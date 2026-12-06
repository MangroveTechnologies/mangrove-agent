"""Native read-only accounting refresh inside custody, independent of a client.

Only a short-lived policy-checked SIWX identity leaves custody. The server receipt
must still pass the existing pinned-key, challenge, scope and watermark checks.
No payment, deposit preparation, collection or hold release is requested here.
"""
from src.custody import receipt_transport, runtime
from src.custody.allocation import Allocation
from src.custody.spending_approvals import SpendingApprovals


def refresh_accounting(policy, wallet, chain):
    runtime.require()
    from src.services import wallet_manager
    from src.shared.x402.siwx import build_siwx_header_for_wallet

    spending = SpendingApprovals(policy)
    origin, _ = spending._destination()
    spending._receipt_key()
    allocation = Allocation(policy)
    with policy.db:
        challenge = allocation.challenge(wallet=wallet, chain=chain, origin=origin)
    if challenge is None:
        return 'current'
    endpoint = origin + '/api/v1/x402/channel-status?challenge=' + challenge

    def sign_identity(**arguments):
        return policy.sign('sign_siwx_message', arguments,
                           lambda: wallet_manager.sign_siwx_message(**arguments))

    identity = build_siwx_header_for_wallet(endpoint, wallet, f'eip155:{chain}', sign_identity)
    response = receipt_transport.get_accounting(endpoint, identity, timeout_seconds=4)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get('accounting_receipt'), dict):
        raise ValueError('Signed accounting receipt unavailable')
    with policy.db:
        allocation.accept_accounting(payload['accounting_receipt'], wallet, chain, origin)
    return 'refreshed'
