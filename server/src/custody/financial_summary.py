"""One public financial projection; never an authorization or a balance read."""
from __future__ import annotations

import json
import time

from src.custody.allocation import charge_parts


def summarize(policy, snapshot):
    allocation = snapshot['allocation']
    wallet, chain = snapshot['selected_wallet'], snapshot['chain_id']
    balance = snapshot['balance']
    row = policy.db.execute('SELECT body FROM allowance_accounting WHERE id=1').fetchone()
    body = json.loads(row[0]) if row and row[0] else None
    same_scope = bool(body and body['wallet_address'] == wallet and body['network'] == f'eip155:{chain}'
                      and body['service_origin'] == snapshot['service_origin'])
    current = same_scope and body['expires_at'] > int(time.time())
    available = pending = restricted = billed = selected_credit = funding_fees = tool_charges = None
    selected = None
    eligible_ids = {c['channel_id'] for c in snapshot['channel_inventory'].get('channels', []) if c.get('can_select')}
    if current:
        available = pending = restricted = billed = funding_fees = tool_charges = 0
        partial = any(c.get('state') == 'unavailable' for c in body['channels'])
        for channel in body['channels']:
            if channel.get('state') == 'unavailable':
                if channel['channelId'].lower() == snapshot['channel_id']:
                    selected = channel
                continue
            charged, reserved, funded = (int(channel[k]) for k in ('chargedCumulativeAmount', 'reservedAmount', 'balance'))
            credit = max(0, funded - charged - reserved)
            eligible = channel['channelId'].lower() in eligible_ids
            available += credit if eligible else 0
            restricted += credit if not eligible else 0
            pending += reserved
            billed += charged
            fee, tools = charge_parts(channel)
            funding_fees += fee
            tool_charges += tools
            if channel['channelId'].lower() == snapshot['channel_id']:
                selected = channel
                selected_credit = credit if eligible else 0
        if selected is None:
            selected_credit = 0
        if partial:
            available = pending = restricted = billed = funding_fees = tool_charges = None
    reasons = []
    from src.custody.refund_requests import payment_ceiling
    if wallet and snapshot.get('channel_id') and payment_ceiling(policy, wallet, chain, snapshot['channel_id']) is not None:
        reasons.append('escrow_restricted')

    if not wallet:
        reasons.append('wallet_required')
    if allocation['state'] == 'overallocated':
        reasons.append('commitments_exceed_allowance')
    if not current:
        reasons.append('accounting_not_current')
    elif selected is None or selected_credit is None or selected_credit == 0:
        reasons.append('escrow_restricted' if selected and selected.get('state') in {'review', 'withdrawing', 'pending', 'unavailable'}
                       else 'escrow_unavailable' if selected and selected.get('state') == 'ready'
                       and int(selected['balance']) > int(selected['chargedCumulativeAmount']) + int(selected['reservedAmount'])
                       else 'escrow_empty_or_reserved')
    if snapshot['limits']['remaining_micro_usd'] == 0:
        reasons.append('spending_permission_exhausted')
    if snapshot['wallet_selection'].get('state') != 'ready':
        reasons.append('wallet_acknowledgement_required')
    return dict(version=1, wallet_address=wallet, chain_id=chain,
                wallet_balance_micro_usd=balance.get('wallet_micro_usd') if balance.get('state') == 'verified' else None,
                wallet_balance_state=balance.get('state'), wallet_checked_at=balance.get('checked_at'),
                accounting_state='current' if current else 'stale' if same_scope else 'scope_mismatch' if body else 'not_checked',
                accounting_checked_at=body['issued_at'] if same_scope else None,
                accounting_expires_at=body['expires_at'] if same_scope else None,
                approved_lifetime_micro_usd=allocation['total_micro_usd'],
                remaining_permission_micro_usd=snapshot['limits']['remaining_micro_usd'],
                committed_micro_usd=allocation['committed_micro_usd'],
                unallocated_micro_usd=allocation['unallocated_micro_usd'],
                unattributed_hold_micro_usd=allocation['unattributed_hold_micro_usd'],
                pending_deposit_micro_usd=allocation['pending_deposit_micro_usd'],
                available_escrow_micro_usd=available, selected_channel_credit_micro_usd=selected_credit,
                pending_tools_micro_usd=pending, restricted_escrow_micro_usd=restricted,
                verified_batch_charges_micro_usd=billed,
                verified_tool_charges_micro_usd=tool_charges, verified_funding_fees_micro_usd=funding_fees,
                blocking_reasons=reasons,
                warning_reasons=['historical_ownership_unresolved'] if allocation['unattributed_hold_micro_usd'] else [],
                authorization_required_per_request=True)
