"""Native read-only accounting refresh inside custody, independent of a client.

Only a short-lived policy-checked SIWX identity leaves custody. The server receipt
must still pass the existing pinned-key, challenge, scope and watermark checks.
No payment, deposit preparation, collection or hold release is requested here.
"""
import json
from contextlib import contextmanager

import httpx

from src.custody import receipt_transport, runtime
from src.custody.allocation import Allocation
from src.custody.spending_approvals import SpendingApprovals

# Only fixed codes leave custody. Never publish exception text, URLs, proofs,
# signatures, or response bodies, including those supplied by a remote service.
_VALIDATION_CODES = {
    'Accounting challenge expired or changed': 'ACCOUNTING_CHALLENGE_INVALID',
    'Accounting receipt differs from protected wallet and service': 'ACCOUNTING_SCOPE_MISMATCH',
    'Invalid or partial accounting channels': 'ACCOUNTING_CHANNELS_INCOMPLETE',
    'Accounting charge category watermark moved backwards': 'ACCOUNTING_CHARGES_REGRESSED',
    'Accounting charge watermark moved backwards': 'ACCOUNTING_CHARGES_REGRESSED',
    'Accounting snapshot omitted recorded channels': 'ACCOUNTING_CHANNELS_OMITTED',
}
_CODES = frozenset(_VALIDATION_CODES.values()) | {
    'ACCOUNTING_CONFIGURATION_UNAVAILABLE', 'ACCOUNTING_IDENTITY_UNAVAILABLE',
    'ACCOUNTING_TIMEOUT', 'ACCOUNTING_TRANSPORT_UNAVAILABLE',
    'ACCOUNTING_AUTHENTICATION_REFUSED', 'ACCOUNTING_SERVICE_UNAVAILABLE',
    'ACCOUNTING_HTTP_REFUSED', 'ACCOUNTING_RESPONSE_INVALID',
    'ACCOUNTING_RECEIPT_REJECTED', 'ACCOUNTING_SIGNATURE_INVALID',
    'ACCOUNTING_REFRESH_UNAVAILABLE', 'ACCOUNTING_RECOVERY_UNSUPPORTED',
}


class AccountingRefreshFailed(ValueError):
    def __init__(self, code):
        self.code = code if code in _CODES else 'ACCOUNTING_REFRESH_UNAVAILABLE'
        super().__init__(self.code)


def failure_code(error):
    return (error.code if isinstance(error, AccountingRefreshFailed) and error.code in _CODES
            else 'ACCOUNTING_REFRESH_UNAVAILABLE')


@contextmanager
def _stage(default):
    try:
        yield
    except Exception as error:
        if isinstance(error, AccountingRefreshFailed):
            raise
        from cryptography.exceptions import InvalidSignature
        code = default
        if isinstance(error, httpx.TimeoutException):
            code = 'ACCOUNTING_TIMEOUT'
        elif isinstance(error, httpx.HTTPStatusError):
            status = error.response.status_code
            code = ('ACCOUNTING_AUTHENTICATION_REFUSED' if status in {401, 403}
                    else 'ACCOUNTING_SERVICE_UNAVAILABLE' if status >= 500
                    else 'ACCOUNTING_HTTP_REFUSED')
        elif default == 'ACCOUNTING_RECEIPT_REJECTED':
            if isinstance(error, InvalidSignature):
                code = 'ACCOUNTING_SIGNATURE_INVALID'
            elif type(error) is ValueError:
                code = _VALIDATION_CODES.get(str(error), default)
        raise AccountingRefreshFailed(code) from None


def refresh_accounting(policy, wallet, chain, *, force=False):
    runtime.require()
    from src.services import wallet_manager
    from src.shared.x402.siwx import build_siwx_header_for_wallet

    with _stage('ACCOUNTING_CONFIGURATION_UNAVAILABLE'):
        spending = SpendingApprovals(policy)
        origin, _ = spending._destination()
        spending._receipt_key()
        allocation = Allocation(policy)
        needs_recovery = allocation.total(wallet, chain) == 0
        previous = policy.db.execute('SELECT body FROM allowance_accounting WHERE id=1').fetchone()
        old_body = json.loads(previous[0]) if previous and previous[0] else {}
        force = force or (needs_recovery and old_body.get('version') != 2)
        with policy.db:
            challenge = allocation.challenge(wallet=wallet, chain=chain, origin=origin, **({'force': True} if force else {}))
    if challenge is None:
        from src.custody.wallet_recovery import reconcile
        reconcile(policy, wallet, chain)
        return 'current'
    endpoint = origin + '/api/v1/x402/channel-status?challenge=' + challenge + '&recovery=1'

    def sign_identity(**arguments):
        return policy.sign('sign_accounting_identity', arguments,
                           lambda: wallet_manager.sign_siwx_message(**arguments))

    with _stage('ACCOUNTING_IDENTITY_UNAVAILABLE'):
        identity = build_siwx_header_for_wallet(endpoint, wallet, f'eip155:{chain}', sign_identity)
    with _stage('ACCOUNTING_TRANSPORT_UNAVAILABLE'):
        response = receipt_transport.get_accounting(endpoint, identity, timeout_seconds=4)
        response.raise_for_status()
    with _stage('ACCOUNTING_RESPONSE_INVALID'):
        payload = response.json()
        receipt = (payload.get('recovery_receipt') if 'recovery_receipt' in payload else payload.get('accounting_receipt')) if isinstance(payload, dict) else None
        if not isinstance(receipt, dict):
            raise ValueError('Signed accounting receipt unavailable')
        if needs_recovery and (receipt.get('body') or {}).get('version') != 2:
            raise AccountingRefreshFailed('ACCOUNTING_RECOVERY_UNSUPPORTED')
    with _stage('ACCOUNTING_RECEIPT_REJECTED'):
        with policy.db:
            allocation.accept_accounting(receipt, wallet, chain, origin)
    from src.custody.wallet_recovery import reconcile
    reconcile(policy, wallet, chain)
    return 'refreshed'
