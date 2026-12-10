"""Gas estimates are read-only, route-bound and booked exactly once."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from src.services import broker_store as store
from src.services import paper_network_fees as gas
from src.services.dex_service import get_quote as real_dex_quote
from src.services.order_executor import _fresh_paper_cost_quote as fresh_quote
from src.shared.errors import SdkError

from tests.integration.test_paper_confirmed import fill, intent, paper, service
from tests.integration.test_paper_confirmed import ledger as ledger

BASE, QUOTE = "0x" + "a" * 40, "0x" + "b" * 40


def set_enabled(value=True):
    with store.connection() as conn:
        cfg = json.loads(conn.execute("SELECT execution_config_json FROM strategies WHERE id='s'").fetchone()[0])
        cfg["network_fees_enabled"] = value
        conn.execute("UPDATE strategies SET execution_config_json=? WHERE id='s'", (json.dumps(cfg),))


def priced(monkeypatch, amount=0.3, **changes):
    monkeypatch.setattr(paper.order_executor, "_fresh_paper_cost_quote", lambda *_: {
        "execution_cost_quote": {"fee_bps": 2, "slippage_bps": 3.000600120024,
                                 "basis": "reference_notional"},
        "network_fee": {"amount": amount, "currency": "USDC", "source": "fixture_1inch",
                        "quoted_at": datetime.now(timezone.utc).isoformat(), **changes},
    })


def test_both_gas_debits_survive_reload_without_affecting_fee_volume(ledger, monkeypatch):
    set_enabled()
    priced(monkeypatch)
    assert fill()
    state, positions, _, complete = paper.inputs("s", service._get_row("s"), 100)
    with store.connection() as conn:
        entry = dict(conn.execute("SELECT * FROM trades WHERE strategy_id='s'").fetchone())
    costs = json.loads(entry["fees_json"])["paper_costs"]
    assert costs["network_fee"]["amount"] == 0.3
    assert entry["input_amount"] == pytest.approx(2 * entry["fill_price"] * 1.0002 + 0.3)
    assert positions[0]["entry_cash_flow"] == -entry["input_amount"]
    assert paper.prior_30d_quote_volume("s") == pytest.approx(2 * entry["fill_price"])
    assert complete
    priced(monkeypatch, amount=0.7)
    assert fill("exit", "exit")
    state, positions, closes, complete = paper.inputs("s", service._get_row("s"), 100)
    with store.connection() as conn:
        exit_row = dict(conn.execute("SELECT * FROM trades WHERE strategy_id='s' AND p_and_l IS NOT NULL").fetchone())
    expected = 2 * exit_row["fill_price"] * 0.9998 - 0.7 - entry["input_amount"]
    assert exit_row["output_amount"] == pytest.approx(2 * exit_row["fill_price"] * 0.9998 - 0.7)
    assert closes[0]["realized_pnl"] == pytest.approx(expected)
    assert state["cash_balance"] == pytest.approx(1000 + expected)
    assert complete and not positions
    assert not fill("exit", "exit")


def test_gas_off_ignores_supplied_amount_and_entry_checks_total_cash(ledger, monkeypatch):
    priced(monkeypatch, amount=900)
    assert fill()  # configured off: gas cannot turn itself on
    assert paper.inputs("s", service._get_row("s"), 100)[0]["cash_balance"] > 799
    set_enabled()
    with pytest.raises(SdkError, match="exceeds confirmed cash"):
        fill("enter", "e2", "p2")


@pytest.mark.parametrize("changes", [{"currency": "USD"}, {"amount": float("nan")},
    {"quoted_at": "2099-01-01T00:00:00Z"}, {"quoted_at": "2020-01-01T00:00:00Z"}])
def test_missing_or_invalid_gas_refuses_entry_but_not_protective_exit(ledger, monkeypatch, changes):
    set_enabled()
    priced(monkeypatch, **changes)
    with pytest.raises(SdkError, match="Paper entry refused"):
        fill()
    with store.connection() as conn:
        assert conn.execute("SELECT count(*) FROM paper_fills").fetchone()[0] == 0
    priced(monkeypatch)
    assert fill()
    priced(monkeypatch, **changes)
    assert fill("exit", "exit")
    with store.connection() as conn:
        receipt = json.loads(conn.execute("SELECT fees_json FROM trades WHERE p_and_l IS NOT NULL").fetchone()[0])
    assert receipt["paper_costs"]["network_fee"]["known"] is False


def test_context_never_infers_chain_and_gas_uses_actual_quote_currency(ledger, monkeypatch):
    with pytest.raises(SdkError, match="context_required"):
        gas.estimate("s", intent(), 100)
    value = gas.PaperExecutionContext(chain_id=8453, base_token_address=BASE, quote_token_address=QUOTE)
    with pytest.raises(SdkError, match="inactive"):
        gas.configure("s", value)
    with store.connection() as conn:
        conn.execute("UPDATE strategies SET status='inactive' WHERE id='s'")
    with pytest.raises(SdkError, match="explicitly recorded USD"):
        gas.configure("s", value)
    with store.connection() as conn:
        conn.execute("UPDATE strategies SET market_context_json=? WHERE id='s'", (json.dumps({
            "base_token": "BTC", "quote_token": "USD", "market_data_venue": "KRAKEN"}),))
    gas.configure("s", value)
    client = MagicMock()
    client.dex.token_info.side_effect = lambda chain_id, address: SimpleNamespace(
        address=address, symbol="BTC" if address == BASE else "USDC", chain_id=chain_id)
    client.dex.gas_price.return_value = SimpleNamespace(chain_id=8453, gas={"medium": {"maxFeePerGas": "1000000000"}})
    # Native wei per ONE USDC. No dollar-peg or per-base-unit interpretation.
    client.dex.spot_price.return_value = SimpleNamespace(chain_id=8453, prices={QUOTE: "500000000000000"})
    client.call_tool_result.return_value.result.is_error = False
    client.call_tool_result.return_value.result.data.return_value = {
        "chain_id": 8453, "currency": "USD", "prices": {QUOTE: "0.8"},
    }
    monkeypatch.setattr(gas, "mangrove_markets_client", lambda: client)
    monkeypatch.setattr(paper.order_executor, "_fetch_usd_mark_price", lambda symbol: 0.8 if symbol == "USDC" else 100)
    quote = MagicMock(return_value={"estimated_gas": "200000"})
    monkeypatch.setattr(gas.dex_service, "get_quote", quote)
    result = gas.estimate("s", intent(), 100)
    assert result["amount"] == pytest.approx(0.32)
    assert quote.call_args.args == (QUOTE, BASE, 250, 8453)
    assert result["currency"] == "USD"
    client.dex.prepare_swap.assert_not_called()
    client.dex.approve_token.assert_not_called()
    client.dex.broadcast.assert_not_called()
    quote.return_value = {"estimated_gas": None}
    with pytest.raises(Exception):
        gas.estimate("s", intent(), 100)


def test_cex_gas_true_does_not_call_estimator_or_debit_gas(ledger, monkeypatch):
    set_enabled()
    with store.connection() as conn:
        conn.execute("INSERT INTO broker_routes VALUES ('s','robinhood','a','b','crypto','1000','100','0.001',?)", (store.now(),))
    assert not gas.applicable("s")
    monkeypatch.setattr(gas, "estimate", lambda *_: pytest.fail("CEX must not estimate gas"))
    client = MagicMock()
    client.execution.paper_cost_quote.return_value = {"execution_cost_quote": {
        "fee_bps": 0, "slippage_bps": 5, "basis": "reference_notional"}}
    monkeypatch.setattr(paper.order_executor, "mangrove_ai_client", lambda: client)
    result = fresh_quote(intent(), "s", 100)
    assert result["network_fee_reason"] == "network_fees_not_applicable"
    assert client.execution.paper_cost_quote.call_args.args[0]["strategy"]["execution_config"]["network_fees_enabled"] is False
    amount, receipt = paper.order_executor._paper_network_fee("s", {"network_fee": {
        "amount": 10, "currency": "USDC", "source": "unexpected", "quoted_at": datetime.now(timezone.utc).isoformat()}})
    assert amount == 0 and receipt["reason"] == "network_fees_not_applicable"
    assert fill()
    assert paper.inputs("s", service._get_row("s"), 100)[0]["cash_balance"] == pytest.approx(799.9)


def test_new_usd_book_refuses_an_unlabeled_different_currency_or_stale_mark(monkeypatch):
    client = MagicMock()
    monkeypatch.setattr(paper.order_executor, "mangrove_ai_client", lambda: client)
    for currency, stale in [(None, False), ("USDT", False), ("USD", True)]:
        client.crypto_assets.get_market_data.return_value = SimpleNamespace(
            quote_token=currency, price_stale=stale, data={"current_price": 0.8})
        with pytest.raises(SdkError, match="explicitly USD"):
            paper.order_executor._fetch_usd_mark_price("USDC")
    client.crypto_assets.get_market_data.return_value = SimpleNamespace(
        quote_token="USD", price_stale=False, data={"current_price": 0.8})
    assert paper.order_executor._fetch_usd_mark_price("USDC") == 0.8
    client.crypto_assets.get_market_data.assert_called_with("USDC", provider="coingecko")


@pytest.mark.parametrize("reason", ["TP", "SIGNAL", "TIME_WIN"])
def test_profit_seeking_exit_waits_for_nonnegative_net_cash_after_gas(ledger, monkeypatch, reason):
    set_enabled()
    priced(monkeypatch, amount=2)
    assert fill()
    exit_intent = intent("exit", "exit").model_copy(update={"exit_reason": reason})
    from src.services import confirmed_execution as confirmed

    from tests.integration.test_paper_confirmed import template
    assert not paper.fill("s", "eval", exit_intent, template(), confirmed.snapshot_revision("s"))
    with store.connection() as conn:
        assert conn.execute("SELECT count(*) FROM trades").fetchone()[0] == 1
        assert conn.execute("SELECT status FROM positions WHERE id='p'").fetchone()[0] == "open"
    monkeypatch.setattr(paper.order_executor, "_fetch_mark_price", lambda _: 110)
    assert paper.fill("s", "eval", exit_intent, template(), confirmed.snapshot_revision("s"))
    assert paper.inputs("s", service._get_row("s"), 110)[2][0]["realized_pnl"] > 0


def test_stale_gas_after_booking_lock_refuses_entry_but_keeps_manual_exit(ledger, monkeypatch):
    from datetime import timedelta

    from src.services import confirmed_execution as confirmed

    from tests.integration.test_paper_confirmed import template

    set_enabled()
    priced(monkeypatch)
    original = paper.order_executor._recheck_paper_gas_at_booking
    def delayed(trade):
        trade.fees["paper_costs"]["network_fee"]["quoted_at"] = (datetime.now(timezone.utc) - timedelta(seconds=121)).isoformat()
        original(trade)
    monkeypatch.setattr(paper.order_executor, "_recheck_paper_gas_at_booking", delayed)
    with pytest.raises(SdkError, match="stale_at_booking"):
        fill()
    monkeypatch.setattr(paper.order_executor, "_recheck_paper_gas_at_booking", original)
    assert fill()
    monkeypatch.setattr(paper.order_executor, "_recheck_paper_gas_at_booking", delayed)
    assert paper.fill("s", "eval", intent("exit", "exit"), template(), confirmed.snapshot_revision("s"))
    with store.connection() as conn:
        exit_row = dict(conn.execute("SELECT * FROM trades WHERE p_and_l IS NOT NULL").fetchone())
    assert exit_row["output_amount"] == pytest.approx(2 * exit_row["fill_price"] * 0.9998)
    assert json.loads(exit_row["fees_json"])["paper_costs"]["network_fee"]["known"] is False


# Explicit examples, independent of the production table, exercise provider
# metadata all the way through route quoting in both directions.
TOKEN_ROUTES = [
    ("BTC", "cbBTC", 8453), ("BTC", "WBTC", 1),
    ("BTC", "BTC.b", 43114), ("BTC", "WBTC.e", 43114),
    ("BTC", "BTCB", 56), ("BTC", "tBTC", 1),
    ("ETH", "WETH", 8453), ("ETH", "WETH.e", 43114),
    ("BNB", "WBNB", 56), ("AVAX", "WAVAX", 43114),
    ("POL", "WPOL", 137), ("MATIC", "WMATIC", 137),
    ("XDAI", "WXDAI", 100),
    ("DOGE", "cbDOGE", 8453), ("XRP", "cbXRP", 8453),
    ("ADA", "cbADA", 8453), ("LTC", "cbLTC", 8453),
    ("MEGA", "cbMEGA", 8453), ("HYPE", "cbHYPE", 8453),
    ("ZEC", "cbZEC", 8453),
    ("LINK", "LINK", 1), ("ETH", "ETH", 8453),
    (" btc ", " cBbTc ", 8453),
    *((asset, asset + ".e", 43114) for asset in (
        "1INCH", "AAVE", "BAT", "BUSD", "BWARE", "COMP", "CRV", "DAI", "GRT", "INFRA",
        "LINK", "MKR", "SHIB", "SNX", "SUSHI", "SWAP", "UMA", "UNI", "USDT", "WBTC", "WETH",
        "YFI", "ZRX", "ALPHA", "WOO",
    )),
]


@pytest.fixture
def route_provider(ledger, monkeypatch):
    def setup(asset="BTC", token_symbol="cbBTC", chain_id=8453):
        with store.connection() as conn:
            conn.execute("UPDATE strategies SET status='inactive',market_context_json=? WHERE id='s'",
                         (json.dumps({"base_token": asset, "quote_token": "USD", "market_data_venue": "KRAKEN"}),))
        gas.configure("s", gas.PaperExecutionContext(
            chain_id=chain_id, base_token_address=BASE, quote_token_address=QUOTE))
        with store.connection() as conn:
            conn.execute("UPDATE strategies SET status='paper' WHERE id='s'")
        set_enabled()
        client = MagicMock()
        tokens = {
            BASE: SimpleNamespace(address=BASE, symbol=token_symbol, chain_id=chain_id),
            QUOTE: SimpleNamespace(address=QUOTE, symbol="USDC", chain_id=chain_id),
        }
        client.dex.token_info.side_effect = lambda chain_id, address: tokens[address]
        client.dex.gas_price.return_value = SimpleNamespace(
            chain_id=chain_id, gas={"medium": {"maxFeePerGas": "1000000000"}})
        client.dex.spot_price.return_value = SimpleNamespace(chain_id=chain_id, prices={QUOTE: "500000000000000"})
        client.call_tool_result.return_value.result.is_error = False
        client.call_tool_result.return_value.result.data.return_value = {
            "chain_id": chain_id, "currency": "USD", "prices": {QUOTE: "0.8"},
        }
        monkeypatch.setattr(gas, "mangrove_markets_client", lambda: client)
        quote = MagicMock(return_value={"estimated_gas": "200000"})
        monkeypatch.setattr(gas.dex_service, "get_quote", quote)
        monkeypatch.setattr(paper.order_executor, "_fetch_usd_mark_price", lambda _: 100)
        # Exercise the real estimator and executor, mocking only remote services.
        monkeypatch.setattr(paper.order_executor, "_fresh_paper_cost_quote", fresh_quote)
        engine = MagicMock()
        engine.execution.paper_cost_quote.return_value = {"execution_cost_quote": {
            "fee_bps": 0, "slippage_bps": 5, "basis": "reference_notional"}}
        monkeypatch.setattr(paper.order_executor, "mangrove_ai_client", lambda: engine)
        return tokens, quote, client
    return setup


@pytest.mark.parametrize("asset,token_symbol,chain_id", TOKEN_ROUTES)
@pytest.mark.parametrize("action", ["enter", "exit"])
def test_supported_token_forms_estimate_gas_on_configured_route(route_provider, asset, token_symbol, chain_id, action):
    _, quote, client = route_provider(asset, token_symbol, chain_id)
    order = intent(action).model_copy(update={"symbol": asset})
    result = gas.estimate("s", order, 100)
    assert result["amount"] == pytest.approx(0.32)
    assert result["currency"] == "USD"
    expected = (QUOTE, BASE, 250, chain_id) if action == "enter" else (BASE, QUOTE, 2, chain_id)
    assert quote.call_args.args == expected
    client.dex.prepare_swap.assert_not_called()
    client.dex.approve_token.assert_not_called()
    client.dex.broadcast.assert_not_called()


@pytest.mark.parametrize("asset,token_symbol", [
    ("BTC", "ETH"), ("BTC", "fakeWBTC"), ("BTC", "BTC2X"),
    ("ETH", "stETH"), ("ETH", "wstETH"), ("ETH", "cbETH"), ("ETH", "rETH"),
    ("WBTC", "cbBTC"), ("WBTC", "BTC"), ("LINK", "WLINK"),
    ("USDC", "USDC.e"), ("USDC", "USDbC"), ("USDC", "USDT"),
    ("MATIC", "WPOL"), ("POL", "WMATIC"),
    ("UNKNOWN", "UNKNOWN.e"), ("ETH", "ETH.evil"),
    ("BTC", ""), ("BTC", None), ("BTC", 123),
])
def test_unrelated_or_malformed_token_forms_never_reach_quote(route_provider, asset, token_symbol):
    _, quote, _ = route_provider(asset, token_symbol)
    with pytest.raises(SdkError, match="metadata does not match"):
        gas.estimate("s", intent().model_copy(update={"symbol": asset}), 100)
    quote.assert_not_called()


@pytest.mark.parametrize("token_key,field,value", [
    (BASE, "address", QUOTE), (BASE, "chain_id", 1),
    (QUOTE, "address", BASE), (QUOTE, "chain_id", 1),
    (QUOTE, "symbol", "USDC.e"), (QUOTE, "symbol", "USDbC"),
])
def test_wrapped_base_does_not_relax_route_or_settlement_identity(route_provider, token_key, field, value):
    tokens, quote, _ = route_provider()
    setattr(tokens[token_key], field, value)
    with pytest.raises(SdkError, match="metadata does not match"):
        gas.estimate("s", intent(), 100)
    quote.assert_not_called()


def test_cbbtc_entry_and_exit_book_gas_once_and_unknown_costs_hold_entry(route_provider):
    tokens, _, _ = route_provider()
    tokens[BASE].symbol = "unrelated"
    before = paper.inputs("s", service._get_row("s"), 100)[0]["cash_balance"]
    with pytest.raises(SdkError, match="Paper entry refused: network_fee_estimate_unavailable"):
        fill()
    with store.connection() as conn:
        for table in ("trades", "positions", "paper_fills"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert paper.inputs("s", service._get_row("s"), 100)[0]["cash_balance"] == before
    tokens[BASE].symbol = "cbBTC"
    assert fill()
    assert fill("exit", "exit")
    with store.connection() as conn:
        trades = [dict(row) for row in conn.execute("SELECT * FROM trades ORDER BY rowid")]
    entry, exit_trade = trades
    assert entry["input_amount"] == pytest.approx(200.1 + 0.32)
    assert exit_trade["output_amount"] == pytest.approx(199.9 - 0.32)
    assert exit_trade["p_and_l"] == pytest.approx(-0.84)
    for trade in trades:
        receipt = json.loads(trade["fees_json"])["paper_costs"]["network_fee"]
        assert receipt["known"] is True
        assert receipt["amount"] == pytest.approx(0.32)
    assert paper.inputs("s", service._get_row("s"), 100)[0]["cash_balance"] == pytest.approx(before - 0.84)


def test_invalid_token_metadata_still_allows_protective_exit_with_unknown_gas(route_provider):
    tokens, _, _ = route_provider()
    assert fill()
    tokens[BASE].symbol = "unrelated"
    assert fill("exit", "exit")
    with store.connection() as conn:
        receipt = json.loads(conn.execute("SELECT fees_json FROM trades WHERE p_and_l IS NOT NULL").fetchone()[0])
    assert receipt["paper_costs"]["network_fee"]["known"] is False


@pytest.mark.parametrize("asset,token_symbol,decimals", [("BTC", "cbBTC", 8), ("BTC", "WBTC", 8), ("ETH", "WETH", 18)])
@pytest.mark.parametrize("action", ["enter", "exit"])
def test_gas_route_through_installed_markets_sdk_and_real_unit_conversion(
    route_provider, monkeypatch, asset, token_symbol, decimals, action,
):
    import httpx
    from mangrove_markets._services.dex import DexService

    _, _, client = route_provider(asset, token_symbol)
    # Restore the implementation captured before the fixture replaced get_quote.
    monkeypatch.setattr(gas.dex_service, "get_quote", real_dex_quote)
    monkeypatch.setattr(gas.dex_service, "mangrove_markets_client", lambda: client)
    requests = []

    def request(method, path, *, json):
        assert method == "POST"
        requests.append((path, json))
        if path == "/tools/oneinch_token_info":
            is_base = json["address"] == BASE
            data = {"chain_id": 8453, "token": {
                "address": json["address"], "symbol": token_symbol if is_base else "USDC",
                "name": "Synthetic token", "decimals": decimals if is_base else 6,
                "chainId": 8453, "tags": [{"provider": "1inch", "value": "fixture"}],
            }}
        elif path == "/tools/dex_get_quote":
            expected_raw = 250 * 10**6 if action == "enter" else 2 * 10**decimals
            assert json["amount"] == expected_raw
            data = {"quote_id": "fixture", "venue_id": "1inch", "chain_id": 8453,
                    "input_token": json["input_token"], "output_token": json["output_token"],
                    "src_token_address": json["input_token"], "dst_token_address": json["output_token"],
                    "input_amount": expected_raw, "output_amount": 2 * 10**decimals if action == "enter" else 250 * 10**6,
                    "exchange_rate": 1, "estimated_gas": "200000"}
        elif path == "/tools/oneinch_gas_price":
            data = {"chain_id": 8453, "gas": {"medium": {"maxFeePerGas": "1000000000"}}}
        elif path == "/tools/oneinch_spot_price":
            data = {"chain_id": 8453, "prices": {QUOTE: "500000000000000"}}
        else:
            pytest.fail(f"Unexpected SDK request: {path}")
        return httpx.Response(200, json=data)

    transport = MagicMock()
    transport.request.side_effect = request
    client.dex = DexService(transport)
    result = gas.estimate("s", intent(action).model_copy(update={"symbol": asset}), 100)
    assert result["amount"] == pytest.approx(0.32)
    assert sum(path == "/tools/dex_get_quote" for path, _ in requests) == 1


@pytest.mark.parametrize("address", [BASE, QUOTE])
@pytest.mark.parametrize("metadata", [
    {"chainId": 1}, {"chain_id": 8453, "chainId": 1},
    {"chain_id": 1, "chainId": 8453}, {"chainId": True}, {"chainId": "8453"},
])
def test_provider_camelcase_chain_identity_cannot_bypass_route_check(route_provider, address, metadata):
    from mangrove_markets.models.market_data import TokenInfo

    tokens, quote, _ = route_provider()
    tokens[address] = TokenInfo.model_validate({
        "address": address, "symbol": "cbBTC" if address == BASE else "USDC",
        "name": "Synthetic token", "decimals": 8 if address == BASE else 6, **metadata,
    })
    with pytest.raises(SdkError, match="metadata does not match"):
        gas.estimate("s", intent(), 100)
    quote.assert_not_called()


@pytest.mark.parametrize("metadata", [{}, {"chainId": 8453}, {"chain_id": 8453}, {"chain_id": 8453, "chainId": 8453}])
def test_supported_provider_chain_metadata_shapes(route_provider, metadata):
    from mangrove_markets.models.market_data import TokenInfo

    tokens, _, _ = route_provider()
    tokens[BASE] = TokenInfo.model_validate({
        "address": BASE, "symbol": "cbBTC", "name": "Synthetic token", "decimals": 8, **metadata,
    })
    assert gas.estimate("s", intent(), 100)["amount"] == pytest.approx(0.32)
