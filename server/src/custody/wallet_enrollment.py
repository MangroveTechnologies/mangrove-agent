"""Human-only payment permissions; deposits retain their separate exact approval."""
from __future__ import annotations

import copy
import json
import re
import uuid

from src.custody.policy import canonical, digest, integer


def initialize(db):
    db.execute('CREATE TABLE IF NOT EXISTS wallet_installation_identity '
               '(id INTEGER PRIMARY KEY CHECK(id=1), nonce TEXT NOT NULL)')
    db.execute('INSERT OR IGNORE INTO wallet_installation_identity VALUES(1,?)', (str(uuid.uuid4()),))
    db.execute('''CREATE TABLE IF NOT EXISTS wallet_enrollment (
        id INTEGER PRIMARY KEY CHECK(id=1), review TEXT NOT NULL,
        base_revision TEXT NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS wallet_enrollments (
        wallet TEXT NOT NULL, chain INTEGER NOT NULL, origin TEXT NOT NULL,
        review TEXT NOT NULL, base_revision TEXT NOT NULL,
        PRIMARY KEY(wallet,chain,origin))''')
    # Migrate complete custody-owned evidence only, never infer permissions
    # from balances, payment history or a server spending-limit receipt.
    retain_current(db)


def retain_current(db):
    """Retain the active enrollment inside the caller's transaction."""
    row = db.execute('SELECT review,base_revision FROM wallet_enrollment WHERE id=1').fetchone()
    if row:
        review = json.loads(row[0])
        db.execute('INSERT INTO wallet_enrollments VALUES(?,?,?,?,?) '
                   'ON CONFLICT(wallet,chain,origin) DO UPDATE SET '
                   'review=excluded.review,base_revision=excluded.base_revision',
                   (review['wallet_address'].lower(), review['chain_id'], review['service_origin'], row[0], row[1]))


def activate_retained(policy, wallet, chain, origin):
    """Restore exact reviewed terms; selection and policy must commit together."""
    from src.custody import runtime
    runtime.require()
    retain_current(policy.db)
    row = policy.db.execute('SELECT review,base_revision FROM wallet_enrollments '
                            'WHERE wallet=? AND chain=? AND origin=?',
                            (wallet.lower(), chain, origin)).fetchone()
    if row is None:
        return False
    review = json.loads(row[0])
    if (review['wallet_address'].lower() != wallet.lower() or review['chain_id'] != chain
            or review['service_origin'] != origin):
        raise ValueError('Retained wallet enrollment scope is inconsistent')
    policy.db.execute('INSERT INTO wallet_enrollment VALUES(1,?,?) ON CONFLICT(id) '
                      'DO UPDATE SET review=excluded.review,base_revision=excluded.base_revision', tuple(row))
    return True


def settings(policy):
    base = policy._base_settings
    row = policy.db.execute('SELECT review,base_revision FROM wallet_enrollment WHERE id=1').fetchone()
    if row is None:
        return base
    review = json.loads(row[0])
    result = copy.deepcopy(base)
    # Enrollment does not modify unrelated trading/gas/marketplace permissions.
    # The total is zero until SpendingApprovals verifies the server receipt.
    valid = row[1] == digest(base)
    result['x402'] = dict(wallet_address=review['wallet_address'], chain_id=review['chain_id'],
                          payees=[review['payee']] if valid else [],
                          max_payment_micro_usd=review['per_payment_micro_usd'] if valid else 0,
                          lifetime_micro_usd=0, max_validity_seconds=300)
    if 'escrow_limits' in review:
        result['x402_batch'] = dict(review['escrow_limits'], wallet_address=review['wallet_address'],
                                    chain_id=review['chain_id'], receiver=review['payee'] if valid else '',
                                    max_payment_micro_usd=review['per_payment_micro_usd'] if valid else 0,
                                    lifetime_micro_usd=0)
    result['siwx_origins'] = [review['service_origin']] if valid else []
    result['identity_chains'] = [f"eip155:{review['chain_id']}"] if valid else []
    result['identity_wallets'] = [review['wallet_address']] if valid else []
    result['enrollment_revision'] = digest(review)
    return result


def record_activation(policy, identifier):
    row = policy.db.execute('SELECT review FROM wallet_enrollment WHERE id=1').fetchone()
    if row is None:
        return
    review = json.loads(row[0])
    reviewed = digest(review)
    if str(uuid.uuid5(uuid.NAMESPACE_URL, 'mangrove-enrollment:' + reviewed)) != identifier:
        return
    from src.custody.audit_sync import record_local_event
    record_local_event(policy, identifier, 'policy_enrollment', 'completed',
                       _audit_details(review), event_id=str(uuid.uuid5(uuid.UUID(identifier), 'completed')), commit=False)


def _audit_details(review):
    return {'request_digest': digest(review), 'wallet_address': review['wallet_address'],
            'chain_id': review['chain_id'], 'amount_micro_usd': review['total_limit_micro_usd'],
            'recipient': review['payee']}


class Enrollment:
    def __init__(self, policy):
        self.policy = policy

    def review(self, wallet_address, per_payment_micro_usd, total_limit_micro_usd):
        from src.config import app_config
        from src.custody import runtime
        from src.custody.spending_approvals import MAX_LIMIT, SpendingApprovals
        from src.services import wallet_manager
        runtime.require()
        if not isinstance(wallet_address, str) or not re.fullmatch(r'0x[0-9a-fA-F]{40}', wallet_address):
            raise ValueError('Select a valid wallet')
        per_payment = integer(per_payment_micro_usd, minimum=1)
        total = integer(total_limit_micro_usd)
        if not per_payment <= total <= MAX_LIMIT:
            raise ValueError('Per-payment limit must fit within the total allowance')
        network = str(app_config.X402_NETWORK)
        if network not in {'eip155:8453', 'eip155:84532'}:
            raise ValueError('Protected payment network is unsupported')
        chain = int(network.split(':')[1])
        wallet = next((w for w in wallet_manager.list_wallets() if w.address.lower() == wallet_address.lower()
                       and w.chain == 'evm' and w.chain_id == chain), None)
        if wallet is None:
            raise ValueError('Wallet does not match the protected payment network')
        wallet_manager.require_backup_confirmed(wallet.address)
        payee = str(app_config.X402_PAY_TO)
        if not re.fullmatch(r'0x[0-9a-fA-F]{40}', payee) or int(payee, 16) == 0:
            raise ValueError('Protected payment receiver is invalid')
        from src.custody.service_authority import metadata as approved_metadata
        from src.custody.service_authority import terms
        authorizer = str(terms(self.policy)['receiver_authorizer'] or payee)
        if not re.fullmatch(r'0x[0-9a-fA-F]{40}', authorizer) or int(authorizer, 16) == 0:
            raise ValueError('Protected escrow authorizer is invalid')
        from x402.mechanisms.evm.batch_settlement.constants import MAX_WITHDRAW_DELAY, MIN_WITHDRAW_DELAY
        delay = integer(getattr(app_config, 'X402_BATCH_WITHDRAW_DELAY', 86400), minimum=1)
        if not MIN_WITHDRAW_DELAY <= delay <= MAX_WITHDRAW_DELAY:
            raise ValueError('Protected escrow withdrawal delay is invalid')
        store = SpendingApprovals(self.policy)
        key = store._receipt_key()
        metadata = approved_metadata(self.policy)
        fields = {'version', 'algorithm', 'public_key', 'service_origin', 'chain_id',
                  'pay_to', 'receiver_authorizer', 'withdraw_delay_seconds', 'challenge'}
        if not isinstance(metadata, dict) or set(metadata) != fields | {'signature'}:
            raise ValueError('Verified service enrollment metadata is required')
        if not isinstance(metadata['challenge'], str) or not re.fullmatch(r'[0-9a-f]{64}', metadata['challenge']):
            raise ValueError('Installation metadata requires the reviewed fresh enrollment challenge')
        from cryptography.exceptions import InvalidSignature
        try:
            key.verify(bytes.fromhex(metadata['signature']),
                       ('Mangrove custody enrollment v1\n' + canonical({k: metadata[k] for k in fields})).encode('ascii'))
        except (ValueError, TypeError, InvalidSignature):
            raise ValueError('Service enrollment metadata signature is invalid') from None
        if (type(metadata['version']) is not int or metadata['version'] != 1
                or metadata['algorithm'] != 'Ed25519'
                or metadata['public_key'] != self.policy._base_settings['approval_receipt_public_key']
                or type(metadata['chain_id']) is not int or metadata['chain_id'] != chain
                or metadata['service_origin'] != store._destination()[0]
                or metadata['pay_to'] != payee.lower() or metadata['receiver_authorizer'] != authorizer.lower()
                or type(metadata['withdraw_delay_seconds']) is not int or metadata['withdraw_delay_seconds'] != delay):
            raise ValueError('Protected payment configuration does not match signed service metadata')
        used = store._used(wallet_address, chain)
        from src.custody.allocation import Allocation
        if total < max(used, Allocation(self.policy).components(wallet_address, chain)['committed']):
            raise ValueError('Allowance cannot erase previously authorized spending')
        # Existing administrator rules are not silently replaced by enrollment.
        if self.policy._base_settings.get('x402') or self.policy._base_settings.get('x402_batch'):
            raise ValueError('Existing administrator payment rules require spending-limit review, not fresh enrollment')
        installation = self.policy.db.execute('SELECT nonce FROM wallet_installation_identity WHERE id=1').fetchone()
        if not installation or str(uuid.UUID(installation[0])) != installation[0]:
            raise ValueError('Installation enrollment identity is unavailable')
        result = dict(installation_nonce=installation[0], wallet_address=wallet.address.lower(), chain_id=chain,
                      service_origin=store._destination()[0], payee=payee.lower(),
                      per_payment_micro_usd=per_payment, total_limit_micro_usd=total,
                      payment_schemes=['exact', 'batch'], policy_scope='custody_lifetime',
                      escrow_limits={'receiver_authorizer': authorizer.lower(), 'withdraw_delay_seconds': delay,
                                     'max_deposit_micro_usd': total, 'lifetime_deposit_micro_usd': total,
                                     'max_channel_micro_usd': total},
                      base_revision=digest(self.policy._base_settings), usage_micro_usd=used)
        existing = self.policy.db.execute('SELECT review FROM wallet_enrollment WHERE id=1').fetchone()
        if existing and json.loads(existing[0]).get('service_metadata'):
            result['service_metadata'] = metadata
        # A pre-upgrade human approval may have committed its enrollment before
        # the spending request was persisted. Preserve that exact durable
        # identity across the crash/retry gap instead of inventing a replacement.
        legacy = json.loads(existing[0]) if existing else None
        if (legacy and 'installation_nonce' not in legacy
                and legacy == {k: v for k, v in result.items() if k != 'installation_nonce'}):
            result.pop('installation_nonce')
        return {**result, 'review_digest': digest(result)}

    def approve(self, review_digest, wallet_address, per_payment_micro_usd, total_limit_micro_usd):
        from src.custody.spending_approvals import SpendingApprovals
        current = self.review(wallet_address, per_payment_micro_usd, total_limit_micro_usd)
        if current.pop('review_digest') != review_digest:
            raise ValueError('Enrollment terms or spending changed; review again')
        identifier = str(uuid.uuid5(uuid.NAMESPACE_URL, 'mangrove-enrollment:' + review_digest))
        db = self.policy.db
        db.execute('BEGIN IMMEDIATE')
        try:
            if SpendingApprovals(self.policy)._used(wallet_address, current['chain_id']) != current['usage_micro_usd']:
                raise ValueError('Spending changed; review again')
            waiting = db.execute("SELECT id FROM spending_requests WHERE state='approved_pending_sync'").fetchone()
            if waiting and waiting[0] != identifier:
                raise ValueError('Synchronize the previous approval before changing wallet permissions')
            retain_current(db)
            db.execute('INSERT INTO wallet_enrollment VALUES(1,?,?) ON CONFLICT(id) '
                       'DO UPDATE SET review=excluded.review,base_revision=excluded.base_revision',
                       (canonical(current), digest(self.policy._base_settings)))
            retain_current(db)
            from src.custody.audit_sync import record_local_event
            # A retry of the same enrollment never invents a new human action.
            event_id = str(uuid.uuid5(uuid.UUID(identifier), 'approved'))
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='human_action_events'").fetchone()
            recorded = exists and db.execute('SELECT 1 FROM human_action_events WHERE id=?', (event_id,)).fetchone()
            if not recorded:
                record_local_event(self.policy, identifier, 'policy_enrollment', 'approved',
                                   _audit_details(current), event_id=event_id, commit=False)
            db.commit()
        except Exception:
            db.rollback()
            raise
        # Human enrollment first authorizes identity-only discovery. Payment
        # limits remain zero until a separately acknowledged spending receipt.
        # Imported escrow must be discovered before approving that receipt.
        from src.custody.allocation import Allocation
        allocation = Allocation(self.policy)
        try:
            allocation.require_accounting_baseline(wallet_address, current['chain_id'], fresh=True)
        except ValueError:
            from src.custody.accounting_refresh import refresh_accounting
            refresh_accounting(self.policy, wallet_address, current['chain_id'])
            allocation.require_accounting_baseline(wallet_address, current['chain_id'], fresh=True)
        store = SpendingApprovals(self.policy)
        existing_request = db.execute('SELECT 1 FROM spending_requests WHERE id=?', (identifier,)).fetchone()
        if not existing_request:
            from src.custody.approval_recovery import recover_for_enrollment
            recover_for_enrollment(store, wallet_address, current['chain_id'])
        record = store.propose(identifier, wallet_address, current['chain_id'], total_limit_micro_usd)
        if record['state'] == 'pending':
            return store.approve(identifier, record['revision'])
        if record['state'] == 'approved_pending_sync':
            return store.sync(identifier)
        return record
