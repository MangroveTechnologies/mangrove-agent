"""Protected Claude readiness checks. Never approves or submits payments."""
import json
import time


def require_financial_ready(snapshot):
    financial = snapshot.get('financial_summary') or {}
    limits = snapshot.get('limits') or {}
    positive = (financial.get('approved_lifetime_micro_usd'),
                financial.get('remaining_permission_micro_usd'),
                financial.get('selected_channel_credit_micro_usd'),
                limits.get('max_payment_micro_usd'))
    expires = financial.get('accounting_expires_at')
    if (not snapshot.get('selected_wallet')
            or (snapshot.get('wallet_selection') or {}).get('state') != 'ready'
            or financial.get('wallet_address') != snapshot['selected_wallet']
            or financial.get('chain_id') != snapshot.get('chain_id')
            or financial.get('accounting_state') != 'current'
            or type(expires) is not int or expires <= time.time()
            or any(type(value) is not int or value <= 0 for value in positive)
            or financial.get('blocking_reasons') != []):
        raise ValueError('Claude requires active spending permission and verified usable escrow credit. Refresh the wallet or recover the original deposit.')


def verify_provisional_credit(policy, snapshot):
    """Reverify canonical inclusion for the exact approved provisional deposit.

    Fresh signed accounting must already admit the selected channel. A submitted
    transaction, UI plan label or agent assertion alone cannot unlock launch.
    """
    row = policy.db.execute('SELECT body FROM allowance_accounting WHERE id=1').fetchone()
    body = json.loads(row[0]) if row and row[0] else {}
    selected = next((item for item in body.get('channels', [])
                     if item.get('channelId', '').lower() == snapshot.get('channel_id')), None)
    if not selected:
        raise ValueError('Selected escrow evidence is unavailable')
    if selected.get('fundingState') != 'included':
        if selected.get('fundingState') not in {None, 'confirmed'}:
            raise ValueError('Selected funding requires review')
        return
    observed = selected.get('fundingObservedAt')
    if type(observed) is not int or not 0 <= time.time() - observed <= 60:
        raise ValueError('Provisional funding evidence expired; refresh the wallet')
    plan = snapshot.get('plan') or {}
    transaction = selected.get('fundingTransaction')
    if (plan.get('state') not in {'funding_finalizing', 'ready'}
            or not plan.get('deposit_id') or plan.get('transaction') != transaction):
        raise ValueError('The original deposit inclusion is not verified')
    from src.custody.action_requests import ActionRequests
    review = ActionRequests(policy).get_escrow(plan['deposit_id'])
    approved = policy.db.execute('SELECT state FROM escrow_review_requests WHERE identifier=? AND revision=?',
                                 (plan['deposit_id'], review['revision'])).fetchone()
    if not approved or approved[0] != 'approved':
        raise ValueError('The original deposit lacks independent approval')
    args = review['request']['arguments']
    if (args['wallet_address'].lower() != snapshot['selected_wallet']
            or args['domain']['chainId'] != snapshot['chain_id']):
        raise ValueError('Deposit scope differs from selected wallet')
    from src.custody.accounting_chain import PublicChain
    from src.services.batch_payment_service import verify_included_deposit_transaction
    rpc = PublicChain(snapshot['chain_id'])
    try:
        verify_included_deposit_transaction(transaction, args, snapshot['channel_id'],
                                            f"eip155:{snapshot['chain_id']}", rpc=rpc)
    finally:
        rpc.close()


LAUNCH_REASONS = {
    'LAUNCH_SELECTION_NOT_READY': 'The selected wallet is not acknowledged by the agent. Refresh the wallet and wait for it to connect.',
    'LAUNCH_BACKUP_REQUIRED': 'The selected wallet backup must be confirmed in the wallet app.',
    'LAUNCH_ACCOUNTING_UNAVAILABLE': 'Current escrow accounting could not be verified. Your deposit and allowance were not changed.',
    'LAUNCH_FINANCIAL_NOT_READY': 'Current usable escrow credit and spending permission are required. Review the wallet status; do not deposit again to fix verification.',
    'LAUNCH_INCLUSION_UNAVAILABLE': 'The original deposit inclusion could not be reverified. Its funds remain reserved; do not create another deposit.',
    'LAUNCH_VERIFICATION_EXPIRED': 'Wallet verification changed or expired during the check. Refresh and open Claude again.',
    'LAUNCH_CHECK_UNAVAILABLE': 'The protected launch check could not complete. Wallet permissions were not changed.',
}


class LaunchRefused(ValueError):
    def __init__(self, code):
        self.code = code if isinstance(code, str) and code in LAUNCH_REASONS else 'LAUNCH_CHECK_UNAVAILABLE'
        super().__init__(LAUNCH_REASONS[self.code] + ' Reference: ' + self.code)


def refresh_for_launch(policy, snapshot):
    """Refresh short-lived evidence before launch, using custody's signed accounting.

    A successful UI read is not a permanent launch grant. Reuse sufficiently
    fresh evidence; never make the user renew spending permission to refresh it.
    """
    financial = snapshot.get('financial_summary') or {}
    expires = financial.get('accounting_expires_at')
    needs_refresh = (financial.get('accounting_state') != 'current'
                     or type(expires) is not int or expires <= time.time() + 15)
    row = policy.db.execute('SELECT body FROM allowance_accounting WHERE id=1').fetchone()
    body = json.loads(row[0]) if row and row[0] else {}
    selected = next((item for item in body.get('channels', [])
                     if item.get('channelId', '').lower() == snapshot.get('channel_id')), None)
    if selected and selected.get('fundingState') == 'included':
        observed = selected.get('fundingObservedAt')
        needs_refresh |= type(observed) is not int or not 0 <= time.time() - observed < 45
    if needs_refresh:
        from src.custody.accounting_refresh import refresh_accounting
        refresh_accounting(policy, snapshot['selected_wallet'], snapshot['chain_id'], force=True)
