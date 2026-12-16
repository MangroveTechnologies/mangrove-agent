"""Finalized provenance for external escrow, never spending authorization.

An imported wallet can have real escrow without custody's original approval
journal. Preserve its entire observed allocation; attach evidence separately
instead of manufacturing an approved deposit or offsetting signing exposure.
"""
import re
import time

from src.custody.policy import canonical, digest


def initialize(db):
    db.execute('CREATE TABLE IF NOT EXISTS allowance_external_provenance ('
               'channel_id TEXT PRIMARY KEY, amount TEXT NOT NULL, evidence TEXT NOT NULL)')


def verified(allocation, parts, body):
    """Display attribution only; callers must independently enforce freshness."""
    result = {}
    for item in body['channels']:
        if item.get('state') == 'unavailable':
            continue
        channel = item['channelId'].lower()
        row = allocation.db.execute('SELECT amount FROM allowance_external_provenance WHERE channel_id=?',
                                    (channel,)).fetchone()
        observed = allocation.db.execute('SELECT amount FROM allowance_observed_channels WHERE channel_id=?',
                                         (channel,)).fetchone()
        # New funding, returns or overlapping local records need fresh evidence.
        # Never use historical provenance to explain a different observation.
        if (row and observed and int(row[0]) == int(observed[0]) == int(item['balance'])
                and not parts['known_funded'].get(channel, 0)):
            result[channel] = int(row[0])
    return result


def reconcile(guide, channel_id, transactions, expected_token):
    from eth_abi import decode
    from eth_utils import keccak
    from x402.mechanisms.evm.batch_settlement.constants import BATCH_SETTLEMENT_ADDRESS

    from src.custody import runtime
    from src.custody.allocation import Allocation
    from src.custody.channel_recovery import inventory
    from src.custody.guided_setup import PublicChain
    from src.custody.wallet_selection import current

    runtime.require()
    if (not isinstance(channel_id, str) or not re.fullmatch(r'0x[0-9a-f]{64}', channel_id)
            or not isinstance(transactions, list) or not 1 <= len(transactions) <= 32
            or any(not isinstance(t, str) or not re.fullmatch(r'0x[0-9a-f]{64}', t) for t in transactions)
            or len(set(transactions)) != len(transactions)):
        raise ValueError('Supply distinct original funding transactions for one channel')
    if not expected_token or (current(guide.policy) or {}).get('token') != expected_token:
        raise ValueError('Wallet selection changed; refresh before reconciliation')
    value = guide._load()
    wallet = value.get('selected_wallet')
    chain, _origin = guide._context()
    channels = inventory(guide, value)
    if not any(c['channel_id'] == channel_id for c in channels['channels']):
        raise ValueError('Fresh verified channel identity is required')
    allocation = Allocation(guide.policy)
    parts = allocation.components(wallet, chain)
    observed = guide.db.execute('SELECT amount FROM allowance_observed_channels WHERE channel_id=?', (channel_id,)).fetchone()
    if not observed or int(observed[0]) <= 0 or parts['known_funded'].get(channel_id, 0):
        raise ValueError('External funding must be separate from retained local deposits')
    held = int(observed[0])
    rpc = PublicChain(chain)  # One deadline for the whole operation, no writes.
    evidence = []
    try:
        if int(rpc('eth_chainId', []), 16) != chain:
            raise ValueError('Funding evidence is on the wrong chain')
        final = rpc('eth_getBlockByNumber', ['finalized', False])
        final_number = int(final['number'], 16)
        topic = '0x' + keccak(text='Deposited(bytes32,address,uint128,uint128)').hex()
        total = 0
        for transaction in transactions:
            receipt = rpc('eth_getTransactionReceipt', [transaction])
            if (not receipt or receipt.get('status') != '0x1'
                    or receipt.get('transactionHash', '').lower() != transaction
                    or int(receipt['blockNumber'], 16) > final_number):
                raise ValueError('Original funding is not successfully finalized')
            block = rpc('eth_getBlockByNumber', [receipt['blockNumber'], False])
            if block['hash'].lower() != receipt['blockHash'].lower():
                raise ValueError('Original funding is not canonical')
            matches = []
            indices = set()
            for log in receipt.get('logs', []):
                topics = [t.lower() for t in log.get('topics', [])]
                if (log.get('address', '').lower() != BATCH_SETTLEMENT_ADDRESS.lower()
                        or len(topics) != 3 or topics[:2] != [topic, channel_id]):
                    continue
                if (log.get('removed') or log.get('transactionHash', '').lower() != transaction
                        or log.get('blockHash', '').lower() != receipt['blockHash'].lower()
                        or log.get('blockNumber') != receipt['blockNumber']
                        or not isinstance(log.get('logIndex'), str)
                        or not re.fullmatch(r'0x[0-9a-fA-F]+', log['logIndex'])
                        or int(log['logIndex'], 16) in indices):
                    raise ValueError('Conflicting original funding event')
                indices.add(int(log['logIndex'], 16))
                amount, _balance = decode(['uint128', 'uint128'], bytes.fromhex(log['data'].removeprefix('0x')))
                if amount <= 0:
                    raise ValueError('Original funding event has no funds')
                matches.append(dict(log_index=int(log['logIndex'], 16), amount=str(amount)))
                total += amount
            if not matches:
                raise ValueError('Transaction does not fund the exact escrow channel')
            evidence.append(dict(transaction=transaction, block_number=int(receipt['blockNumber'], 16),
                                 block_hash=receipt['blockHash'].lower(), deposits=matches))
        data = '0x' + keccak(text='channels(bytes32)')[:4].hex() + channel_id[2:]
        raw = rpc('eth_call', [{'to': BATCH_SETTLEMENT_ADDRESS, 'data': data},
                              {'blockHash': final['hash'], 'requireCanonical': True}])
        balance, _claimed = decode(['uint128', 'uint128'], bytes.fromhex(raw.removeprefix('0x')))
        # No partial attribution, inferred returns, or absorption of new deposits.
        if total != held or balance != held:
            raise ValueError('Original funding does not exactly explain the retained external allocation')
        if (current(guide.policy) or {}).get('token') != expected_token:
            raise ValueError('Wallet selection changed during reconciliation')
        before = allocation.components(wallet, chain)['committed']
        with guide.db:
            guide.db.execute('INSERT INTO allowance_external_provenance VALUES(?,?,?) '
                             'ON CONFLICT(channel_id) DO UPDATE SET amount=excluded.amount,evidence=excluded.evidence',
                             (channel_id, str(held), canonical(dict(chain_id=chain, wallet=wallet,
                                finalized_block=final_number, finalized_hash=final['hash'], transactions=evidence))))
            if allocation.components(wallet, chain)['committed'] != before:
                raise ValueError('Reconciliation must preserve all commitments')
            guide.policy._record('reconcile_external_funding', digest(dict(channel=channel_id, evidence=evidence)),
                                 'verified_no_capacity_released')
        return dict(channel_id=channel_id, verified_funding_micro_usd=held,
                    committed_micro_usd=before, checked_at=int(time.time()))
    finally:
        rpc.close()
