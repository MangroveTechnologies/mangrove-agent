"""Public, allowlisted projection for the read-only desktop shell.

Uses the existing authenticated human client. No secret methods, DB access,
policy changes, signatures, approvals, or generic operation dispatch.
"""
from __future__ import annotations

import re

_ADDRESS = re.compile(r'0x[0-9a-fA-F]{40}')
_CHANNEL = re.compile(r'0x[0-9a-fA-F]{64}')
_STATES = {'ready', 'draft', 'pending', 'active', 'approved', 'rejected', 'expired', 'cancelled',
           'approved_pending_sync', 'needs_review', 'review', 'withdrawing', 'confirmed',
           'not_checked', 'unavailable', 'partial', 'verified', 'stale', 'scope_mismatch', 'current',
           'switching', 'waiting_for_agent', 'sync_failed', 'setup_required',
           'permissions_pending', 'funding_requested', 'funding_submitting', 'funding_review',
           'funding_queued', 'funding_finalizing', 'accounting_unavailable', 'overallocated'}
_REASONS = {'wallet_required', 'commitments_exceed_allowance', 'accounting_not_current',
            'escrow_restricted', 'escrow_unavailable', 'escrow_empty_or_reserved',
            'spending_permission_exhausted', 'wallet_acknowledgement_required'}


def amount(value):
    # Decimal strings preserve exact USDC units across Python / JS / Rust.
    return str(value) if type(value) is int and value >= 0 else None


def stamp(value):
    return value if type(value) is int and 0 <= value <= 253402300799 else None


def address(value):
    return value.lower() if isinstance(value, str) and _ADDRESS.fullmatch(value) else None


def channel(value):
    return value.lower() if isinstance(value, str) and _CHANNEL.fullmatch(value) else None


def state(value):
    return value if isinstance(value, str) and value in _STATES else 'unavailable'


def selection_token(value):
    return value if isinstance(value, str) and re.fullmatch(r'[a-f0-9]{64}', value) else None


def project(snapshot, wallets, spending, deposits):
    selected = address(snapshot.get('selected_wallet'))
    balance = snapshot.get('balance') or {}
    last = balance.get('last_verified') or {}
    financial = snapshot.get('financial_summary') or {}
    allocation = snapshot.get('allocation') or {}
    limits = snapshot.get('limits') or {}
    records = []
    for item in spending[:100]:
        req = item.get('request') or {}
        if not selected or address(req.get('wallet_address')) != selected:
            continue
        records.append({'kind': 'spending_limit', 'amount': amount(req.get('total_limit_micro_usd')),
                        'state': state(item.get('state'))})
    for item in deposits[:100]:
        args = (item.get('request') or {}).get('arguments') or {}
        if not selected or address(args.get('wallet_address')) != selected:
            continue
        records.append({'kind': 'escrow_deposit', 'amount': amount((args.get('message') or {}).get('value')),
                        'state': state(item.get('state'))})
    current = financial.get('accounting_state') == 'current'
    recovery = snapshot.get('wallet_recovery') or {}
    return {
        'version': 1, 'selectedWallet': selected,
        'chainId': snapshot.get('chain_id') if type(snapshot.get('chain_id')) is int else None,
        'selectionToken': selection_token((snapshot.get('wallet_selection') or {}).get('token')),
        'selectionState': state((snapshot.get('wallet_selection') or {}).get('state')),
        'planState': state((snapshot.get('plan') or {}).get('state')) if snapshot.get('plan') else None,
        'wallets': [{'address': address(w.address), 'backupConfirmed': bool(w.backup_confirmed_at)}
                    for w in wallets[:16] if address(w.address) and getattr(w, 'chain', None) == 'evm'
                    and getattr(w, 'chain_id', None) == snapshot.get('chain_id')],
        'balance': {'state': state(balance.get('state')),
                    'wallet': amount(balance.get('wallet_micro_usd')) if balance.get('state') == 'verified' else None,
                    'checkedAt': stamp(balance.get('checked_at')),
                    'lastKnown': amount(last.get('wallet_micro_usd')) if last.get('state') == 'verified' else None,
                    'lastCheckedAt': stamp(last.get('checked_at'))},
        'accounting': {'state': state(financial.get('accounting_state')), 'checkedAt': stamp(financial.get('accounting_checked_at')),
                       'expiresAt': stamp(financial.get('accounting_expires_at')),
                       'available': amount(financial.get('selected_channel_credit_micro_usd')) if current else None,
                       'pending': amount(financial.get('pending_tools_micro_usd')) if current else None,
                       'restricted': amount(financial.get('restricted_escrow_micro_usd')) if current else None},
        'limits': {'remaining': amount(limits.get('remaining_micro_usd')), 'total': amount(limits.get('total_micro_usd')), 'perPayment': amount(limits.get('max_payment_micro_usd')),
                   'spent': amount(allocation.get('tool_spent_micro_usd')), 'fees': amount(allocation.get('funding_charges_micro_usd')),
                   'committed': amount(allocation.get('committed_micro_usd')), 'unallocated': amount(allocation.get('unallocated_micro_usd')),
                   'escrow': amount(allocation.get('escrow_allocation_micro_usd')),
                   'unknownHolds': amount(allocation.get('unattributed_hold_micro_usd'))},
        'blockingReasons': [r for r in financial.get('blocking_reasons', []) if isinstance(r, str) and r in _REASONS],
        'channels': [{'id': channel(c.get('channel_id')), 'state': state(c.get('state')),
                      'available': amount(c.get('available_micro_usd')) if current else None,
                      'eligible': c.get('can_select') is True and current,
                      'selected': c.get('channel_id') == snapshot.get('channel_id')}
                     for c in (snapshot.get('channel_inventory') or {}).get('channels', [])[:100] if channel(c.get('channel_id'))],
        'history': records,
        'recovery': {'state': state(recovery.get('state', 'not_checked')),
                     'checkedAt': stamp(recovery.get('checked_at')), 'expiresAt': stamp(recovery.get('expires_at')),
                     'permissionRequired': recovery.get('spending_permission_required') is True,
                     'errorCode': recovery.get('error_code') if isinstance(recovery.get('error_code'), str) and re.fullmatch(r'ACCOUNTING_[A-Z_]+', recovery['error_code']) else None,
                     'channels': [{'id': channel(c.get('channel_id')), 'state': state(c.get('state')),
                                   'available': amount(c.get('available_micro_usd')), 'charged': amount(c.get('charged_micro_usd')),
                                   'reserved': amount(c.get('reserved_micro_usd')), 'signedCeiling': amount(c.get('signed_ceiling_micro_usd')),
                                   'verified': c.get('verified') is True}
                                  for c in recovery.get('channels', [])[:100] if channel(c.get('channel_id'))]},
    }


def snapshot(controller, *, refresh=False):
    current = controller.guided_status()
    if refresh and current.get('selected_wallet'):
        current = controller.guided_balance()
    # Older protected revisions must be upgraded, never guessed from cash.
    if 'financial_summary' not in current:
        raise ValueError('The protected custody version does not support the desktop view')
    return project(current, controller.list_wallets(), controller.spending.list_requests(), controller.list_escrow_requests())
