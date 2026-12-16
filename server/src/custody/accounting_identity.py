"""Internal, challenge-bound identity for accounting before spending enrollment.

Not an agent/human signing RPC. An installed, pinned service may be queried for
custody-owned wallets without granting payments or general SIWX permission.
"""
import re
import time

from src.custody import runtime
from src.custody.policy import canonical, digest


def authorize(policy, args):
    from src.config import app_config
    from src.custody.service_authority import metadata
    from src.custody.spending_approvals import SpendingApprovals
    from src.services import wallet_manager

    runtime.require()
    # Retain all existing origin, fixed-message, wallet and proof-time checks.
    chain = wallet_manager._validate_siwx(**args)
    row = wallet_manager._get_wallet_row(args['wallet_address'])
    if not row or row.get('chain_id') != chain:
        raise ValueError('Accounting wallet network mismatch')
    store = SpendingApprovals(policy)
    origin, _ = store._destination()
    service = metadata(policy)
    fields = {'version', 'algorithm', 'public_key', 'service_origin', 'chain_id',
              'pay_to', 'receiver_authorizer', 'withdraw_delay_seconds', 'challenge'}
    if not isinstance(service, dict) or set(service) != fields | {'signature'}:
        raise ValueError('Verified accounting service metadata required')
    store._receipt_key().verify(bytes.fromhex(service['signature']),
        ('Mangrove custody enrollment v1\n' + canonical({k: service[k] for k in fields})).encode('ascii'))
    if (type(service['version']) is not int or service['version'] != 1
            or service['algorithm'] != 'Ed25519'
            or service['public_key'] != policy._base_settings.get('approval_receipt_public_key')
            or service['service_origin'] != origin or type(service['chain_id']) is not int
            or service['chain_id'] != chain
            or service['pay_to'] != str(app_config.X402_PAY_TO).lower()):
        raise ValueError('Accounting service metadata scope mismatch')
    challenge = policy.db.execute(
        'SELECT challenge,challenge_at FROM allowance_accounting WHERE id=1').fetchone()
    now = int(time.time())
    if (not challenge or not isinstance(challenge[0], str)
            or not re.fullmatch(r'[0-9a-f]{64}', challenge[0])
            or type(challenge[1]) is not int or not 0 <= now - challenge[1] < 60
            or args['uri'] not in {origin + '/api/v1/x402/channel-status?challenge=' + challenge[0],
                                    origin + '/api/v1/x402/channel-status?challenge=' + challenge[0] + '&recovery=1'}):
        raise ValueError('Accounting identity requires the current exact challenge')
    return 'accounting-identity:' + digest(args), []
