"""Real SQLite operation ownership and worker recovery; no live chain calls."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from src.config import app_config
from src.services import payment_operations as operations
from src.services import payment_reconciliation_worker as worker
from src.services import spend_service
from src.shared.db import sqlite
from src.shared.errors import ValidationError, X402PaymentUncertain

from . import test_x402_uncertainty as evidence_fixtures
from .test_x402_uncertainty import NETWORK, RPC, TX, reserve

database = evidence_fixtures.database


@pytest.fixture(autouse=True)
def local_journal_key(tmp_path, monkeypatch):
    """Own real disposable encryption material instead of another test's cache."""
    from src.shared.crypto import fernet

    monkeypatch.setattr(app_config, 'MASTER_KEY_PATH', str(tmp_path / 'master.key'))
    monkeypatch.setattr(fernet, '_read_keychain', lambda: None)
    fernet.reset_master_key_cache()
    fernet.get_master_key()
    yield
    fernet.reset_master_key_cache()


@pytest.mark.asyncio
@pytest.mark.parametrize('url', ['https://payments.test/a', 'http://localhost/a', 'http://127.0.0.1/a', 'http://[::1]/a'])
async def test_async_operation_keeps_local_development_and_strips_caller_recovery_token(monkeypatch, url):
    from src.services import x402_payer
    monkeypatch.setattr(x402_payer, 'resolve_payer_wallet', lambda _: 'synthetic-payer')
    monkeypatch.setattr(x402_payer, 'get_network', lambda: NETWORK)
    monkeypatch.setattr(operations, 'begin', lambda *a: ({'id': 'synthetic-operation'}, True))
    monkeypatch.setattr(operations, 'reservation_ids', lambda _: [])
    monkeypatch.setattr(operations, 'abandon_unsigned', lambda _: None)
    received = []

    @operations.tracked_payment
    async def request(url, headers=None, timeout=30):
        received.append(headers)
        return x402_payer.PaymentResult(status_code=200, body={}, paid=False)

    await request(url, headers={'X-Payment-Recovery-Token': 'SYNTHETIC_SECRET', 'Accept': 'application/json'})
    assert received == [{'accept': 'application/json'}]


def test_concurrent_duplicate_claim_has_single_owner(database):
    with ThreadPoolExecutor(max_workers=8) as pool:
        claims = list(pool.map(lambda _: operations.begin('same-request'), range(8)))
    assert sum(created for _, created in claims) == 1
    assert len({row['id'] for row, _ in claims}) == 1
    sqlite.reset_connection()
    row, created = operations.begin('same-request')
    assert not created and row['id'] == claims[0][0]['id']


def test_operation_can_reserve_only_once_but_other_operation_can_pay(database):
    first, _ = operations.begin('one')
    reserve(operation_id=first['id'])
    with pytest.raises(X402PaymentUncertain):
        reserve(operation_id=first['id'])
    other, _ = operations.begin('two')
    reserve(operation_id=other['id'])
    assert spend_service.get_status()['spent_usd'] == .002
    assert len(spend_service.get_status()['pending_operations']) == 2


def test_identity_conflict_fails_before_new_signature(database):
    row, _ = operations.begin('one')
    with pytest.raises(ValidationError):
        operations.begin('different', row['id'])
    assert spend_service.list_payments() == []


def test_unsigned_failure_can_be_retried_without_reserving_money(database):
    row, _ = operations.begin('one')
    operations.abandon_unsigned(row['id'])
    _, created = operations.begin('one', row['id'])
    assert created


def test_worker_releases_proven_nonpayment_and_restores_existing_budget(database, monkeypatch):
    monkeypatch.setattr(app_config, 'X402_SPEND_CAP_USD', .001)
    row, _ = operations.begin('one')
    rid = reserve(operation_id=row['id'])
    assert spend_service.get_status()['exhausted']
    assert worker.run_once(urls={NETWORK: 'synthetic'}, rpc_factory=lambda _: RPC(), now=1000) == 1
    assert spend_service.get_status()['spent_usd'] == 0
    assert spend_service.get_status()['cap_usd'] == .001
    assert not spend_service.get_status()['exhausted']
    assert sqlite.get_connection().execute('SELECT state FROM x402_payments WHERE id = ?', (rid,)).fetchone()[0] == 'released'
    assert worker.run_once(urls={NETWORK: 'synthetic'}, rpc_factory=lambda _: pytest.fail('already resolved'), now=2000) == 0
    assert operations.proven_unpaid(row['id'])


def test_replacement_requires_finalized_evidence(database):
    row, _ = operations.begin('replacement')
    assert not operations.proven_unpaid(row['id'])
    rid = reserve(operation_id=row['id'])
    assert not operations.proven_unpaid(row['id'])
    conn = sqlite.get_connection()
    conn.execute("UPDATE x402_operations SET state='unsigned_failed' WHERE id=?", (row['id'],))
    conn.execute("UPDATE x402_payments SET state='released', release_reason='expired_unused_at_finalized_block' WHERE id=?", (rid,))
    conn.commit()
    assert not operations.proven_unpaid(row['id'])


def test_legacy_released_payment_reports_missing_proof_without_new_attempt(database):
    row, _ = operations.begin('legacy')
    rid = reserve(operation_id=row['id'])
    worker.run_once(urls={NETWORK: 'synthetic'}, rpc_factory=lambda _: RPC(), now=1000)
    with pytest.raises(X402PaymentUncertain) as caught:
        operations.begin('legacy', row['id'])
    result = caught.value.to_dict()
    assert result['payment_state'] == 'released'
    assert result['upstream_error'] == 'legacy_recovery_proof_missing'
    assert result['retry_payment'] is False
    assert result['reservation_ids'] == [rid]
    assert 'remains reserved' not in result['message']
    conn = sqlite.get_connection()
    assert conn.execute('SELECT count(*) FROM x402_operations').fetchone()[0] == 1
    assert conn.execute('SELECT state FROM x402_payments WHERE id=?', (rid,)).fetchone()[0] == 'released'


def test_unsigned_attempt_without_payment_is_not_a_replacement(database):
    row, _ = operations.begin('unsigned')
    operations.abandon_unsigned(row['id'])
    assert not operations.proven_unpaid(row['id'])
    assert not operations.proven_unpaid('missing')


def test_settled_payment_never_allows_replacement(database):
    row, _ = operations.begin('settled')
    rid = reserve(operation_id=row['id'])
    conn = sqlite.get_connection()
    conn.execute("UPDATE x402_payments SET state='settled', transaction_hash=? WHERE id=?", (TX, rid))
    conn.execute("UPDATE x402_operations SET state='unsigned_failed' WHERE id=?", (row['id'],))
    conn.commit()
    assert not operations.proven_unpaid(row['id'])
    assert operations.recovery_headers(row['id']) == {'X-Payment-Recovery-Transaction': TX}


def test_uncertain_payment_has_no_transaction_recovery_hint(database):
    row, _ = operations.begin('uncertain')
    reserve(operation_id=row['id'])
    assert operations.recovery_headers(row['id']) == {}


def test_shared_replacement_requires_server_and_chain_evidence(database):
    row, _ = operations.begin('stable-command')
    original_headers = operations.identity_headers(row['id'])
    reserve(operation_id=row['id'])
    operations.record_replacement_permission(row['id'], True)
    assert operations.begin('stable-command', row['id'])[0]['id'] == row['id']
    worker.run_once(urls={NETWORK: 'synthetic'}, rpc_factory=lambda _: RPC(), now=1000)
    replacement, created = operations.begin('stable-command', row['id'])
    assert created and replacement['id'] != row['id']
    assert operations.identity_headers(replacement['id']) == original_headers
    sqlite.reset_connection()
    repeated, created = operations.begin('stable-command', row['id'])
    assert not created and repeated['id'] == replacement['id']


def test_chain_expiry_alone_does_not_replace_explicit_request(database):
    row, _ = operations.begin('stable-command')
    operations.save_headers(row['id'], {'idempotency': 'v1', 'headers': {}})
    reserve(operation_id=row['id'])
    worker.run_once(urls={NETWORK: 'synthetic'}, rpc_factory=lambda _: RPC(), now=1000)
    repeated, created = operations.begin('stable-command', row['id'])
    assert not created and repeated['id'] == row['id']


def test_worker_unknown_retains_amount_and_backoff_survives_restart(database):
    rid = reserve()
    def fail(*args):
        raise TimeoutError('SYNTHETIC_SECRET')
    worker.run_once(urls={NETWORK: 'synthetic'}, rpc_factory=lambda _: fail, now=1000)
    sqlite.reset_connection()
    job = sqlite.get_connection().execute('SELECT * FROM x402_reconciliation_jobs WHERE reservation_id = ?', (rid,)).fetchone()
    assert job['attempts'] == 1 and job['next_check'] > 1000
    assert job['outcome'] == 'inspection_unavailable'
    assert worker.run_once(urls={NETWORK: 'synthetic'}, rpc_factory=lambda _: pytest.fail('backoff'), now=1001) == 0
    assert spend_service.get_status()['spent_usd'] == .001
    reserve()
    assert spend_service.get_status()['spent_usd'] == .002


def test_worker_discovers_transaction_then_checks_exact_receipt(database):
    reserve()
    rpc = RPC(used=1)
    def dispatch(method, params):
        if method == 'eth_getLogs':
            assert params[0]['topics'][2].startswith('0x')
            return [{'transactionHash': TX, 'removed': False}]
        return rpc(method, params)
    worker.run_once(urls={NETWORK: 'synthetic'}, rpc_factory=lambda _: dispatch, now=1000)
    assert spend_service.list_payments()[0]['state'] == 'settled'
    assert spend_service.get_status()['spent_usd'] == .001


def test_worker_never_uses_unconfigured_public_rpc(database, monkeypatch):
    reserve()
    monkeypatch.setattr(app_config, 'X402_RECONCILIATION_RPC_URLS', None)
    assert worker.run_once(rpc_factory=lambda _: pytest.fail('unexpected RPC')) == 0


def test_worker_durable_lease_prevents_concurrent_inspections(database):
    reserve()
    def factory(_):
        assert worker.run_once(urls={NETWORK: 'synthetic'}, rpc_factory=lambda _: pytest.fail('duplicate'), now=1001) == 0
        return RPC()
    worker.run_once(urls={NETWORK: 'synthetic'}, rpc_factory=factory, now=1000)


def test_normal_retry_reconciles_expired_unused_before_new_attempt(database, monkeypatch):
    first, _ = operations.begin('same-request')
    rid = reserve(operation_id=first['id'])
    monkeypatch.setattr(worker, 'configured_urls', lambda: {NETWORK: 'synthetic'})
    run = worker.run_once
    monkeypatch.setattr(worker, 'run_once', lambda **kwargs: run(rpc_factory=lambda _: RPC(), **kwargs))
    retried, created = operations.begin('same-request')
    assert created and retried['id'] != first['id']
    assert sqlite.get_connection().execute('SELECT state FROM x402_payments WHERE id=?', (rid,)).fetchone()[0] == 'released'
    assert sqlite.get_connection().execute('SELECT state FROM x402_operations WHERE id=?', (first['id'],)).fetchone()[0] == 'unsigned_failed'
    assert spend_service.get_status()['spent_usd'] == 0
    assert len(spend_service.list_payments()) == 1


def test_recovery_does_not_sign_replacement_for_ambiguous_payment(database, monkeypatch):
    first, _ = operations.begin('same-request')
    reserve(operation_id=first['id'])
    monkeypatch.setattr(worker, 'configured_urls', lambda: {NETWORK: 'synthetic'})
    run = worker.run_once
    def unavailable(*args):
        raise TimeoutError('SECRET')
    monkeypatch.setattr(worker, 'run_once', lambda **kwargs: run(rpc_factory=lambda _: unavailable, **kwargs))
    recovered, created = operations.begin('same-request')
    assert not created and recovered['id'] == first['id']
    assert spend_service.get_status()['spent_usd'] == .001
    assert len(spend_service.list_payments()) == 1


def test_different_request_does_not_wait_for_old_recovery(database, monkeypatch):
    first, _ = operations.begin('first-tool')
    reserve(operation_id=first['id'])
    monkeypatch.setattr(worker, 'configured_urls', lambda: {NETWORK: 'synthetic'})
    monkeypatch.setattr(worker, 'run_once', lambda **kwargs: pytest.fail('Unrelated request waited for recovery'))
    other, created = operations.begin('other-tool')
    assert created and other['id'] != first['id']
    reserve(operation_id=other['id'])
    assert spend_service.get_status()['spent_usd'] == .002


def test_targeted_recovery_does_not_process_another_operation(database):
    first, _ = operations.begin('first')
    second, _ = operations.begin('second')
    rid = reserve(operation_id=first['id'])
    other = reserve(operation_id=second['id'])
    assert worker.run_once(urls={NETWORK: 'synthetic'}, rpc_factory=lambda _: RPC(), operation_id=first['id']) == 1
    rows = {r['id']: r['state'] for r in sqlite.get_connection().execute('SELECT id,state FROM x402_payments')}
    assert rows[rid] == 'released' and rows[other] == 'authorized'


def test_rpc_inspection_has_total_deadline(monkeypatch):
    rpc = worker.ReadOnlyRPC('https://rpc.test')
    try:
        monkeypatch.setattr(worker.time, 'monotonic', lambda: rpc.deadline + 1)
        with pytest.raises(TimeoutError):
            rpc('eth_chainId', [])
    finally:
        rpc.close()


def test_confirmed_settlement_keeps_original_operation_for_result_recovery(database, monkeypatch):
    first, _ = operations.begin('same-request')
    rid = reserve(operation_id=first['id'])
    with spend_service._budget_transaction() as conn:
        conn.execute('UPDATE x402_payments SET transaction_hash=? WHERE id=?', (TX, rid))
    monkeypatch.setattr(worker, 'configured_urls', lambda: {NETWORK: 'synthetic'})
    run = worker.run_once
    monkeypatch.setattr(worker, 'run_once', lambda **kwargs: run(rpc_factory=lambda _: RPC(used=1), **kwargs))
    recovered, created = operations.begin('same-request')
    assert not created and recovered['id'] == first['id']
    assert sqlite.get_connection().execute('SELECT state FROM x402_payments WHERE id=?', (rid,)).fetchone()[0] == 'settled'
    assert spend_service.get_status()['spent_usd'] == .001


def test_concurrent_retries_after_proven_nonpayment_have_one_new_owner(database, monkeypatch):
    first, _ = operations.begin('same-request')
    reserve(operation_id=first['id'])
    monkeypatch.setattr(worker, 'configured_urls', lambda: {NETWORK: 'synthetic'})
    run = worker.run_once
    monkeypatch.setattr(worker, 'run_once', lambda **kwargs: run(rpc_factory=lambda _: RPC(), **kwargs))
    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(pool.map(lambda _: operations.begin('same-request'), range(4)))
    assert sum(created for _, created in claims) == 1
    new = [row['id'] for row, created in claims if created]
    assert new[0] != first['id']
    assert len(spend_service.list_payments()) == 1


def test_fresh_identity_does_not_inherit_identical_pending_request(database, monkeypatch):
    import uuid
    first, _ = operations.begin('identical', str(uuid.uuid4()))
    original = reserve(operation_id=first['id'])
    monkeypatch.setattr(worker, 'configured_urls', lambda: {NETWORK: 'synthetic'})
    monkeypatch.setattr(worker, 'run_once', lambda **kwargs: pytest.fail('Fresh request waited for old recovery'))
    second, created = operations.begin('identical', str(uuid.uuid4()))
    assert created and second['id'] != first['id']
    reserve(operation_id=second['id'])
    status = spend_service.get_status()
    assert status['reserved_usd'] == .002
    assert status['settled_usd'] == 0
    assert sqlite.get_connection().execute('SELECT state FROM x402_payments WHERE id=?', (original,)).fetchone()[0] == 'authorized'


def test_same_explicit_identity_still_has_one_owner_under_concurrency(database):
    import uuid
    oid = str(uuid.uuid4())
    with ThreadPoolExecutor(max_workers=8) as pool:
        claims = list(pool.map(lambda _: operations.begin('same-request', oid), range(8)))
    assert sum(created for _, created in claims) == 1
    assert {row['id'] for row, _ in claims} == {oid}


def test_recovery_selects_original_when_identical_new_request_exists(database, monkeypatch):
    import uuid
    first, _ = operations.begin('identical', str(uuid.uuid4()))
    original = reserve(operation_id=first['id'])
    second, _ = operations.begin('identical', str(uuid.uuid4()))
    reserve(operation_id=second['id'])
    monkeypatch.setattr(worker, 'configured_urls', lambda: {})
    recovered, created = operations.begin('identical', first['id'])
    assert not created and recovered['id'] == first['id']
    assert operations.reservation_ids(first['id']) == [original]


def test_expired_unused_release_does_not_remove_history_or_other_reservation(database):
    import uuid
    first, _ = operations.begin('identical', str(uuid.uuid4()))
    rid = reserve(operation_id=first['id'])
    second, _ = operations.begin('identical', str(uuid.uuid4()))
    reserve(operation_id=second['id'])
    assert worker.run_once(urls={NETWORK: 'synthetic'}, rpc_factory=lambda _: RPC(), operation_id=first['id']) == 1
    status = spend_service.get_status()
    assert status['reserved_usd'] == .001
    assert status['settled_usd'] == 0
    assert len(spend_service.list_payments()) == 2
    assert sqlite.get_connection().execute('SELECT state FROM x402_payments WHERE id=?', (rid,)).fetchone()[0] == 'released'


def test_operation_index_upgrade_preserves_existing_reservation(database):
    import uuid
    from pathlib import Path
    first, _ = operations.begin('identical', str(uuid.uuid4()))
    rid = reserve(operation_id=first['id'])
    conn = sqlite.get_connection()
    conn.executescript("DROP INDEX idx_x402_active_operation; CREATE UNIQUE INDEX idx_x402_active_operation "
                       "ON x402_operations(fingerprint) WHERE state = 'pending';")
    migration = Path(operations.__file__).parents[1] / 'shared/db/migrations/015_independent_payment_operations.sql'
    conn.executescript(migration.read_text())
    second, created = operations.begin('identical', str(uuid.uuid4()))
    assert created and second['id'] != first['id']
    row = conn.execute('SELECT state,operation_id FROM x402_payments WHERE id=?', (rid,)).fetchone()
    assert row['state'] == 'authorized' and row['operation_id'] == first['id']


def test_uncertain_diagnostics_survive_restart_without_authorizing_again(database):
    import httpx
    from src.services.x402_payer import unconfirmed_response_error

    operation, _ = operations.begin('unknown-503')
    rid = spend_service.reserve(value=5000, wallet_address='synthetic-payer', payee='synthetic-payee',
                                network=NETWORK, operation_id=operation['id'])
    error = unconfirmed_response_error(httpx.Response(503, json={'error': 'new-code', 'reason': 'SYNTHETIC_SECRET'}), [rid])
    error.operation_id = operation['id']
    operations.record_uncertainty(error)
    sqlite.reset_connection()
    recovered, created = operations.begin('unknown-503', operation['id'])
    assert not created and recovered['id'] == operation['id']
    duplicate = X402PaymentUncertain(operation_id=operation['id'], reservation_ids=[rid])
    operations.record_uncertainty(duplicate)
    assert duplicate.to_dict()['upstream_status'] == 503
    assert duplicate.to_dict()['upstream_error_status'] == 'redacted'
    row = operations.pending_status()[0]
    assert row['diagnostics']['upstream_reason_status'] == 'redacted'
    assert row['uncertain_reserved_micro_usd'] == 5000
    assert row['charged_micro_usd'] == 0
    assert row['payment_scheme'] == 'exact'
    assert row['channel_id'] is None
    assert row['recovery_action'] == 'recover_original_operation'
    status = spend_service.get_status()
    assert status['uncertain_reserved_usd'] == .005
    assert status['settled_usd'] == 0
    assert status['payment_count'] == 1
    assert spend_service.list_payments()[0]['operation_id'] == operation['id']
    assert 'SYNTHETIC_SECRET' not in str(row)
    assert 'SYNTHETIC_SECRET' not in sqlite.get_connection().execute(
        'SELECT metadata FROM x402_operation_diagnostics').fetchone()[0]


@pytest.mark.parametrize('metadata', ['not-json', '[]', '{"upstream_error":"SYNTHETIC_SECRET","upstream_reason_status":[]}',
                                     '{"upstream_error":"SYNTHETIC_SECRET","correlation_id":"SYNTHETIC_SECRET"}'])
def test_persisted_diagnostics_are_revalidated(database, metadata):
    operation, _ = operations.begin('malformed-diagnostics')
    with spend_service._budget_transaction() as conn:
        conn.execute('INSERT INTO x402_operation_diagnostics VALUES(?,?,?)', (operation['id'], metadata, 'now'))
    result = operations.pending_status()[0]
    assert 'SYNTHETIC_SECRET' not in str(result)
    assert result['diagnostics']['upstream_error'] is None
    assert result['diagnostics']['correlation_id'] is None


def test_concurrent_diagnostics_cannot_reopen_completed_operation(database):
    operation, _ = operations.begin('concurrent-diagnostics')
    def record(_):
        operations.record_uncertainty(X402PaymentUncertain(operation_id=operation['id'], upstream_status=503,
                                                          upstream_error='batch_admission_paused'))
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(record, range(8)))
    operations.complete(operation['id'], {'saved': True})
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(record, range(8)))
    with spend_service._budget_transaction() as conn:
        assert conn.execute('SELECT COUNT(*) FROM x402_operation_diagnostics').fetchone()[0] == 1
        assert conn.execute('SELECT state FROM x402_operations WHERE id=?', (operation['id'],)).fetchone()[0] == 'complete'
    assert operations.pending_status() == []
    assert operations.unseal(operations.begin('concurrent-diagnostics', operation['id'])[0]['response']) == {'saved': True}


def test_diagnostics_migration_is_restart_safe_and_keeps_existing_operations(database):
    from pathlib import Path
    operation, _ = operations.begin('migration-preserved')
    operations.record_uncertainty(X402PaymentUncertain(operation_id=operation['id'], upstream_status=503))
    migration = Path(sqlite.MIGRATIONS_DIR) / '030_payment_operation_diagnostics.sql'
    sqlite.get_connection().executescript(migration.read_text())
    sqlite.reset_connection()
    assert operations.pending_status()[0]['id'] == operation['id']
    assert operations.pending_status()[0]['diagnostics']['upstream_status'] == 503
