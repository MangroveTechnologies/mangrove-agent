"""Synthetic human intent and chain evidence only; never touch installed state."""
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.custody import refund_requests as returns

WALLET, CHANNEL, TOKEN = '0x' + '11' * 20, '0x' + '22' * 32, 'a' * 64


@pytest.fixture
def queue(monkeypatch):
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE allowance_accounting(id INTEGER PRIMARY KEY, body TEXT)')
    db.execute('INSERT INTO allowance_accounting VALUES(1,?)', (json.dumps(dict(wallet_address=WALLET,
        network='eip155:8453', service_origin='https://service.test', expires_at=9999999999,
        channels=[dict(channelId=CHANNEL, channelConfig={'receiver': '0x'+'33'*20}, state='ready', reservedAmount='0', balance='5000000',
                       chargedCumulativeAmount='1')])),))
    queue = returns.RefundRequests(SimpleNamespace(db=db))
    current = dict(selected_wallet=WALLET, chain_id=8453, service_origin='https://service.test',
                   wallet_selection={'token': TOKEN}, allocation={'pending_deposit_micro_usd': 0})
    def context(token=None):
        if token is not None and token != TOKEN:
            raise ValueError('changed')
        return current
    monkeypatch.setattr(queue, '_context', context)
    monkeypatch.setattr(returns, 'chain_anchor', lambda _: 9)
    return queue


def human(queue, action, record=None):
    return queue.human(action, CHANNEL, TOKEN, record['id'] if record else None, record['digest'] if record else None)


def test_no_work_before_exact_human_approval_and_original_request_survives_restart(queue):
    review = human(queue, 'prepare')
    assert queue.work() is None
    assert human(queue, 'prepare')['id'] == review['id']
    human(queue, 'approve', review)
    work = queue.work()
    assert work['id'] == review['id'] and work['amount'] == '4999999'
    assert queue.work() is None  # no busy polling or duplicate attempt
    restarted = returns.RefundRequests(queue.policy)
    assert restarted._get(review['id'])['amount'] == '4999999'
    assert human(queue, 'cancel', review)['state'] == 'cancel_requested'
    assert returns.payment_ceiling(queue.policy, WALLET, 8453, CHANNEL) == 1


def test_stale_review_or_token_cannot_approve(queue):
    review = human(queue, 'prepare')
    with pytest.raises(ValueError):
        queue.human('approve', CHANNEL, 'other', review['id'], review['digest'])
    body = json.loads(queue.db.execute('SELECT body FROM allowance_accounting').fetchone()[0])
    body['channels'][0]['chargedCumulativeAmount'] = '2'
    queue.db.execute('UPDATE allowance_accounting SET body=?', (json.dumps(body),))
    with pytest.raises(ValueError, match='Amounts changed'):
        human(queue, 'approve', review)
    assert queue.work() is None
    assert human(queue, 'cancel', review)['state'] == 'cancelled'


def test_agent_cannot_confirm_unapproved_or_replace_original_identity(queue, monkeypatch):
    review = human(queue, 'prepare')
    with pytest.raises(ValueError):
        queue.report(review['id'], 'confirmed', transaction='0x'+'33'*32)
    human(queue, 'approve', review)
    original = review['id']
    queue.report(review['id'], 'prepared', refund_id=original, amount='4999999', charged='1')
    with pytest.raises(ValueError, match='differs'):
        queue.report(review['id'], 'prepared', refund_id='22222222-2222-4222-8222-222222222222', amount='4999999', charged='1')
    verifier = Mock(side_effect=ValueError('not final'))
    monkeypatch.setattr(returns, 'verify_return', verifier)
    with pytest.raises(ValueError, match='not final'):
        queue.report(review['id'], 'confirmed', refund_id=original, transaction='0x'+'33'*32)
    assert queue._get(review['id'])['state'] == 'submitted'
    verifier.side_effect = None
    verifier.return_value = 10
    assert queue.report(review['id'], 'confirmed', refund_id=original, transaction='0x'+'33'*32)['state'] == 'confirmed'


def test_bounded_attempts_enter_review_recovery_retains_id(queue):
    review = human(queue, 'prepare')
    human(queue, 'approve', review)
    for _ in range(5):
        work = queue.work()
        assert work is not None
        work['next_attempt'] = 0
        queue._save(work)
    assert queue.work() is None
    assert human(queue, 'read')['state'] == 'needs_review'
    assert human(queue, 'retry', review)['id'] == review['id']
    assert queue.work()['id'] == review['id']


def test_cross_wallet_and_network_work_is_not_returned(queue, monkeypatch):
    review = human(queue, 'prepare')
    human(queue, 'approve', review)
    current = {**queue._context(), 'chain_id': 84532}
    monkeypatch.setattr(queue, '_context', lambda *_: current)
    assert queue.work() is None
    with pytest.raises(ValueError):
        queue.report(review['id'], 'pending')


@pytest.mark.parametrize('fault', [None, 'payer', 'amount', 'token', 'not_final', 'reorg', 'chain', 'old_receipt'])
def test_custody_requires_exact_finalized_refund_to_original_wallet(monkeypatch, fault):
    from eth_abi import encode
    from eth_utils import keccak
    from x402.mechanisms.evm.batch_settlement.constants import BATCH_SETTLEMENT_ADDRESS
    from src.services.x402_inspection import TOKENS
    tx, block_hash = '0x'+'44'*32, '0x'+'55'*32
    payer = '0x' + WALLET[2:].rjust(64, '0')
    contract = BATCH_SETTLEMENT_ADDRESS.lower()
    refund = dict(address=contract, transactionHash=tx, topics=[
        '0x'+keccak(text='Refunded(bytes32,address,uint128)').hex(), CHANNEL, '0x'+('33'*20).rjust(64, '0')], data='0x'+encode(['uint128'], [4999999]).hex())
    transfer = dict(address=TOKENS['eip155:8453'], transactionHash=tx, topics=[
        '0x'+keccak(text='Transfer(address,address,uint256)').hex(), '0x'+contract[2:].rjust(64, '0'), payer],
        data='0x'+encode(['uint256'], [4999999]).hex())
    if fault == 'payer': transfer['topics'][2] = '0x'+'66'*32
    if fault == 'amount': transfer['data'] = '0x'+encode(['uint256'], [1]).hex()
    if fault == 'token': transfer['address'] = WALLET
    receipt = dict(transactionHash=tx, status='0x1', blockNumber='0xa', blockHash=block_hash, logs=[refund, transfer])
    def rpc(method, args):
        if method == 'eth_chainId': return hex(84532 if fault == 'chain' else 8453)
        if method == 'eth_getTransactionReceipt': return receipt
        if args[0] == 'finalized': return {'number': '0x9' if fault == 'not_final' else '0xb'}
        return {'hash': '0x'+'77'*32 if fault == 'reorg' else block_hash}
    reader = Mock(side_effect=rpc)
    monkeypatch.setattr('src.custody.accounting_chain.PublicChain', lambda _: reader)
    record = dict(chainId=8453, wallet=WALLET, receiver='0x'+'33'*20, channel=CHANNEL, amount='4999999',
                  anchor=10 if fault == 'old_receipt' else 9)
    if fault:
        with pytest.raises(ValueError): returns.verify_return(record, tx)
    else:
        returns.verify_return(record, tx)
    reader.close.assert_called_once()


def test_pending_return_pauses_only_its_channel_and_retains_refund_voucher_ceiling(queue):
    review = human(queue, 'prepare')
    assert returns.payment_ceiling(queue.policy, WALLET, 8453, CHANNEL) is None
    human(queue, 'approve', review)
    assert returns.payment_ceiling(queue.policy, WALLET, 8453, CHANNEL) == 1
    assert returns.payment_ceiling(queue.policy, WALLET, 8453, '0x'+'44'*32) is None
    assert returns.payment_ceiling(queue.policy, WALLET, 84532, CHANNEL) is None
    assert returns.payment_ceiling(queue.policy, '0x'+'55'*20, 8453, CHANNEL) is None


def test_previous_receipt_cannot_complete_another_return(queue, monkeypatch):
    review = human(queue, 'prepare')
    human(queue, 'approve', review)
    original = review['id']
    queue.report(review['id'], 'prepared', refund_id=original, amount='4999999', charged='1')
    monkeypatch.setattr(returns, 'verify_return', lambda *_: 10)
    tx = '0x'+'44'*32
    queue.report(review['id'], 'confirmed', refund_id=original, transaction=tx)
    body = json.loads(queue.db.execute('SELECT body FROM allowance_accounting').fetchone()[0])
    body['channels'][0]['observedBlock'] = 10
    queue.db.execute('UPDATE allowance_accounting SET body=?', (json.dumps(body),))
    second = human(queue, 'prepare')
    human(queue, 'approve', second)
    queue.report(second['id'], 'prepared', refund_id=second['id'], amount='4999999', charged='1')
    with pytest.raises(ValueError, match='another return'):
        queue.report(second['id'], 'confirmed', refund_id=second['id'], transaction=tx)


def test_normal_finality_wait_does_not_count_as_failure_but_has_absolute_deadline(queue, monkeypatch):
    now = 1000000
    monkeypatch.setattr(returns.time, 'time', lambda: now)
    review = human(queue, 'prepare')
    human(queue, 'approve', review)
    for _ in range(25):
        work = queue.work()
        assert work is not None
        queue.report(work['id'], 'pending')
        now += 60
    assert human(queue, 'read')['state'] == 'approved'
    now += 7200
    assert queue.work() is None
    assert human(queue, 'read')['state'] == 'needs_review'


def test_old_accounting_cannot_restore_spending_after_return(queue, monkeypatch):
    review = human(queue, 'prepare')
    human(queue, 'approve', review)
    original = review['id']
    queue.report(review['id'], 'prepared', refund_id=original, amount='4999999', charged='1')
    monkeypatch.setattr(returns, 'verify_return', lambda *_: 10)
    queue.report(review['id'], 'confirmed', refund_id=original, transaction='0x'+'44'*32)
    assert returns.payment_ceiling(queue.policy, WALLET, 8453, CHANNEL) == 1
    with pytest.raises(ValueError, match='Refresh verified accounting'):
        human(queue, 'prepare')
    body = json.loads(queue.db.execute('SELECT body FROM allowance_accounting').fetchone()[0])
    body['issued_at'] = queue._get(review['id'])['confirmed_at'] + 3600
    body['channels'][0]['observedBlock'] = 9
    queue.db.execute('UPDATE allowance_accounting SET body=?', (json.dumps(body),))
    # A server clock ahead of custody cannot make pre-return block evidence new.
    assert returns.payment_ceiling(queue.policy, WALLET, 8453, CHANNEL) == 1
    body['channels'][0]['observedBlock'] = 10
    queue.db.execute('UPDATE allowance_accounting SET body=?', (json.dumps(body),))
    assert returns.payment_ceiling(queue.policy, WALLET, 8453, CHANNEL) is None


def test_human_status_exposes_expired_observation_even_when_agent_is_offline(queue, monkeypatch):
    now = 1000000
    monkeypatch.setattr(returns.time, 'time', lambda: now)
    review = human(queue, 'prepare')
    human(queue, 'approve', review)
    now += 7201
    status = human(queue, 'read')
    assert status['state'] == 'needs_review'
    assert status['id'] == review['id']
    assert returns.payment_ceiling(queue.policy, WALLET, 8453, CHANNEL) == 1


def test_unsigned_cancellation_fences_late_prepared_ack_before_releasing_channel(queue):
    review = human(queue, 'prepare')
    human(queue, 'approve', review)
    work = queue.work()
    assert work['id'] == review['id']
    assert human(queue, 'cancel', review)['state'] == 'cancel_requested'
    assert returns.payment_ceiling(queue.policy, WALLET, 8453, CHANNEL) == 1
    with pytest.raises(ValueError, match='fenced'):
        queue.report(review['id'], 'prepared', refund_id=review['id'], amount='4999999', charged='1')
    assert queue.report(review['id'], 'cancelled')['state'] == 'cancelled'
    assert returns.payment_ceiling(queue.policy, WALLET, 8453, CHANNEL) is None
    assert human(queue, 'prepare')['id'] != review['id']
    assert queue._get(review['id'])['state'] == 'cancelled'


def test_prepared_ack_cannot_be_cancelled_by_agent_unsigned_claim(queue):
    review = human(queue, 'prepare')
    human(queue, 'approve', review)
    queue.report(review['id'], 'prepared', refund_id=review['id'], amount='4999999', charged='1')
    with pytest.raises(ValueError, match='holds'):
        human(queue, 'cancel', review)
    with pytest.raises(ValueError, match='never-acknowledged'):
        queue.report(review['id'], 'cancelled')
    assert returns.payment_ceiling(queue.policy, WALLET, 8453, CHANNEL) == 1


def test_changed_amount_before_preparation_can_cancel_and_review_current_terms(queue):
    review = human(queue, 'prepare')
    human(queue, 'approve', review)
    queue.report(review['id'], 'review')
    body = json.loads(queue.db.execute('SELECT body FROM allowance_accounting').fetchone()[0])
    body['channels'][0]['chargedCumulativeAmount'] = '2'
    queue.db.execute('UPDATE allowance_accounting SET body=?', (json.dumps(body),))
    assert human(queue, 'cancel', review)['state'] == 'cancel_requested'
    queue.report(review['id'], 'cancelled')
    next_review = human(queue, 'prepare')
    assert next_review['id'] != review['id'] and next_review['amount'] == '4999998'


def test_cancellation_migration_preserves_rows_across_crash_and_marker_replay(tmp_path):
    from pathlib import Path
    directory = Path(__file__).resolve().parents[2] / 'src/shared/db/migrations'
    path = tmp_path / 'synthetic-migration.db'
    db = sqlite3.connect(path)
    db.executescript((directory / '023_x402_batch_channels.sql').read_text())
    db.execute('CREATE TABLE synthetic_wallets(ciphertext BLOB)')
    db.execute('INSERT INTO synthetic_wallets VALUES(?)', (b'synthetic encrypted wallet marker',))
    original = [(str(i), str(i), b'original encrypted request', b'original encrypted proof' if i else None,
                 state, 'original timestamp') for i, state in enumerate(('prepared', 'submitted', 'confirmed', 'review'))]
    db.executemany('INSERT INTO x402_batch_refunds VALUES(?,?,?,?,?,?)', original)
    db.commit()
    migration = (directory / '029_native_refund_cancellation.sql').read_text()
    # Crash after the old table is dropped but before the transaction commits.
    db.executescript(migration.split('ALTER TABLE x402_batch_refunds_next RENAME')[0])
    db.close()
    db = sqlite3.connect(path)
    assert db.execute('SELECT * FROM x402_batch_refunds ORDER BY id').fetchall() == original
    assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='x402_batch_refunds_next'").fetchone()
    db.executescript(migration)
    assert db.execute('SELECT * FROM x402_batch_refunds ORDER BY id').fetchall() == original
    db.execute("INSERT INTO x402_batch_refunds VALUES('cancelled','0',?,NULL,'cancelled','cancelled timestamp')", (b'preserved unsigned request',))
    tombstone = ('cancelled', WALLET, 'eip155:8453', CHANNEL, 'cancellation fence timestamp')
    db.execute('INSERT INTO x402_native_refund_cancellations VALUES(?,?,?,?,?)', tombstone)
    db.commit()
    before = db.execute('SELECT * FROM x402_batch_refunds ORDER BY id').fetchall()
    # Simulate successful DDL with a missing migration marker: execute again.
    db.close()
    db = sqlite3.connect(path)
    db.executescript(migration)
    assert db.execute('SELECT * FROM x402_batch_refunds ORDER BY id').fetchall() == before
    assert db.execute('SELECT * FROM x402_native_refund_cancellations').fetchall() == [tombstone]
    assert db.execute('SELECT ciphertext FROM synthetic_wallets').fetchone()[0] == b'synthetic encrypted wallet marker'
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO x402_batch_refunds VALUES('duplicate','0',?,NULL,'prepared','new timestamp')", (b'no duplicate active refund',))
    db.close()
