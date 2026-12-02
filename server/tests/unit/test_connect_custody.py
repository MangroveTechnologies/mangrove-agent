"""Non-admin connection preserves credentials and refuses identity/service changes."""
import importlib.util
import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest


@pytest.fixture
def connector():
    path = Path(__file__).resolve().parents[3] / 'scripts/connect-custody.py'
    spec = importlib.util.spec_from_file_location('connect_custody', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def configured(connector, tmp_path, monkeypatch):
    settings = {'agent_uid': os.geteuid(), 'custody_uid': 991, 'socket_path': '/protected/custody.sock'}
    cfg = {'AUTH_ENABLED': True, 'API_KEYS': 'synthetic-local-auth', 'MANGROVE_ACCESS_MODE': 'x402',
           'X402_NETWORK': 'eip155:8453', 'X402_PAYER_WALLET': 'public-wallet-sentinel',
           'X402_SPEND_CAP_USD': 0.01, 'unrelated': {'preserve': True}}
    path = tmp_path / 'local-config.json'
    path.write_text(json.dumps(cfg))
    path.chmod(0o600)
    monkeypatch.setattr(connector, 'inspect_policy', lambda _: settings)
    probe = Mock()
    monkeypatch.setattr(connector, 'verify_socket', probe)
    return path, cfg, probe


def test_wrong_identity_refuses_before_reading_agent_credentials(connector, tmp_path, monkeypatch):
    policy = tmp_path / 'policy.json'
    policy.write_text(json.dumps({'agent_uid': 991, 'custody_uid': 992}))
    monkeypatch.setattr(connector, 'check_owned_path', lambda *a, **k: None)
    monkeypatch.setattr(connector, 'check_ancestors', lambda *a, **k: None)
    monkeypatch.setattr(connector.os, 'getuid', lambda: 501)
    reader = Mock(side_effect=AssertionError('must not read credentials'))
    monkeypatch.setattr(connector, 'read_config', reader)
    with pytest.raises(ValueError, match='restricted agent UID'):
        connector.connect(policy, tmp_path / 'not-read.json')
    reader.assert_not_called()


def test_configure_changes_only_public_custody_fields(connector, configured):
    path, before, probe = configured
    public = connector.connect(Path('/policy'), path)
    assert json.loads(path.read_text()) == {**before, **public}
    assert path.stat().st_mode & 0o777 == 0o600
    assert set(public) == {'CUSTODY_SOCKET', 'CUSTODY_UID'}
    probe.assert_called_once()
    first = path.stat().st_mtime_ns
    connector.connect(Path('/policy'), path)
    assert path.stat().st_mtime_ns == first


def test_check_only_never_updates_config(connector, configured):
    path, _, probe = configured
    before = path.read_bytes()
    connector.connect(Path('/policy'), path, check_only=True)
    assert path.read_bytes() == before
    probe.assert_called_once()


def test_socket_failure_preserves_config(connector, configured):
    path, _, probe = configured
    before = path.read_bytes()
    probe.side_effect = ValueError('custody unavailable')
    with pytest.raises(ValueError, match='unavailable'):
        connector.connect(Path('/policy'), path)
    assert path.read_bytes() == before


@pytest.mark.parametrize('change', [
    {'MANGROVE_ACCESS_MODE': 'api-key'}, {'CUSTODY_UID': 990}, {'CUSTODY_SOCKET': '/other.sock'},
])
def test_existing_access_and_custody_are_not_silently_replaced(connector, configured, change):
    path, cfg, probe = configured
    path.write_text(json.dumps({**cfg, **change}))
    before = path.read_bytes()
    with pytest.raises(ValueError):
        connector.connect(Path('/policy'), path)
    assert path.read_bytes() == before
    probe.assert_not_called()


def test_symlink_config_is_never_followed(connector, configured, tmp_path):
    target, _, probe = configured
    before = target.read_bytes()
    alias = tmp_path / 'config-alias.json'
    alias.symlink_to(target)
    with pytest.raises(ValueError):
        connector.connect(Path('/policy'), alias)
    assert target.read_bytes() == before
    probe.assert_not_called()
