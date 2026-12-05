"""Gas estimates are read-only, route-bound and booked exactly once."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from src.services import broker_store as store
from src.services import paper_network_fees as gas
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
