"""Synthetic durable work and lifecycle tests; no desktop, accounts or network."""
import threading
import time
from types import SimpleNamespace

import pytest

from src.custody import reconciliation
from src.custody.policy import Policy


@pytest.fixture
def state(tmp_path):
    policy = Policy({}, tmp_path)
    yield policy
    policy.db.close()


def add_request(policy, identifier, state='approved_pending_sync', attempts=0, retry_at=0):
    policy.db.execute('INSERT INTO spending_requests VALUES(?,?,?,?,?,NULL,NULL)',
                      (identifier, '{}', 'revision', 'base', state))
    policy.db.execute('INSERT INTO spending_delivery(request_id,attempts,retry_at,error_code) VALUES(?,?,?,?)',
                      (identifier, attempts, retry_at, ''))
    policy.db.commit()


def test_restart_resumes_only_due_previously_approved_receipts(state, monkeypatch, tmp_path):
    add_request(state, 'pending-human', state='pending')
    add_request(state, 'already-active', state='active')
    add_request(state, 'needs-review', attempts=5)
    add_request(state, 'retry-later', retry_at=int(time.time())+3600)
    add_request(state, 'approved-before-desktop-closed')
    lock = threading.Lock()
    calls = []
    class ReceiptDelivery:
        def __init__(self, policy):
            assert policy is state
        def sync_due(self, identifier):
            assert lock.locked()
            calls.append(identifier)
            state.db.execute("UPDATE spending_requests SET state='active' WHERE id=?", (identifier,))
            state.db.commit()
        # No approve/create/import/submit methods exist on the worker's facade.
    monkeypatch.setattr(reconciliation, 'SpendingApprovals', ReceiptDelivery)
    first = reconciliation.Reconciliation({'state_dir': str(tmp_path)}, state, lock)
    first.tick()
    second = reconciliation.Reconciliation({'state_dir': str(tmp_path)}, state, lock)
    second.tick()
    assert calls == ['approved-before-desktop-closed']
    assert not lock.locked()
    assert state.db.execute("SELECT state FROM spending_requests WHERE id='pending-human'").fetchone()[0] == 'pending'


def test_one_audit_delivery_per_tick_and_only_when_enrolled(state, monkeypatch, tmp_path):
    calls = []
    consent = {'id': 'installation'}
    lock = threading.Lock()
    class AuditDelivery:
        def __init__(self, policy, directory):
            assert lock.locked() and policy is state and directory == str(tmp_path)
        def capture_installation(self, value):
            assert value is consent
            calls.append('installation')
        def capture_events(self):
            calls.append('capture')
        def sync_pending(self, limit, *, dispatch_lock):
            assert dispatch_lock is lock and lock.locked()
            calls.append(('sync', limit))
    monkeypatch.setattr(reconciliation, 'AuditSync', AuditDelivery)
    worker = reconciliation.Reconciliation({'state_dir': str(tmp_path), 'installation_consent': consent, 'policy': state._base_settings}, state, lock)
    worker.tick()
    assert calls == []
    state._base_settings['audit_enabled'] = True
    worker.tick()
    assert calls == ['installation', 'capture', ('sync', 1)]


def test_stop_interrupts_idle_wait_and_joins_before_return(state, monkeypatch, tmp_path):
    ticked = threading.Event()
    worker = reconciliation.Reconciliation({'state_dir': str(tmp_path)}, state, threading.Lock(), interval=3600)
    monkeypatch.setattr(worker, 'tick', ticked.set)
    with worker:
        assert ticked.wait(1)
    assert worker.stopping.is_set() and not worker.thread.is_alive()


def test_stop_does_not_wait_for_somebody_elses_dispatch_lock(state, tmp_path):
    lock = threading.Lock()
    lock.acquire()
    worker = reconciliation.Reconciliation({'state_dir': str(tmp_path)}, state, lock)
    try:
        with worker:
            assert worker.thread.is_alive()
        assert not worker.thread.is_alive()
        assert lock.locked()  # worker never releases a lock it did not acquire
    finally:
        lock.release()


def test_stop_waits_for_inflight_delivery_before_releasing_worker(state, monkeypatch, tmp_path):
    add_request(state, 'approved')
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    def sync(identifier):
        assert identifier == 'approved'
        entered.set()
        assert release.wait(2)
    monkeypatch.setattr(reconciliation, 'SpendingApprovals', lambda _: SimpleNamespace(sync_due=sync))
    worker = reconciliation.Reconciliation({'state_dir': str(tmp_path)}, state, threading.Lock())
    worker.__enter__()
    assert entered.wait(1)
    stopper = threading.Thread(target=lambda: (worker.stop(), finished.set()))
    stopper.start()
    assert not finished.wait(0.05)
    release.set()
    assert finished.wait(1)
    stopper.join()
    assert not worker.thread.is_alive()


def test_delivery_errors_do_not_log_private_exception_data_or_approve(state, monkeypatch, tmp_path, caplog):
    add_request(state, 'approved')
    def refuse(_identifier):
        raise ValueError('synthetic-private-marker')
    monkeypatch.setattr(reconciliation, 'SpendingApprovals', lambda _: SimpleNamespace(sync_due=refuse))
    lock = threading.Lock()
    worker = reconciliation.Reconciliation({'state_dir': str(tmp_path)}, state, lock)
    worker.tick()
    assert 'requires inspection' in caplog.text and 'synthetic-private-marker' not in caplog.text
    assert state.db.execute("SELECT state FROM spending_requests WHERE id='approved'").fetchone()[0] == 'approved_pending_sync'
    assert not lock.locked()


def test_daemon_keeps_exclusive_state_lock_until_reconciliation_stops(state, monkeypatch, tmp_path):
    from src.custody import daemon
    add_request(state, 'approved')
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()
    workers = []
    def deliver(_identifier):
        entered.set()
        assert release.wait(2)
    monkeypatch.setattr(reconciliation, 'SpendingApprovals', lambda _: SimpleNamespace(sync_due=deliver))
    def create_worker(*args):
        worker = reconciliation.Reconciliation(*args)
        workers.append(worker)
        return worker
    monkeypatch.setattr(daemon, 'Reconciliation', create_worker)
    monkeypatch.setattr(daemon, 'Broker', lambda _: SimpleNamespace(policy=state))
    monkeypatch.setattr(daemon, '_acquire_state_lock', lambda _: 12345)
    def close_state(descriptor):
        assert descriptor == 12345 and workers[0].stopping.is_set()
        assert not workers[0].thread.is_alive()
        closed.set()
    monkeypatch.setattr(daemon, 'os', SimpleNamespace(close=close_state))
    monkeypatch.setattr(daemon.signal, 'signal', lambda *_: None)
    class Listener:
        def __init__(self, *_):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def bind(self, path):
            from pathlib import Path
            Path(path).touch()
        def listen(self, *_):
            pass
        def accept(self):
            assert entered.wait(1)
            raise SystemExit
    monkeypatch.setattr(daemon, 'socket', SimpleNamespace(socket=Listener, AF_UNIX=1, SOCK_STREAM=1))
    errors = []
    def serve():
        try:
            daemon.serve({'state_dir': str(tmp_path), 'socket_path': str(tmp_path / 'agent.sock'),
                          'agent_uid': 501, 'custody_uid': 502})
        except SystemExit:
            pass
        except Exception as error:
            errors.append(error)
    thread = threading.Thread(target=serve)
    thread.start()
    try:
        assert entered.wait(1)
        assert not closed.wait(0.05)
    finally:
        release.set()
        thread.join(2)
    assert closed.is_set() and not thread.is_alive() and not errors
