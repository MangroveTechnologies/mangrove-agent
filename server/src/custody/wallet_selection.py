"""Acknowledged public wallet selection; never grants spending permission.

Called under custody's dispatch lock. Acknowledgments are process-local so a
custody restart cannot reuse an old agent heartbeat. Selection versions survive
A -> B -> A and bind wallet, channel, destination and current protected policy.
"""
import json
import time

from src.custody.policy import digest

LEASE_SECONDS = 90


def stored(policy):
    if not policy.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='guided_wallet_setup'").fetchone():
        return {}
    row = policy.db.execute('SELECT value FROM guided_wallet_setup WHERE id=1').fetchone()
    return json.loads(row[0]) if row else {}


def describe(policy, value, chain, origin):
    from src.custody.readiness import inspect
    wallet = value.get('selected_wallet')
    token = digest({'version': value.get('selection_version', 'initial'), 'wallet': wallet,
                    'channels': value.get('channel_selections'), 'chain': chain, 'origin': origin,
                    'policy': policy.settings})
    scope = digest({'wallet': wallet.lower() if wallet else None, 'chain': chain, 'origin': origin})
    channel = (value.get('channel_selections') or {}).get(scope)
    salt = channel['salt'] if channel else '0x' + '00' * 32
    result = {'token': token, 'wallet': wallet, 'channel_salt': salt, 'state': 'setup_required'}
    if not wallet:
        return result
    ready = inspect(policy, wallet_address=wallet, chain_id=chain, origin=origin, batch=True)
    if (ready.get('wallet') != 'backed_up' or ready.get('identity') != 'approved'
            or ready.get('payment_policy') != 'configured'):
        result['reason'] = ('backup_required' if ready.get('wallet') == 'backup_required' else
                            'wallet_not_found' if ready.get('wallet') != 'backed_up' else
                            'configuration_mismatch' if ready.get('identity') == 'configuration_mismatch' else
                            'limit_reached' if (ready.get('identity') == 'approved'
                                                and ready.get('payment_policy') == 'limit_reached'
                                                and (ready.get('limits') or {}).get('lifetime_micro_usd', 0) > 0) else
                            'permission_required')
        return result
    ack = getattr(policy, '_wallet_selection_ack', {})
    pending = getattr(policy, '_wallet_selection_pending', {})
    if pending.get('token') != token:
        pending = policy._wallet_selection_pending = {'token': token, 'since': time.monotonic()}
    if ack.get('token') == token and ack.get('wallet') == wallet and time.monotonic() - ack.get('at', 0) < LEASE_SECONDS:
        result['state'] = 'ready'
    else:
        result['state'] = 'switching' if value.get('heartbeat', 0) > time.time() - LEASE_SECONDS else 'waiting_for_agent'
        if result['state'] == 'switching' and time.monotonic() - pending['since'] > 60:
            result['state'] = 'sync_failed'
    return result


def current(policy):
    # Avoid creating schema or committing inside Policy.sign's transaction.
    value = stored(policy)
    if not value.get('selected_wallet'):
        return None
    from src.config import app_config
    from src.custody.spending_approvals import SpendingApprovals
    chain = int(str(app_config.X402_NETWORK).split(':')[1])
    origin = SpendingApprovals(policy)._destination()[0]
    return describe(policy, value, chain, origin)


def acknowledge(policy, *, token, wallet_address):
    selected = current(policy)
    if not selected or selected['token'] != token or selected['wallet'] != wallet_address:
        raise ValueError('Wallet selection changed; synchronize the latest selection')
    # Readiness is independently evaluated by custody, never accepted from agent.
    if selected['state'] == 'setup_required':
        raise ValueError('Wallet setup required')
    policy._wallet_selection_ack = {'token': token, 'wallet': wallet_address, 'at': time.monotonic()}
    return current(policy)


def require_ready(policy, *, token=None, wallet_address=None):
    from src.custody.refusal_errors import PolicyRefused
    selected = current(policy)
    if selected and wallet_address is not None and selected['wallet'] != wallet_address.lower():
        raise PolicyRefused('CUSTODY_WALLET_MISMATCH', 'Request wallet differs from selected wallet')
    if (not selected or selected['state'] != 'ready'
            or (token is not None and selected['token'] != token)
            or (wallet_address is not None and selected['wallet'] != wallet_address.lower())):
        raise PolicyRefused('CUSTODY_SELECTION_NOT_READY', 'Selected wallet is not ready; complete setup and wait for agent acknowledgment')
    return selected


def require_new_payment(policy, wallet, channel_config=None):
    # Existing nonguided installations retain their original policy boundary.
    if stored(policy).get('selected_wallet'):
        selected = require_ready(policy, wallet_address=wallet)
        if channel_config is not None and channel_config.get('salt', '').lower() != selected['channel_salt']:
            from src.custody.refusal_errors import PolicyRefused
            raise PolicyRefused('CUSTODY_CHANNEL_MISMATCH', 'Request channel differs from acknowledged selection')


def require_launch_context(policy, *, token, wallet_address):
    """Human launch gate; payment checks remain independently enforced."""
    from src.custody.guided_setup import GuidedSetup
    from src.custody.launch_eligibility import (
        LaunchRefused,
        refresh_for_launch,
        require_financial_ready,
        verify_provisional_credit,
    )
    try:
        selected = require_ready(policy, token=token, wallet_address=wallet_address)
        if not token or not wallet_address:
            raise ValueError('A current wallet context is required')
    except Exception:
        raise LaunchRefused('LAUNCH_SELECTION_NOT_READY') from None
    guide = GuidedSetup(policy)
    try:
        guide._wallet(wallet_address, backup=True)
    except Exception:
        raise LaunchRefused('LAUNCH_BACKUP_REQUIRED') from None
    try:
        refresh_for_launch(policy, guide.status())
        snapshot = guide.status()
    except Exception:
        raise LaunchRefused('LAUNCH_ACCOUNTING_UNAVAILABLE') from None
    try:
        require_financial_ready(snapshot)
    except Exception:
        raise LaunchRefused('LAUNCH_FINANCIAL_NOT_READY') from None
    try:
        verify_provisional_credit(policy, snapshot)
    except Exception:
        raise LaunchRefused('LAUNCH_INCLUSION_UNAVAILABLE') from None
    # Chain I/O may outlast an accounting receipt or acknowledgement lease.
    try:
        require_ready(policy, token=token, wallet_address=wallet_address)
        require_financial_ready(guide.status())
    except Exception:
        raise LaunchRefused('LAUNCH_VERIFICATION_EXPIRED') from None
    return {'wallet': selected['wallet'], 'token': selected['token']}
