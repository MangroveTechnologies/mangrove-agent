"""Human-reviewed correction of an unused enrollment's escrow authority.

This is deliberately not key rotation for funded channels. Root routing and the
receipt pin remain unchanged; only signed, explicitly approved metadata is stored.
"""
from __future__ import annotations

import json
import re
import secrets
import time
import uuid

from src.custody import runtime
from src.custody.policy import canonical, digest
from src.custody.spending_approvals import SpendingApprovals


def metadata(policy):
    from src.config import app_config
    row = policy.db.execute('SELECT review FROM wallet_enrollment WHERE id=1').fetchone()
    return (json.loads(row[0]).get('service_metadata') if row else None) or app_config.CUSTODY_SERVICE_METADATA


def terms(policy):
    from src.config import app_config
    row = policy.db.execute('SELECT review FROM wallet_enrollment WHERE id=1').fetchone()
    approved = json.loads(row[0]).get('service_metadata') if row else None
    if approved:
        return approved
    return {'pay_to': app_config.X402_PAY_TO, 'receiver_authorizer': app_config.X402_BATCH_RECEIVER_AUTHORIZER,
            'withdraw_delay_seconds': app_config.X402_BATCH_WITHDRAW_DELAY}


class AuthorityCorrection:
    def __init__(self, policy):
        runtime.require()
        self.policy, self.db = policy, policy.db
        self.store = SpendingApprovals(policy)
        self.db.execute('CREATE TABLE IF NOT EXISTS authority_correction (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL)')
        self.db.commit()

    def _save(self, value):
        self.db.execute('INSERT INTO authority_correction VALUES(1,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value',
                        (canonical(value),))

    def _load(self):
        row = self.db.execute('SELECT value FROM authority_correction WHERE id=1').fetchone()
        return json.loads(row[0]) if row else None

    def begin(self):
        prior = self._load()
        if prior and prior.get('state') == 'approved':
            return {'approved': True, 'review_digest': prior['review_digest']}
        value = {'state': 'challenge', 'challenge': secrets.token_hex(32), 'expires_at': int(time.time()) + 300}
        with self.db:
            self._save(value)
        return {'url': self.store._destination()[0] + '/api/v1/wallet-approvals/public-key?challenge=' + value['challenge']}

    def _verify(self, candidate, challenge):
        from cryptography.exceptions import InvalidSignature
        current = metadata(self.policy)
        fields = {'version', 'algorithm', 'public_key', 'service_origin', 'chain_id', 'pay_to',
                  'receiver_authorizer', 'withdraw_delay_seconds', 'challenge'}
        if not isinstance(candidate, dict) or set(candidate) != fields | {'signature'}:
            raise ValueError('Invalid service metadata')
        if any(candidate[k] != current[k] for k in fields - {'challenge', 'receiver_authorizer'}):
            raise ValueError('Only an escrow authority correction is supported')
        authority = candidate['receiver_authorizer']
        if (candidate['challenge'] != challenge or not isinstance(authority, str)
                or not re.fullmatch(r'0x[0-9a-f]{40}', authority) or int(authority, 16) == 0
                or authority == current['receiver_authorizer']):
            raise ValueError('Service authority or challenge is invalid or unchanged')
        try:
            self.store._receipt_key().verify(bytes.fromhex(candidate['signature']),
                ('Mangrove custody enrollment v1\n' + canonical({k: candidate[k] for k in fields})).encode('ascii'))
        except (ValueError, TypeError, InvalidSignature):
            raise ValueError('Service metadata signature is invalid') from None

    def _snapshot(self, candidate):
        from src.custody.guided_setup import GuidedSetup
        if self.policy._base_settings.get('x402') or self.policy._base_settings.get('x402_batch'):
            raise ValueError('Administrator-authored payment rules cannot be corrected here')
        row = self.db.execute('SELECT review,base_revision FROM wallet_enrollment WHERE id=1').fetchone()
        if not row or row[1] != digest(self.policy._base_settings):
            raise ValueError('A valid existing enrollment is required')
        if self.db.execute("SELECT 1 FROM audit WHERE operation IN ('sign_batch_payment','sign_batch_withdrawal') AND outcome IN ('signed','replayed','reserved','replacement_reserved') LIMIT 1").fetchone():
            raise ValueError('Signed or uncertain batch operations require channel recovery')
        if self.db.execute("SELECT 1 FROM spending_requests WHERE state IN ('pending','approved_pending_sync') LIMIT 1").fetchone():
            raise ValueError('Resolve pending spending approvals first')
        # Never change an authority after an escrow approval, even after expiry.
        from src.custody.action_requests import ActionRequests
        ActionRequests(self.policy)
        if self.db.execute("SELECT 1 FROM escrow_review_requests WHERE state='approved' LIMIT 1").fetchone():
            raise ValueError('Approved deposits require original channel recovery')
        enrollment = json.loads(row[0])
        guide = GuidedSetup(self.policy)
        state = guide._load()
        plan = state.get('plan')
        if (not plan or plan['state'] != 'needs_review' or plan.get('transaction')
                or plan.get('deposit_id') or plan.get('funding_request')
                or plan['summary']['wallet_address'] != enrollment['wallet_address']):
            raise ValueError('Only an unprepared first-funding setup can be corrected')
        for raw, in self.db.execute('SELECT request FROM escrow_review_requests'):
            request = json.loads(raw)['arguments']
            config = request['channel_config']
            if (config['receiverAuthorizer'].lower() != candidate['receiver_authorizer']
                    or request['wallet_address'].lower() != enrollment['wallet_address']
                    or request['message']['value'] != plan['summary']['funding_micro_usd']):
                raise ValueError('An existing unsigned deposit has different terms; preserve its identity')
        used = self.store._used()
        limits = guide._limits(enrollment['wallet_address'])
        if limits['total_micro_usd'] != plan['summary']['total_limit_micro_usd']:
            raise ValueError('The existing allowance must be active and unchanged')
        return {'enrollment': enrollment, 'plan': plan, 'used': used, 'limits': limits,
                'base_revision': row[1], 'escrow_requests': [tuple(r) for r in self.db.execute('SELECT * FROM escrow_review_requests ORDER BY identifier,revision')]}

    def _empty_channels(self, candidate, wallet):
        from src.custody.guided_setup import read_balances
        for selected in (terms(self.policy), candidate):
            balance = read_balances(wallet, service_terms=selected, finalized=True)
            if balance['escrow_deposited_micro_usd'] or balance['escrow_claimed_micro_usd'] or balance['withdraw_requested_at']:
                raise ValueError('Existing escrow funds or withdrawals require original channel recovery')

    def review(self, candidate):
        value = self._load()
        if not value or value['state'] != 'challenge' or value['expires_at'] < int(time.time()):
            raise ValueError('Start a fresh authority review')
        self._verify(candidate, value['challenge'])
        snapshot = self._snapshot(candidate)
        self._empty_channels(candidate, snapshot['enrollment']['wallet_address'])
        review = {'old_authority': terms(self.policy)['receiver_authorizer'], 'new_authority': candidate['receiver_authorizer'],
                  'wallet_address': snapshot['enrollment']['wallet_address'], 'pay_to': candidate['pay_to'],
                  'chain_id': candidate['chain_id'], 'service_origin': candidate['service_origin'],
                  'total_limit_micro_usd': snapshot['limits']['total_micro_usd'],
                  'max_payment_micro_usd': snapshot['limits']['max_payment_micro_usd'],
                  'used_micro_usd': snapshot['used'], 'funding_micro_usd': snapshot['plan']['summary']['funding_micro_usd'],
                  'plan_id': snapshot['plan']['id']}
        value.update(state='review', metadata=candidate, snapshot_digest=digest(snapshot), review=review)
        value['review_digest'] = digest(value)
        with self.db:
            self._save(value)
        return {**review, 'review_digest': value['review_digest']}

    def approve(self, expected_digest):
        value = self._load()
        if not value or value.get('review_digest') != expected_digest:
            raise ValueError('Review the exact authority correction')
        if value['state'] == 'approved':
            return self._resume(value)
        if value['state'] != 'review' or value['expires_at'] < int(time.time()):
            raise ValueError('Authority review expired')
        self._verify(value['metadata'], value['challenge'])
        snapshot = self._snapshot(value['metadata'])
        if digest(snapshot) != value['snapshot_digest']:
            raise ValueError('Wallet policy or setup changed; review again')
        self._empty_channels(value['metadata'], snapshot['enrollment']['wallet_address'])
        from src.custody.audit_sync import record_local_event
        from src.custody.guided_setup import GuidedSetup
        enrollment = snapshot['enrollment']
        enrollment['service_metadata'] = value['metadata']
        enrollment['escrow_limits']['receiver_authorizer'] = value['metadata']['receiver_authorizer']
        enrollment['total_limit_micro_usd'] = snapshot['limits']['total_micro_usd']
        enrollment['usage_micro_usd'] = snapshot['used']
        identifier = str(uuid.uuid5(uuid.NAMESPACE_URL, 'mangrove-enrollment:' + digest(enrollment)))
        guide = GuidedSetup(self.policy)
        state = guide._load()
        plan = state['plan']
        plan['summary']['receiver_authorizer'] = value['metadata']['receiver_authorizer']
        plan.update(state='permissions_pending', approval_id=identifier, error_code=None, enrollment=None)
        value.update(state='approved', approval_id=identifier)
        with self.db:
            self.db.execute('UPDATE wallet_enrollment SET review=? WHERE id=1', (canonical(enrollment),))
            from src.custody.wallet_enrollment import retain_current
            retain_current(self.db)
            value['approved_base_digest'] = digest(self.policy.approval_base_settings)
            value['approved_summary_digest'] = digest(plan['summary'])
            plan['review_digest'] = digest({'summary': plan['summary'], 'base': self.policy.approval_base_settings, 'enrollment': None})
            state['balance'] = None
            self.db.execute('UPDATE guided_wallet_setup SET value=? WHERE id=1', (canonical(state),))
            self._save(value)
            record_local_event(self.policy, identifier, 'policy_enrollment', 'approved',
                {'request_digest': expected_digest, 'wallet_address': enrollment['wallet_address'],
                 'chain_id': enrollment['chain_id'], 'amount_micro_usd': enrollment['total_limit_micro_usd'],
                 'recipient': enrollment['payee']}, commit=False)
        return self._resume(value)

    def _resume(self, value):
        review = value['review']
        from src.custody.guided_setup import GuidedSetup
        plan = GuidedSetup(self.policy)._load().get('plan') or {}
        if (digest(self.policy.approval_base_settings) != value['approved_base_digest']
                or plan.get('id') != review['plan_id']
                or digest(plan.get('summary')) != value['approved_summary_digest']):
            raise ValueError('Approved authority correction no longer matches the current policy or setup')
        record = self.store.propose(value['approval_id'], review['wallet_address'], review['chain_id'], review['total_limit_micro_usd'])
        if record['state'] == 'pending':
            record = self.store.approve(record['approval_id'], record['revision'])
        elif record['state'] == 'approved_pending_sync':
            record = self.store.sync(record['approval_id'])
        return {'state': record['state'], 'approval_id': record['approval_id'], 'plan_id': review['plan_id']}
