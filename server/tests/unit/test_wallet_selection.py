"""Synthetic selection races, handoff and signing enforcement; no real wallet I/O."""
import threading
import time
import socket
from unittest.mock import Mock

import pytest
from src.custody import wallet_selection as selection
from src.custody.policy import canonical, digest
from tests.unit.test_guided_custody import guide, approvals  # noqa: F401


@pytest.fixture
def selected(guide, monkeypatch):
    g, a = guide
    from src.custody import readiness
    monkeypatch.setattr(readiness, 'inspect', lambda *args, **kwargs: {
        'wallet': 'backed_up', 'identity': 'approved', 'payment_policy': 'configured'})
    g.status(agent=True)
    return g, a


def test_unconfigured_wallet_cannot_acknowledge_or_launch(guide):
    g, a = guide
    state = selection.current(a.policy)
    assert state['state'] == 'setup_required'
    with pytest.raises(ValueError, match='setup required'):
        selection.acknowledge(a.policy, token=state['token'], wallet_address=a.wallet)
    with pytest.raises(ValueError, match='not ready'):
        selection.require_ready(a.policy)


def test_ack_is_exact_and_invalidated_by_a_b_a_and_policy_change(selected):
    g, a = selected
    first = selection.current(a.policy)
    assert first['state'] == 'switching'
    selection.acknowledge(a.policy, token=first['token'], wallet_address=a.wallet)
    assert selection.require_ready(a.policy)['wallet'] == a.wallet
    # Model two human switches, including returning to the same address.
    value = g._load()
    value.update(selected_wallet='0x' + 'ab' * 20, selection_version='second')
    g._save(value)
    with pytest.raises(ValueError):
        selection.acknowledge(a.policy, token=first['token'], wallet_address=a.wallet)
    value.update(selected_wallet=a.wallet, selection_version='third')
    g._save(value)
    assert selection.current(a.policy)['token'] != first['token']
    with pytest.raises(ValueError):
        selection.require_ready(a.policy)
    latest = selection.current(a.policy)
    selection.acknowledge(a.policy, token=latest['token'], wallet_address=a.wallet)
    a.policy._base_settings['selection_test_revision'] = 1
    with pytest.raises(ValueError):
        selection.require_ready(a.policy, token=latest['token'], wallet_address=a.wallet)


def test_ack_expires_and_is_not_reused_after_custody_restart(selected):
    g, a = selected
    token = selection.current(a.policy)['token']
    selection.acknowledge(a.policy, token=token, wallet_address=a.wallet)
    a.policy._wallet_selection_ack['at'] -= selection.LEASE_SECONDS + 1
    with pytest.raises(ValueError):
        selection.require_ready(a.policy)
    selection.acknowledge(a.policy, token=token, wallet_address=a.wallet)
    del a.policy._wallet_selection_ack
    with pytest.raises(ValueError):
        selection.require_ready(a.policy)


def test_signing_stops_new_requests_but_keeps_exact_signed_recovery(selected, monkeypatch):
    g, a = selected
    args = {'wallet_address': a.wallet, 'message': {}}
    signer = Mock(return_value='never')
    authorize = Mock()
    monkeypatch.setattr(a.policy, 'authorize', authorize)
    with pytest.raises(ValueError, match='not ready'):
        a.policy.sign('sign_x402_authorization', args, signer)
    signer.assert_not_called()
    authorize.assert_not_called()
    # Original signed evidence is returned under existing replay validity checks.
    request_digest = digest({'operation': 'sign_x402_authorization', 'arguments': args})
    a.policy.db.execute('INSERT INTO signatures(replay_key,digest,policy_digest,result) VALUES(?,?,?,?)',
                        ('original', request_digest, digest(a.policy.settings), canonical('saved-signature')))
    a.policy.db.commit()
    monkeypatch.setattr(a.policy, '_x402', Mock())
    assert a.policy.sign('sign_x402_authorization', args, signer) == 'saved-signature'
    signer.assert_not_called()


def test_watch_releases_signing_lock_and_wakes_on_selection(selected, monkeypatch):
    from src.custody import daemon
    from src.custody.transport import send, receive
    g, a = selected
    broker = daemon.Broker.__new__(daemon.Broker)
    broker.policy = a.policy
    broker.settings = {}
    broker.selection_changed = threading.Condition()
    broker.selection_generation = 0
    token = selection.current(a.policy)['token']
    server, client = socket.socketpair()
    lock, slots = threading.Lock(), threading.BoundedSemaphore(1)
    slots.acquire()
    monkeypatch.setattr(daemon, 'peer_uid', lambda _: 123)
    waiting = threading.Event()
    original = broker.selection_changed.wait_for
    def wait(*args, **kwargs):
        waiting.set()
        return original(*args, **kwargs)
    monkeypatch.setattr(broker.selection_changed, 'wait_for', wait)
    worker = threading.Thread(target=daemon._handle, args=(server, broker, 123, lock, slots))
    worker.start()
    try:
        send(client, {'operation': 'wallet_selection_wait', 'arguments': {'token': token, 'timeout': 30}})
        assert waiting.wait(2)
        assert lock.acquire(timeout=1), 'Subscription must not hold the signing lock'
        try:
            value = g._load()
            value['selection_version'] = 'new'
            g._save(value)
        finally:
            lock.release()
        broker.notify_selection()
        response = receive(client, timeout_seconds=2)
        assert response['ok']
        assert response['result']['token'] != token
    finally:
        broker.notify_selection()
        client.close()
        worker.join(3)
    assert not worker.is_alive()


@pytest.mark.parametrize('keep_draft', [False, True])
def test_real_readiness_and_agent_mirror_acknowledge_only_approved_wallet(guide, monkeypatch, tmp_path, keep_draft):
    import json
    from src.custody import readiness
    from src.services import guided_wallet_setup as bridge
    g, a = guide
    monkeypatch.setattr('src.shared.clients.mangrove._payment_destination', lambda _: {'base_url': 'https://service.example/api/v1'})
    # The shared fixture models an already-enrolled payment policy; add its
    # independently approved identity scope for the real readiness inspection.
    a.policy._base_settings.update(siwx_origins=['https://service.example'],
                                   identity_chains=['eip155:84532'], identity_wallets=[a.wallet])
    plan = g.plan(25_000_000, 0)['plan']
    if not keep_draft:
        g.approve(plan['id'], plan['review_digest'])
    snapshot = g.status(agent=True)
    assert snapshot['wallet_selection']['state'] == 'switching'
    config = tmp_path / 'agent-config.json'
    config.write_text('{}')
    monkeypatch.setattr(bridge, '_config_path', lambda: config)
    def inspect(wallet):
        return {**readiness.inspect(a.policy, wallet_address=wallet, chain_id=84532,
                                  origin='https://service.example', batch=True), 'network': 'eip155:84532'}
    monkeypatch.setattr(bridge.wallet_setup, 'status', inspect)
    approved_total = inspect(a.wallet)['limits']['lifetime_micro_usd']
    def call(operation, args):
        assert operation == 'wallet_selection_ack'
        assert json.loads(config.read_text())['X402_PAYER_WALLET'] == a.wallet
        return selection.acknowledge(a.policy, **args)
    monkeypatch.setattr(bridge.client, 'call', call)
    for name in ('X402_PAYER_WALLET', 'X402_SPEND_CAP_USD', 'X402_BATCH_ENABLED'):
        monkeypatch.setattr(bridge.app_config, name, None)
    assert bridge._mirror(snapshot)
    assert selection.require_ready(a.policy)['wallet'] == a.wallet
    assert json.loads(config.read_text())['X402_SPEND_CAP_USD'] == approved_total / 1_000_000
    if keep_draft:
        assert g.status()['plan']['state'] == 'draft'
        assert inspect(a.wallet)['limits']['lifetime_micro_usd'] == approved_total
    with pytest.raises(ValueError):
        selection.require_new_payment(a.policy, '0x' + 'ab' * 20)


def test_unacknowledged_switch_has_explicit_retry_without_financial_changes(selected):
    g, a = selected
    first = selection.current(a.policy)
    a.policy._wallet_selection_pending['since'] -= 61
    assert selection.current(a.policy)['state'] == 'sync_failed'
    before = a.policy.db.execute('SELECT scope,amount FROM usage ORDER BY scope').fetchall()
    result = g.retry_selection(first['token'])
    assert result['wallet_selection']['token'] != first['token']
    assert result['wallet_selection']['state'] == 'switching'
    assert a.policy.db.execute('SELECT scope,amount FROM usage ORDER BY scope').fetchall() == before
    with pytest.raises(ValueError):
        selection.acknowledge(a.policy, token=first['token'], wallet_address=a.wallet)
    with pytest.raises(ValueError):
        g.retry_selection(first['token'])


def test_selection_diagnostics_distinguish_wrong_wallet_from_waiting(selected):
    from src.custody.refusal_errors import PolicyRefused
    g, a = selected
    with pytest.raises(PolicyRefused) as waiting:
        selection.require_ready(a.policy, wallet_address=a.wallet)
    assert waiting.value.code == 'CUSTODY_SELECTION_NOT_READY'
    with pytest.raises(PolicyRefused) as wrong:
        selection.require_ready(a.policy, wallet_address='0x' + 'ef' * 20)
    assert wrong.value.code == 'CUSTODY_WALLET_MISMATCH'


def test_human_launch_during_missing_ack_does_not_unlock_payments(guide):
    g, a = guide
    current = selection.current(a.policy)
    with pytest.raises(ValueError):
        selection.require_launch_context(a.policy, token=current['token'], wallet_address=a.wallet)
    with pytest.raises(ValueError):
        selection.require_launch_context(a.policy, token='stale', wallet_address=a.wallet)
    with pytest.raises(ValueError):
        selection.require_launch_context(a.policy, token=current['token'], wallet_address='0x'+'ff'*20)
    with pytest.raises(ValueError):
        selection.require_new_payment(a.policy, a.wallet)


@pytest.mark.parametrize('expires_during_check', [False, True])
def test_authoritative_launch_checks_finances_before_and_after_chain_io(selected, monkeypatch, expires_during_check):
    from src.custody import launch_eligibility
    from src.custody.guided_setup import GuidedSetup
    from tests.unit.test_launch_eligibility import ready
    g, a = selected
    current = selection.current(a.policy)
    selection.acknowledge(a.policy, token=current['token'], wallet_address=a.wallet)
    snapshot = ready()
    snapshot.update(selected_wallet=a.wallet, chain_id=84532)
    snapshot['financial_summary'].update(wallet_address=a.wallet, chain_id=84532)
    monkeypatch.setattr(GuidedSetup, 'status', lambda _: snapshot)
    def verify(*_):
        if expires_during_check:
            snapshot['financial_summary']['accounting_expires_at'] = 0
    check = Mock(side_effect=verify)
    monkeypatch.setattr(launch_eligibility, 'verify_provisional_credit', check)
    if expires_during_check:
        with pytest.raises(ValueError):
            selection.require_launch_context(a.policy, token=current['token'], wallet_address=a.wallet)
    else:
        result = selection.require_launch_context(a.policy, token=current['token'], wallet_address=a.wallet)
        assert result['wallet'] == a.wallet
    check.assert_called_once()
    assert a.policy.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 0


@pytest.mark.parametrize('outcome', ['refreshed', 'unavailable', 'empty', 'inclusion_failure'])
def test_launch_refreshes_then_uses_authoritative_finances(selected, monkeypatch, outcome):
    from src.custody import launch_eligibility
    from src.custody.guided_setup import GuidedSetup
    from tests.unit.test_launch_eligibility import ready
    g, a = selected
    current = selection.current(a.policy)
    selection.acknowledge(a.policy, token=current['token'], wallet_address=a.wallet)
    snapshot = ready()
    snapshot.update(selected_wallet=a.wallet, chain_id=84532)
    snapshot['financial_summary'].update(wallet_address=a.wallet, chain_id=84532, accounting_expires_at=0)
    monkeypatch.setattr(GuidedSetup, 'status', lambda _: snapshot)
    def refresh(*_):
        if outcome == 'unavailable':
            raise OSError('private provider diagnostic')
        snapshot['financial_summary']['accounting_expires_at'] = int(time.time()) + 60
        if outcome == 'empty':
            snapshot['financial_summary']['selected_channel_credit_micro_usd'] = 0
    monkeypatch.setattr(launch_eligibility, 'refresh_for_launch', refresh)
    verify = Mock(side_effect=ValueError('private rpc error') if outcome == 'inclusion_failure' else None)
    monkeypatch.setattr(launch_eligibility, 'verify_provisional_credit', verify)
    if outcome == 'refreshed':
        assert selection.require_launch_context(a.policy, token=current['token'], wallet_address=a.wallet)['wallet'] == a.wallet
    else:
        with pytest.raises(launch_eligibility.LaunchRefused) as error:
            selection.require_launch_context(a.policy, token=current['token'], wallet_address=a.wallet)
        assert error.value.code == {'unavailable':'LAUNCH_ACCOUNTING_UNAVAILABLE', 'empty':'LAUNCH_FINANCIAL_NOT_READY',
                                    'inclusion_failure':'LAUNCH_INCLUSION_UNAVAILABLE'}[outcome]
        assert 'private' not in str(error.value)
    assert a.policy.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 0
