"""External funding evidence improves attribution, never releases commitments."""
import json
import time
from copy import deepcopy
from types import SimpleNamespace

import pytest
from eth_abi import encode
from eth_utils import keccak
from x402.mechanisms.evm.batch_settlement.constants import BATCH_SETTLEMENT_ADDRESS

from src.custody import funding_provenance as provenance
from src.custody.policy import canonical
from tests.unit.test_custody_allocation import (  # noqa: F401
    accept,
    allocation,
    channel,
    prepare,
    receipt,
    sign,
)

TX = '0x' + '11' * 32
BLOCK = '0x' + '22' * 32
TOKEN = 'synthetic-selection'


@pytest.fixture
def history(allocation, monkeypatch, request):  # noqa: F811
    a, fixture_channel, key = allocation
    signed = receipt(a, fixture_channel, key, charged=getattr(request, 'param', 2_000_000))
    signed['body']['channels'][0]['state'] = 'review'
    signed['signature'] = key.sign(('Mangrove custody accounting v1\n' + canonical(signed['body'])).encode('ascii')).hex()
    accept(a, fixture_channel, signed)
    cid = signed['body']['channels'][0]['channelId'].lower()
    guide = SimpleNamespace(policy=a.policy, db=a.db,
        _load=lambda: {'selected_wallet': fixture_channel[0].address.lower()},
        _context=lambda: (84532, 'https://example.com'))
    monkeypatch.setattr('src.custody.runtime.require', lambda: None)
    monkeypatch.setattr('src.custody.wallet_selection.current', lambda _: {'token': TOKEN})
    monkeypatch.setattr('src.custody.channel_recovery.inventory',
                        lambda *_: {'channels': [{'channel_id': cid, 'state': 'review', 'can_select': False}]})
    log = dict(address=BATCH_SETTLEMENT_ADDRESS, topics=[
        '0x'+keccak(text='Deposited(bytes32,address,uint128,uint128)').hex(), cid,
        '0x'+'00'*32], data='0x'+encode(['uint128', 'uint128'], [6_000_000, 6_000_000]).hex(),
        transactionHash=TX, blockHash=BLOCK, blockNumber='0xa', logIndex='0x0')
    transaction = dict(status='0x1', transactionHash=TX, blockHash=BLOCK, blockNumber='0xa', logs=[log])
    data = dict(transaction=transaction, finalized=20, balance=6_000_000)

    class RPC:
        def __call__(self, method, params):
            if method == 'eth_chainId':
                return hex(84532)
            if method == 'eth_getTransactionReceipt':
                return data['transaction']
            if method == 'eth_getBlockByNumber':
                return dict(number=hex(data['finalized']) if params[0] == 'finalized' else '0xa', hash=BLOCK)
            assert method == 'eth_call'
            assert params[1] == {'blockHash': BLOCK, 'requireCanonical': True}
            return '0x' + encode(['uint128', 'uint128'], [data['balance'], 0]).hex()

        def close(self):
            pass

    monkeypatch.setattr('src.custody.guided_setup.PublicChain', lambda _: RPC())
    return a, guide, cid, data


def test_external_provenance_preserves_allocation_and_review(history):
    a, guide, cid, _ = history
    before = a.components()
    total = a.total()
    assert a.snapshot()['actual_spent_micro_usd'] is None
    for _ in range(2):  # Exact retries add no funds and duplicate no allocation.
        provenance.reconcile(guide, cid, [TX], TOKEN)
        assert a.components() == before
        assert a.total() == total
    result = a.snapshot()
    assert result['actual_spent_micro_usd'] == 2_000_000
    assert result['escrow_allocation_micro_usd'] == 4_000_000
    assert result['committed_micro_usd'] == 6_000_000
    assert result['verified_channel_subtotals']['review_channel_count'] == 1
    assert result['verified_channel_subtotals']['restricted_escrow_micro_usd'] == 4_000_000
    assert a.db.execute('SELECT count(*) FROM allowance_deposits').fetchone()[0] == 0


@pytest.mark.parametrize('failure', ['failed', 'unfinalized', 'wrong_channel', 'removed',
                                    'duplicate_event', 'wrong_block', 'partial_funding', 'returned'])
def test_invalid_provenance_never_changes_any_allocation(history, failure):
    a, guide, cid, data = history
    tx = data['transaction']
    if failure == 'failed':
        tx['status'] = '0x0'
    if failure == 'unfinalized':
        data['finalized'] = 9
    if failure == 'wrong_channel':
        tx['logs'][0]['topics'][1] = '0x'+'ff'*32
    if failure == 'removed':
        tx['logs'][0]['removed'] = True
    if failure == 'duplicate_event':
        tx['logs'].append(dict(tx['logs'][0]))
    if failure == 'wrong_block':
        tx['logs'][0]['blockHash'] = '0x'+'ff'*32
    if failure == 'partial_funding':
        tx['logs'][0]['data'] = '0x'+encode(['uint128','uint128'], [5_000_000,6_000_000]).hex()
    if failure == 'returned':
        data['balance'] = 5_000_000
    before = a.components()
    with pytest.raises(ValueError):
        provenance.reconcile(guide, cid, [TX], TOKEN)
    assert a.components() == before
    assert a.db.execute('SELECT count(*) FROM allowance_external_provenance').fetchone()[0] == 0


def test_new_local_deposit_cannot_consume_or_validate_old_hold(history, allocation):  # noqa: F811
    a, guide, cid, _ = history
    provenance.reconcile(guide, cid, [TX], TOKEN)
    args, _ = prepare(a, allocation[1], 4_000_000)
    sign(a, args)
    assert a.snapshot()['committed_micro_usd'] == 10_000_000
    assert a.snapshot()['actual_spent_micro_usd'] is None
    with pytest.raises(ValueError, match='separate'):
        provenance.reconcile(guide, cid, [TX], TOKEN)


def test_changed_wallet_and_duplicate_transaction_rejected(history):
    _, guide, cid, _ = history
    with pytest.raises(ValueError, match='selection changed'):
        provenance.reconcile(guide, cid, [TX], 'wrong')
    with pytest.raises(ValueError, match='distinct'):
        provenance.reconcile(guide, cid, [TX, TX], TOKEN)


def test_reconciled_funding_still_blocks_an_insufficient_allowance(history, monkeypatch):
    a, guide, cid, _ = history
    monkeypatch.setattr(type(a), 'total', lambda *_: 5_000_000)
    provenance.reconcile(guide, cid, [TX], TOKEN)
    snapshot = a.snapshot()
    assert snapshot['state'] == 'overallocated'
    assert snapshot['total_micro_usd'] == 5_000_000
    assert snapshot['committed_micro_usd'] == 6_000_000
    assert snapshot['unallocated_micro_usd'] == 0
    with pytest.raises(ValueError, match='unallocated'):
        a.require_capacity()


@pytest.mark.parametrize('change', ['expired', 'balance', 'hold', 'foreign_wallet'])
def test_provenance_never_substitutes_for_current_wallet_accounting(history, change):
    a, guide, cid, _ = history
    provenance.reconcile(guide, cid, [TX], TOKEN)
    body = json.loads(a.db.execute('SELECT body FROM allowance_accounting').fetchone()[0])
    if change == 'expired':
        body['expires_at'] = int(time.time()) - 1
    elif change == 'balance':
        body['channels'][0]['balance'] = '7000000'
    elif change == 'hold':
        a.db.execute("UPDATE allowance_observed_channels SET amount='7000000'")
    elif change == 'foreign_wallet':
        body['wallet_address'] = '0x'+'aa'*20
    a.db.execute('UPDATE allowance_accounting SET body=?', (canonical(body),))
    result = a.snapshot()
    assert result['actual_spent_micro_usd'] is None
    assert result['verified_external_funding_micro_usd'] == 0
    assert result['exposure_hold_micro_usd'] >= 6_000_000


@pytest.mark.parametrize('history', [1], indirect=True)
def test_two_historical_channels_keep_eleven_committed_against_eight(history, allocation, monkeypatch):  # noqa: F811
    from x402.mechanisms.evm.batch_settlement.types import ChannelConfig
    from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id

    a, guide, old, data = history
    provenance.reconcile(guide, old, [TX], TOKEN)
    later = int(time.time()) + 55
    monkeypatch.setattr(time, 'time', lambda: later)
    signed = receipt(a, allocation[1], allocation[2], charged=1)
    first = signed['body']['channels'][0]
    first['state'] = 'review'
    second = deepcopy(first)
    second['channelConfig']['salt'] = '0x'+'33'*32
    second_id = compute_channel_id(ChannelConfig.from_dict(second['channelConfig']), 84532).lower()
    second.update(channelId=second_id, state='ready', balance='5000000', chargedCumulativeAmount='145001')
    signed['body']['channels'].append(second)
    signed['signature'] = allocation[2].sign(('Mangrove custody accounting v1\n'+canonical(signed['body'])).encode('ascii')).hex()
    accept(a, allocation[1], signed)
    monkeypatch.setattr(type(a), 'total', lambda *_: 8_000_000)
    monkeypatch.setattr('src.custody.channel_recovery.inventory', lambda *_: {'channels': [{'channel_id': second_id}]})
    assert a.snapshot()['actual_spent_micro_usd'] is None
    transaction = '0x'+'44'*32
    data['transaction']['transactionHash'] = transaction
    log = data['transaction']['logs'][0]
    log.update(transactionHash=transaction, data='0x'+encode(['uint128','uint128'], [5_000_000,5_000_000]).hex())
    log['topics'][1] = second_id
    data['balance'] = 5_000_000
    provenance.reconcile(guide, second_id, [transaction], TOKEN)
    result = a.snapshot()
    assert result['state'] == 'overallocated'
    assert result['committed_micro_usd'] == 11_000_000
    assert result['total_micro_usd'] == 8_000_000
    assert result['actual_spent_micro_usd'] == 145_002
    assert result['escrow_allocation_micro_usd'] == 10_854_998
    assert result['verified_channel_subtotals']['restricted_escrow_micro_usd'] == 5_999_999
    assert result['verified_external_funding_micro_usd'] == 11_000_000
    assert result['exposure_hold_micro_usd'] == 0  # Classified; commitments are retained above.
