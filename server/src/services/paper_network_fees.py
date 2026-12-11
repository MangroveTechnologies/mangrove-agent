"""Read-only gas estimation for an explicitly configured paper swap route."""

import json
from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.services import broker_store as store
from src.services import dex_service, onchain_assets
from src.shared.clients.mangrove import mangrove_markets_client
from src.shared.errors import SdkError


class PaperExecutionContext(BaseModel):
    """Addresses are supplied explicitly; no wallet, signing or balance is needed."""

    model_config = ConfigDict(extra="forbid")
    chain_id: int = Field(strict=True, gt=0)
    base_token_address: str = Field(pattern=r"^0x[0-9a-fA-F]{40}$")
    quote_token_address: str = Field(pattern=r"^0x[0-9a-fA-F]{40}$")
    # The engine's bars, stops, account inputs and P&L all use USD. The DEX
    # route uses USDC, converted only at the gas-estimation boundary.
    settlement_currency: Literal["USD"] = "USD"


def context(strategy_id: str) -> dict | None:
    with store.connection() as conn:
        row = conn.execute("SELECT paper_execution_context_json FROM strategies WHERE id=?", (strategy_id,)).fetchone()
    return json.loads(row[0]) if row and row[0] else None


def applicable(strategy_id: str) -> bool:
    """A configured broker or adopted equity route does not execute a swap."""
    with store.connection() as conn:
        if conn.execute("SELECT 1 FROM broker_routes WHERE strategy_id=?", (strategy_id,)).fetchone():
            return False
        bound = conn.execute("SELECT asset_class FROM local_deployments WHERE strategy_id=?", (strategy_id,)).fetchone()
    return not bound or bound[0] != "equity"


def book_currency(strategy_id: str) -> str:
    """New explicit books use USD; legacy USDC-tagged receipts stay unchanged."""
    route = context(strategy_id)
    return PaperExecutionContext.model_validate(route).settlement_currency if route else "USDC"


def configure(strategy_id: str, value: PaperExecutionContext) -> dict:
    """Set an inactive, history-free paper route without activating any execution."""
    with store.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT status,evaluation_lane,market_context_json FROM strategies WHERE id=?", (strategy_id,)).fetchone()
        if not row or row[0] not in {"draft", "inactive"}:
            raise SdkError("Paper execution context requires an inactive strategy.")
        market = json.loads(row["market_context_json"] or "{}")
        if row["evaluation_lane"] != "stateless" or market.get("quote_token") != "USD":
            raise SdkError("A USD paper context requires the stateless lane and an explicitly recorded USD evaluation market.")
        if value.base_token_address.lower() == value.quote_token_address.lower():
            raise SdkError("Paper base and quote addresses must differ.")
        for table in ("trades", "positions", "broker_orders"):
            if conn.execute(f"SELECT 1 FROM {table} WHERE strategy_id=? LIMIT 1", (strategy_id,)).fetchone():
                raise SdkError("A strategy with execution history cannot change its paper route.")
        conn.execute("UPDATE strategies SET paper_execution_context_json=?,updated_at=? WHERE id=?",
                     (value.model_dump_json(), store.now(), strategy_id))
    return value.model_dump()


def _positive(value) -> Decimal:
    if isinstance(value, bool):
        raise ValueError("boolean price")
    number = Decimal(str(value))
    if not number.is_finite() or number <= 0:
        raise ValueError("non-positive or non-finite gas estimate input")
    return number


def estimate(strategy_id, intent, mark) -> dict:
    """Quote gas units × current max fee / USDC price in native wei × USDC/USD.

    The 1inch price v1.1 endpoint without a currency parameter returns native
    wei per token, not USD. Dividing by the configured USDC token price converts
    into route USDC, then a current USD price values the paper book. Every call is a
    read; no prepare, approval, signing, balance access or transaction occurs.
    """
    if not applicable(strategy_id):
        raise SdkError("network_fees_not_applicable")
    route = context(strategy_id)
    if not route:
        raise SdkError("network_fee_execution_context_required")
    route = PaperExecutionContext.model_validate(route)
    client = mangrove_markets_client()
    started = datetime.now(timezone.utc)
    for address, symbol in ((route.base_token_address, intent.symbol), (route.quote_token_address, "USDC")):
        token = client.dex.token_info(chain_id=route.chain_id, address=address)
        # The SDK exposes chain_id but retains 1inch's chainId as extra data.
        # Validate every supplied identity; a missing snake-case field must not
        # hide a conflicting provider value. Some responses omit both fields.
        chains = (getattr(token, "chain_id", None), getattr(token, "chainId", None))
        if (token.address.lower() != address.lower() or not onchain_assets.represents(symbol, token.symbol)
                or any(value is not None and (type(value) is not int or value != route.chain_id) for value in chains)):
            raise SdkError("Paper execution token metadata does not match its configured chain and symbol.")
    fx = client.call_tool_result("oneinch_spot_price", {
        "chain_id": route.chain_id, "tokens": route.quote_token_address, "currency": "USD",
    })
    fx_data = fx.result.data()
    if (fx.result.is_error or not isinstance(fx_data, dict) or fx_data.get("chain_id") != route.chain_id
            or fx_data.get("currency") != "USD"):
        raise SdkError("Gas conversion requires the configured token's explicit USD price.")
    usdc_usd = _positive(next((value for key, value in fx_data.get("prices", {}).items()
                              if key.lower() == route.quote_token_address.lower()), None))
    buy = intent.side == "buy"
    quote = dex_service.get_quote(
        route.quote_token_address if buy else route.base_token_address,
        route.base_token_address if buy else route.quote_token_address,
        float(Decimal(str(intent.amount)) * Decimal(str(mark)) / usdc_usd) if buy else intent.amount,
        route.chain_id, venue_id="1inch",
    )
    units = _positive(quote.get("estimated_gas"))
    if units != units.to_integral_value():
        raise SdkError("Provider gas units must be an integer.")
    gas_response = client.dex.gas_price(chain_id=route.chain_id)
    prices = client.dex.spot_price(chain_id=route.chain_id, tokens=route.quote_token_address)
    if gas_response.chain_id != route.chain_id or prices.chain_id != route.chain_id:
        raise SdkError("Gas or conversion price belongs to another chain.")
    gas = gas_response.gas or {}
    medium = gas.get("medium")
    # Both fields are native wei per gas unit. maxFeePerGas is a conservative
    # current simulation estimate, not a claim about mined effective gas price.
    raw_price = medium.get("maxFeePerGas") if isinstance(medium, dict) else medium
    if raw_price is None:
        raw_price = getattr(gas_response, "medium", None)
    per_gas = _positive(raw_price)
    quote_wei = _positive(next((value for key, value in prices.prices.items()
                               if key.lower() == route.quote_token_address.lower()), None))
    amount = float(units * per_gas / quote_wei * usdc_usd)
    _positive(amount)
    return {"amount": amount, "currency": "USD", "source": "1inch_quote_max_fee_spot_and_usdc_usd",
            "quoted_at": started.isoformat()}
