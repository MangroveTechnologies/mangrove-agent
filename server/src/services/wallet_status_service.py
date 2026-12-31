"""Unsigned custody snapshots shared by free discovery and authenticated status.

Only public wallet metadata and acknowledged policy are refreshed. These reads
never refresh signed accounting, reserve funds, or initiate human approvals.
"""
from threading import RLock

from src.custody import client, runtime
from src.services import payment_identity, spend_service, spending_approval_service, wallet_manager
from src.shared.db.sqlite import get_connection

_snapshot_lock = RLock()


def get_snapshot(*, include_budget: bool = True) -> dict:
    # list_wallets caches metadata on the shared SQLite connection. Serialize
    # snapshots so concurrent first reads cannot interleave those writes.
    with _snapshot_lock:
        remote = client.configured() and not runtime.active()
        try:
            wallets = wallet_manager.list_wallets()
            state = 'loaded' if wallets else ('absent' if remote or runtime.active() else 'uninitialized')
        except Exception:  # A failed read is not evidence of wallet absence.
            wallets = wallet_manager._local_wallets()
            state = 'unavailable'
        result = {
            'wallets_count': len(wallets) if state not in {'unavailable', 'uninitialized'} or wallets else None,
            'wallets_status': state,
            'payer': payment_identity.get_status(wallets=wallets, refresh_status=state),
        }
        if include_budget:
            policy = None
            policy_state = 'uninitialized'
            if remote and result['payer']['selection_status'] == 'configured':
                try:
                    policy = spending_approval_service._read_and_apply_policy()
                    policy_state = 'loaded'
                except Exception:
                    policy_state = 'unavailable'
            elif remote and state == 'unavailable':
                policy_state = 'unavailable'
            try:
                budget = spend_service.get_status()
            except Exception:  # Preserve free discovery when local reporting fails.
                result['budget'] = {'exhausted': None, 'error': 'unavailable'}
                return result
            synced = get_connection().execute('SELECT 1 FROM x402_policy_sync WHERE id=1').fetchone() is not None
            budget['policy_status'] = policy_state
            budget['policy_initialized'] = synced
            # A local cap is a reporting mirror, not an approved lifetime total
            # or a verified escrow balance. Retain the last local mirror on outage.
            budget['custody_allowance'] = ({
                key: policy.get(key) for key in (
                    'total_limit_micro_usd', 'remaining_micro_usd', 'usage_micro_usd',
                    'max_payment_micro_usd', 'budget_scope', 'accounting_version',
                )
            } if policy is not None else None)
            budget['escrow_balance_status'] = 'not_checked'
            result['budget'] = budget
        return result


def public_budget(budget: dict) -> dict:
    """Free discovery exposes totals, never payment/wallet/approval identities."""
    public_fields = {
        'exhausted', 'exhausted_at', 'exhausted_reason', 'cap_usd', 'cap_source',
        'spent_usd', 'settled_usd', 'reserved_usd', 'uncertain_reserved_usd',
        'remaining_usd', 'payment_count', 'unreconciled_count', 'period_id',
        'period_started_at', 'policy_status', 'policy_initialized',
        'custody_allowance', 'escrow_balance_status', 'error',
    }
    return {key: value for key, value in budget.items() if key in public_fields}
