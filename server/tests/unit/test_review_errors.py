"""Safe review diagnostics across custody, transport, bridge and presentation."""
import os
import socket
import stat
import threading
import uuid
from types import SimpleNamespace

import pytest
from src.custody import client, daemon
from src.custody.approval_ui import review_failure_text
from src.custody.review_errors import REVIEW_FAILURES, ReviewRefused
from src.custody.transport import receive, send
from src.services import batch_payment_service as batch
from src.services import guided_wallet_setup as bridge

from tests.unit import test_guided_custody
from tests.unit.test_guided_custody import deposit, start
from tests.unit.test_spending_approvals import approvals  # noqa: F401

guide = test_guided_custody.guide

@pytest.mark.parametrize('field,value,code', [
    ('wallet_address', '0x' + '99' * 20, 'WALLET'),
    ('chain_id', 8453, 'NETWORK'),
    ('funding_micro_usd', 6_000_000, 'AMOUNT'),
    ('payee', '0x' + '99' * 20, 'RECIPIENT'),
    ('receiver_authorizer', '0x' + '99' * 20, 'AUTHORIZER'),
    ('withdraw_delay_seconds', 172800, 'DELAY'),
])
def test_exact_mismatch_code_without_linking_or_releasing_hold(guide, field, value, code):
    g, a = guide
    plan = start(g, 5_000_000)
    record = deposit(g, a)
    saved = g._load()
    saved['plan']['summary'][field] = value
    g._save(saved)
    before = g.status()['allocation']
    with pytest.raises(ReviewRefused) as error:
        g.report(plan['id'], 'prepared', record['identifier'])
    assert error.value.code == 'DEPOSIT_REVIEW_' + code + '_MISMATCH'
    assert g._load()['plan']['deposit_id'] is None
    assert g.status()['allocation'] == before
    assert a.policy.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 0


def test_missing_review_and_missing_terms_are_distinct(guide):
    g, _ = guide
    plan = start(g, 5_000_000)
    with pytest.raises(ReviewRefused) as error:
        g.report(plan['id'], 'prepared', str(uuid.uuid4()))
    assert error.value.code == 'DEPOSIT_REVIEW_NOT_FOUND'
    record = deposit(*guide)
    saved = g._load()
    del saved['plan']['summary']['receiver_authorizer']
    g._save(saved)
    with pytest.raises(ReviewRefused) as error:
        g.report(plan['id'], 'prepared', record['identifier'])
    assert error.value.code == 'DEPOSIT_REVIEW_TERMS_INVALID'


@pytest.mark.parametrize('allowed,operation,typed', [
    (True, 'guided_setup_report', True),
    (True, 'guided_setup_report', False),
    (False, 'guided_setup_report', True),
    (True, 'sign_batch_payment', True),
])
def test_wire_only_exposes_allowlisted_codes_after_peer_admission(allowed, operation, typed):
    sentinel = 'SYNTHETIC_PRIVATE_EXCEPTION_AND_PAYLOAD'
    calls = []
    def dispatch(request):
        calls.append(request)
        if typed:
            raise ReviewRefused('DEPOSIT_REVIEW_AUTHORIZER_MISMATCH', sentinel)
        raise ValueError(sentinel)
    left, right = socket.socketpair()
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    worker = threading.Thread(target=daemon._handle, args=(right, SimpleNamespace(dispatch=dispatch),
        os.getuid() if allowed else os.getuid()+1, threading.Lock(), slots))
    with left:
        send(left, {'operation': operation, 'arguments': {'private': sentinel}})
        worker.start()
        result = receive(left)
    worker.join(timeout=2)
    assert not worker.is_alive()
    expected = {'ok': False, 'error': 'Custody operation refused'}
    if allowed and typed and operation == 'guided_setup_report':
        expected['code'] = 'DEPOSIT_REVIEW_AUTHORIZER_MISMATCH'
    assert result == expected
    assert sentinel not in str(result)
    assert bool(calls) is allowed


def test_real_report_through_wire_client_bridge_and_display(guide, monkeypatch):
    from src.config import app_config
    g, a = guide
    plan = start(g, 5_000_000)
    record = deposit(g, a, receiverAuthorizer='0x' + '33' * 20)
    left, right = socket.socketpair()
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    broker = SimpleNamespace(dispatch=lambda request: g.report(**request['arguments']))
    worker = threading.Thread(target=daemon._handle, args=(right, broker, os.getuid(), threading.Lock(), slots))
    expected_uid = os.getuid()+1
    monkeypatch.setattr(app_config, 'CUSTODY_SOCKET', '/synthetic/custody.sock')
    monkeypatch.setattr(app_config, 'CUSTODY_UID', expected_uid)
    monkeypatch.setattr(client, 'Path', lambda _: SimpleNamespace(is_absolute=lambda: True, parent='/synthetic',
        lstat=lambda: SimpleNamespace(st_mode=stat.S_IFSOCK, st_uid=expected_uid)))
    monkeypatch.setattr(client, 'check_ancestors', lambda *a, **k: None)
    monkeypatch.setattr(client, 'peer_uid', lambda _: expected_uid)
    # Use the real connected socket and framing, with only connection setup
    # replaced: no installed endpoint or private wallet is accessed.
    class Connected:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            left.close()
        def connect(self, *args):
            pass
        def __getattr__(self, name):
            return getattr(left, name)
    monkeypatch.setattr(client.socket, 'socket', lambda *a, **k: Connected())
    worker.start()
    with pytest.raises(client.CustodyRefused) as error:
        client.call('guided_setup_report', {'plan_id': plan['id'], 'phase': 'prepared', 'deposit_id': record['identifier']})
    worker.join(timeout=2)
    assert not worker.is_alive()
    refusal = error.value
    assert refusal.code == 'DEPOSIT_REVIEW_AUTHORIZER_MISMATCH'
    monkeypatch.setattr(bridge, 'status', lambda: {**g.status(), 'supported': True})
    monkeypatch.setattr(bridge, '_mirror', lambda _: True)
    monkeypatch.setattr(bridge, '_sync_accounting', lambda *args: None)
    monkeypatch.setattr(batch, 'prepare_deposit', lambda **kwargs: {'depositId': record['identifier']})
    monkeypatch.setattr(batch, 'submit_deposit', lambda *_: pytest.fail('Diagnostic must not submit'))
    def relay(operation, args):
        if args.get('phase') == 'prepared':
            raise refusal
        return g.report(**args)
    monkeypatch.setattr(client, 'call', relay)
    bridge._progress_locked()
    saved = g.status()
    assert saved['plan']['id'] == plan['id']
    assert saved['plan']['error_code'] == refusal.code
    assert saved['allocation']['pending_deposit_micro_usd'] == 5_000_000
    assert 'escrow authorization wallet differs' in review_failure_text(saved['plan']['error_code'])
    assert a.policy.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 0
    assert g.retry(plan['id'])['plan']['state'] == 'funding_requested'


@pytest.mark.parametrize('code', [None, 'SYNTHETIC_PRIVATE_PAYLOAD', {'code': 'secret'}, ['secret']])
def test_client_discards_unknown_or_malformed_codes(code):
    assert client.CustodyRefused('generic', code=code).code == 'SIGNING_ERROR'


@pytest.mark.parametrize('failure,expected', [
    (client.CustodyRefused('SYNTHETIC_PRIVATE', code='DEPOSIT_REVIEW_NOT_FOUND'), 'DEPOSIT_REVIEW_NOT_FOUND'),
    (client.CustodyRefused('SYNTHETIC_PRIVATE'), 'DEPOSIT_REVIEW_DELIVERY_REFUSED'),
    (bridge.SigningError('SYNTHETIC_PRIVATE'), 'DEPOSIT_REVIEW_CONNECTION_UNAVAILABLE'),
])
def test_preparation_retains_identity_and_reports_delivery_failure(monkeypatch, failure, expected):
    from src.custody import runtime
    identifier = str(uuid.uuid4())
    prepared = {'state': 'approval_required', 'depositId': identifier, 'approvalRequest': {'synthetic': True}}
    monkeypatch.setattr(batch, '_prepare_deposit', lambda **kwargs: dict(prepared))
    monkeypatch.setattr(client, 'configured', lambda: True)
    monkeypatch.setattr(runtime, 'active', lambda: False)
    def refused(operation, arguments):
        assert operation == 'propose_escrow_review'
        assert arguments['identifier'] == identifier
        raise failure
    monkeypatch.setattr(client, 'call', refused)
    result = batch.prepare_deposit(amount_usdc='5')
    assert result['depositId'] == identifier
    assert result['approvalRequest'] == prepared['approvalRequest']
    assert result['approval_delivery'] == 'pending_delivery'
    assert result['approval_delivery_error'] == expected
    assert 'SYNTHETIC_PRIVATE' not in str(result)


@pytest.mark.parametrize('code', REVIEW_FAILURES)
def test_all_public_reasons_have_readable_display_and_identity_warning(code):
    text = review_failure_text(code)
    assert REVIEW_FAILURES[code] in text
    assert 'Diagnostic: ' + code in text
    assert 'No replacement or new approval' in text
