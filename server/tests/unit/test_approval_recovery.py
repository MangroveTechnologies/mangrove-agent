"""Reset custody / retained backend history, using synthetic signed server responses."""
import time
import uuid

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.custody import approval_recovery as recovery, receipt_transport, runtime
from src.custody.policy import canonical, digest
from tests.unit.test_spending_approvals import approvals, propose  # noqa: F401


@pytest.fixture
def conflict(approvals, monkeypatch):
    a = approvals
    key = Ed25519PrivateKey.generate()
    a.policy._base_settings['approval_receipt_public_key'] = key.public_key().public_bytes_raw().hex()
    a.key = key
    a.head = 'a' * 64
    a.mutate = lambda body: body
    a.calls = []

    def post(url, envelope, timeout_seconds):
        a.calls.append((url, envelope))
        if url.endswith('/head'):
            body = dict(version=1, **envelope, revision=a.head, checked_at=int(time.time()))
            body = a.mutate(body)
            body['signature'] = key.sign((recovery.DOMAIN + canonical(body)).encode()).hex()
            return httpx.Response(200, json=body)
        request = envelope['approval']
        state = 'recorded' if request['previous_revision'] == a.head else 'conflict'
        body = dict(approval_id=request['approval_id'], revision=digest(request), status=state,
                    recorded_at='2026-12-07T00:00:00+00:00')
        body['signature'] = key.sign(('Mangrove approval acknowledgment v1\n' + canonical(body)).encode()).hex()
        if state == 'recorded':
            a.head = body['revision']
        return httpx.Response(200 if state == 'recorded' else 409, json=body)
    monkeypatch.setattr(receipt_transport, 'post_json', post)
    request = propose(a)
    a.identifier = request['approval_id']
    assert a.store.approve(a.identifier, request['revision'])['state'] == 'superseded'
    return a


def test_reset_wallet_recovers_ordering_only_then_requires_new_human_approval(conflict):
    a = conflict
    before = a.policy.settings
    usage = a.store._used()
    recovery.recover(a.store, a.identifier)
    assert a.policy.settings == before
    assert a.store._used() == usage
    assert a.store._get(a.identifier)['state'] == 'superseded'
    assert not a.store._active(a.wallet, 84532)
    replacement = propose(a)
    assert replacement['approval_id'] != a.identifier
    assert replacement['request']['previous_revision'] == a.head
    assert a.policy.settings == before
    result = a.store.approve(replacement['approval_id'], replacement['revision'])
    assert result['state'] == 'active'
    assert a.store._used() == usage
    assert a.store.status(a.wallet, 84532)['revision'] == result['revision']
    assert a.store.status(a.wallet, 84532)['total_limit_micro_usd'] == 25_000_000
    assert a.policy.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 0


@pytest.mark.parametrize('field,value', [
    ('wallet_address', '0x'+'ef'*20), ('chain_id', 8453), ('chain_id', True),
    ('service_origin', 'https://wrong.example'), ('challenge', '0'*64),
    ('checked_at', 1), ('checked_at', int(time.time())+1000), ('checked_at', True),
    ('revision', None), ('revision', 'bad'), ('version', True), ('unexpected', 'field'),
])
def test_signed_but_wrong_or_stale_head_cannot_change_permission(conflict, field, value):
    a = conflict
    a.mutate = lambda body: {**body, field: value}
    before = a.policy.settings
    with pytest.raises(ValueError, match='could not be verified'):
        recovery.recover(a.store, a.identifier)
    assert a.policy.settings == before
    assert a.policy.db.execute('SELECT count(*) FROM spending_recovery_heads').fetchone()[0] == 0


def test_wrong_signing_key_and_unavailable_server_fail_closed(conflict, monkeypatch):
    a = conflict
    a.policy._base_settings['approval_receipt_public_key'] = Ed25519PrivateKey.generate().public_key().public_bytes_raw().hex()
    with pytest.raises(ValueError, match='could not be verified'):
        recovery.recover(a.store, a.identifier)
    monkeypatch.setattr(receipt_transport, 'post_json', lambda *a, **kw: httpx.Response(503, json={'secret':'not exposed'}))
    with pytest.raises(ValueError, match='could not be verified'):
        recovery.recover(a.store, a.identifier)
    assert a.store._get(a.identifier)['state'] == 'superseded'


def test_pending_request_prevents_recovery_and_agent_cannot_recover(conflict, monkeypatch):
    a = conflict
    replacement = propose(a)
    with pytest.raises(ValueError, match='pending'):
        recovery.recover(a.store, a.identifier)
    a.store.reject(replacement['approval_id'], replacement['revision'])
    monkeypatch.setattr(runtime, '_active', False)
    with pytest.raises(Exception):
        recovery.recover(a.store, a.identifier)
    assert a.policy.db.execute('SELECT count(*) FROM spending_recovery_heads').fetchone()[0] == 0


def test_head_advancing_again_conflicts_instead_of_overwriting(conflict):
    a = conflict
    recovery.recover(a.store, a.identifier)
    replacement = propose(a)
    a.head = 'b'*64
    assert a.store.approve(replacement['approval_id'], replacement['revision'])['state'] == 'superseded'
    assert not a.store._active(a.wallet, 84532)


def test_policy_change_invalidates_recovery_anchor(conflict):
    a = conflict
    recovery.recover(a.store, a.identifier)
    a.policy._base_settings['new_revision'] = True
    assert a.store.status(a.wallet, 84532)['revision'] == digest(a.policy.approval_base_settings)


def test_recovery_never_erases_committed_usage(conflict):
    a = conflict
    recovery.recover(a.store, a.identifier)
    with pytest.raises(ValueError, match='already authorized'):
        a.store.propose(str(uuid.uuid4()), a.wallet, 84532, 1)
    assert a.store._used() == 7_000_000


@pytest.mark.parametrize('head', [None, 'b' * 64])
def test_first_enrollment_recovers_signed_ordering_without_prior_conflict(approvals, monkeypatch, head):
    a = approvals
    key = a.accounting_key
    before = a.policy.settings
    def post(url, envelope, timeout_seconds):
        assert url.endswith('/head')
        body = dict(version=1, **envelope, revision=head, checked_at=int(time.time()))
        body['signature'] = key.sign((recovery.DOMAIN + canonical(body)).encode()).hex()
        return httpx.Response(200, json=body)
    monkeypatch.setattr(receipt_transport, 'post_json', post)
    result = recovery.recover_for_enrollment(a.store, a.wallet, 84532)
    assert result['revision'] == head
    assert a.policy.settings == before
    assert a.policy.db.execute('SELECT count(*) FROM spending_requests').fetchone()[0] == 0
    request = propose(a)
    assert request['request']['previous_revision'] == (head or digest(a.policy.approval_base_settings))
    assert request['state'] == 'pending'


def test_enrollment_head_failure_never_creates_permission_or_new_request(approvals, monkeypatch):
    a = approvals
    monkeypatch.setattr(receipt_transport, 'post_json', lambda *a, **kw: httpx.Response(503))
    before = a.policy.settings
    with pytest.raises(ValueError, match='history could not be verified'):
        recovery.recover_for_enrollment(a.store, a.wallet, 84532)
    assert a.policy.settings == before
    assert a.policy.db.execute('SELECT count(*) FROM spending_requests').fetchone()[0] == 0
