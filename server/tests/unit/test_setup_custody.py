"""Exercise custody onboarding against real HTTP without wallets or secrets."""
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

SPEC = importlib.util.spec_from_file_location(
    'custody_setup', Path(__file__).resolve().parents[3] / 'scripts/setup_support.py')
setup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(setup)
ADDR = '0x' + '1' * 40


@pytest.fixture
def local_agent(tmp_path, monkeypatch):
    state = {'custody': {'configured': False}, 'wallets': [], 'events': [],
             'error': {'code': 'SIGNING_ERROR', 'message': 'must-not-display'}}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            state['events'].append(('GET', self.path))
            code = 200
            if urlsplit(self.path).path.endswith('/wallet/setup-status'):
                code = 200 if self.headers.get('X-API-Key') == 'synthetic-key' else 401
                selected = parse_qs(urlsplit(self.path).query).get('address', [cfg.get('X402_PAYER_WALLET')])[0]
                wallet = next((w for w in state['wallets'] if w['address'] == selected), None)
                wallet_state = ('migration_required' if wallet and wallet.get('custody_status') != 'isolated'
                                else 'backed_up' if wallet and wallet.get('backup_confirmed_at')
                                else 'backup_required' if wallet else 'not_found')
                body = {'service': 'ready' if state['custody']['configured'] else 'unconfigured',
                        'wallet': wallet_state, 'identity': 'approved', 'payment_policy': 'configured',
                        'signed': False, 'funds_checked': False, **state.get('readiness', {})}
            elif self.path.endswith('/wallet/list'):
                code = 200 if self.headers.get('X-API-Key') else 401
                body = state['wallets'] if code == 200 else {}
            else:
                code, body = 500, state['error']
            self.send_response(code)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def do_POST(self):
            state['events'].append(('POST', self.path))
            # Consume the request before closing the connection. Leaving its
            # body unread can reset the socket and truncate the error response.
            self.rfile.read(int(self.headers.get('Content-Length', '0')))
            body = json.dumps(state['error']).encode()
            self.send_response(500)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    cfg = {'AUTH_ENABLED': True, 'API_KEYS': 'synthetic-key', 'MANGROVE_ACCESS_MODE': 'x402',
           'MANGROVE_API_KEY': '', 'X402_NETWORK': 'eip155:8453',
           'LOCAL_AGENT_URL': f'http://127.0.0.1:{server.server_port}'}
    checkpoint = tmp_path / 'wallet-setup.json'
    monkeypatch.setattr(setup, 'onboarding_path', lambda: checkpoint)
    monkeypatch.setattr(setup.sys.stdin, 'isatty', lambda: True)
    try:
        yield cfg, state, checkpoint
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


@pytest.mark.parametrize('stage', [None, 'pending', 'wallet', 'selected'])
def test_unconfigured_custody_never_prompts_mutates_or_changes_checkpoint(local_agent, monkeypatch, capsys, stage):
    cfg, state, checkpoint = local_agent
    if stage:
        setup.save_onboarding({'stage': stage, 'action': 'create', 'network': cfg['X402_NETWORK'],
                               **({'address': ADDR} if stage != 'pending' else {})})
    before = checkpoint.read_bytes() if checkpoint.exists() else None
    monkeypatch.setattr(setup, 'choose', Mock(side_effect=AssertionError('No wallet menu')))
    setup.onboard(cfg)
    assert (checkpoint.read_bytes() if checkpoint.exists() else None) == before
    assert state['events'] == [('GET', '/api/v1/agent/wallet/setup-status')]
    output = capsys.readouterr().out
    assert 'CUSTODY_SOCKET and CUSTODY_UID' in output
    assert 'separate restricted agent and custody OS users' in output
    assert 'POLICY' not in output and 'result is uncertain' not in output


@pytest.mark.parametrize('action', ['create', 'select'])
def test_direct_wallet_command_preflights_before_confirmation(local_agent, monkeypatch, action):
    cfg, state, _ = local_agent
    monkeypatch.setattr('builtins.input', Mock(side_effect=AssertionError('No confirmation')))
    before = Mock(side_effect=AssertionError('No mutation checkpoint'))
    with pytest.raises(setup.SetupError, match='needs isolated custody'):
        setup.wallet_action(action, cfg, before_mutation=before)
    assert state['events'] == [('GET', '/api/v1/agent/wallet/setup-status')]


@pytest.mark.parametrize('custody_status', ['migration_required', 'custody_unconfigured', None])
def test_old_backup_flag_cannot_bypass_custody(local_agent, monkeypatch, capsys, custody_status):
    cfg, state, checkpoint = local_agent
    state['custody']['configured'] = True
    state['wallets'] = [dict(address=ADDR, chain='evm', custody_status=custody_status,
                             backup_confirmed_at='old-confirmation')]
    cfg['X402_PAYER_WALLET'] = ADDR
    setup.save_onboarding(dict(stage='selected', action='create', network=cfg['X402_NETWORK'], address=ADDR))
    before = checkpoint.read_bytes()
    setup.onboard(cfg)
    assert checkpoint.read_bytes() == before
    assert 'Complete the administrator migration' in capsys.readouterr().out
    assert all(method == 'GET' for method, _ in state['events'])
    setup.finish_onboarding(cfg)
    assert checkpoint.read_bytes() == before
    with pytest.raises(setup.SetupError, match='not ready in isolated custody'):
        setup.wait_for_backup(cfg, ADDR)
    with pytest.raises(setup.SetupError, match='not ready in isolated custody'):
        setup.wallet_action('select', cfg, selected_address=ADDR)


def test_pending_create_cannot_recover_to_legacy_wallet(local_agent, monkeypatch, capsys):
    cfg, state, checkpoint = local_agent
    state['custody']['configured'] = True
    state['wallets'] = [dict(address=ADDR, chain='evm', custody_status='migration_required',
                             backup_confirmed_at=None)]
    setup.save_onboarding(dict(stage='pending', action='create', network=cfg['X402_NETWORK']))
    before = checkpoint.read_bytes()
    monkeypatch.setattr(setup, 'choose', lambda *args: '1')
    setup.onboard(cfg)
    assert checkpoint.read_bytes() == before
    assert 'Complete the administrator migration' in capsys.readouterr().out
    assert all(method == 'GET' for method, _ in state['events'])


def test_signing_failure_diagnostic_is_safe_and_not_retried(local_agent):
    cfg, state, _ = local_agent
    state['error']['message'] = '\x1b[2Jsecret must-not-display'
    with pytest.raises(setup.SetupError, match='isolated custody could not perform') as exc:
        setup.request(cfg, '/api/v1/agent/wallet/create', {})
    assert 'must-not-display' not in str(exc.value) and '\x1b' not in str(exc.value)
    assert state['events'] == [('POST', '/api/v1/agent/wallet/create')]


def test_isolated_wallet_can_finish_backup_check_without_mutation(local_agent):
    cfg, state, checkpoint = local_agent
    state['custody']['configured'] = True
    state['wallets'] = [dict(address=ADDR, chain='evm', custody_status='isolated',
                             backup_confirmed_at='confirmed-by-admin')]
    setup.require_custody(cfg)
    assert setup.wait_for_backup(cfg, ADDR)
    cfg['X402_PAYER_WALLET'] = ADDR
    setup.save_onboarding(dict(stage='selected', action='create', address=ADDR, network=cfg['X402_NETWORK']))
    setup.finish_onboarding(cfg)
    assert not checkpoint.exists()
    assert all(method == 'GET' for method, _ in state['events'])


@pytest.mark.parametrize('readiness', [
    {'identity': 'policy_required'}, {'identity': 'configuration_mismatch'},
    {'payment_policy': 'policy_required'}, {'payment_policy': 'limit_reached'},
    {'service': 'unavailable'}, {'service': 'inspection_refused'},
])
def test_payment_readiness_preserves_checkpoint_and_never_requests_escrow(local_agent, readiness):
    cfg, state, checkpoint = local_agent
    state['custody']['configured'] = True
    state['wallets'] = [dict(address=ADDR, chain='evm', custody_status='isolated',
                             backup_confirmed_at='confirmed-by-admin')]
    state['readiness'] = readiness
    cfg.update(X402_PAYER_WALLET=ADDR, X402_BATCH_ENABLED=True)
    setup.save_onboarding(dict(stage='selected', action='create', address=ADDR, network=cfg['X402_NETWORK']))
    before = checkpoint.read_bytes()
    setup.finish_onboarding(cfg)
    setup.setup_escrow(cfg)
    assert checkpoint.read_bytes() == before
    assert len(state['events']) == 2
    assert all(method == 'GET' and urlsplit(path).path.endswith('/wallet/setup-status')
               for method, path in state['events'])


@pytest.mark.parametrize('action', ['create', 'select'])
@pytest.mark.parametrize('service', ['unavailable', 'inspection_refused', 'upgrade_required'])
def test_configured_but_unusable_custody_blocks_direct_mutations(local_agent, monkeypatch, action, service):
    cfg, state, _ = local_agent
    state['custody']['configured'] = True
    state['readiness'] = {'service': service}
    monkeypatch.setattr('builtins.input', Mock(side_effect=AssertionError('No confirmation')))
    with pytest.raises(setup.SetupError):
        setup.wallet_action(action, cfg, before_mutation=Mock(side_effect=AssertionError('No checkpoint')))
    assert state['events'] == [('GET', '/api/v1/agent/wallet/setup-status')]
