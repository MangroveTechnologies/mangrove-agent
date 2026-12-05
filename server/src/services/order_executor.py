"""order_executor — SINGLE swap path for cron-driven + user-initiated trades.

Takes an OrderIntent and executes it:
- Paper mode: fetch current market price via mangroveai.crypto_assets,
  build a simulated Trade row with mode=paper, status=simulated,
  tx_hash=None.
- Live mode: full 6-step DEX swap via mangrovemarkets:
    1. dex_service.get_quote (human amount -> float-exact base units)
    2. dex.approve_token for exactly the quoted base units (may return None)
    3. If approval returned: wallet_manager.sign → dex.broadcast → poll
       tx_status, then re-quote the same base units
    4. dex.prepare_swap from the latest quote, bound to an intent built
       from that quote
    5. wallet_manager.sign → dex.broadcast
    6. poll dex.tx_status until confirmed
  Build a Trade row with mode=live, tx_hash, fill price from quote.

Both paths end with trade_log.log_trade + optionally update_position.

Callers:
- strategy_service.tick (cron-driven): passes order_intents from
  mangroveai.execution.evaluate() + the strategy's mode + wallet_address
  from the allocation.
- POST /dex/swap route (user-initiated): builds an OrderIntent from the
  request body + hands to execute_one(mode='live').
"""

from __future__ import annotations

import json
import math
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Literal

from src.config import app_config
from src.models.domain import OrderIntent, Position, Trade
from src.services import dex_service, trade_log
from src.services.transaction_intent import (
    NATIVE_TOKEN,
    ONEINCH_ROUTING_FEE_BPS,
    ApprovalIntent,
    SwapIntent,
    minimum_return,
    router_for_chain,
    validate_transaction,
)
from src.services.wallet_manager import sign as wallet_sign
from src.shared.clients.mangrove import mangrove_ai_client, mangrove_markets_client
from src.shared.errors import SdkError, SigningError, ValidationError
from src.shared.logging import get_logger

_log = get_logger(__name__)

# How long to wait for a tx to move past "pending" when broadcasting a live swap.
_TX_POLL_TIMEOUT_S = 60.0
_TX_POLL_INTERVAL_S = 2.0


def _fetch_mark_price(symbol: str) -> float:
    """Pull a current mark price via crypto_assets.get_market_data()."""
    resp = mangrove_ai_client().crypto_assets.get_market_data(symbol)
    data = getattr(resp, "data", None) or {}
    for key in ("current_price", "price", "usd_price"):
        if key in data and data[key] is not None:
            try:
                return float(data[key])
            except (TypeError, ValueError):
                continue
    raise SdkError(
        f"No current price found in market data for {symbol}.",
        suggestion="Check the symbol is recognized by mangroveai.crypto_assets.get_market_data().",
    )


def _fetch_usd_mark_price(symbol: str) -> float:
    """Explicit USD reading for new USD paper books; never assume a selected pair."""
    response = mangrove_ai_client().crypto_assets.get_market_data(symbol, provider="coingecko")
    if getattr(response, "quote_token", None) != "USD" or getattr(response, "price_stale", None) is True:
        raise SdkError("Paper USD book requires a current explicitly USD market reading.")
    data = getattr(response, "data", None) or {}
    price = data.get("current_price")
    if isinstance(price, bool) or not isinstance(price, (float, int)) or not math.isfinite(price) or price <= 0:
        raise SdkError("Paper USD market reading has no finite positive price.")
    return float(price)


_BPS = 10_000.0
# slippage_bps already includes the per-fill floor top-up; floor_topup_bps is informational.
_QUOTE_RATES = ("fee_bps", "slippage_bps")
PAPER_COST_SOURCE_QUOTE = "execution_cost_quote"
PAPER_COST_SOURCE_FALLBACK = "fallback_exit_no_fresh_quote"
PAPER_EXIT_FALLBACK_SLIPPAGE_BPS = 25.0
PAPER_COST_FLOOR_BPS = 5.0


def _usable_cost_quote(intent: OrderIntent) -> tuple[dict | None, str | None]:
    """The engine's per-fill cost quote, or None and why it cannot price this fill."""
    quote = intent.execution_cost_quote
    if not isinstance(quote, dict):
        return None, intent.execution_cost_quote_reason or "execution_cost_quote absent"
    if not all(k in quote for k in _QUOTE_RATES):
        return None, intent.execution_cost_quote_reason or "execution_cost_quote has no rates"
    if quote.get("basis") != "reference_notional":
        return None, f"execution_cost_quote basis {quote.get('basis')!r} is not reference_notional"
    rates = {}
    for key in _QUOTE_RATES:
        value = quote[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            return None, f"execution_cost_quote {key} is not a non-negative number"
        rates[key] = float(value)
        if value >= _BPS:
            return None, f"execution_cost_quote {key} must be below 10000"
    topup = quote.get("floor_topup_bps", 0.0)
    if isinstance(topup, bool) or not isinstance(topup, (int, float)) or not math.isfinite(topup) or topup < 0:
        return None, "execution_cost_quote floor_topup_bps is not a non-negative number"
    return {**quote, **rates}, None


def _fresh_paper_cost_quote(intent: OrderIntent, strategy_id: str, mark: float) -> dict:
    """Ask the canonical engine at fill time, independently of an evaluation quote."""
    from src.services import paper_confirmed, paper_network_fees, strategy_service

    row = strategy_service._get_row(strategy_id)
    strategy = strategy_service._stateless_strategy_dict(row)
    strategy.update(strategy_service.PAPER_EVALUATION_FIELDS)
    strategy["prior_30d_quote_volume"] = paper_confirmed.prior_30d_quote_volume(strategy_id)
    request = {
        "strategy": strategy, "side": intent.side, "reference_price": mark,
        "quantity": intent.amount, "settlement_currency": paper_network_fees.book_currency(strategy_id),
    }
    gas, gas_reason = None, "network_fees_disabled"
    if not paper_network_fees.applicable(strategy_id):
        gas_reason = "network_fees_not_applicable"
        strategy["execution_config"] = {**strategy["execution_config"], "network_fees_enabled": False}
    elif strategy["execution_config"].get("network_fees_enabled") is True:
        try:
            gas = paper_network_fees.estimate(strategy_id, intent, mark)
            request["network_fee"] = gas
        except Exception as exc:
            gas_reason = "network_fee_estimate_unavailable: " + type(exc).__name__ + ": " + str(exc)[:200]
    try:
        response = mangrove_ai_client().execution.paper_cost_quote(request)
        data = response if isinstance(response, dict) else response.model_dump(exclude_none=True)
    except Exception as exc:
        # A current independently sourced gas estimate remains usable for a
        # protective exit even if the core engine quote is unavailable.
        data = {"execution_cost_quote_reason": "fresh_quote_failed: " + type(exc).__name__ + ": " + str(exc)[:200]}
    if not isinstance(data, dict):
        raise SdkError("Fresh paper quote response was not an object.")
    if gas is not None:
        data["network_fee"] = gas
    else:
        data.pop("network_fee", None)
        data["network_fee_reason"] = gas_reason
    return data


def _paper_network_fee(strategy_id: str, fresh: dict) -> tuple[float, dict]:
    """Gas is paid once in booked cash; missing gas is never described as free."""
    from src.services import paper_network_fees, strategy_service

    config = json.loads(strategy_service._get_row(strategy_id)["execution_config_json"] or "{}")
    if not paper_network_fees.applicable(strategy_id):
        return 0.0, {"enabled": False, "known": True, "reason": "network_fees_not_applicable"}
    if config.get("network_fees_enabled") is not True:
        return 0.0, {"enabled": False, "known": True, "reason": "network_fees_disabled"}
    gas = fresh.get("network_fee")
    try:
        if not isinstance(gas, dict) or gas.get("currency") != paper_network_fees.book_currency(strategy_id) or not gas.get("source"):
            raise ValueError("missing same-currency estimate")
        amount = gas["amount"]
        if isinstance(amount, bool) or not isinstance(amount, (float, int)) or not math.isfinite(amount) or amount < 0:
            raise ValueError("invalid gas amount")
        at = datetime.fromisoformat(gas["quoted_at"].replace("Z", "+00:00"))
        if at.tzinfo is None or not 0 <= (datetime.now(timezone.utc) - at).total_seconds() <= 120:
            raise ValueError("stale or future gas estimate")
        return amount, {**gas, "enabled": True, "known": True}
    except (ValueError, KeyError, TypeError, AttributeError):
        return 0.0, {"enabled": True, "known": False, "reason": fresh.get("network_fee_reason") or "network_fee_estimate_unavailable"}


def _recheck_paper_gas_at_booking(trade: Trade) -> None:
    """A wait for the book lock cannot freshen an earlier gas observation."""
    receipt = trade.fees.get("paper_costs", {}).get("network_fee", {})
    if not receipt.get("enabled") or not receipt.get("known"):
        return
    at = datetime.fromisoformat(receipt["quoted_at"].replace("Z", "+00:00"))
    if at.tzinfo is not None and 0 <= (datetime.now(timezone.utc) - at).total_seconds() <= 120:
        return
    if trade.order_intent.action != "exit":
        raise SdkError("Paper entry refused: network_fee_estimate_stale_at_booking")
    # Protective exit continuity: remove a now-stale estimate instead of
    # presenting it as current gas. Core fee and slippage remain charged.
    trade.output_amount += receipt["amount"]
    trade.fees["paper_costs"]["network_fee"] = {
        "enabled": True, "known": False, "reason": "network_fee_estimate_stale_at_booking",
    }


def _last_quoted_paper_fee(strategy_id: str) -> dict:
    """A known earlier engine fee is evidence, never a current venue schedule."""
    from src.services import broker_store

    now = datetime.now(timezone.utc)
    with broker_store.connection() as conn:
        rows = conn.execute("SELECT id,fees_json,executed_at FROM trades WHERE strategy_id=? "
                            "AND mode='paper' AND status='simulated' ORDER BY julianday(executed_at) DESC,id DESC",
                            (strategy_id,))
        for row in rows:
            try:
                fees = json.loads(row["fees_json"] or "{}")
                if not isinstance(fees, dict):
                    raise ValueError("invalid fee receipt")
                costs = fees.get("paper_costs") or {}
                if not isinstance(costs, dict):
                    raise ValueError("invalid fee receipt")
                fee = costs.get("fee_bps")
                if costs.get("source") != PAPER_COST_SOURCE_QUOTE:
                    continue
                if (isinstance(fee, bool) or not isinstance(fee, (int, float))
                        or not math.isfinite(fee) or not 0 <= fee < _BPS):
                    raise ValueError("invalid recorded fee")
                quoted_at = costs.get("quoted_at") or row["executed_at"]
                at = datetime.fromisoformat(quoted_at.replace("Z", "+00:00"))
                booked_at = datetime.fromisoformat(row["executed_at"].replace("Z", "+00:00"))
                if at.tzinfo is None:
                    at = at.replace(tzinfo=timezone.utc)
                if booked_at.tzinfo is None:
                    booked_at = booked_at.replace(tzinfo=timezone.utc)
                if at > now or booked_at > now:
                    raise ValueError("future fee receipt")
                age = (now - at).total_seconds()
            except (ValueError, TypeError, AttributeError):
                _log.warning("paper.fee.invalid_receipt", strategy_id=strategy_id, trade_id=row["id"])
                continue
            return {"fee_bps": fee, "fee_known": True, "fee_source": "last_engine_quote",
                    "fee_source_quoted_at": quoted_at, "fee_source_age_seconds": age}

    return {"fee_bps": 0.0, "fee_known": False, "fee_source": "unknown",
            "fee_source_quoted_at": None, "fee_source_age_seconds": None}


def _paper_fill(intent: OrderIntent, strategy_id: str, evaluation_id: str | None, *, record: bool = True) -> Trade:
    """Fresh engine pricing for entries; protective exits retain a flagged fallback."""
    from src.services import paper_network_fees

    currency = paper_network_fees.book_currency(strategy_id)
    mark = _fetch_usd_mark_price(intent.symbol) if currency == "USD" else _fetch_mark_price(intent.symbol)
    quoted_at = None
    fresh = {}
    try:
        fresh = _fresh_paper_cost_quote(intent, strategy_id, mark)
        quoted_at = fresh.get("quoted_at")
        quoted_intent = intent.model_copy(update={
            "execution_cost_quote": fresh.get("execution_cost_quote"),
            "execution_cost_quote_reason": fresh.get("execution_cost_quote_reason"),
        })
        quote, missing = _usable_cost_quote(quoted_intent)
    except Exception as exc:
        quote, missing = None, "fresh_quote_failed: " + type(exc).__name__ + ": " + str(exc)[:200]
    gas_amount, gas_receipt = _paper_network_fee(strategy_id, fresh)
    if not gas_receipt["known"]:
        if intent.action != "exit":
            raise SdkError("Paper entry refused: " + gas_receipt["reason"])
        _log.warning("order.paper.network_fee_unknown", strategy_id=strategy_id, reason=gas_receipt["reason"])
    source = PAPER_COST_SOURCE_QUOTE
    fallback = {}
    if quote is None:
        if intent.action != "exit":
            raise SdkError("Paper entry refused: fresh execution cost quote unavailable: " + str(missing))
        fallback = _last_quoted_paper_fee(strategy_id)
        quote = {"fee_bps": fallback["fee_bps"], "slippage_bps": PAPER_EXIT_FALLBACK_SLIPPAGE_BPS,
                 "floor_topup_bps": 0.0, "fee_model": "last_known_or_unknown",
                 "slippage_model": "exit_fallback_25bps", "basis": "reference_notional"}
        source = PAPER_COST_SOURCE_FALLBACK
        _log.warning("order.paper.cost_quote_missing", strategy_id=strategy_id,
                     symbol=intent.symbol, side=intent.side, reason=missing)
    # The fee is charged on the slipped price. Solve the combined floor on the
    # reference notional, separately for buys and sells; the rates do not just add.
    fee_rate = quote["fee_bps"] / _BPS
    required_slip = max(0.0, (PAPER_COST_FLOOR_BPS / _BPS - fee_rate)
                        / (1 + fee_rate if intent.side == "buy" else 1 - fee_rate))
    floor_added = max(0.0, required_slip * _BPS - quote["slippage_bps"])
    quote = {**quote, "slippage_bps": quote["slippage_bps"] + floor_added,
             "floor_topup_bps": float(quote.get("floor_topup_bps") or 0.0) + floor_added}
    adverse = quote["slippage_bps"] / _BPS
    fill_price = mark * (1 + adverse) if intent.side == "buy" else mark * (1 - adverse)
    fee = intent.amount * fill_price * quote["fee_bps"] / _BPS
    paper_costs = {
        "source": source,
        "reference_price": mark,
        "quoted_at": quoted_at if source == PAPER_COST_SOURCE_QUOTE else None,
        **fallback,
        "fee_amount": fee,
        "fee_asset": currency,
        "network_fee": gas_receipt,
        **{k: quote.get(k) for k in (*_QUOTE_RATES, "floor_topup_bps", "fee_model", "slippage_model", "basis")},
    }
    if missing is not None:
        paper_costs["reason"] = missing
    # New explicit paper books use the engine's USD accounting currency.
    # Older books keep their original USDC labels and numeric receipts.
    if intent.side == "buy":
        input_token, output_token = currency, intent.symbol
        input_amount = intent.amount * fill_price + fee + gas_amount
        output_amount = intent.amount
    else:
        input_token, output_token = intent.symbol, currency
        input_amount = intent.amount
        output_amount = intent.amount * fill_price - fee - gas_amount

    trade = Trade(
        id=str(uuid.uuid4()),
        strategy_id=strategy_id,
        evaluation_id=evaluation_id,
        order_intent=intent,
        mode="paper",
        tx_hash=None,
        input_token=input_token,
        input_amount=input_amount,
        output_token=output_token,
        output_amount=output_amount,
        fill_price=fill_price,
        fees={"paper_costs": paper_costs},
        status="simulated",
        executed_at=trade_log.now_utc(),
    )
    if record:
        _recheck_paper_gas_at_booking(trade)
        trade_log.log_trade(trade)
    if record:
        _log.info(
            "order.paper.simulated",
            trade_id=trade.id,
            strategy_id=strategy_id,
            symbol=intent.symbol,
            side=intent.side,
            amount=intent.amount,
            fill_price=fill_price,
            reference_price=mark,
            fee=fee,
            cost_source=paper_costs["source"],
        )
    return trade


def _poll_tx(tx_hash: str, chain_id: int, venue_id: str | None = None) -> dict[str, Any]:
    """Poll dex.tx_status until it's out of 'pending' or timeout."""
    client = mangrove_markets_client()
    deadline = time.monotonic() + _TX_POLL_TIMEOUT_S
    last_status: Any = None
    while time.monotonic() < deadline:
        status = client.dex.tx_status(tx_hash=tx_hash, chain_id=chain_id, venue_id=venue_id)
        last_status = status
        s = (getattr(status, "status", "") or "").lower()
        if s and s != "pending":
            return {
                "tx_hash": tx_hash,
                "status": s,
                "block_number": getattr(status, "block_number", None),
                "error": getattr(status, "error_message", None),
            }
        time.sleep(_TX_POLL_INTERVAL_S)
    return {
        "tx_hash": tx_hash,
        "status": (getattr(last_status, "status", "timeout") or "timeout"),
        "block_number": None,
        "error": "poll timeout",
    }


def _validate_slippage(slippage_pct: float | None) -> None:
    """Raise SigningError if slippage_pct is missing or out of range."""
    if slippage_pct is None:
        raise SigningError(
            "slippage_pct is required for live swaps.",
            suggestion=(
                "Direct swap callers pass slippage_pct in the request body "
                "(decimal, e.g. 0.002 = 0.2%). Cron-driven swaps pull it "
                "from the active allocation — re-promote the strategy to "
                "live with an allocation block that includes slippage_pct."
            ),
        )
    if not isinstance(slippage_pct, (int, float)) or not math.isfinite(slippage_pct) or slippage_pct <= 0 or slippage_pct > 0.0025:
        raise SigningError(
            f"slippage_pct {slippage_pct} outside allowed range (0, 0.0025].",
            suggestion=(
                "Max allowed slippage is 0.25% (0.0025 decimal). Tighter "
                "values trade off fewer fills for better prices; looser "
                "values are refused to prevent rekt-on-illiquid-pair "
                "execution."
            ),
        )


def _resolve_tokens(intent: OrderIntent) -> tuple[str, str, float]:
    """Determine input/output tokens and the INPUT amount from an OrderIntent.

    Prefers explicit token addresses (user-initiated swaps via /dex/swap),
    where `amount` is already the input-token amount and is used verbatim.

    Cron/engine intents carry `amount` in ASSET units (the engine's
    position_size, #139). The DEX swap API takes the INPUT amount:
    - buy  (USDC -> asset): input = amount * price, using the engine's
      evaluation-time `ref_price` (fallback: current mark price). Same
      convention as _paper_fill, so paper and live take the same economic
      exposure for the same intent.
    - sell (asset -> USDC): the input IS the asset qty — pass through.
    """
    if intent.input_token_address and intent.output_token_address:
        return intent.input_token_address, intent.output_token_address, intent.amount
    if intent.side == "buy":
        price = intent.ref_price or _fetch_mark_price(intent.symbol)
        return "USDC", intent.symbol, intent.amount * price
    return intent.symbol, "USDC", intent.amount


def _swap_intent(
    quote: dict,
    *,
    chain_id: int,
    wallet_address: str,
    router_address: str,
    input_token: str,
    output_token: str,
    amount_base_units: int,
    slippage_pct: float,
) -> SwapIntent:
    """Intent for the swap that ``quote`` prepares, at the approved amount.

    The minimum output comes from this quote, the one prepare_swap builds
    from, after the reviewed routing fee and the caller's slippage.
    """
    if quote.get("input_amount_base_units") != amount_base_units:
        raise SdkError("DEX quote amount differs from the approved swap amount.")
    return SwapIntent(
        chain_id, wallet_address, router_address, input_token, output_token,
        amount_base_units, minimum_return(
            quote.get("output_amount_base_units"), slippage_pct,
            routing_fee_bps=ONEINCH_ROUTING_FEE_BPS,
        ),
        routing_fee_bps=ONEINCH_ROUTING_FEE_BPS,
    )


def _handle_approval(
    client: Any,
    input_token: str,
    chain_id: int,
    wallet_address: str,
    venue_id: str | None,
    *,
    amount_base_units: int,
    router_address: str,
) -> str | None:
    """Steps 2-3: approve token + sign/broadcast + poll. Returns approval tx_hash or None."""
    if input_token == NATIVE_TOKEN:
        return None
    try:
        approval_tx = client.dex.approve_token(
            token_address=input_token,
            chain_id=chain_id,
            wallet_address=wallet_address,
            amount=amount_base_units,
        )
    except Exception as e:  # noqa: BLE001
        raise SdkError(f"dex.approve_token failed: {e}") from e

    if approval_tx is None:
        return None

    approval_payload = getattr(approval_tx, "payload", {})
    approval_intent = ApprovalIntent(chain_id, wallet_address, input_token, router_address, amount_base_units)
    validate_transaction(approval_payload, approval_intent, wallet_address, chain_id)
    signed_approval = wallet_sign(
        approval_payload,
        wallet_address,
        chain_id=chain_id,
        intent=approval_intent,
    )
    _log.info("order.live.signed", kind="approval", wallet=wallet_address)
    try:
        broadcast_result = client.dex.broadcast(signed_tx=signed_approval, chain_id=chain_id, venue_id=venue_id)
    except Exception as e:  # noqa: BLE001
        raise SdkError(f"dex.broadcast(approval) failed: {e}") from e

    approval_tx_hash = getattr(broadcast_result, "tx_hash", None)
    _log.info("order.live.broadcast", kind="approval", tx_hash=approval_tx_hash)
    if not approval_tx_hash:
        raise SdkError("Approval broadcast outcome is unresolved: no transaction hash; no swap submitted.")
    if approval_tx_hash:
        poll_result = _poll_tx(approval_tx_hash, chain_id, venue_id)
        if poll_result["status"] not in ("confirmed", "success"):
            raise SdkError(
                f"Approval tx did not confirm: {poll_result['status']} ({poll_result.get('error')})",
            )
    return approval_tx_hash


def _live_swap(
    intent: OrderIntent,
    strategy_id: str,
    evaluation_id: str | None,
    wallet_address: str,
    chain_id: int | None = None,
    venue_id: str | None = None,
    slippage_pct: float | None = None,
    max_input_amount: float | None = None,
) -> Trade:
    """Execute the full 6-step live swap flow.

    The SDK never receives the private key — signing happens locally via
    wallet_manager.sign(). The SDK sees unsigned tx payloads + signed tx
    hex strings.

    `slippage_pct` is the user's tolerance as a DECIMAL (0.005 = 0.5%).
    REQUIRED for live swaps — no fallback. Direct swaps supply it via
    SwapRequest; cron swaps via the active allocation (migration 004
    added `slippage_pct` to the allocations table). Capped at 0.0025
    (0.25%) at the input layer; re-checked here as defense-in-depth.
    Converted to the upstream's percentage convention (1.0 = 1%) at
    the `dex.prepare_swap()` boundary.
    """
    if chain_id is None:
        raise SigningError(
            "chain_id is required for live swaps.",
            suggestion="Pass chain_id in the OrderIntent metadata or strategy config.",
        )

    _validate_slippage(slippage_pct)

    client = mangrove_markets_client()
    input_token, output_token, input_amount = _resolve_tokens(intent)
    requested_input_token, requested_output_token = input_token, output_token
    # These assets come from the original order, never prepare_swap's payload.
    input_token = dex_service.resolve_token_address(client, chain_id, input_token)
    output_token = dex_service.resolve_token_address(client, chain_id, output_token)
    router_address = router_for_chain(chain_id)

    # Allocation cap: cron intents are sized by the ENGINE off its own
    # simulated account, not off the user's allocation block. Never spend
    # more input than the allocation allows (defense for the funds path;
    # user-initiated /dex/swap passes no cap — the user typed the amount).
    if max_input_amount is not None and input_amount > max_input_amount:
        _log.warning(
            "order.live.amount_capped",
            strategy_id=strategy_id,
            symbol=intent.symbol,
            requested_input=input_amount,
            allocation_cap=max_input_amount,
        )
        input_amount = max_input_amount

    # 0. Preflight: refuse a wallet that holds none of the input token before
    # quoting or signing an approval (formerly the Claude-only
    # preflight-swap.sh hook; now enforced for every client).
    dex_service.require_input_balance(client, input_token, chain_id, wallet_address)

    # 1. Quote — via dex_service, the single human<->base-units boundary.
    # `input_amount` is HUMAN units (the agent's convention everywhere);
    # dex_service resolves the token's decimals, converts to the base
    # units the backend expects, rejects dust that rounds to 0, and
    # converts the returned amounts back to human units.
    quote = dex_service.get_quote(
        input_token=input_token,
        output_token=output_token,
        amount=input_amount,
        chain_id=chain_id,
        venue_id=venue_id,
    )

    _log.info(
        "order.executing",
        trade_symbol=intent.symbol,
        side=intent.side,
        input_token=input_token,
        output_token=output_token,
        input_amount=input_amount,
        quote_id=quote.get("quote_id"),
    )

    # The quote's float-exact base units are the one amount approved, prepared
    # and signed. The current provider estimates the swap against on-chain
    # allowance, so a first swap needs its finite approval confirmed before
    # prepare_swap can return calldata. Unsupported routes may therefore leave
    # that bounded allowance and approval gas, never a swap.
    amount_base_units = quote["input_amount_base_units"]
    approval_tx_hash = _handle_approval(
        client, input_token, chain_id, wallet_address, venue_id,
        amount_base_units=amount_base_units, router_address=router_address,
    )
    # Everything between a confirmed approval and the signed swap runs in one
    # try, so any failure there (re-quote, intent, prepare, validation,
    # signing) is reported and recorded with the approval it leaves behind.
    fees: dict[str, Any] = {}
    sdk_slippage = slippage_pct * 100.0  # type: ignore[operator]
    try:
        if approval_tx_hash:
            # The swap is prepared after the approval confirms, so its minimum
            # output and recorded fees come from a quote taken after it as well.
            quote = dex_service.get_quote(
                input_token=input_token,
                output_token=output_token,
                amount=input_amount,
                chain_id=chain_id,
                venue_id=venue_id,
            )
        swap_intent = _swap_intent(
            quote, chain_id=chain_id, wallet_address=wallet_address, router_address=router_address,
            input_token=input_token, output_token=output_token,
            amount_base_units=amount_base_units, slippage_pct=slippage_pct,  # type: ignore[arg-type]
        )
        fees = {
            "venue_fee": quote.get("venue_fee", 0.0),
            "mangrove_fee": quote.get("mangrove_fee", 0.0),
            "price_impact_percent": quote.get("price_impact_percent", 0.0),
            "routing_fee_cap_bps": ONEINCH_ROUTING_FEE_BPS,
            "minimum_return_base_units": str(swap_intent.min_return_amount),
            "gross_quote_output_base_units": str(quote.get("output_amount_base_units")),
        }

        # 4. Prepare swap (nonce is fetched after the confirmed approval).
        # Upstream `dex.prepare_swap` takes slippage as a PERCENTAGE
        # (1.0 = 1%, documented in MangroveMarkets-MCP-Server/src/dex/tools.py).
        # Our API convention is DECIMAL (0.005 = 0.5%) to match the rest of
        # the trading stack (MangroveAI trading defaults: backtest slippage_pct
        # = 0.004 = 0.4%). Convert at the boundary.
        try:
            swap_tx = client.dex.prepare_swap(
                quote_id=quote["quote_id"], wallet_address=wallet_address, slippage=sdk_slippage,
            )
        except Exception as e:  # noqa: BLE001
            raise SdkError(f"dex.prepare_swap failed: {e}") from e
        validate_transaction(getattr(swap_tx, "payload", {}), swap_intent, wallet_address, chain_id)
        # 5. Sign only the transaction matching the original operation.
        signed_swap = wallet_sign(
            getattr(swap_tx, "payload", {}), wallet_address, chain_id=chain_id, intent=swap_intent,
        )
    except Exception as exc:
        if not approval_tx_hash:
            raise
        detail = getattr(exc, "message", None) or str(exc) or type(exc).__name__
        message = (
            f"Swap was not broadcast. Approval {approval_tx_hash} was confirmed; "
            f"its bounded allowance and gas remain. {detail}"
        )
        trade_log.log_trade(Trade(
            id=str(uuid.uuid4()), strategy_id=strategy_id, evaluation_id=evaluation_id,
            order_intent=intent, mode="live", tx_hash=None,
            input_token=requested_input_token, input_amount=input_amount,
            output_token=requested_output_token, output_amount=0, fill_price=0,
            fees={**fees, "approval_tx_hash": approval_tx_hash, "swap_broadcast": False,
                  "error": detail}, status="failed", executed_at=trade_log.now_utc(),
        ))
        if isinstance(exc, (SigningError, SdkError, ValidationError)):
            raise type(exc)(message, suggestion=exc.suggestion) from None
        raise SdkError(message) from exc
    _log.info("order.live.signed", kind="swap", wallet=wallet_address)
    try:
        broadcast_result = client.dex.broadcast(signed_tx=signed_swap, chain_id=chain_id, venue_id=venue_id)
    except Exception as e:  # noqa: BLE001
        raise SdkError(f"dex.broadcast(swap) failed: {e}") from e
    tx_hash = getattr(broadcast_result, "tx_hash", None)
    _log.info("order.live.broadcast", kind="swap", tx_hash=tx_hash)

    # 6. Poll
    final = _poll_tx(tx_hash, chain_id, venue_id) if tx_hash else {"status": "failed", "error": "no tx_hash"}
    status_str = final["status"]
    confirmed_at = trade_log.now_utc() if status_str in ("confirmed", "success") else None
    trade_status = (
        "confirmed" if status_str in ("confirmed", "success") else ("failed" if status_str == "failed" else "pending")
    )
    _log.info("order.live.confirmed", tx_hash=tx_hash, status=status_str, block_number=final.get("block_number"))

    # dex_service already converted output_amount back to human units
    # (the raw value is quote["output_amount_base_units"]).
    output_amount = float(quote.get("output_amount", 0.0))

    # Fill price in the paper-mode convention: the price of intent.symbol
    # in the counter-token (input per output on a buy, output per input on
    # a sell). The quote's raw exchange_rate is a BASE-UNITS ratio (e.g.
    # 1.79e-9 for WETH->USDC), not a human price — never store it as one.
    if intent.side == "buy":
        fill_price = (input_amount / output_amount) if output_amount else 0.0
    else:
        fill_price = (output_amount / input_amount) if input_amount else 0.0

    trade = Trade(
        id=str(uuid.uuid4()),
        strategy_id=strategy_id,
        evaluation_id=evaluation_id,
        order_intent=intent,
        mode="live",
        tx_hash=tx_hash,
        input_token=requested_input_token,
        input_amount=input_amount,
        output_token=requested_output_token,
        output_amount=output_amount,
        fill_price=fill_price,
        fees={**fees, "approval_tx_hash": approval_tx_hash},
        status=trade_status,
        executed_at=trade_log.now_utc(),
        confirmed_at=confirmed_at,
    )
    trade_log.log_trade(trade)
    return trade


def execute_one(
    intent: OrderIntent,
    mode: Literal["paper", "live"],
    strategy_id: str = "user-initiated",
    evaluation_id: str | None = None,
    wallet_address: str | None = None,
    chain_id: int | None = None,
    venue_id: str | None = None,
    slippage_pct: float | None = None,
    max_input_amount: float | None = None,
) -> Trade:
    """Execute a single OrderIntent.

    `slippage_pct` is a DECIMAL (0.005 = 0.5%). REQUIRED for live mode —
    there is no fallback; _validate_slippage raises without it. Direct
    callers pass it in the request body, cron callers pull it from the
    active allocation (migration 004).

    strategy_id defaults to "user-initiated" for /dex/swap-style callers;
    cron-driven callers pass the real strategy UUID.
    """
    if mode == "paper":
        trade = _paper_fill(intent, strategy_id=strategy_id, evaluation_id=evaluation_id)
    elif mode == "live":
        if not wallet_address:
            raise SigningError(
                "wallet_address is required for live execution.",
                suggestion="Pass a wallet_address from the strategy's active allocation, or from the /dex/swap request body.",
            )
        # Backup gate: live trading refuses on wallets the user hasn't
        # confirmed backing up. The user's signed-off backup is the
        # disaster-recovery path if the master key is ever lost; we will
        # not move real funds without it. Paper mode is exempt (above).
        from src.services.wallet_manager import require_backup_confirmed

        require_backup_confirmed(wallet_address)
        trade = _live_swap(
            intent,
            strategy_id=strategy_id,
            evaluation_id=evaluation_id,
            wallet_address=wallet_address,
            chain_id=chain_id,
            venue_id=venue_id,
            slippage_pct=slippage_pct,
            max_input_amount=max_input_amount,
        )
    else:
        raise SigningError(f"Unknown mode: {mode}")

    _maintain_position(trade, strategy_id=strategy_id)
    return trade


def _maintain_position(trade: Trade, strategy_id: str) -> None:
    """Keep the LOCAL positions table in sync with strategy fills (#151).

    The agent persists its own positions in ALL cases — regardless of
    which evaluation lane produced the intent or whether the engine also
    tracks the position server-side. Entry fills open a row (keyed to the
    engine's position id when the intent carries one), exit fills close
    the matching row pro-rata and fill the exit trade's p_and_l.

    Bookkeeping must never fail a trade: errors are logged, not raised.
    User-initiated swaps (no strategy) are not positions — skipped.
    """
    intent = trade.order_intent
    if intent is None or strategy_id == "user-initiated":
        return
    if trade.status not in {"confirmed", "simulated"}:
        return
    if trade.mode == "live" and not (trade.fees.get("settlement") or {}).get("asset_fill_verified"):
        # Legacy status labels and quote amounts do not prove a physical fill.
        # Strategy LIVE uses dex_confirmed's atomic receipt journal instead.
        return
    try:
        if intent.action == "enter":
            # Asset quantity acquired: for a buy, the output leg.
            entry_amount = trade.output_amount if intent.side == "buy" else trade.input_amount
            trade_log.update_position(
                Position(
                    id=intent.engine_position_id or str(uuid.uuid4()),
                    strategy_id=strategy_id,
                    asset=intent.symbol,
                    entry_trade_id=trade.id,
                    entry_price=trade.fill_price,
                    entry_amount=float(entry_amount or 0.0),
                    entry_time=trade.executed_at,
                    status="open",
                    stop_loss=intent.stop_loss,
                    take_profit=intent.take_profit,
                )
            )
            return

        # Exit: close the engine-keyed row, else oldest open (FIFO).
        position = None
        if intent.engine_position_id:
            position = trade_log.get_position(intent.engine_position_id)
        if position is None or position.status != "open":
            position = trade_log.find_open_position(strategy_id, intent.symbol)
        if position is None:
            _log.warning(
                "position.exit.unmatched",
                strategy_id=strategy_id,
                symbol=intent.symbol,
                engine_position_id=intent.engine_position_id,
                trade_id=trade.id,
            )
            return

        # Asset quantity sold: for a sell, the input leg.
        exit_amount = float((trade.input_amount if intent.side == "sell" else trade.output_amount) or 0.0)
        position.exit_trade_id = trade.id
        position.exit_price = trade.fill_price
        position.exit_amount = exit_amount
        position.exit_time = trade.executed_at
        position.status = "closed"
        trade_log.update_position(position)

        # P&L on the exit trade, pro-rata for partial exits.
        closed_fraction = min(exit_amount / position.entry_amount, 1.0) if position.entry_amount else 1.0
        entry_cost = position.entry_price * position.entry_amount * closed_fraction
        exit_proceeds = trade.fill_price * exit_amount
        pnl = exit_proceeds - entry_cost
        if trade.mode == "paper":
            entry_fees = trade_log.get_trade_fees(position.entry_trade_id)
            pnl -= _paper_fee(trade.fees) + _paper_fee(entry_fees) * closed_fraction
        trade_log.set_trade_pnl(trade.id, pnl)
    except Exception as e:  # noqa: BLE001
        _log.error(
            "position.bookkeeping.errored",
            strategy_id=strategy_id,
            trade_id=trade.id,
            exception=str(e),
        )


def _paper_fee(fees: dict) -> float:
    return float(((fees or {}).get("paper_costs") or {}).get("fee_amount") or 0.0)


def execute_many(
    intents: list[OrderIntent],
    mode: Literal["paper", "live"],
    strategy_id: str,
    evaluation_id: str | None = None,
    wallet_address: str | None = None,
    chain_id: int | None = None,
    venue_id: str | None = None,
    slippage_pct: float | None = None,
    max_input_amount: float | None = None,
) -> list[Trade]:
    """Execute N intents in order. Failures on one do not abort the batch.

    Exceptions during a single intent's execution are logged as
    order.errored and the batch continues; the returned list only contains
    trades that were successfully logged to SQLite.
    """
    results: list[Trade] = []
    _ = app_config  # config access forces validation at import time in some tests
    for intent in intents:
        try:
            t = execute_one(
                intent,
                mode=mode,
                strategy_id=strategy_id,
                evaluation_id=evaluation_id,
                wallet_address=wallet_address,
                chain_id=chain_id,
                venue_id=venue_id,
                slippage_pct=slippage_pct,
                max_input_amount=max_input_amount,
            )
            results.append(t)
        except Exception as e:  # noqa: BLE001
            _log.error(
                "order.errored",
                strategy_id=strategy_id,
                symbol=intent.symbol,
                side=intent.side,
                exception=str(e),
            )
            # Intentional: don't re-raise. The caller (strategy_service.tick)
            # logs the evaluation and moves on.
    return results
