"""Untrusted agent side: propose/read only; no approval or receipt injection API."""
from decimal import Decimal, InvalidOperation

from src.custody import client
from src.services import spend_service, wallet_manager
from src.shared.errors import ValidationError
from src.shared.x402.config import get_network, get_payer_wallet


def _identity():
    wallet = get_payer_wallet()
    network = get_network()
    if not wallet or network not in {'eip155:8453', 'eip155:84532'}:
        raise ValidationError('Select a supported payment wallet before requesting a limit change.')
    wallet_manager.require_custody_signable(wallet)
    return {'wallet_address': wallet, 'chain_id': int(network.split(':')[1])}


def propose(approval_id: str, total_limit_usdc: str) -> dict:
    try:
        amount = Decimal(total_limit_usdc) * 1_000_000
        if not amount.is_finite() or amount < 0 or amount > 1_000_000_000_000 or amount != amount.to_integral_value():
            raise ValueError
    except (InvalidOperation, ValueError, TypeError):
        raise ValidationError('Enter an exact nonnegative USDC total with at most six decimal places.') from None
    record = client.call('propose_spending_limit', {'approval_id': approval_id, **_identity(),
                                                 'total_limit_micro_usd': int(amount)})
    return {**record, 'next_step': 'Review in the independent protected wallet approval terminal. Chat cannot approve.',
            'escrow_funding_authorized': False}


def status(approval_id: str | None = None) -> dict:
    policy = _read_and_apply_policy()
    result = {'custody': policy, 'agent_budget': spend_service.get_status(),
              'escrow': 'Separate balance and deposit approval; a limit change never funds escrow.'}
    if approval_id:
        result['approval'] = client.call('spending_request_status', {'identifier': approval_id})
    return result


def refresh_budget():
    """Mirror acknowledged policy before payments, preserving period and usage."""
    from src.custody import runtime
    if runtime.active() or not client.configured() or not get_payer_wallet():
        return
    # A configured signer outage refuses payment rather than trusting stale
    # authority. Ordinary status remains available independently of custody.
    _read_and_apply_policy()


def _read_and_apply_policy():
    # Serialize the read as well as the write, including across agent processes.
    # Otherwise a delayed response can overwrite a more recent approval.
    identity = _identity()
    spend_service.get_status()  # Initialize the local ledger before locking it.
    with spend_service._budget_transaction() as conn:
        policy = client.call('spending_limit_status', identity)
        if policy.get('policy_valid') is False:
            raise ValidationError('Protected custody policy changed; independent reconciliation is required.')
        identifier = policy.get('active_approval_id')
        if not identifier:
            return policy
        remaining = policy.get('remaining_micro_usd')
        if type(remaining) is not int or remaining < 0:
            raise ValidationError('Custody returned an invalid spending allowance.')
        # Accounting upgrades change the interpretation of remaining authority
        # without changing an already signed approval revision. Re-sync once,
        # retaining the agent ledger and all past usage.
        revision = policy['revision']
        if policy.get('accounting_version') == 2:
            from src.custody.policy import digest
            revision = digest({'revision': revision, 'accounting_version': 2, **identity})
        state = spend_service._get_state(conn)
        old = conn.execute('SELECT revision FROM x402_policy_sync WHERE id=1').fetchone()
        if old and old[0] == revision:
            return policy
        spent = spend_service._spent_micro_usd(state['period_id'], conn)
        # The local period may have a different history than custody's lifetime
        # ledger. Retain it and give this period only the remaining authority.
        spend_service._update_state(conn=conn, period_cap_micro_usd=spent + remaining,
                                    exhausted=int(remaining == 0), exhausted_at=None, exhausted_reason=None)
        conn.execute('INSERT INTO x402_policy_sync(id,revision,approval_id) VALUES(1,?,?) '
                     'ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,approval_id=excluded.approval_id',
                     (revision, identifier))
        return policy
