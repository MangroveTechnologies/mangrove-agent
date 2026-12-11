"""Provisional credit uses synthetic chain/HTTP evidence and real SQLite."""
import time

import pytest

from src.services import batch_payment_service as service, payment_operations, spend_service
from src.services.batch_channels import ChannelUnavailable
from src.shared.db import sqlite
from tests.unit.test_batch_channels import storage, terms  # noqa: F401
from tests.unit.test_standalone_funding import funding, saved  # noqa: F401


def include(funding, monkeypatch):
    prepared, receipt, _ = funding
    receipt['extra']['depositState'] = 'included'
    monkeypatch.setattr(service, 'request', lambda *_a, **_k: (200, {'state': 'complete', 'receipt': receipt}))
    monkeypatch.setattr(service, 'verify_included_deposit_transaction', lambda tx, *_a: tx)
    result = service.submit_deposit(prepared['depositId'])
    assert result['state'] == 'included'
    return prepared, receipt


def snapshot_for(terms, receipt):
    return {**terms[2], 'balance': '6000000', 'chargedCumulativeAmount': '1',
            'canAuthorize': True, 'fundingState': 'included',
            'fundingTransaction': receipt['transaction'], 'fundingObservedAt': int(time.time())}


def test_included_credit_survives_restart_without_finalizing_or_double_counting(storage, terms, funding, monkeypatch):
    prepared, receipt = include(funding, monkeypatch)
    identifier = prepared['depositId']
    assert saved(identifier)['state'] == 'submitted'
    sqlite.reset_connection()
    snapshot = snapshot_for(terms, receipt)
    storage.reconcile(terms[0], terms[1], snapshot)
    assert service.included_funding_ready(terms[2]['channelId'], snapshot)
    with pytest.raises(ChannelUnavailable, match='Insufficient'):
        storage.acquire(terms[2]['channelId'], 'too-large', '6000000')
    storage.acquire(terms[2]['channelId'], 'one', '10000')
    with pytest.raises(ChannelUnavailable, match='outstanding'):
        storage.acquire(terms[2]['channelId'], 'two', '10000')
    assert saved(identifier)['state'] == 'submitted'
    assert payment_operations.unseal(saved(identifier)['request'])['approval'] == prepared['approvalRequest']


@pytest.mark.parametrize('fault', ['stale_server', 'future_server', 'missing_server', 'disabled_server', 'wrong_tx', 'stale_local', 'quarantined'])
def test_provisional_admission_requires_fresh_matching_both_sides(storage, terms, funding, monkeypatch, fault):
    prepared, receipt = include(funding, monkeypatch)
    snapshot = snapshot_for(terms, receipt)
    if fault == 'stale_server': snapshot['fundingObservedAt'] -= 61
    if fault == 'future_server': snapshot['fundingObservedAt'] += 61
    if fault == 'missing_server': snapshot.pop('fundingState')
    if fault == 'disabled_server': snapshot['canAuthorize'] = False
    if fault == 'wrong_tx': snapshot['fundingTransaction'] = '0x' + 'aa' * 32
    if fault in {'stale_local', 'quarantined'}:
        with spend_service._budget_transaction() as conn:
            conn.execute('UPDATE x402_batch_included_funding SET verified_at=0,quarantined=?', (int(fault == 'quarantined'),))
        monkeypatch.setattr(service, 'observe_deposit', lambda _: {'state': 'submitted'})
    storage.reconcile(terms[0], terms[1], snapshot)
    assert not service.included_funding_ready(terms[2]['channelId'], snapshot)
    with pytest.raises(ChannelUnavailable):
        storage.acquire(terms[2]['channelId'], 'op', '10000')


def test_included_deposit_never_reposts_or_expires_on_missing_remote(funding, monkeypatch):
    prepared, _ = include(funding, monkeypatch)
    identifier = prepared['depositId']
    before = saved(identifier)
    def get_only(method, endpoint, **kwargs):
        assert method == 'GET'
        return 404, {'state': 'not_found'}
    monkeypatch.setattr(service, 'request', get_only)
    with pytest.raises(ChannelUnavailable, match='missing upstream'):
        service.submit_deposit(identifier)
    with pytest.raises(ChannelUnavailable, match='cannot expire'):
        service.expire_deposit(identifier)
    assert saved(identifier) == before
    with spend_service._budget_transaction() as conn:
        assert conn.execute('SELECT quarantined FROM x402_batch_included_funding').fetchone()[0] == 1


def test_chain_outage_invalidates_cached_credit_without_releasing_deposit(funding, monkeypatch):
    prepared, _ = include(funding, monkeypatch)
    def unavailable(*_): raise ChannelUnavailable('Unavailable')
    monkeypatch.setattr(service, 'verify_included_deposit_transaction', unavailable)
    with pytest.raises(ChannelUnavailable):
        service.observe_deposit(prepared['depositId'])
    with spend_service._budget_transaction() as conn:
        assert not service.included_funding_evidence(conn, prepared['depositId'])
    assert saved(prepared['depositId'])['state'] == 'submitted'


def test_later_finality_uses_original_receipt_even_after_tool_charges(storage, terms, funding, monkeypatch):
    prepared, receipt = include(funding, monkeypatch)
    snapshot = snapshot_for(terms, receipt)
    snapshot['chargedCumulativeAmount'] = '30001'
    storage.reconcile(terms[0], terms[1], snapshot)
    receipt['extra']['depositState'] = 'confirmed'
    monkeypatch.setattr(service, 'confirm_deposit_transaction', lambda tx, *_: tx)
    result = service.observe_deposit(prepared['depositId'])
    assert result['state'] == 'confirmed'
    assert saved(prepared['depositId'])['state'] == 'confirmed'
    assert storage.get(terms[2]['channelId']).charged_cumulative_amount == '30001'


@pytest.mark.parametrize('fault', ['none', 'reverted', 'wrong_chain', 'wrong_nonce', 'wrong_amount', 'wrong_channel', 'noncanonical', 'removed'])
def test_inclusion_requires_exact_success_canonical_receipt(terms, fault):
    from eth_abi import encode
    from eth_utils import keccak
    from x402.mechanisms.evm.batch_settlement.constants import BATCH_SETTLEMENT_ADDRESS
    tx, block, nonce = '0x' + 'ab' * 32, '0x' + 'cd' * 32, '0x' + 'ef' * 32
    payer = '0x' + terms[1]['payer'][2:].rjust(64, '0')
    args = {'domain': {'chainId': 84532, 'verifyingContract': terms[1]['token']},
            'wallet_address': terms[1]['payer'], 'message': {'nonce': nonce, 'value': 5000000}}
    receipt = {'transactionHash': tx, 'blockHash': block, 'blockNumber': '0x100',
               'status': '0x0' if fault == 'reverted' else '0x1', 'logs': [
        {'address': terms[1]['token'], 'transactionHash': tx,
         'topics': ['0x' + keccak(text='AuthorizationUsed(address,bytes32)').hex(), payer,
                    '0x' + '00' * 32 if fault == 'wrong_nonce' else nonce]},
        {'address': BATCH_SETTLEMENT_ADDRESS, 'transactionHash': tx, 'removed': fault == 'removed',
         'topics': ['0x' + keccak(text='Deposited(bytes32,address,uint128,uint128)').hex(),
                    '0x' + '00' * 32 if fault == 'wrong_channel' else terms[2]['channelId'], payer],
         'data': '0x' + encode(['uint128', 'uint128'], [1 if fault == 'wrong_amount' else 5000000, 5000000]).hex()}]}
    class RPC:
        def __call__(self, method, params):
            if method == 'eth_chainId': return hex(1 if fault == 'wrong_chain' else 84532)
            if method == 'eth_getTransactionReceipt': return receipt
            assert params[0] != 'finalized', 'Inclusion must not claim finality'
            return {'hash': '0x' + '00' * 32 if fault == 'noncanonical' else block}
        def close(self): pass
    if fault == 'none':
        assert service.verify_included_deposit_transaction(tx, args, terms[2]['channelId'], terms[0], rpc=RPC()) == tx
    else:
        with pytest.raises(ChannelUnavailable):
            service.verify_included_deposit_transaction(tx, args, terms[2]['channelId'], terms[0], rpc=RPC())


@pytest.mark.parametrize('remote_state', ['complete', 'review'])
def test_first_paid_tool_signed_deposit_is_observed_before_next_admission(storage, terms, funding, monkeypatch, remote_state):
    prepared, receipt, signs = funding
    identifier, operation_id = prepared['depositId'], 'original-tool'
    with spend_service._budget_transaction() as conn:
        row = conn.execute('SELECT request FROM x402_batch_deposits WHERE id=?', (identifier,)).fetchone()
        record = payment_operations.unseal(row['request'])
        record.update(fundingMode='first_paid_tool', toolOperationId=operation_id)
        conn.execute("UPDATE x402_batch_deposits SET request=?,state='signed' WHERE id=?",
                     (payment_operations.seal(record), identifier))
    receipt['extra'].update(operationId=operation_id, depositState='included', chargeKind='tool')
    monkeypatch.setattr(payment_operations, 'identity_headers', lambda _: {'X-Payment-Recovery-Token': 'synthetic'})
    requests = []
    def get_only(method, endpoint, **kwargs):
        assert method == 'GET' and endpoint == 'operation-status'
        requests.append(kwargs)
        return 200, {'state': remote_state, 'receipt': receipt}
    monkeypatch.setattr(service, 'request', get_only)
    monkeypatch.setattr(service, 'verify_included_deposit_transaction', lambda tx, *_: tx)
    snapshot = snapshot_for(terms, receipt)
    storage.reconcile(terms[0], terms[1], snapshot)
    if remote_state == 'review':
        with pytest.raises(ChannelUnavailable, match='not complete'):
            service.included_funding_ready(terms[2]['channelId'], snapshot)
        assert saved(identifier)['state'] == 'signed'
        with pytest.raises(ChannelUnavailable):
            storage.acquire(terms[2]['channelId'], 'next', '10000')
    else:
        assert service.included_funding_ready(terms[2]['channelId'], snapshot)
        assert saved(identifier)['state'] == 'submitted'
        storage.acquire(terms[2]['channelId'], 'next', '10000')
    assert len(requests) == 1 and not signs


def test_review_with_stale_included_receipt_invalidates_previous_credit(funding, monkeypatch):
    prepared, receipt = include(funding, monkeypatch)
    identifier = prepared['depositId']
    with spend_service._budget_transaction() as conn:
        row = conn.execute('SELECT request FROM x402_batch_deposits WHERE id=?', (identifier,)).fetchone()
        record = payment_operations.unseal(row['request'])
        record.update(fundingMode='first_paid_tool', toolOperationId='original-tool')
        conn.execute('UPDATE x402_batch_deposits SET request=? WHERE id=?', (payment_operations.seal(record), identifier))
    receipt['extra']['operationId'] = 'original-tool'
    monkeypatch.setattr(payment_operations, 'identity_headers', lambda _: {'X-Payment-Recovery-Token': 'synthetic'})
    monkeypatch.setattr(service, 'request', lambda *_a, **_k: (200, {'state': 'review', 'receipt': receipt}))
    with pytest.raises(ChannelUnavailable, match='not complete'):
        service.observe_deposit(identifier)
    with spend_service._budget_transaction() as conn:
        assert not service.included_funding_evidence(conn, identifier)
        assert conn.execute('SELECT quarantined FROM x402_batch_included_funding').fetchone()[0] == 1
    assert saved(identifier)['state'] == 'submitted'
