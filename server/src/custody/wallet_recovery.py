"""Read-only recovery of public financial state; never restores spending consent.

The complete escrow allocation remains held, including authority potentially
released by an old installation but never delivered to the service. A verified
chain balance explains that allocation; it does not manufacture an old deposit
approval, signature, or permission to discard the original installation.
"""
import json
import re
import time

from src.custody.policy import canonical


def reconcile(policy, wallet, chain):
    import httpx
    from eth_abi import decode
    from eth_abi.exceptions import DecodingError
    from eth_utils import keccak
    from x402.mechanisms.evm.batch_settlement.constants import BATCH_SETTLEMENT_ADDRESS

    from src.custody.accounting_chain import PublicChain
    from src.custody.allocation import Allocation

    row = policy.db.execute('SELECT body FROM allowance_accounting WHERE id=1').fetchone()
    body = json.loads(row[0]) if row and row[0] else None
    if (not body or body.get('version') != 2 or body['wallet_address'] != wallet.lower()
            or body['network'] != f'eip155:{chain}' or body['expires_at'] <= int(time.time())):
        return
    allocation = Allocation(policy)
    parts = allocation.components(wallet, chain)
    candidates = []
    for item in body['channels']:
        channel = item['channelId'].lower()
        observed = policy.db.execute('SELECT amount FROM allowance_observed_channels WHERE channel_id=?', (channel,)).fetchone()
        if (item.get('state') != 'unavailable' and not item.get('fundingState') == 'included'
                and not parts['known_funded'].get(channel, 0) and observed
                and int(observed[0]) == int(item['balance'])
                and int(item['chargedCumulativeAmount']) <= int(item['balance'])):
            existing = policy.db.execute('SELECT amount FROM allowance_external_provenance WHERE channel_id=?', (channel,)).fetchone()
            if not existing or existing[0] != observed[0]:
                candidates.append(item)
    if not candidates:
        return
    rpc = PublicChain(chain)  # One shared deadline, even for a large inventory.
    try:
        if int(rpc('eth_chainId', []), 16) != chain:
            raise ValueError('Recovery chain identity mismatch')
        block = rpc('eth_getBlockByNumber', ['finalized', False])
        if (not isinstance(block, dict) or not re.fullmatch(r'0x[0-9a-fA-F]{64}', block.get('hash', ''))
                or not re.fullmatch(r'0x[0-9a-fA-F]+', block.get('number', ''))):
            raise ValueError('Finalized recovery block unavailable')
        before = allocation.components(wallet, chain)['committed']
        for item in candidates:
            channel = item['channelId'].lower()
            data = '0x' + keccak(text='channels(bytes32)')[:4].hex() + channel[2:]
            try:
                raw = rpc('eth_call', [{'to': BATCH_SETTLEMENT_ADDRESS, 'data': data},
                                      {'blockHash': block['hash'], 'requireCanonical': True}])
                balance, claimed = decode(['uint128', 'uint128'], bytes.fromhex(raw.removeprefix('0x')))
                # Prove the retained funding, not collection finality. Collection
                # advances totalClaimed without changing the channel's gross
                # balance. A newer signed snapshot may therefore include claims
                # absent from this finalized block. Keep all commitments and
                # billed charges; never accept backwards or unearned claims.
                if (balance != int(item['balance'])
                        or not 0 <= claimed <= int(item['totalClaimed']) <= int(item['chargedCumulativeAmount']) <= balance
                        or body['expires_at'] <= int(time.time())):
                    continue
                with policy.db:
                    policy.db.execute('INSERT INTO allowance_external_provenance VALUES(?,?,?) '
                                      'ON CONFLICT(channel_id) DO UPDATE SET amount=excluded.amount,evidence=excluded.evidence',
                                      (channel, str(balance), canonical(dict(source='recovered_finalized_balance',
                                       chain_id=chain, wallet=wallet.lower(), finalized_block=int(block['number'], 16),
                                       finalized_hash=block['hash'].lower(), balance=str(balance), total_claimed=str(claimed),
                                       accounting_total_claimed=item['totalClaimed']))))
                    if allocation.components(wallet, chain)['committed'] != before:
                        raise ValueError('Recovery changed retained commitments')
            except (ValueError, TypeError, KeyError, DecodingError, httpx.HTTPError):
                # Individual unavailable channels keep their old allocation and
                # evidence; one RPC failure must not erase another channel.
                continue
    finally:
        rpc.close()


def describe(policy, snapshot):
    row = policy.db.execute('SELECT body FROM allowance_accounting WHERE id=1').fetchone()
    body = json.loads(row[0]) if row and row[0] else None
    matching = (body and body.get('version') == 2 and body['wallet_address'] == snapshot['selected_wallet']
                and body['network'] == f"eip155:{snapshot['chain_id']}"
                and body['service_origin'] == snapshot['service_origin'])
    fresh = matching and body['expires_at'] > int(time.time())
    channels = []
    if matching:
        for item in body['channels']:
            verified = bool(fresh and item.get('state') != 'unavailable')
            channels.append(dict(channel_id=item['channelId'].lower(), state=item.get('state'), verified=verified,
                available_micro_usd=max(0, int(item['balance']) - int(item['chargedCumulativeAmount']) - int(item['reservedAmount'])) if verified else None,
                charged_micro_usd=int(item['chargedCumulativeAmount']), reserved_micro_usd=int(item['reservedAmount']),
                signed_ceiling_micro_usd=int(item['signedMaxClaimable'])))
    refresh = snapshot.get('accounting_refresh') or {}
    unsupported = bool(body and body.get('version') != 2 and snapshot['limits']['total_micro_usd'] == 0)
    if unsupported:
        refresh = {'state': 'unavailable', 'error_code': 'ACCOUNTING_RECOVERY_UNSUPPORTED'}
    unresolved = (snapshot.get('allocation') or {}).get('exposure_hold_micro_usd', 0)
    return dict(state=('partial' if unresolved or any(not c['verified'] for c in channels) else 'verified') if fresh
                      else 'unavailable' if refresh.get('state') == 'unavailable' else 'not_checked',
                checked_at=body['issued_at'] if matching else None, expires_at=body['expires_at'] if matching else None,
                channels=channels, spending_permission_required=snapshot['limits']['total_micro_usd'] == 0,
                error_code=refresh.get('error_code'))


def payment_baseline(policy, wallet, chain, channel):
    """Already-earned cumulative charges are not the price of the next call.

    This affects only the incremental per-payment check. The signer still
    reserves the complete cumulative voucher against its lifetime allowance.
    """
    from src.custody.spending_approvals import SpendingApprovals
    row = policy.db.execute('SELECT body FROM allowance_accounting WHERE id=1').fetchone()
    body = json.loads(row[0]) if row and row[0] else None
    if (not body or body.get('version') != 2 or body['wallet_address'] != wallet.lower()
            or body['network'] != f'eip155:{chain}'
            or body['service_origin'] != SpendingApprovals(policy)._destination()[0]
            or body['expires_at'] <= int(time.time())):
        return 0
    item = next((c for c in body['channels'] if c['channelId'].lower() == channel.lower()), None)
    if not item or item.get('state') != 'ready' or item.get('canAuthorize') is not True:
        return 0
    return int(item['chargedCumulativeAmount'])
