"""Integration tests for discovery routes — /status and /tools."""
from __future__ import annotations

import os
import sqlite3

os.environ.setdefault("ENVIRONMENT", "test")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    monkeypatch.setattr("src.mcp.mangrove_proxy.catalog", AsyncMock(return_value=[]))
    monkeypatch.setattr("src.mcp.marketplace_proxy.list_tools", AsyncMock(return_value=[]))
    db_file = tmp_path / "disc.db"
    from src.api.routes import discovery
    from src.config import app_config
    from src.services import scheduler_service as ss
    from src.shared.db import sqlite as db_mod

    monkeypatch.setattr(app_config, "DB_PATH", str(db_file))
    db_mod.reset_connection()
    ss.reset_scheduler_cache()
    discovery.reset_catalog_cache()

    from src.app import create_app
    app = create_app()
    with TestClient(app) as c:
        yield c
    ss.reset_scheduler_cache()
    db_mod.reset_connection()
    discovery.reset_catalog_cache()


def test_status_returns_expected_shape(client):
    r = client.get("/api/v1/agent/status")
    assert r.status_code == 200
    body = r.json()
    # Backwards-compat: original `version` field still present.
    assert "version" in body
    assert isinstance(body["version"], str)
    # New: explicit server_version mirrors `version`, plus sdk_versions + catalog.
    assert body["server_version"] == body["version"]
    assert set(body["sdk_versions"].keys()) == {"mangroveai", "mangrovemarkets"}
    assert set(body["catalog"].keys()) == {
        "signals_total",
        "kb_indicators_total",
        "kb_tags_total",
        "as_of",
        "error",
    }
    # Unchanged fields.
    assert body["wallets_count"] == 0
    assert set(body["strategies"].keys()) == {"draft", "inactive", "paper", "live", "archived"}
    assert body["active_cron_jobs"] == 0
    assert "db_path" in body
    assert body["uptime_seconds"] >= 0


def test_status_counts_wallets_and_strategies(client):
    from src.shared.db.sqlite import get_connection

    conn = get_connection()
    conn.execute(
        """INSERT INTO wallets (id, address, chain, network, chain_id,
           encrypted_secret, encryption_method, created_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        ("w1", "0xabc", "evm", "testnet", 84532, b"ct", "fernet-v1",
         "2026-04-20T00:00:00+00:00"),
    )
    for sid, status in [("s1", "paper"), ("s2", "live"), ("s3", "paper"), ("s4", "archived")]:
        conn.execute(
            """INSERT INTO strategies (id, mangrove_id, name, asset, timeframe, status,
               entry_json, exit_json, execution_config_json, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (sid, f"mg-{sid}", sid, "ETH", "1h", status, "[]", "[]", "{}",
             "2026-04-20T00:00:00+00:00", "2026-04-20T00:00:00+00:00"),
        )
    conn.commit()

    body = client.get("/api/v1/agent/status").json()
    assert body["wallets_count"] == 1
    assert body["strategies"]["paper"] == 2
    assert body["strategies"]["live"] == 1
    assert body["strategies"]["archived"] == 1


def test_status_reports_catalog_counts_when_sdk_reachable(client, monkeypatch):
    """With a stubbed SDK, catalog counts flow through end-to-end."""
    from types import SimpleNamespace

    from src.api.routes import discovery

    class _StubSignals:
        def list_iter(self, *, limit_per_page):
            yield from (SimpleNamespace(name=f"sig_{i}") for i in range(228))

    class _StubIndicators:
        def list(self, **_):
            return [SimpleNamespace(name=f"ind_{i}") for i in range(70)]

    class _StubTags:
        def list(self):
            return [SimpleNamespace(tag=f"t_{i}") for i in range(42)]

    class _StubKB:
        indicators = _StubIndicators()
        tags = _StubTags()

    class _StubClient:
        signals = _StubSignals()
        kb = _StubKB()

    discovery.reset_catalog_cache()
    monkeypatch.setattr(
        "src.shared.clients.mangrove.mangrove_ai_client",
        lambda: _StubClient(),
    )

    body = client.get("/api/v1/agent/status").json()
    assert body["catalog"]["signals_total"] == 228
    assert body["catalog"]["kb_indicators_total"] == 70
    assert body["catalog"]["kb_tags_total"] == 42
    assert body["catalog"]["error"] is None
    assert body["catalog"]["as_of"] is not None


def test_status_catalog_is_resilient_when_sdk_unreachable(client, monkeypatch):
    """If the SDK client itself raises, catalog fields are null with a truncated error note."""
    from src.api.routes import discovery

    def _raise():
        raise RuntimeError("no API key configured")

    discovery.reset_catalog_cache()
    monkeypatch.setattr(
        "src.shared.clients.mangrove.mangrove_ai_client",
        _raise,
    )

    body = client.get("/api/v1/agent/status").json()
    assert body["catalog"]["signals_total"] is None
    assert body["catalog"]["kb_indicators_total"] is None
    assert body["catalog"]["kb_tags_total"] is None
    assert body["catalog"]["error"] is not None
    assert "client_init_failed" in body["catalog"]["error"]


def test_sdk_versions_are_strings_or_null(client):
    body = client.get("/api/v1/agent/status").json()
    for sdk in ("mangroveai", "mangrovemarkets"):
        v = body["sdk_versions"][sdk]
        assert v is None or (isinstance(v, str) and len(v) > 0)


def test_tools_returns_registered_catalog(client):
    r = client.get("/api/v1/agent/tools")
    assert r.status_code == 200
    body = r.json()
    assert "tools" in body
    assert isinstance(body["tools"], list)
    names = {t["name"] for t in body["tools"]}
    assert {"status", "list_tools", "create_wallet", "list_wallets"} <= names
    assert "hello_mangrove" not in names


def test_discovery_endpoints_do_not_require_api_key(client):
    # No X-API-Key header.
    assert client.get("/api/v1/agent/status").status_code == 200
    assert client.get("/api/v1/agent/tools").status_code == 200
    assert client.get("/health").status_code == 200


def test_oauth_status_does_not_initialize_sdk_or_make_catalog_reads(client, monkeypatch):
    from unittest.mock import Mock

    from src.api.routes import discovery
    from src.config import app_config

    monkeypatch.setattr(app_config, "MANGROVE_ACCESS_MODE", "oauth")
    api_key = Mock(side_effect=AssertionError("OAuth status must not use API keys"))
    sdk = Mock(side_effect=AssertionError("Free status must not fetch metered catalogs"))
    monkeypatch.setattr("src.shared.clients.mangrove._api_key", api_key)
    monkeypatch.setattr("src.shared.clients.mangrove.mangrove_ai_client", sdk)
    discovery.reset_catalog_cache()
    response = client.get("/api/v1/agent/status")
    assert response.status_code == 200
    catalog = response.json()["catalog"]
    assert catalog["error"] == "catalog_counts_unavailable_in_oauth_mode"
    assert all(catalog[key] is None for key in ("signals_total", "kb_indicators_total", "kb_tags_total"))
    api_key.assert_not_called()
    sdk.assert_not_called()


@pytest.mark.parametrize("mode", ["oauth", "api-key"])
def test_status_excludes_unrelated_wallet_budget(client, monkeypatch, mode):
    from src.config import app_config

    monkeypatch.setattr(app_config, "MANGROVE_ACCESS_MODE", mode, raising=False)

    def unexpected_budget_read():
        pytest.fail("Non-wallet status must not read the x402 ledger")

    monkeypatch.setattr("src.services.spend_service.get_status", unexpected_budget_read)
    body = client.get("/api/v1/agent/status").json()
    assert body["access_mode"] == mode
    assert body["x402_spend"] is None


def test_status_reports_active_wallet_budget(client, monkeypatch):
    from src.config import app_config

    monkeypatch.setattr(app_config, "MANGROVE_ACCESS_MODE", "x402", raising=False)
    budget = {"remaining_usd": 4.70, "exhausted": False}
    monkeypatch.setattr("src.services.spend_service.get_status", lambda: budget)
    body = client.get("/api/v1/agent/status").json()
    assert body["access_mode"] == "x402"
    assert body["x402_spend"]["remaining_usd"] == budget["remaining_usd"]
    assert body["x402_spend"]["exhausted"] is False


@pytest.mark.parametrize("key,expected", [("saved-key", "api-key"), (None, "x402")])
def test_status_resolves_legacy_authentication_mode(client, monkeypatch, key, expected):
    from src.config import app_config

    monkeypatch.setattr(app_config, "MANGROVE_ACCESS_MODE", None, raising=False)
    monkeypatch.setattr(app_config, "MANGROVE_API_KEY", key)
    body = client.get("/api/v1/agent/status").json()
    assert body["access_mode"] == expected
    assert (body["x402_spend"] is None) == (expected == "api-key")


def test_oauth_failure_is_visible_in_status_and_catalog(client, monkeypatch):
    from unittest.mock import AsyncMock

    from src.config import app_config
    from src.services import mangrove_oauth
    monkeypatch.setattr(app_config, 'MANGROVE_ACCESS_MODE', 'oauth')
    monkeypatch.setattr(mangrove_oauth, 'status', lambda: {
        'connected': False, 'reason': 'refresh_incomplete',
        'action': 'Run ./scripts/setup.sh --auth oauth --oauth login to reconnect.',
    })
    monkeypatch.setattr('src.mcp.mangrove_proxy.catalog', AsyncMock(
        side_effect=mangrove_oauth.OAuthError('private upstream detail')))
    status = client.get('/api/v1/agent/status').json()
    assert status['oauth_connection']['reason'] == 'refresh_incomplete'
    catalog = client.get('/api/v1/agent/tools').json()
    assert catalog['mangroveai_status'] == 'unavailable'
    assert catalog['mangroveai_error']['code'] == 'OAUTH_CONNECTION_REQUIRED'
    assert '--oauth login' in catalog['mangroveai_error']['message']
    assert 'private upstream detail' not in str(catalog)


@pytest.mark.asyncio
async def test_oauth_status_keeps_event_loop_responsive(client, monkeypatch):
    import asyncio
    import threading

    from src.api.routes import discovery
    from src.config import app_config
    from src.services import mangrove_oauth

    monkeypatch.setattr(app_config, 'MANGROVE_ACCESS_MODE', 'oauth')
    heartbeat = threading.Event()
    def waiting_status():
        return {'connected': heartbeat.wait(timeout=1)}
    monkeypatch.setattr(mangrove_oauth, 'status', waiting_status)
    async def tick():
        await asyncio.sleep(0.01)
        heartbeat.set()
    result, _ = await asyncio.gather(discovery.status(), tick())
    assert result['oauth_connection']['connected'] is True


@pytest.mark.asyncio
async def test_free_status_omits_oauth_grant_details(client, monkeypatch):
    """REST /status and the MCP status tool both return the readiness summary."""
    import json

    from src.config import app_config
    from src.mcp.server import create_mcp_server
    from src.services import mangrove_oauth

    monkeypatch.setattr(app_config, 'MANGROVE_ACCESS_MODE', 'oauth')
    monkeypatch.setattr(mangrove_oauth, 'status', lambda: {
        'connected': True, 'revocation_pending': True, 'pending': True, 'reason': None,
        'action': 'OAuth grant revocation is pending for https://issuer.example.test. Configure it.',
        'scopes': ['strategies:read', 'offline_access'], 'expires_at': 1_900_000_000,
    })
    expected = {'connected': True, 'revocation_pending': True, 'reason': None,
                'action': mangrove_oauth.REVOCATION_PENDING_ACTION}
    response = client.get('/api/v1/agent/status')
    assert response.json()['oauth_connection'] == expected
    tool_output = await create_mcp_server()._tool_manager._tools['status'].run({})
    assert json.loads(tool_output)['oauth_connection'] == expected
    for private in ('issuer.example.test', 'strategies:read', '1900000000'):
        assert private not in response.text
        assert private not in tool_output


@pytest.mark.parametrize('error_type', [OSError, sqlite3.OperationalError])
def test_oauth_store_errors_are_sanitized(client, monkeypatch, error_type):
    from src.config import app_config
    from src.services import mangrove_oauth
    monkeypatch.setattr(app_config, 'MANGROVE_ACCESS_MODE', 'oauth')
    def failed():
        raise error_type('private filesystem or database detail')
    monkeypatch.setattr(mangrove_oauth, 'status', failed)
    response = client.get('/api/v1/agent/status')
    assert response.status_code == 200
    assert response.json()['oauth_connection'] == {
        'connected': False, 'revocation_pending': None, 'reason': 'credential_store_unavailable',
        'action': mangrove_oauth.STORE_UNAVAILABLE_ACTION,
    }
    assert 'private filesystem' not in response.text


def test_corrupt_oauth_store_keeps_status_available(client, monkeypatch, tmp_path):
    from src.config import app_config
    from src.services import mangrove_oauth
    monkeypatch.setattr(app_config, 'MANGROVE_ACCESS_MODE', 'oauth')
    monkeypatch.setattr(app_config, 'DB_PATH', str(tmp_path / 'agent.db'))
    (tmp_path / 'oauth.db').write_bytes(b'not a sqlite database')
    response = client.get('/api/v1/agent/status')
    assert response.status_code == 200
    assert response.json()['oauth_connection'] == {
        'connected': False, 'revocation_pending': None, 'reason': 'credential_store_unavailable',
        'action': mangrove_oauth.STORE_UNAVAILABLE_ACTION,
    }


def test_first_free_status_refreshes_custody_without_exposing_identity(client, monkeypatch):
    from src.config import app_config
    from src.custody import client as custody_client
    from src.custody import runtime
    address = '0x' + 'a' * 40
    calls = []
    monkeypatch.setattr(app_config, 'MANGROVE_ACCESS_MODE', 'x402')
    monkeypatch.setattr(app_config, 'X402_PAYER_WALLET', address)
    monkeypatch.setattr(app_config, 'X402_NETWORK', 'eip155:8453')
    monkeypatch.setattr(app_config, 'X402_SPEND_CAP_USD', 25)
    monkeypatch.setattr(runtime, '_active', False)
    monkeypatch.setattr(custody_client, 'configured', lambda: True)

    def unsigned(operation, arguments):
        calls.append(operation)
        if operation == 'list_wallets':
            return [{'address': address, 'chain': 'evm', 'network': 'mainnet', 'chain_id': 8453,
                     'created_at': '2026-01-01T00:00:00+00:00', 'label': 'PRIVATE_LABEL'}]
        assert operation == 'spending_limit_status'
        return {'active_approval_id': 'PRIVATE_APPROVAL', 'revision': 'a' * 64,
                'remaining_micro_usd': 5_000_000, 'total_limit_micro_usd': 5_000_000,
                'policy_valid': True}

    monkeypatch.setattr(custody_client, 'call', unsigned)
    response = client.get('/api/v1/agent/status')
    body = response.json()
    assert body['wallets_count'] == 1
    assert body['wallets_status'] == 'loaded'
    assert body['x402_spend']['cap_usd'] == 5
    assert body['x402_spend']['cap_source'] == 'authorized'
    assert calls == ['list_wallets', 'spending_limit_status']
    assert not any(private in response.text for private in (address, 'PRIVATE_LABEL', 'PRIVATE_APPROVAL'))
    def outage(*_):
        raise OSError('PRIVATE_ERROR')
    monkeypatch.setattr(custody_client, 'call', outage)
    body = client.get('/api/v1/agent/status').json()
    assert body['wallets_count'] == 1
    assert body['wallets_status'] == 'unavailable'
    assert body['x402_spend']['remaining_usd'] == 5
    assert body['x402_spend']['policy_status'] == 'unavailable'
    assert 'PRIVATE_ERROR' not in str(body)


def test_free_status_redacts_payment_wallets(client, monkeypatch):
    from src.config import app_config
    from src.services import spend_service
    monkeypatch.setattr(app_config, 'MANGROVE_ACCESS_MODE', 'x402')
    spend_service.reserve(value=5000, wallet_address='PRIVATE_PAYER')
    response = client.get('/api/v1/agent/status')
    assert response.json()['x402_spend']['reserved_usd'] == .005
    assert 'PRIVATE_PAYER' not in response.text
    assert 'unresolved_payments' not in response.json()['x402_spend']
