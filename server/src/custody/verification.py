"""Human-only, one-shot Base Sepolia funding verification approval.

This journal is separate from guided setup and escrow review requests. It never
submits a transaction or treats verification as billing, cancellation or funding.
"""
import json
import secrets
import time
import uuid

from x402.mechanisms.evm.batch_settlement.constants import (
    ERC3009_DEPOSIT_COLLECTOR_ADDRESS,
    RECEIVE_AUTHORIZATION_TYPES,
    VOUCHER_TYPES,
)
from x402.mechanisms.evm.batch_settlement.encoding import build_erc3009_deposit_nonce
from x402.mechanisms.evm.batch_settlement.types import ChannelConfig
from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id, get_batch_settlement_eip712_domain

from src.custody.allocation import Allocation
from src.custody.batch import address, bytes32
from src.custody.policy import canonical, digest

ERRORS = {
    'NO_DIAGNOSTIC': 'No verification request has been prepared.',
    'WRONG_NETWORK': 'This helper only supports Base Sepolia.',
    'SIGNING_LIMIT': 'The existing deposit or payment signing limit has insufficient capacity.',
    'ACCOUNTING_UNAVAILABLE': 'Refresh verified wallet accounting before preparing this diagnostic.',
    'ALLOWANCE_CAPACITY': 'Existing commitments leave less than 6 USDC unallocated. No original hold was changed.',
}


class VerificationRefused(ValueError):
    def __init__(self, code):
        self.code = code if code in ERRORS else 'NO_DIAGNOSTIC'
        super().__init__(ERRORS[self.code])


class FundingVerification:
    def __init__(self, broker):
        self.broker, self.policy = broker, broker.policy
        self.db = self.policy.db
        self.db.execute('''CREATE TABLE IF NOT EXISTS funding_verification (
            id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL, revision TEXT NOT NULL,
            state TEXT NOT NULL, result TEXT)''')
        self.db.commit()

    def _row(self):
        row = self.db.execute('SELECT body,revision,state,result FROM funding_verification WHERE id=1').fetchone()
        if not row:
            raise VerificationRefused('NO_DIAGNOSTIC')
        return json.loads(row[0]), row[1], row[2], json.loads(row[3]) if row[3] else None

    def status(self):
        body, revision, state, result = self._row()
        expired = body['deposit']['message']['validBefore'] <= int(time.time())
        return dict(identifier=body['identifier'], revision=revision, state=state,
                    authorization_expired=expired, needs_review=expired and state not in {'cancelled', 'expired_unused'},
                    deposit_micro_usdc=6_000_000, funding_charge_micro_usdc=1,
                    wallet=body['deposit']['wallet_address'], channel=body['voucher']['message']['channelId'],
                    receiver=body['deposit']['channel_config']['receiver'],
                    receiver_authorizer=body['deposit']['channel_config']['receiverAuthorizer'],
                    withdraw_delay_seconds=body['deposit']['channel_config']['withdrawDelay'],
                    authorization_deadline=body['deposit']['message']['validBefore'], result=result)

    def prepare(self):
        from src.custody import runtime
        runtime.require()
        if self.db.execute('SELECT 1 FROM funding_verification').fetchone():
            return self.status()  # Never renew or replace a previous diagnostic implicitly.
        rule = self.policy.settings.get('x402_batch', {})
        if rule.get('chain_id') != 84532:
            raise VerificationRefused('WRONG_NETWORK')
        wallet = address(rule['wallet_address'])
        config = dict(payer=wallet, payerAuthorizer=wallet, receiver=address(rule['receiver']),
                      receiverAuthorizer=address(rule['receiver_authorizer']),
                      token='0x036CbD53842c5426634e7929541eC2318f3dCF7e',
                      withdrawDelay=rule['withdraw_delay_seconds'], salt='0x' + secrets.token_hex(32))
        channel = compute_channel_id(ChannelConfig.from_dict(config), 84532)
        salt = '0x' + secrets.token_hex(32)
        shared = dict(wallet_address=wallet, channel_config=config)
        deposit = dict(shared, domain={'name': 'USDC', 'version': '2', 'chainId': 84532, 'verifyingContract': config['token']},
                       types=RECEIVE_AUTHORIZATION_TYPES, primary_type='ReceiveWithAuthorization', deposit_salt=salt,
                       message={'from': wallet, 'to': ERC3009_DEPOSIT_COLLECTOR_ADDRESS, 'value': 6_000_000,
                                'validAfter': 0, 'validBefore': int(time.time()) + 600,
                                'nonce': bytes32(build_erc3009_deposit_nonce(channel, salt))})
        voucher = dict(shared, domain=get_batch_settlement_eip712_domain(84532), types=VOUCHER_TYPES,
                       primary_type='Voucher', message={'channelId': channel, 'maxClaimableAmount': 1})
        body = dict(identifier=str(uuid.uuid4()), purpose='cdp_verify_only_funding_charge', deposit=deposit, voucher=voucher)
        # Existing exact policy checks, including per-payment and gross deposit limits.
        for args in (deposit, voucher):
            _slot, claims = self.policy._batch(args, replay=True)
            for scope, amount, ceiling in claims:
                if self.policy._budget_usage(scope) + amount > ceiling:
                    raise VerificationRefused('SIGNING_LIMIT')
        allocation = Allocation(self.policy)
        try:
            allocation.require_accounting_baseline(wallet, 84532, fresh=True)
        except ValueError:
            raise VerificationRefused('ACCOUNTING_UNAVAILABLE') from None
        if allocation.components()['committed'] + 6_000_000 > allocation.total():
            raise VerificationRefused('ALLOWANCE_CAPACITY')
        with self.db:
            allocation.reserve_deposit(deposit, body['identifier'])
            self.db.execute('INSERT INTO funding_verification VALUES(1,?,?,?,NULL)',
                            (canonical(body), digest(body), 'prepared'))
            self.policy._record('funding_verification', digest(body), 'prepared')
        return self.status()

    def sign(self, expected_digest):
        from src.custody import runtime
        runtime.require()
        body, revision, state, _result = self._row()
        if expected_digest != revision or state not in {'prepared', 'approved', 'signed'}:
            raise ValueError('Review the original verification terms')
        # Validate again before saving consent. Broker.dispatch still checks backup,
        # wallet adapter, policy, shared allocation, replay identity and signature journal.
        for args in (body['deposit'], body['voucher']):
            self.policy._batch(args, replay=True)
        request = {'operation': 'sign_batch_payment', 'arguments': body['deposit']}
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO approvals VALUES(?,?)', (digest(request), int(time.time())))
            self.db.execute("UPDATE funding_verification SET state='approved' WHERE id=1")
            self.policy._record('funding_verification', revision, 'human_approved_deposit_and_fee')
        deposit_signature = self.broker.dispatch(request)
        voucher_signature = self.broker.dispatch({'operation': 'sign_batch_payment', 'arguments': body['voucher']})
        with self.db:
            self.db.execute("UPDATE funding_verification SET state='signed' WHERE id=1")
        # Returned only on the enrolled human socket, never through the agent API.
        return dict(body=body, deposit_signature=deposit_signature, voucher_signature=voucher_signature)

    def record(self, expected_digest, result):
        _body, revision, state, _previous = self._row()
        if revision != expected_digest or state != 'signed':
            raise ValueError('No matching signed diagnostic')
        # Diagnostic evidence only; cannot update allocation, bills, approvals or signatures.
        from src.custody.verification_probe import validate_result
        validate_result(result)
        with self.db:
            self.db.execute('UPDATE funding_verification SET result=? WHERE id=1', (canonical(result),))
            self.policy._record('funding_verification', revision, 'diagnostic_recorded')
        return self.status()

    def cancel_unsigned(self, expected_digest):
        from src.custody import runtime
        runtime.require()
        body, revision, state, _result = self._row()
        if revision != expected_digest or state != 'prepared':
            raise ValueError('Only an unapproved diagnostic can be cancelled')
        with self.db:
            Allocation(self.policy).cancel(body['deposit'], body['identifier'])
            self.db.execute("UPDATE funding_verification SET state='cancelled' WHERE id=1")
        return self.status()

    def recover_expiry(self, expected_digest):
        from src.custody import runtime
        runtime.require()
        body, revision, state, _result = self._row()
        if revision != expected_digest or state not in {'approved', 'signed', 'expired_unused'}:
            raise ValueError('No matching approved diagnostic to recover')
        with self.db:
            Allocation(self.policy).expire(body['identifier'])
            self.db.execute("UPDATE funding_verification SET state='expired_unused' WHERE id=1")
        # Voucher high-water exposure and gross signing history are intentionally retained.
        return self.status()
