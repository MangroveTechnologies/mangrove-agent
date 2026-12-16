"""Paper fills price through the locked SDK's real paper_cost_quote request, over loopback HTTP."""

import ipaddress
import json
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import httpx
import pytest
from mangrove_ai import MangroveAI
from src.services import broker_store as store
from src.services.order_executor import _fresh_paper_cost_quote
from src.shared.errors import SdkError

from tests.integration.test_paper_confirmed import fill, ledger, paper  # noqa: F401

PATH = "/api/v1/execution/paper-cost-quote"
# Engine 7.14.1 venue-prices a gross strategy's on-chain fill: no separate venue
# fee (DEX fees sit in the swap price) plus modeled slippage.
ONCHAIN_QUOTE = {"fee_bps": 0.0, "slippage_bps": 12.0, "floor_topup_bps": 0.0,
                 "fee_model": "onchain_swap_in_price", "slippage_model": "volume",
                 "basis": "reference_notional"}


@pytest.fixture
def engine(monkeypatch):
    """A loopback engine and the real installed SDK client the executor uses."""
    connect, resolve = socket.socket.connect, socket.getaddrinfo

    def local_connect(connection, address):
        if isinstance(address, tuple):
            assert ipaddress.ip_address(address[0]).is_loopback, "External connection denied"
        return connect(connection, address)

    def local_resolve(host, *args, **kwargs):
        assert ipaddress.ip_address(host).is_loopback, "External resolution denied"
        return resolve(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", local_connect)
    monkeypatch.setattr(socket, "getaddrinfo", local_resolve)
    state = {"requests": [], "response": None}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            state["requests"].append((self.path, json.loads(body)))
            payload = json.dumps(state["response"]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    sdk = MangroveAI(
        api_key="synthetic-local-api-key",
        base_url=f"http://127.0.0.1:{server.server_port}/api/v1",
        load_dotenv=False, auto_auth=False, max_retries=0,
        httpx_client=httpx.Client(trust_env=False),
    )
    monkeypatch.setattr(paper.order_executor, "mangrove_ai_client", lambda: sdk)
    monkeypatch.setattr(paper.order_executor, "_fresh_paper_cost_quote", _fresh_paper_cost_quote)
    try:
        yield state
    finally:
        sdk.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_entry_books_the_engine_quote_returned_through_the_installed_sdk(ledger, engine):  # noqa: F811
    engine["response"] = {"success": True, "quoted_at": "2026-12-07T18:00:00+00:00",
                          "reward_basis": "gross_price_distance", "execution_cost_quote": ONCHAIN_QUOTE,
                          "network_fee_reason": "network_fees_disabled"}
    assert fill()
    [(path, sent)] = engine["requests"]
    assert path == PATH
    assert sent["side"] == "buy" and sent["reference_price"] == 100 and sent["quantity"] == 2
    assert sent["strategy"]["trading_mode"] == "paper" and sent["strategy"]["execution_venue"] == "onchain"
    assert "network_fee" not in sent
    with store.connection() as conn:
        costs = json.loads(conn.execute("SELECT fees_json FROM trades").fetchone()[0])["paper_costs"]
    assert costs["source"] == "execution_cost_quote"
    assert costs["quoted_at"] == "2026-12-07T18:00:00+00:00"
    assert costs["fee_bps"] == 0.0 and costs["slippage_bps"] == 12.0
    assert costs["fee_model"] == "onchain_swap_in_price"
    assert costs["fee_amount"] == 0.0
    assert costs["network_fee"]["reason"] == "network_fees_disabled"


def test_entry_is_refused_when_the_installed_sdk_returns_no_quote(ledger, engine):  # noqa: F811
    engine["response"] = {"success": True, "quoted_at": "2026-12-07T18:00:00+00:00",
                          "execution_cost_quote_reason": "market_unpriced",
                          "network_fee_reason": "network_fees_disabled"}
    with pytest.raises(SdkError, match="fresh execution cost quote unavailable: market_unpriced"):
        fill()
    assert len(engine["requests"]) == 1
    with store.connection() as conn:
        assert conn.execute("SELECT count(*) FROM paper_fills").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM positions").fetchone()[0] == 0
