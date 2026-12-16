"""Durable expiry scheduling with synthetic records; no network or signatures."""
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest
from src.services import deposit_expiry_recovery as recovery


@pytest.fixture
def saved(monkeypatch, tmp_path):
    path = tmp_path / 'recovery.db'
    db = sqlite3.connect(path)
    db.execute('CREATE TABLE x402_batch_deposits(id TEXT PRIMARY KEY,request BLOB,state TEXT)')
    migration = Path(__file__).parents[2] / 'src/shared/db/migrations/027_deposit_expiry_recovery.sql'
    db.executescript(migration.read_text())
    db.execute('INSERT INTO x402_batch_deposits VALUES(?,?,?)',
               ('original', json.dumps({'approval': {'arguments': {'message': {'validBefore': 1000}}}}), 'submitted'))
    db.commit()
    db.close()
    @contextmanager
    def transaction():
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()
    monkeypatch.setattr(recovery.spend_service, '_budget_transaction', transaction)
    monkeypatch.setattr(recovery.payment_operations, 'unseal', json.loads)
    expire = Mock(return_value={'state': 'expired'})
    monkeypatch.setattr(recovery.batch, 'expire_deposit', expire)
    monkeypatch.setattr(recovery.batch, 'submit_deposit', Mock(side_effect=AssertionError('Must not submit')))
    monkeypatch.setattr(recovery.batch, 'prepare_deposit', Mock(side_effect=AssertionError('Must not prepare')))
    return {'id': 'plan', 'deposit_id': 'original'}, expire, Mock(), transaction


def test_no_rpc_before_deadline_then_single_recovery(saved):
    plan, expire, report, _ = saved
    for now in (1, 999, 1000, 1014):
        recovery.recover(plan, report, now=now)
    expire.assert_not_called()
    recovery.recover(plan, report, now=1015)
    expire.assert_called_once_with('original')
    report.assert_called_once_with(plan, 'expired', deposit_id='original')


def test_finality_delay_has_durable_backoff_and_keeps_identity(saved):
    plan, expire, report, transaction = saved
    expire.side_effect = ValueError('not finalized')
    recovery.recover(plan, report, now=1015)
    # Each call opens a new SQLite connection, as after a process restart.
    for now in range(1016, 1075):
        recovery.recover(plan, report, now=now)
    assert expire.call_count == 1
    recovery.recover(plan, report, now=1075)
    assert expire.call_count == 2
    with transaction() as conn:
        job = conn.execute('SELECT * FROM x402_deposit_expiry_recovery').fetchone()
        assert job['next_check'] == 1195
        assert conn.execute('SELECT state FROM x402_batch_deposits').fetchone()[0] == 'submitted'
    report.assert_not_called()


def test_custody_failure_retries_local_expired_record(saved):
    plan, expire, report, transaction = saved
    report.side_effect = OSError('custody offline')
    recovery.recover(plan, report, now=1015)
    with transaction() as conn:
        conn.execute("UPDATE x402_batch_deposits SET state='expired'")
    report.side_effect = None
    recovery.recover(plan, report, now=1075)
    assert report.call_count == 2
    assert expire.call_count == 2


@pytest.mark.parametrize('state', ['confirmed', 'cancelled'])
def test_terminal_or_unsigned_record_not_recovered(saved, state):
    plan, expire, report, transaction = saved
    with transaction() as conn:
        conn.execute('UPDATE x402_batch_deposits SET state=?', (state,))
    recovery.recover(plan, report, now=2000)
    expire.assert_not_called()
    report.assert_not_called()


def test_backoff_capped_at_fifteen_minutes(saved):
    plan, expire, report, transaction = saved
    expire.side_effect = ValueError('uncertain')
    now = 1015
    for expected in (60, 120, 240, 480, 900, 900):
        recovery.recover(plan, report, now=now)
        with transaction() as conn:
            next_check = conn.execute('SELECT next_check FROM x402_deposit_expiry_recovery').fetchone()[0]
        assert next_check == now + expected
        now = next_check
    report.assert_not_called()


def test_missing_local_signature_still_requires_finalized_expiry_proof(saved):
    plan, expire, report, transaction = saved
    with transaction() as conn:
        conn.execute("UPDATE x402_batch_deposits SET state='approval_required'")
    expire.side_effect = ValueError('nonce outcome uncertain')
    recovery.recover(plan, report, now=2000)
    expire.assert_called_once_with('original')
    report.assert_not_called()
    with transaction() as conn:
        assert conn.execute('SELECT state FROM x402_batch_deposits').fetchone()[0] == 'approval_required'
