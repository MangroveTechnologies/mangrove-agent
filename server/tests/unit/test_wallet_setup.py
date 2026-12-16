"""Public preflight and onboarding failures use synthetic metadata only."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
from src.services import wallet_setup
from src.shared.errors import SigningError

ADDR = '0x' + '11' * 20
ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location('setup_preflight', ROOT / 'scripts/setup_support.py')
setup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(setup)


@pytest.fixture
def inspection(monkeypatch):
    monkeypatch.setattr(wallet_setup, 'get_network', lambda: 'eip155:84532')
    monkeypatch.setattr(wallet_setup, 'get_payer_wallet', lambda: ADDR)
    monkeypatch.setattr(wallet_setup, '_payment_destination', lambda _: {'base_url': 'https://example.com/api/v1'})
    monkeypatch.setattr(wallet_setup.client, 'configured', lambda: True)
    monkeypatch.setattr(wallet_setup.wallet_manager, '_local_wallets', lambda: [])
    reply = {'protocol_version': 1, 'service': 'ready', 'wallet': 'backed_up',
             'identity': 'approved', 'payment_policy': 'configured', 'limits': {}, 'policy_revision': 'revision'}
    calls = []
    def call(operation, args):
        calls.append((operation, args))
        return reply
    monkeypatch.setattr(wallet_setup.client, 'call', call)
    return reply, calls


def test_setup_inspection_uses_only_unsigned_authenticated_custody_operation(inspection):
    _, calls = inspection
    result = wallet_setup.status()
    assert result['signed'] is False and result['funds_checked'] is False
    assert result['wallet'] == 'backed_up'
    assert calls == [('readiness', {'wallet_address': ADDR, 'chain_id': 84532,
                                   'origin': 'https://example.com', 'batch': False})]


def test_custody_copy_does_not_override_unretired_legacy_state(inspection, monkeypatch):
    monkeypatch.setattr(wallet_setup.wallet_manager, '_local_wallets', lambda: [
        SimpleNamespace(address=ADDR, custody_status='migration_required')])
    assert wallet_setup.status()['wallet'] == 'migration_required'


@pytest.mark.parametrize('error,state', [
    (SigningError('private details'), 'unavailable'),
    (wallet_setup.client.CustodyRefused('private details'), 'inspection_refused'),
])
def test_preflight_refusal_is_specific_but_never_leaks_details(inspection, monkeypatch, error, state):
    def fail(*a):
        raise error
    monkeypatch.setattr(wallet_setup.client, 'call', fail)
    result = wallet_setup.status()
    assert result['service'] == state
    assert 'private details' not in str(result)


def test_configured_socket_is_not_service_health(inspection, monkeypatch):
    reply, calls = inspection
    reply['protocol_version'] = 99
    assert wallet_setup.status()['service'] == 'upgrade_required'
    monkeypatch.setattr(wallet_setup.client, 'configured', lambda: False)
    calls.clear()
    assert wallet_setup.status()['service'] == 'unconfigured'
    assert not calls


def test_invalid_payer_configuration_is_not_echoed(inspection, monkeypatch):
    _, calls = inspection
    monkeypatch.setattr(wallet_setup, 'get_payer_wallet', lambda: 'secret-shaped-input')
    result = wallet_setup.status()
    assert result['service'] == 'invalid_configuration'
    assert result['address'] is None and not calls
    assert 'secret-shaped-input' not in str(result)


@pytest.mark.parametrize('changes', [
    {'service': 'unconfigured'}, {'service': 'unavailable'}, {'service': 'inspection_refused'},
    {'service': 'upgrade_required'}, {'wallet': 'migration_required'}, {'wallet': 'backup_required'},
    {'wallet': 'not_found'}, {'identity': 'policy_required'}, {'payment_policy': 'limit_reached'},
    {'payment_policy': 'policy_required'},
])
def test_escrow_never_queries_or_funds_before_readiness(monkeypatch, changes):
    state = {'service': 'ready', 'wallet': 'backed_up', 'identity': 'approved',
             'payment_policy': 'configured', 'signed': False, 'funds_checked': False, **changes}
    monkeypatch.setattr(setup, 'request', lambda *_a, **_k: state)
    monkeypatch.setattr(setup, 'escrow_status', lambda *_: pytest.fail('Must not request an identity signature'))
    monkeypatch.setattr(setup, 'escrow_command', lambda *_a, **_k: pytest.fail('Must not prepare or submit funds'))
    setup.setup_escrow({'MANGROVE_ACCESS_MODE': 'x402', 'X402_BATCH_ENABLED': True, 'X402_PAYER_WALLET': ADDR})


def test_unavailable_custody_explains_next_step_before_wallet_menu(monkeypatch, capsys):
    monkeypatch.setattr(setup.sys.stdin, 'isatty', lambda: True)
    monkeypatch.setattr(setup, 'request', lambda *_a, **_k: {
        'service': 'unavailable', 'signed': False, 'funds_checked': False})
    monkeypatch.setattr(setup, 'choose', lambda *_: pytest.fail('No wallet menu before custody'))
    setup.onboard({'MANGROVE_ACCESS_MODE': 'x402'})
    assert 'Custody is unavailable' in capsys.readouterr().out


def test_existing_migration_does_not_prevent_service_check_for_another_wallet(monkeypatch):
    monkeypatch.setattr(setup, 'request', lambda *_a, **_k: {
        'service': 'ready', 'wallet': 'migration_required', 'signed': False, 'funds_checked': False})
    assert setup.custody_step({}, service_only=True)
    assert not setup.custody_step({}, ADDR)


def test_selected_checkpoint_survives_missing_policy(monkeypatch, tmp_path):
    import json

    checkpoint = tmp_path / 'wallet-setup.json'
    state = {'stage': 'selected', 'action': 'existing', 'address': ADDR, 'network': 'eip155:84532'}
    checkpoint.write_text(json.dumps(state))
    monkeypatch.setattr(setup, 'onboarding_path', lambda: checkpoint)
    monkeypatch.setattr(setup, 'request', lambda *_a, **_k: {
        'service': 'ready', 'wallet': 'backed_up', 'identity': 'policy_required',
        'payment_policy': 'policy_required', 'signed': False, 'funds_checked': False})
    setup.finish_onboarding({'MANGROVE_ACCESS_MODE': 'x402', 'X402_PAYER_WALLET': ADDR,
                             'X402_NETWORK': 'eip155:84532'})
    assert json.loads(checkpoint.read_text()) == state


def test_local_auth_can_succeed_when_signer_is_unavailable(monkeypatch):
    calls = []
    def request(cfg, path, *, authenticated=True):
        calls.append((path, authenticated))
        if not authenticated:
            raise setup.SetupError('Agent returned HTTP 401; check local authentication and server logs.')
        return {'service': 'unavailable', 'signed': False, 'funds_checked': False}
    monkeypatch.setattr(setup, 'request', request)
    setup.check_local_auth({'AUTH_ENABLED': True, 'API_KEYS': 'synthetic-local-key'})
    assert calls == [('/api/v1/agent/wallet/setup-status', True), ('/api/v1/agent/wallet/setup-status', False)]


@pytest.mark.parametrize('mode', ['api-key', 'oauth'])
def test_non_wallet_onboarding_never_contacts_custody(monkeypatch, mode):
    monkeypatch.setattr(setup, 'request', lambda *_a, **_k: pytest.fail('No wallet preflight'))
    setup.onboard({'MANGROVE_ACCESS_MODE': mode, 'MANGROVE_API_KEY': 'synthetic-key' if mode == 'api-key' else ''})


def test_setup_status_route_requires_authentication(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.api.routes.wallet import router
    from src.config import app_config
    from src.shared.errors import AuthMissingApiKey

    monkeypatch.setattr(app_config, 'AUTH_ENABLED', True)
    monkeypatch.setattr(app_config, 'API_KEYS', 'synthetic-local-key')
    monkeypatch.setattr(wallet_setup, 'status', lambda address=None: {'signed': False})
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        with pytest.raises(AuthMissingApiKey):
            client.get('/wallet/setup-status')
        assert client.get('/wallet/setup-status', headers={'X-API-Key': 'synthetic-local-key'}).status_code == 200
        assert client.get('/wallet/setup-status?address=invalid', headers={'X-API-Key': 'synthetic-local-key'}).status_code == 422
