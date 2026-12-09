import hashlib
import json
import time
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.custody import receipt_transport
from src.custody.audit_protocol import ACK_DOMAIN, canonical, revision, verify
from src.custody.audit_sync import AuditSync
from src.custody.policy import Policy
from src.custody.spending_approvals import SpendingApprovals

ORIGIN = 'https://approvals.example'


@pytest.fixture
def audit(tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    policy = Policy({'audit_enabled': True, 'approval_receipt_public_key': key.public_key().public_bytes_raw().hex()}, tmp_path)
    monkeypatch.setattr(SpendingApprovals, '_destination', lambda _: (ORIGIN, ORIGIN + '/api/v1/wallet-approvals/receipts'))
    result = AuditSync(policy, tmp_path)
    captured = []
    def post(url, json, timeout_seconds):
        assert url.endswith('/wallet-approvals/events')
        body = verify(json, ORIGIN)
        captured.append(json)
        ack = dict(device_id=body['device_id'], event_id=body['event']['id'], revision=revision(body),
                   status='recorded', recorded_at='2026-12-02T00:00:00+00:00')
        ack['signature'] = key.sign((ACK_DOMAIN + canonical(ack)).encode()).hex()
        return httpx.Response(200, json=ack, request=httpx.Request('POST', url))
    monkeypatch.setattr(receipt_transport, 'post_json', post)
    yield result, captured
    policy.db.close()


def event():
    return dict(id=str(uuid4()), action_id=str(uuid4()), at=int(time.time()), action='wallet_backup', outcome='confirmed',
                details={'address': '0x' + '11' * 20})


def test_disabled_audit_does_not_create_identity_or_outbound_call(audit):
    store, captured = audit
    store.enabled = False
    assert store.enqueue(event()) is False
    assert store.sync_pending()['enabled'] is False
    assert not (store.state_dir / 'audit-device.key').exists()
    assert not captured


def test_exact_retry_uses_durable_identity_and_event_without_double_delivery(audit):
    store, captured = audit
    value = event()
    assert store.enqueue(value)
    assert not store.enqueue(value)
    identity = (store.state_dir / 'audit-device.key').read_bytes()
    assert len(identity) == 32
    assert (store.state_dir / 'audit-device.key').stat().st_mode & 0o777 == 0o600
    assert store.sync_pending()['counts'] == {'synced': 1}
    assert store.sync_pending()['counts'] == {'synced': 1}
    assert len(captured) == 1
    assert captured[0]['device_id'] == hashlib.sha256(Ed25519PrivateKey.from_private_bytes(identity).public_key().public_bytes_raw()).hexdigest()
    changed = {**value, 'outcome': 'display_approved'}
    with pytest.raises(ValueError, match='different terms'):
        store.enqueue(changed)


def test_unsigned_ack_never_marks_synced_and_bounded_retries_need_review(audit, monkeypatch):
    store, _ = audit
    store.enqueue(event())
    monkeypatch.setattr(receipt_transport, 'post_json', lambda url, _envelope, **kw: httpx.Response(200, json={'status': 'recorded'}, request=httpx.Request('POST', url)))
    for _ in range(5):
        store.db.execute('UPDATE custody_audit_outbox SET retry_at=0')
        store.db.commit()
        store.sync_pending(limit=1)
    assert store.status()['counts'] == {'needs_review': 1}
    assert store.db.execute('SELECT attempts,error_code FROM custody_audit_outbox').fetchone() == (5, 'invalid_acknowledgment')
    assert store.retry()['counts'] == {'pending': 1}


def test_capture_skips_malformed_public_row_but_records_later_event(audit):
    store, captured = audit
    store.db.execute('CREATE TABLE human_action_events(id TEXT PRIMARY KEY,action_id TEXT,at INTEGER,action TEXT,outcome TEXT,public_details TEXT)')
    valid = event()
    for details in [{'secret': 'do-not-export'}, valid['details']]:
        store.db.execute('INSERT INTO human_action_events VALUES(?,?,?,?,?,?)',
                         (str(uuid4()), valid['action_id'], valid['at'], valid['action'], valid['outcome'], json.dumps(details)))
    store.db.commit()
    assert store.capture_events() == 1
    assert store.sync_pending()['counts'] == {'needs_review': 1, 'synced': 1}
    assert 'do-not-export' not in canonical(captured)


def test_non_custody_role_cannot_access_audit_identity(audit, monkeypatch):
    store, _ = audit
    from src.custody import runtime
    from src.shared.errors import SigningError
    monkeypatch.setattr(runtime, '_active', False)
    with pytest.raises(SigningError):
        store.enqueue(event())


def test_installation_capture_is_explicit_idempotent_and_completed_only_on_capture(audit):
    store, _ = audit
    consent = {'id': str(uuid4()), 'at': int(time.time()) - 100, 'platform': 'darwin', 'consent_version': 1}
    store.capture_installation(consent)
    rows = store.db.execute('SELECT action_id,at,outcome FROM human_action_events ORDER BY rowid').fetchall()
    assert len(rows) == 2
    assert rows[0] == (consent['id'], consent['at'], 'approved')
    assert rows[1][0] == consent['id'] and rows[1][1] > consent['at'] and rows[1][2] == 'completed'
    store.capture_installation(consent)
    assert store.db.execute('SELECT action_id,at,outcome FROM human_action_events ORDER BY rowid').fetchall() == rows
    assert store.sync_pending()['counts'] == {'synced': 2}


def test_local_audit_helper_refuses_secret_fields_before_writing(audit):
    store, _ = audit
    from src.custody.audit_sync import record_local_event
    with pytest.raises(ValueError):
        record_local_event(store.policy, str(uuid4()), 'wallet_backup', 'confirmed', {'address': '0x' + '11' * 20, 'secret': 'never-stored'})
    assert not store.db.execute("SELECT 1 FROM sqlite_master WHERE name='human_action_events'").fetchone()


def test_corrupted_outbox_never_sends_unknown_secret_field(audit):
    store, captured = audit
    value = event()
    store.enqueue(value)
    raw = json.loads(store.db.execute('SELECT envelope FROM custody_audit_outbox').fetchone()[0])
    raw['event']['details']['secret'] = 'never-send'
    store.db.execute('UPDATE custody_audit_outbox SET envelope=?', (canonical(raw),))
    store.db.commit()
    result = store.sync_pending()
    assert result['counts'] == {'needs_review': 1}
    assert result['issues'][0]['error_code'] == 'invalid_local_event'
    assert captured == []


@pytest.mark.parametrize('failure', [False, True])
def test_network_delivery_releases_dispatch_lock_and_reacquires_for_record(audit, monkeypatch, failure):
    import threading
    store, captured = audit
    store.enqueue(event())
    lock = threading.Lock()
    original = receipt_transport.post_json
    def delayed(url, envelope, **kwargs):
        assert lock.acquire(timeout=0.1), 'Network delivery must not hold the custody lock'
        try:
            if failure:
                raise httpx.ConnectError('synthetic network failure')
            return original(url, envelope, **kwargs)
        finally:
            lock.release()
    monkeypatch.setattr(receipt_transport, 'post_json', delayed)
    with lock:
        result = store.sync_pending(limit=1, dispatch_lock=lock)
        assert lock.locked()
    assert result['counts'] == ({'pending': 1} if failure else {'synced': 1})


def test_outbox_change_during_network_wait_is_not_overwritten(audit, monkeypatch):
    import threading
    store, _ = audit
    store.enqueue(event())
    lock = threading.Lock()
    original = receipt_transport.post_json
    def concurrent_change(url, envelope, **kwargs):
        with lock:
            store.db.execute("UPDATE custody_audit_outbox SET state='needs_review',error_code='conflict'")
            store.db.commit()
        return original(url, envelope, **kwargs)
    monkeypatch.setattr(receipt_transport, 'post_json', concurrent_change)
    with lock:
        store.sync_pending(limit=1, dispatch_lock=lock)
    assert store.status()['counts'] == {'needs_review': 1}
    assert store.status()['issues'][0]['error_code'] == 'conflict'


def test_human_audit_poll_only_reads_status(audit, monkeypatch):
    from src.custody.human_channel import HumanBroker
    from types import SimpleNamespace
    store, captured = audit
    store.enqueue(event())
    broker = object.__new__(HumanBroker)
    broker.broker = SimpleNamespace(settings={})
    monkeypatch.setattr(broker, '_audit', lambda: store)
    assert broker.audit_poll()['counts'] == {'pending': 1}
    assert captured == []


def test_exhausted_delivery_recovers_exact_event_after_explicit_retry(audit, monkeypatch):
    store, captured = audit
    value = event()
    store.enqueue(value)
    original = store.db.execute('SELECT event_id,envelope FROM custody_audit_outbox').fetchone()
    healthy = receipt_transport.post_json
    def unavailable(*args, **kwargs):
        raise httpx.ConnectError('synthetic outage')
    monkeypatch.setattr(receipt_transport, 'post_json', unavailable)
    for _ in range(5):
        store.db.execute('UPDATE custody_audit_outbox SET retry_at=0')
        store.db.commit()
        store.sync_pending()
    assert store.status()['retryable'] == 1
    assert store.status()['counts'] == {'needs_review': 1}
    monkeypatch.setattr(receipt_transport, 'post_json', healthy)
    store.sync_pending()
    assert not captured
    store.retry()
    store.sync_pending()
    assert store.status()['counts'] == {'synced': 1}
    assert store.db.execute('SELECT event_id,envelope FROM custody_audit_outbox').fetchone() == original
    store.retry()
    store.sync_pending()
    assert len(captured) == 1


@pytest.mark.parametrize('error', ['conflict', 'invalid_local_event', 'capture_failed', 'configuration_changed'])
def test_retry_never_changes_invalid_or_conflicting_records(audit, error):
    store, _ = audit
    store.enqueue(event())
    store.db.execute("UPDATE custody_audit_outbox SET state='needs_review',error_code=?", (error,))
    store.db.commit()
    before = store.db.execute('SELECT * FROM custody_audit_outbox').fetchall()
    assert store.retry()['retryable'] == 0
    assert store.db.execute('SELECT * FROM custody_audit_outbox').fetchall() == before
