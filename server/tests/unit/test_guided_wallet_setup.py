"""Synthetic public plans; no wallets, custody private storage, or chain calls."""
import copy
import importlib.util
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.services import batch_payment_service as batch
from src.services import guided_wallet_setup as bridge

ADDRESS = '0x' + '11' * 20


@pytest.mark.parametrize('version', [None, 2])
def test_accounting_sync_negotiates_recovery_without_mutating_payment_state(monkeypatch, version):
    challenge = 'aa' * 32
    snapshot = {'accounting_challenge': challenge, 'recovery_receipt_version': version}
    receipt = {'body': {'version': version or 1}, 'signature': 'synthetic'}
    transport = Mock()
    transport.request.return_value = (200, {'recovery_receipt' if version == 2 else 'accounting_receipt': receipt})
    call = Mock()
    monkeypatch.setattr(bridge.client, 'call', call)
    monkeypatch.setattr(bridge, '_ACCOUNTING_RETRY', {'challenge': None, 'attempts': 0, 'after': 0.0})
    bridge._sync_accounting(snapshot, transport)
    params = {'challenge': challenge}
    if version == 2:
        params['recovery'] = '1'
    transport.request.assert_called_once_with('GET', 'channel-status', params=params)
    call.assert_called_once_with('guided_accounting_report', {'receipt': receipt})
    assert transport.method_calls == [
        ('request', ('GET', 'channel-status'), {'params': params})]


@pytest.fixture
def guided(monkeypatch, tmp_path):
    snapshot = {'supported': True, 'selected_wallet': ADDRESS, 'chain_id': 84532,
                'service_origin': 'https://example.com', 'plan': {
                    'id': 'plan-1', 'state': 'funding_requested', 'deposit_id': None,
                    'summary': {'wallet_address': ADDRESS, 'chain_id': 84532, 'service_origin': 'https://example.com',
                                'total_limit_micro_usd': 25_000_000, 'funding_micro_usd': 5_123_456}}}
    readiness = {'service': 'ready', 'wallet': 'backed_up', 'identity': 'approved', 'network': 'eip155:84532',
                 'payment_policy': 'configured', 'payment_schemes': ['batch'], 'limits': {'lifetime_micro_usd': 25_000_000}}
    config = tmp_path / 'config.json'
    config.write_text(json.dumps({'API_KEYS': ['synthetic'], 'unrelated_usage': 7, 'X402_SPEND_CAP_USD': 10}))
    monkeypatch.setattr(bridge, '_config_path', lambda: config)
    monkeypatch.setattr(bridge, 'status', lambda: copy.deepcopy(snapshot))
    monkeypatch.setattr(bridge, '_ACCOUNTING_RETRY', {'challenge': None, 'attempts': 0, 'after': 0.0})
    monkeypatch.setattr(bridge, '_FUNDING_OBSERVATION', {'deposit': None, 'after': 0.0})
    monkeypatch.setattr(bridge.wallet_setup, 'status', lambda _: readiness)
    for key in ('X402_PAYER_WALLET', 'X402_SPEND_CAP_USD', 'X402_BATCH_ENABLED'):
        monkeypatch.setattr(bridge.app_config, key, None)
    report = Mock()
    monkeypatch.setattr(bridge.client, 'call', report)
    prepare = Mock(return_value={'state': 'approval_required', 'depositId': 'deposit-original'})
    submit = Mock(return_value={'state': 'confirmed', 'transaction': '0x' + '22' * 32})
    monkeypatch.setattr(batch, 'prepare_deposit', prepare)
    monkeypatch.setattr(batch, 'submit_deposit', submit)
    return snapshot, readiness, config, report, prepare, submit


def test_exact_human_funding_prepares_but_does_not_submit(guided):
    _, _, config, report, prepare, submit = guided
    bridge.progress()
    prepare.assert_called_once_with(top_up=True, amount_usdc='5.123456', funding_mode=None, channel_salt=batch.LEGACY_CHANNEL_SALT)
    report.assert_called_once_with('guided_setup_report', {'plan_id': 'plan-1', 'phase': 'prepared', 'deposit_id': 'deposit-original'})
    submit.assert_not_called()
    saved = json.loads(config.read_text())
    assert saved['unrelated_usage'] == 7 and saved['API_KEYS'] == ['synthetic']
    assert saved['X402_SPEND_CAP_USD'] == 25 and saved['X402_PAYER_WALLET'] == ADDRESS
    assert config.stat().st_mode & 0o777 == 0o600


def test_first_paid_tool_funding_prepares_explicit_mode_without_submission(guided):
    snapshot, _, _, report, prepare, submit = guided
    snapshot['plan']['summary']['funding_mode'] = 'first_paid_tool'
    bridge.progress()
    prepare.assert_called_once_with(top_up=True, amount_usdc='5.123456', funding_mode='first_paid_tool', channel_salt=batch.LEGACY_CHANNEL_SALT)
    assert report.call_args.args[1]['phase'] == 'prepared'
    submit.assert_not_called()


@pytest.mark.parametrize('state', ['funding_review', 'funding_queued', 'funding_submitting'])
def test_first_paid_tool_setup_only_observes_original_deposit(guided, monkeypatch, state):
    snapshot, _, _, report, prepare, submit = guided
    snapshot['plan']['summary']['funding_mode'] = 'first_paid_tool'
    snapshot['plan'].update(state=state, deposit_id='deposit-original',
                            funding_request={'identifier': 'deposit-original', 'state': 'approved'})
    observe = Mock(return_value={'state': 'awaiting_tool'})
    monkeypatch.setattr(batch, 'observe_deposit', observe, raising=False)
    bridge.progress()
    observe.assert_called_once_with('deposit-original')
    submit.assert_not_called()
    prepare.assert_not_called()
    report.assert_not_called()


def test_first_paid_tool_confirmation_reports_only_original_deposit(guided, monkeypatch):
    snapshot, _, _, report, prepare, submit = guided
    snapshot['plan']['summary']['funding_mode'] = 'first_paid_tool'
    snapshot['plan'].update(state='funding_queued', deposit_id='deposit-original')
    transaction = '0x' + '22' * 32
    monkeypatch.setattr(batch, 'observe_deposit', Mock(return_value={'state': 'confirmed', 'transaction': transaction}), raising=False)
    bridge.progress()
    report.assert_called_once_with('guided_setup_report', {'plan_id': 'plan-1', 'phase': 'confirmed',
                                                          'deposit_id': 'deposit-original', 'transaction': transaction})
    submit.assert_not_called()
    prepare.assert_not_called()


def test_first_tool_funding_observation_waits_a_minute_without_releasing_or_submitting(guided, monkeypatch):
    snapshot, _, _, report, prepare, submit = guided
    snapshot['plan']['summary']['funding_mode'] = 'first_paid_tool'
    snapshot['plan'].update(state='funding_queued', deposit_id='deposit-original')
    clock = [100.0]
    monkeypatch.setattr(bridge.time, 'monotonic', lambda: clock[0])
    observe = Mock(return_value={'state': 'awaiting_tool'})
    monkeypatch.setattr(batch, 'observe_deposit', observe)
    bridge.progress()
    clock[0] = 159.0
    bridge.progress()
    assert observe.call_count == 1
    clock[0] = 160.0
    bridge.progress()
    assert observe.call_count == 2
    report.assert_not_called()
    prepare.assert_not_called()
    submit.assert_not_called()


def test_setup_can_finish_with_approved_first_tool_funding_without_claiming_it_moved(monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location('queued_funding_cli', Path(__file__).resolve().parents[3] / 'scripts/setup_support.py')
    setup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(setup)
    monkeypatch.setattr(setup, 'choose', lambda *args: '1')
    monkeypatch.setattr(setup, 'read_config', lambda: {'X402_BATCH_ENABLED': True})
    monkeypatch.setattr(setup, 'request', lambda *args, **kwargs: pytest.fail('Approved queued setup must not wait for a tool'))
    cfg = {}
    setup.guided_onboard(cfg, {'plan': {'state': 'funding_queued'}, 'settings_synced': True})
    assert cfg['X402_BATCH_ENABLED'] is True
    assert 'Approval alone does not move funds' in ' '.join(capsys.readouterr().out.split())


@pytest.mark.parametrize('state', ['draft', 'permissions_pending'])
def test_unapproved_plan_never_prepares_or_mirrors_spending(guided, state):
    snapshot, _, config, _, prepare, submit = guided
    snapshot['plan']['state'] = state
    bridge.progress()
    prepare.assert_not_called()
    submit.assert_not_called()
    assert json.loads(config.read_text())['X402_SPEND_CAP_USD'] == 10


@pytest.mark.parametrize('field,value', [('identity', 'policy_required'), ('wallet', 'backup_required'), ('payment_policy', 'policy_required')])
def test_missing_protected_readiness_never_funds(guided, field, value):
    _, readiness, _, _, prepare, submit = guided
    readiness[field] = value
    bridge.progress()
    prepare.assert_not_called()
    submit.assert_not_called()


def test_mismatched_approved_cap_refuses_mirroring_and_funding(guided):
    _, readiness, config, _, prepare, _ = guided
    readiness['limits']['lifetime_micro_usd'] += 1
    bridge.progress()
    prepare.assert_not_called()
    assert json.loads(config.read_text())['X402_SPEND_CAP_USD'] == 10


def test_completed_plan_mirrors_later_independently_approved_cap(guided):
    snapshot, readiness, config, _, prepare, submit = guided
    snapshot['plan']['state'] = 'ready'
    snapshot['limits'] = {'total_micro_usd': 30_000_000}
    readiness['limits']['lifetime_micro_usd'] = 30_000_000
    bridge.progress()
    assert json.loads(config.read_text())['X402_SPEND_CAP_USD'] == 30
    assert bridge._settings_match(snapshot)
    snapshot['limits']['total_micro_usd'] = 31_000_000
    assert not bridge._settings_match(snapshot)
    prepare.assert_not_called()
    submit.assert_not_called()


def test_zero_funding_never_prepares_a_default_deposit(guided):
    snapshot, _, _, _, prepare, submit = guided
    snapshot['plan']['summary']['funding_micro_usd'] = 0
    bridge.progress()
    prepare.assert_not_called()
    submit.assert_not_called()


def test_only_exact_approved_original_deposit_is_submitted(guided):
    snapshot, _, _, report, prepare, submit = guided
    snapshot['plan'].update(state='funding_review', deposit_id='deposit-original',
                            funding_request={'identifier': 'deposit-original', 'state': 'pending'})
    bridge.progress()
    submit.assert_not_called()
    snapshot['plan']['funding_request']['state'] = 'approved'
    bridge.progress()
    submit.assert_called_once_with('deposit-original')
    prepare.assert_not_called()
    assert report.call_args.args[1]['phase'] == 'confirmed'
    assert report.call_args.args[1]['deposit_id'] == 'deposit-original'


def test_failed_submission_retains_original_id_and_public_uncertainty(guided):
    snapshot, _, _, _, prepare, submit = guided
    snapshot['plan'].update(state='funding_submitting', deposit_id='deposit-original',
                            funding_request={'identifier': 'deposit-original', 'state': 'expired'})
    submit.side_effect = RuntimeError('private upstream detail')
    result = bridge.progress()
    assert result['bridge_error'] == 'funding_recovery_pending'
    assert result['plan']['deposit_id'] == 'deposit-original'
    assert 'private upstream detail' not in str(result)
    prepare.assert_not_called()


def test_concurrent_poll_does_not_repeat_operations(guided):
    with bridge._LOCK:
        assert bridge.progress()['bridge_state'] == 'busy'
    guided[4].assert_not_called()


def test_other_process_progress_lock_blocks_duplicate_work(guided):
    import fcntl
    path = guided[2].parent / '.guided-progress.lock'
    path.touch(mode=0o600)
    with path.open('r+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert bridge.progress()['bridge_state'] == 'busy'
        guided[4].assert_not_called()
    bridge.progress()
    guided[4].assert_called_once()


def test_progress_lock_rejects_symlink(guided):
    path = guided[2].parent / '.guided-progress.lock'
    path.symlink_to(guided[2])
    with pytest.raises(OSError):
        bridge.progress()
    guided[4].assert_not_called()


def test_accounting_receipt_relay_cannot_approve_or_block_deposit(guided, monkeypatch):
    snapshot, _, _, report, prepare, _ = guided
    snapshot['accounting_challenge'] = 'aa' * 32
    receipt = {'body': {'synthetic': True}, 'signature': 'untrusted-until-custody-verifies'}
    request = Mock(return_value=(200, {'accounting_receipt': receipt}))
    monkeypatch.setattr(batch, 'request', request)
    bridge.progress()
    request.assert_called_once_with('GET', 'channel-status', params={'challenge': 'aa' * 32})
    report.assert_any_call('guided_accounting_report', {'receipt': receipt})
    prepare.assert_called_once()
    request.side_effect = OSError('private-error')
    assert bridge.progress().get('bridge_error') is None


@pytest.mark.parametrize('state', [None, 'draft', 'ready'])
def test_idle_acknowledgement_never_polls_accounting(guided, monkeypatch, state):
    snapshot, _, _, report, prepare, submit = guided
    snapshot['plan'] = None if state is None else {**snapshot['plan'], 'state': state}
    snapshot['wallet_selection'] = {'token': 'current', 'wallet': ADDRESS, 'state': 'ready'}
    snapshot['accounting_challenge'] = 'aa' * 32
    request = Mock()
    monkeypatch.setattr(batch, 'request', request)
    for _ in range(5):
        bridge._background_tick()
    request.assert_not_called()
    report.assert_any_call('wallet_selection_ack', {'token': 'current', 'wallet_address': ADDRESS})
    prepare.assert_not_called()
    submit.assert_not_called()


@pytest.mark.parametrize('mode', ['api-key', 'oauth'])
def test_non_wallet_mode_never_contacts_custody(monkeypatch, mode):
    monkeypatch.setattr(bridge.app_config, 'MANGROVE_ACCESS_MODE', mode)
    monkeypatch.setattr(bridge.client, 'call', lambda *_: pytest.fail('API key flow must not call custody'))
    assert bridge.status() == {'supported': False}


def test_guided_routes_keep_existing_api_key_dependency(monkeypatch):
    from src.api.routes.wallet import router
    from src.config import app_config
    monkeypatch.setattr(app_config, 'AUTH_ENABLED', True)
    monkeypatch.setattr(app_config, 'API_KEYS', 'synthetic-local-key')
    monkeypatch.setattr(bridge, 'status', lambda: {'supported': True})
    monkeypatch.setattr(bridge, 'progress', lambda: {'supported': True})
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        for method, path in [('get', '/wallet/guided-setup'), ('post', '/wallet/guided-setup/progress')]:
            from src.shared.errors import AuthMissingApiKey
            with pytest.raises(AuthMissingApiKey):
                getattr(client, method)(path)
            assert getattr(client, method)(path, headers={'X-API-Key': 'synthetic-local-key'}).status_code == 200


def test_cli_guided_path_observes_without_driving_payment_work(monkeypatch):
    spec = importlib.util.spec_from_file_location('guided_setup_cli', Path(__file__).resolve().parents[3] / 'scripts/setup_support.py')
    setup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(setup)
    config = {'MANGROVE_ACCESS_MODE': 'x402', 'CUSTODY_SOCKET': '/synthetic/socket'}
    calls = []
    progress_states = iter(['needs_review', 'ready', 'ready', 'ready'])
    def request(cfg, path, payload=None, **kwargs):
        calls.append(path)
        assert payload is None
        state = next(progress_states)
        return {'supported': True, 'settings_synced': True, 'plan': {'state': state}}
    monkeypatch.setattr(setup.time, 'sleep', lambda _: None)
    monkeypatch.setattr(setup, 'request', request)
    monkeypatch.setattr(setup, 'read_config', lambda: config)
    monkeypatch.setattr(setup.sys.stdin, 'isatty', lambda: True)
    monkeypatch.setattr(setup, 'choose', lambda *_: '1')
    setup.onboard(config)
    setup.finish_onboarding(config)
    setup.setup_escrow({**config, 'X402_BATCH_ENABLED': True})
    assert '/api/v1/agent/wallet/guided-setup/progress' not in calls
    assert all('guided-setup' in path for path in calls)


def test_unsupported_custody_preserves_legacy_flow(monkeypatch):
    monkeypatch.setattr(bridge.app_config, 'MANGROVE_ACCESS_MODE', 'x402')
    monkeypatch.setattr(bridge.client, 'configured', lambda: True)
    monkeypatch.setattr(bridge.client, 'call', Mock(side_effect=bridge.client.CustodyRefused('unsupported')))
    assert bridge.status() == {'supported': False}


def test_config_symlink_never_replaced(guided, tmp_path, monkeypatch):
    target = tmp_path / 'target.json'
    target.write_text('{}')
    link = tmp_path / 'symlink.json'
    link.symlink_to(target)
    monkeypatch.setattr(bridge, '_config_path', lambda: link)
    assert bridge.progress()['bridge_error'] == 'funding_prepare_unavailable'
    assert target.read_text() == '{}'
    guided[4].assert_not_called()


def test_reapproved_renewal_must_keep_original_deposit(guided):
    snapshot, _, _, report, prepare, submit = guided
    snapshot['plan']['deposit_id'] = 'deposit-original'
    bridge.progress()
    assert report.call_args.args[1]['deposit_id'] == 'deposit-original'
    report.reset_mock()
    prepare.return_value = {'depositId': 'replacement-not-authorized'}
    result = bridge.progress()
    assert result['bridge_error'] == 'funding_prepare_unavailable'
    report.assert_called_once_with('guided_setup_report', {'plan_id': 'plan-1', 'phase': 'error',
        'error_code': 'PREPARATION_UNAVAILABLE', 'expected_state': snapshot['plan']['state']})
    assert snapshot['plan']['deposit_id'] == 'deposit-original'
    submit.assert_not_called()


def test_submission_phase_must_be_durable_before_signing(guided):
    snapshot, _, _, report, _, submit = guided
    snapshot['plan'].update(state='funding_review', deposit_id='deposit-original',
                            funding_request={'identifier': 'deposit-original', 'state': 'approved'})
    report.side_effect = bridge.SigningError('unavailable')
    assert bridge.progress()['bridge_error'] == 'funding_recovery_pending'
    submit.assert_not_called()


def test_background_worker_is_x402_only_and_serialized(monkeypatch):
    from apscheduler.schedulers import background
    scheduler = Mock()
    factory = Mock(return_value=scheduler)
    monkeypatch.setattr(background, 'BackgroundScheduler', factory)
    monkeypatch.setattr(bridge.client, 'configured', lambda: True)
    monkeypatch.setattr(bridge.app_config, 'MANGROVE_ACCESS_MODE', 'oauth')
    assert bridge.start_background() is None
    factory.assert_not_called()
    monkeypatch.setattr(bridge.app_config, 'MANGROVE_ACCESS_MODE', 'x402')
    assert bridge.start_background() is scheduler
    scheduler.start.assert_called_once()
    assert scheduler.add_job.call_args.kwargs['max_instances'] == 1
    assert scheduler.add_job.call_args.kwargs['coalesce'] is True


def test_background_tick_keeps_original_setup_after_connection_failure(monkeypatch, caplog):
    progress = Mock(side_effect=ValueError('synthetic private provider payload'))
    monkeypatch.setattr(bridge, 'progress', progress)
    bridge._background_tick()
    assert 'original setup retained' in caplog.text
    assert 'synthetic private provider payload' not in caplog.text
    progress.assert_called_once()


def test_preparation_failure_reaches_custody_without_private_error(guided):
    snapshot, _, _, report, prepare, submit = guided
    prepare.side_effect = ConnectionError('private URL and credentials')
    result = bridge.progress()
    report.assert_called_once_with('guided_setup_report', {'plan_id': 'plan-1', 'phase': 'error',
        'error_code': 'PREPARATION_UNAVAILABLE', 'expected_state': snapshot['plan']['state']})
    assert 'private URL' not in str(result)
    submit.assert_not_called()


def test_readiness_failure_is_visible_and_cannot_prepare_or_submit(guided):
    snapshot, readiness, _, report, prepare, submit = guided
    readiness['identity'] = 'configuration_mismatch'
    bridge.progress()
    report.assert_called_once_with('guided_setup_report', {'plan_id': 'plan-1', 'phase': 'error',
        'error_code': 'SETUP_POLICY_UNAVAILABLE', 'expected_state': snapshot['plan']['state']})
    prepare.assert_not_called()
    submit.assert_not_called()


def test_submission_uncertainty_is_reported_under_original_plan(guided):
    snapshot, _, _, report, prepare, submit = guided
    snapshot['plan'].update(state='funding_submitting', deposit_id='deposit-original')
    submit.side_effect = TimeoutError('private transport details')
    bridge.progress()
    report.assert_called_once_with('guided_setup_report', {'plan_id': 'plan-1', 'phase': 'error',
        'error_code': 'SUBMISSION_UNCERTAIN', 'expected_state': snapshot['plan']['state']})
    assert snapshot['plan']['deposit_id'] == 'deposit-original'
    prepare.assert_not_called()


def test_cli_finish_later_never_drives_or_waits_for_payments(monkeypatch):
    spec = importlib.util.spec_from_file_location('defer_setup_cli', Path(__file__).resolve().parents[3] / 'scripts/setup_support.py')
    setup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(setup)
    monkeypatch.setattr(setup, 'choose', lambda *_: '4')
    monkeypatch.setattr(setup, 'request', Mock(side_effect=AssertionError('No request after deferral')))
    setup.guided_onboard({}, {'supported': True, 'plan': None})


def test_prepared_deposit_link_failure_is_distinct_and_preserves_identity(guided):
    snapshot, _, _, report, prepare, submit = guided
    def call(method, payload):
        if payload.get('phase') == 'prepared':
            raise ValueError('private custody response')
    report.side_effect = call
    result = bridge.progress()
    report.assert_any_call('guided_setup_report', {'plan_id': 'plan-1', 'phase': 'prepared',
                           'deposit_id': 'deposit-original'})
    report.assert_any_call('guided_setup_report', {'plan_id': 'plan-1', 'phase': 'error',
                           'error_code': 'DEPOSIT_REVIEW_UNAVAILABLE', 'expected_state': snapshot['plan']['state']})
    assert prepare.call_count == 1
    submit.assert_not_called()
    assert 'private custody response' not in str(result)


@pytest.mark.parametrize('code,expected', [
    ('DEPOSIT_REVIEW_DELIVERY_REFUSED', 'DEPOSIT_REVIEW_DELIVERY_REFUSED'),
    ('DEPOSIT_REVIEW_CONNECTION_UNAVAILABLE', 'DEPOSIT_REVIEW_CONNECTION_UNAVAILABLE'),
    ('SYNTHETIC_PRIVATE_PROVIDER_ERROR', 'DEPOSIT_REVIEW_DELIVERY_REFUSED'),
    (None, 'DEPOSIT_REVIEW_DELIVERY_REFUSED'),
])
def test_failed_review_delivery_is_not_misreported_as_link_failure(guided, code, expected):
    snapshot, _, _, report, prepare, submit = guided
    prepare.return_value.update(approval_delivery='pending_delivery', approval_delivery_error=code)
    bridge.progress()
    report.assert_called_once_with('guided_setup_report', {'plan_id': 'plan-1', 'phase': 'error', 'error_code': expected, 'expected_state': snapshot['plan']['state']})
    submit.assert_not_called()


def test_review_connection_failure_retains_original_request(guided):
    snapshot, _, _, report, _, submit = guided
    def call(method, payload):
        if payload.get('phase') == 'prepared':
            raise bridge.SigningError('SYNTHETIC_PRIVATE_TRANSPORT_DETAILS')
    report.side_effect = call
    result = bridge.progress()
    report.assert_any_call('guided_setup_report', {'plan_id': 'plan-1', 'phase': 'error',
        'error_code': 'DEPOSIT_REVIEW_CONNECTION_UNAVAILABLE', 'expected_state': snapshot['plan']['state']})
    assert 'SYNTHETIC_PRIVATE' not in str(result)
    submit.assert_not_called()


def test_uncertain_setup_uses_expiry_recovery_never_submission(guided, monkeypatch):
    from src.services import deposit_expiry_recovery
    snapshot, _, _, _, prepare, submit = guided
    snapshot['plan'].update(state='needs_review', error_code='SUBMISSION_UNCERTAIN', deposit_id='original')
    recover = Mock()
    monkeypatch.setattr(deposit_expiry_recovery, 'recover', recover)
    bridge.progress()
    recover.assert_called_once()
    assert recover.call_args.args[0]['deposit_id'] == 'original'
    prepare.assert_not_called()
    submit.assert_not_called()


def test_standalone_funding_preserves_disclosed_mode(guided):
    snapshot, _, _, _, prepare, submit = guided
    snapshot['plan']['summary'].update(funding_mode='standalone_funding', funding_charge_micro_usdc=1)
    bridge.progress()
    prepare.assert_called_once_with(top_up=True, amount_usdc='5.123456', funding_mode='standalone_funding', channel_salt=batch.LEGACY_CHANNEL_SALT)
    submit.assert_not_called()


def test_separate_channel_preparation_is_bound_to_saved_plan(guided):
    snapshot, _, _, _, prepare, submit = guided
    selected = '0x' + 'ab' * 32
    snapshot['channel_salt'] = selected
    snapshot['plan']['summary']['channel_salt'] = selected
    bridge.progress()
    prepare.assert_called_once_with(top_up=True, amount_usdc='5.123456', funding_mode=None,
                                    channel_salt=selected)
    submit.assert_not_called()


def test_changed_channel_selection_cannot_rewrite_existing_plan(guided):
    snapshot, _, _, report, prepare, submit = guided
    snapshot['channel_salt'] = '0x' + 'ab' * 32
    bridge.progress()
    prepare.assert_not_called()
    submit.assert_not_called()
    assert report.call_args.args[1]['error_code'] == 'SETUP_POLICY_UNAVAILABLE'


def test_uncertain_standalone_checks_original_receipt_without_resubmission(guided, monkeypatch):
    from src.services import deposit_expiry_recovery
    snapshot, _, _, report, prepare, submit = guided
    snapshot['plan']['summary']['funding_mode'] = 'standalone_funding'
    snapshot['plan'].update(state='needs_review', error_code='SUBMISSION_UNCERTAIN', deposit_id='original')
    observe = Mock(return_value={'state': 'confirmed', 'transaction': 'tx'})
    monkeypatch.setattr(batch, 'observe_deposit', observe)
    recover = Mock()
    monkeypatch.setattr(deposit_expiry_recovery, 'recover', recover)
    bridge.progress()
    observe.assert_called_once_with('original')
    report.assert_called_once_with('guided_setup_report', {'plan_id': 'plan-1', 'phase': 'confirmed', 'deposit_id': 'original', 'transaction': 'tx'})
    submit.assert_not_called()
    prepare.assert_not_called()
    recover.assert_not_called()
    bridge.progress()
    assert observe.call_count == 1  # Failed/stale UI polls cannot become busy RPC polling.


def test_existing_approved_wallet_switch_mirrors_before_ack_without_new_plan(guided):
    snapshot, _, config, report, prepare, submit = guided
    snapshot['plan'] = None
    snapshot['wallet_selection'] = {'token': 'new-version', 'wallet': ADDRESS, 'state': 'switching'}
    def ack(operation, arguments):
        assert operation == 'wallet_selection_ack'
        assert json.loads(config.read_text())['X402_PAYER_WALLET'] == ADDRESS
        assert bridge.app_config.X402_PAYER_WALLET == ADDRESS
        assert arguments == {'token': 'new-version', 'wallet_address': ADDRESS}
        return {'state': 'ready'}
    report.side_effect = ack
    assert bridge._mirror(snapshot)
    prepare.assert_not_called()
    submit.assert_not_called()


def test_draft_does_not_deadlock_existing_wallet_acknowledgement(guided):
    snapshot, readiness, config, report, prepare, submit = guided
    snapshot['plan']['state'] = 'draft'
    snapshot['plan']['summary']['total_limit_micro_usd'] = 11_000_000
    readiness['limits']['lifetime_micro_usd'] = 8_000_000
    snapshot['wallet_selection'] = {'token': 'after-restart', 'wallet': ADDRESS, 'state': 'sync_failed'}
    draft = copy.deepcopy(snapshot['plan'])
    bridge.progress()
    report.assert_called_once_with('wallet_selection_ack', {'token': 'after-restart', 'wallet_address': ADDRESS})
    assert json.loads(config.read_text())['X402_SPEND_CAP_USD'] == 8
    assert snapshot['plan'] == draft
    prepare.assert_not_called()
    submit.assert_not_called()


def test_stale_ack_does_not_convert_original_deposit_to_failure(guided):
    snapshot, _, _, report, prepare, submit = guided
    snapshot['wallet_selection'] = {'token': 'old-version', 'wallet': ADDRESS, 'state': 'switching'}
    report.side_effect = bridge.client.CustodyRefused('selection changed')
    result = bridge.progress()
    assert result['bridge_error'] == 'wallet_selection_pending'
    assert report.call_count == 1
    assert report.call_args.args[0] == 'wallet_selection_ack'
    prepare.assert_not_called()
    submit.assert_not_called()


def test_selection_watch_bounds_fast_retries_and_slows_after_ack(monkeypatch):
    monkeypatch.setattr(bridge, '_SELECTION_RETRY', {'token': None, 'attempts': 0, 'failures': 0, 'after': 0.0})
    monkeypatch.setattr(bridge, '_background_tick', Mock())
    current = {'token': 'a' * 64, 'state': 'switching'}
    monkeypatch.setattr(bridge, 'status', lambda: {'wallet_selection': current})
    call = Mock()
    monkeypatch.setattr(bridge.client, 'call', call)
    for _ in range(16):
        bridge._selection_tick()
    assert [c.args[1]['timeout'] for c in call.call_args_list] == [2] * 15 + [30]
    current.update(token='b' * 64, state='ready')
    bridge._selection_tick()
    assert call.call_args.args[1]['timeout'] == 30


def test_watch_reschedules_after_completion_and_stops_at_shutdown(monkeypatch):
    scheduler = Mock(running=True)
    monkeypatch.setattr(bridge, '_selection_tick', Mock())
    bridge._selection_cycle(scheduler)
    assert scheduler.add_job.call_args.args[1] == 'date'
    assert scheduler.add_job.call_args.kwargs['replace_existing'] is True
    scheduler.reset_mock()
    scheduler.running = False
    bridge._selection_cycle(scheduler)
    scheduler.add_job.assert_not_called()


def test_review_failure_acknowledges_current_policy_without_preparing_or_submitting(guided):
    snapshot, _, _, report, prepare, submit = guided
    snapshot['plan'].update(state='needs_review', error_code='DEPOSIT_REVIEW_STATE_CONFLICT')
    snapshot['wallet_selection'] = {'token': 'current-token', 'state': 'sync_failed'}
    bridge.progress()
    report.assert_called_once_with('wallet_selection_ack', {'token': 'current-token', 'wallet_address': ADDRESS})
    prepare.assert_not_called()
    submit.assert_not_called()


def test_missing_link_recovers_original_before_any_preparation(guided, monkeypatch):
    snapshot, _, _, report, prepare, submit = guided
    recover = Mock(return_value={'depositId': 'retained-original', 'state': 'approval_required', 'approval_delivery': 'pending'})
    monkeypatch.setattr(batch, 'recover_prepared_deposit', recover)
    bridge.progress()
    prepare.assert_not_called()
    submit.assert_not_called()
    report.assert_called_once_with('guided_setup_report', {'plan_id': 'plan-1', 'phase': 'prepared', 'deposit_id': 'retained-original'})


@pytest.mark.parametrize('state', ['cancelled', 'expired', 'unavailable'])
def test_terminal_review_recovery_never_prepares_or_submits(guided, monkeypatch, state):
    from src.services import deposit_expiry_recovery
    snapshot, _, _, report, prepare, submit = guided
    plan = snapshot['plan']
    plan.update(state='needs_review', error_code='FUNDING_REVIEW_REQUIRED', deposit_id='original')
    check = Mock(return_value={'state': state})
    if state == 'unavailable':
        check.side_effect = OSError('custody unavailable')
    monkeypatch.setattr(batch, 'deposit_approval_status', check)
    reconcile = Mock()
    monkeypatch.setattr(batch, 'reconcile_cancelled_deposits', reconcile)
    expire = Mock()
    monkeypatch.setattr(deposit_expiry_recovery, 'recover', expire)
    bridge.progress()
    prepare.assert_not_called()
    submit.assert_not_called()
    if state == 'cancelled':
        reconcile.assert_called_once()
        report.assert_called_once_with('guided_setup_report', {'plan_id': 'plan-1', 'phase': 'cancelled', 'deposit_id': 'original'})
    elif state == 'expired':
        expire.assert_called_once()
        report.assert_not_called()
    else:
        reconcile.assert_not_called()
        expire.assert_not_called()
        report.assert_not_called()


def test_old_funding_recovery_cannot_starve_independent_return(guided, monkeypatch):
    from src.services import guided_refunds, deposit_expiry_recovery
    snapshot, _, _, _, _, _ = guided
    snapshot['return_work_pending'] = True
    snapshot['wallet_selection'] = {'token': 'current-token'}
    snapshot['plan'].update(state='needs_review', error_code='FUNDING_REVIEW_REQUIRED', deposit_id='original-deposit')
    returned = Mock()
    recovered = Mock()
    monkeypatch.setattr(guided_refunds, 'progress', returned)
    monkeypatch.setattr(deposit_expiry_recovery, 'recover', recovered)
    monkeypatch.setattr(batch, 'deposit_approval_status', lambda _: {'state': 'expired'})
    bridge.progress()
    returned.assert_called_once()
    recovered.assert_called_once()
