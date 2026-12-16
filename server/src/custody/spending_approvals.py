"""Human-reviewed lifetime-limit changes; agent RPC can propose/read, never approve.

A wallet signature authenticates a narrowly domain-separated audit receipt. It
is not a transaction, installation attestation, deposit, or paid-tool credential.
The old limit stays active until the protected process receives server ACK.
"""
from __future__ import annotations

import copy
import json
import re
import time
import uuid
from urllib.parse import urlsplit

from src.custody import receipt_transport
from src.custody.policy import canonical, digest, integer

DOMAIN = 'Mangrove wallet approval v1\n'
MAX_LIMIT = 1_000_000_000_000


def initialize(db):
    from src.custody.wallet_enrollment import initialize as initialize_enrollment
    initialize_enrollment(db)
    from src.custody.approval_recovery import initialize as initialize_recovery
    initialize_recovery(db)
    db.executescript('''
        CREATE TABLE IF NOT EXISTS spending_requests (
            id TEXT PRIMARY KEY, request TEXT NOT NULL, revision TEXT NOT NULL,
            base_revision TEXT NOT NULL, state TEXT NOT NULL, signature TEXT, receipt TEXT);
        CREATE TABLE IF NOT EXISTS spending_active (
            scope TEXT PRIMARY KEY, request_id TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS spending_delivery (
            request_id TEXT PRIMARY KEY, attempts INTEGER NOT NULL,
            retry_at INTEGER NOT NULL, error_code TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS human_events (
            id INTEGER PRIMARY KEY, at INTEGER NOT NULL, kind TEXT NOT NULL,
            request_id TEXT NOT NULL, revision TEXT NOT NULL, outcome TEXT NOT NULL);
    ''')
    db.commit()


def effective_settings(policy):
    """Overlay only the human-approved cap, never recipients or other guards."""
    settings = policy.approval_base_settings
    rows = policy.db.execute('''SELECT r.request, r.base_revision FROM spending_active a
        JOIN spending_requests r ON r.id=a.request_id WHERE r.state='active' ''').fetchall()
    enrolled_batch = 'enrollment_revision' in settings and bool(settings.get('x402_batch'))
    if not rows and not enrolled_batch:
        return settings
    effective = copy.deepcopy(settings)
    if enrolled_batch:
        effective['x402_batch']['max_deposit_micro_usd'] = 0
        effective['x402_batch']['lifetime_deposit_micro_usd'] = 0
    for raw, base_revision in rows:
        request = json.loads(raw)
        for key in ('x402', 'x402_batch'):
            rule = effective.get(key, {})
            if (rule.get('wallet_address', '').lower() == request['wallet_address']
                    and rule.get('chain_id') == request['chain_id']):
                # A separately edited base policy invalidates the approval. Do
                # not silently fall back to a possibly larger base allowance.
                rule['lifetime_micro_usd'] = (request['total_limit_micro_usd']
                                             if digest(settings) == base_revision else 0)
                if key == 'x402_batch' and enrolled_batch and digest(settings) == base_revision:
                    for limit in ('max_deposit_micro_usd', 'lifetime_deposit_micro_usd'):
                        rule[limit] = settings[key][limit]
    return effective


class SpendingApprovals:
    def __init__(self, policy):
        self.policy = policy
        self.db = policy.db

    def _event(self, record, outcome):
        self.db.execute('INSERT INTO human_events(at,kind,request_id,revision,outcome) VALUES(?,?,?,?,?)',
                        (int(time.time()), 'spending_limit', record['approval_id'], record['revision'], outcome))

    def _used(self, wallet=None, chain=None):
        # Explicit administrator policies retain their original installation
        # ceiling. Guided enrollment grants wallet-specific permission.
        if ('enrollment_revision' not in self.policy.approval_base_settings
                and any(self.policy._base_settings.get(k) for k in ('x402', 'x402_batch'))):
            from src.custody.allocation import Allocation
            return max(self.policy._global_budget_usage('x402'), Allocation(self.policy).usage(wallet, chain))
        from src.custody.allocation import Allocation
        return Allocation(self.policy).usage(wallet, chain)

    def _scope(self, wallet, chain):
        return f'{wallet}:{chain}'

    def _active(self, wallet, chain):
        row = self.db.execute('SELECT request_id FROM spending_active WHERE scope=?',
                              (self._scope(wallet, chain),)).fetchone()
        return self._get(row[0]) if row else None

    def _get(self, identifier):
        identifier = str(uuid.UUID(identifier))
        row = self.db.execute('SELECT request, revision, state FROM spending_requests WHERE id=?', (identifier,)).fetchone()
        if row is None:
            raise ValueError('Approval request not found')
        request = json.loads(row[0])
        state = row[2]
        if state == 'pending' and request['expires_at'] <= int(time.time()):
            state = 'expired'
        result = {'approval_id': identifier, 'request': request, 'revision': row[1], 'state': state}
        if state == 'approved_pending_sync':
            delivery = self.db.execute('SELECT attempts,retry_at,error_code FROM spending_delivery WHERE request_id=?', (identifier,)).fetchone()
            if delivery:
                result.update(delivery_status='needs_review' if delivery[0] >= 5 else 'retry_pending',
                              retry_at=delivery[1], delivery_error=delivery[2])
        return result

    def _terms(self, wallet, chain):
        if not isinstance(wallet, str) or not re.fullmatch(r'0x[0-9a-fA-F]{40}', wallet):
            raise ValueError('Invalid wallet')
        if type(chain) is not int or chain not in {8453, 84532}:
            raise ValueError('Unsupported network')
        rules = [r for k in ('x402', 'x402_batch') if (r := self.policy.settings.get(k, {}))
                 and r.get('wallet_address', '').lower() == wallet.lower() and r.get('chain_id') == chain]
        if not rules:
            raise ValueError('Configure independent wallet, recipient and network permissions first')
        # The existing journal is shared across exact and batch payments. Refuse
        # ambiguous limits rather than widening either rule behind the screen.
        caps = {integer(r.get('lifetime_micro_usd', 0)) for r in rules}
        payments = {integer(r.get('max_payment_micro_usd', 0)) for r in rules}
        if len(caps) != 1 or len(payments) != 1:
            raise ValueError('Existing payment policies need independent reconciliation')
        return caps.pop(), payments.pop()

    def status(self, wallet_address, chain_id):
        cap, per_payment = self._terms(wallet_address, chain_id)
        active = self._active(wallet_address.lower(), chain_id)
        valid = not active or self.db.execute('SELECT base_revision FROM spending_requests WHERE id=?',
                                              (active['approval_id'],)).fetchone()[0] == digest(self.policy.approval_base_settings)
        from src.custody.approval_recovery import previous_revision
        revision = previous_revision(self, wallet_address.lower(), chain_id,
                                     active['revision'] if active else digest(self.policy.approval_base_settings))
        return {'wallet_address': wallet_address.lower(), 'chain_id': chain_id,
                'total_limit_micro_usd': cap, 'max_payment_micro_usd': per_payment,
                'usage_micro_usd': self._used(wallet_address, chain_id),
                'remaining_micro_usd': max(0, cap - self._used(wallet_address, chain_id)),
                'revision': revision,
                'active_approval_id': active['approval_id'] if active else None,
                'policy_valid': valid,
                'budget_scope': 'custody_lifetime', 'accounting_version': 2,
                'allocation_scope': 'wallet_chain',
                'signing_scope': 'wallet_chain' if 'enrollment_revision' in self.policy.approval_base_settings else 'installation',
                'escrow_funded': False}

    def propose(self, approval_id, wallet_address, chain_id, total_limit_micro_usd):
        self._receipt_key()
        identifier = str(uuid.UUID(approval_id))
        cap = integer(total_limit_micro_usd)
        if cap > MAX_LIMIT:
            raise ValueError('Limit is too large')
        self.db.execute('BEGIN IMMEDIATE')
        try:
            old = self.db.execute('SELECT id FROM spending_requests WHERE id=?', (identifier,)).fetchone()
            if old:
                record = self._get(identifier)
                request = record['request']
                if (request['wallet_address'] != wallet_address.lower() or request['chain_id'] != chain_id
                        or request['total_limit_micro_usd'] != cap):
                    raise ValueError('Request ID already belongs to different terms')
                self.db.commit()
                return record
            status = self.status(wallet_address, chain_id)
            if not 0 < status['max_payment_micro_usd'] <= MAX_LIMIT:
                raise ValueError('A supported positive per-payment policy is required')
            from src.custody.allocation import Allocation
            Allocation(self.policy).require_accounting_baseline(wallet_address, chain_id, fresh=True)
            if cap < max(status['usage_micro_usd'], Allocation(self.policy).components(wallet_address, chain_id)['committed']):
                raise ValueError('New allowance cannot erase already authorized spending')
            if self.db.execute("SELECT count(*) FROM spending_requests WHERE state='pending' AND json_extract(request,'$.expires_at')>?",
                               (int(time.time()),)).fetchone()[0] >= 50:
                raise ValueError('Review existing pending requests first')
            now = int(time.time())
            request = {'version': 1, 'approval_id': identifier, 'kind': 'spending_limit',
                       'wallet_address': wallet_address.lower(), 'chain_id': chain_id,
                       'service_origin': self._destination()[0], 'previous_revision': status['revision'],
                       'total_limit_micro_usd': cap, 'max_payment_micro_usd': status['max_payment_micro_usd'],
                       'usage_micro_usd': status['usage_micro_usd'], 'created_at': now, 'expires_at': now + 86400}
            self.db.execute('INSERT INTO spending_requests VALUES(?,?,?,?,?,NULL,NULL)',
                            (identifier, canonical(request), digest(request), digest(self.policy.approval_base_settings), 'pending'))
            record = self._get(identifier)
            self._event(record, 'requested')
            self.db.commit()
            return record
        except Exception:
            self.db.rollback()
            raise

    def list_requests(self):
        return [self._get(row[0]) for row in self.db.execute(
            'SELECT id FROM spending_requests ORDER BY rowid DESC LIMIT 100').fetchall()]

    def history_page(self, wallet_address, chain_id, before=None):
        from src.custody.history import page, scope
        rows = self.db.execute("SELECT id,rowid FROM spending_requests "
            "WHERE lower(json_extract(request,'$.wallet_address'))=? "
            "AND json_extract(request,'$.chain_id')=? AND rowid<? ORDER BY rowid DESC LIMIT 51",
            scope(wallet_address, chain_id, before)).fetchall()
        return page(rows, self._get)

    def review(self, identifier):
        record = self._get(identifier)
        terms = record['request']
        cap, _ = self._terms(terms['wallet_address'], terms['chain_id'])
        return {**record, 'current_usage_micro_usd': self._used(terms['wallet_address'], terms['chain_id']), 'current_total_limit_micro_usd': cap}

    def _human(self):
        from src.custody import runtime
        runtime.require()
        # Deliberately not dispatched by Broker. OS identity plus independent
        # protected UI are the approval boundary; a TTY/confirm field is not.

    def reject(self, identifier, expected_digest):
        self._human()
        self.db.execute('BEGIN IMMEDIATE')
        try:
            record = self._get(identifier)
            if record['revision'] != expected_digest or record['state'] != 'pending':
                raise ValueError('Request changed or is no longer pending')
            self.db.execute("UPDATE spending_requests SET state='rejected' WHERE id=?", (identifier,))
            self._event(record, 'rejected')
            self.db.commit()
            return self._get(identifier)
        except Exception:
            self.db.rollback()
            raise

    def approve(self, identifier, expected_digest):
        self._human()
        self.db.execute('BEGIN IMMEDIATE')
        try:
            record = self._get(identifier)
            request = record['request']
            if record['revision'] != expected_digest or record['state'] != 'pending':
                raise ValueError('Request changed, expired or is no longer pending')
            current = self.status(request['wallet_address'], request['chain_id'])
            base = self.db.execute('SELECT base_revision FROM spending_requests WHERE id=?', (identifier,)).fetchone()[0]
            if current['revision'] != request['previous_revision'] or base != digest(self.policy.approval_base_settings):
                raise ValueError('Policy changed; request a new review')
            from src.custody.allocation import Allocation
            Allocation(self.policy).require_accounting_baseline(request['wallet_address'], request['chain_id'], fresh=True)
            if request['total_limit_micro_usd'] < max(current['usage_micro_usd'], Allocation(self.policy).components(request['wallet_address'], request['chain_id'])['committed']):
                raise ValueError('Spending advanced beyond this allowance; request a new review')
            waiting = self.db.execute("SELECT 1 FROM spending_requests WHERE state='approved_pending_sync'").fetchone()
            if waiting:
                raise ValueError('Synchronize the previously approved request first')
            from eth_account.messages import encode_defunct

            from src.services import wallet_manager
            # Receipts use lowercase canonical addresses; the protected wallet
            # database retains checksummed addresses and matches them exactly.
            wallet = next((w for w in wallet_manager.list_wallets()
                           if w.address.lower() == request['wallet_address']
                           and w.chain == 'evm' and w.chain_id == request['chain_id']), None)
            if wallet is None:
                raise ValueError('Approval wallet or network is unavailable')
            self._receipt_key()
            wallet_manager.require_backup_confirmed(wallet.address)
            secret = wallet_manager._load_secret(wallet.address)
            try:
                signature = wallet_manager._account_from_secret(secret).sign_message(
                    encode_defunct(text=DOMAIN + canonical(request))).signature.hex()
            finally:
                del secret
            signature = '0x' + signature.removeprefix('0x')
            self.db.execute("UPDATE spending_requests SET state='approved_pending_sync',signature=? WHERE id=?",
                            (signature, identifier))
            self._event(record, 'approved_pending_sync')
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        return self.sync(identifier)

    def _receipt_key(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        value = self.policy._base_settings.get('approval_receipt_public_key', '')
        if not isinstance(value, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', value):
            raise ValueError('An independently provisioned server receipt public key is required')
        return Ed25519PublicKey.from_public_bytes(bytes.fromhex(value))

    def _destination(self):
        from src.config import app_config
        from src.shared.clients.mangrove import _payment_destination
        base = _payment_destination(app_config)['base_url'].rstrip('/')
        parsed = urlsplit(base)
        if (parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path != '/api/v1' or not parsed.hostname
                or (parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in {'localhost', '127.0.0.1'}))):
            raise ValueError('Protected approval destination is invalid')
        return f'{parsed.scheme}://{parsed.netloc}', base + '/wallet-approvals/receipts'

    def sync(self, identifier):
        self._human()
        record = self._get(identifier)
        if record['state'] == 'active':
            return record
        if record['state'] != 'approved_pending_sync':
            raise ValueError('Only independently approved receipts can synchronize')
        origin, endpoint = self._destination()
        if origin != record['request']['service_origin']:
            raise ValueError('Protected service destination changed; administrator review required')
        signature = self.db.execute('SELECT signature FROM spending_requests WHERE id=?', (identifier,)).fetchone()[0]
        import httpx
        from cryptography.exceptions import InvalidSignature
        # TLS/default certificate validation; no environment proxy or redirects.
        # The signed receipt stays in custody, so an agent cannot forge the ACK.
        try:
            response = receipt_transport.post_json(
                endpoint, {'approval': record['request'], 'signature': signature}, timeout_seconds=10)
            receipt = response.json()
            acknowledged = {key: receipt[key] for key in ('approval_id', 'revision', 'status', 'recorded_at')}
            self._receipt_key().verify(
                bytes.fromhex(receipt['signature'].removeprefix('0x')),
                ('Mangrove approval acknowledgment v1\n' + canonical(acknowledged)).encode())
            if (receipt.get('approval_id') != identifier or receipt.get('revision') != record['revision']
                    or receipt.get('status') not in {'recorded', 'expired', 'conflict'}
                    or not isinstance(receipt.get('recorded_at'), str)):
                raise ValueError('Invalid acknowledgment')
        except (httpx.HTTPError, ValueError, TypeError, KeyError, InvalidSignature):
            # Preserve exactly the signed request for an explicit retry, even if
            # its deadline passed after the server committed but the reply was lost.
            self._delivery_failed(identifier, 'ACKNOWLEDGMENT_UNVERIFIED')
            return self._get(identifier)
        self.db.execute('BEGIN IMMEDIATE')
        try:
            latest = self._get(identifier)
            if latest['state'] == 'active':
                self.db.commit()
                return latest
            if receipt['status'] in {'expired', 'conflict'}:
                # Only a verified server rejection can resolve an uncertain
                # delivery. HTTP status or an unsigned error is insufficient.
                state = 'expired' if receipt['status'] == 'expired' else 'superseded'
                self.db.execute('UPDATE spending_requests SET state=?,receipt=? WHERE id=?',
                                (state, canonical(receipt), identifier))
                self._event(record, state)
                self.db.commit()
                return self._get(identifier)
            base = self.db.execute('SELECT base_revision FROM spending_requests WHERE id=?', (identifier,)).fetchone()[0]
            current = self.status(record['request']['wallet_address'], record['request']['chain_id'])
            if (base != digest(self.policy.approval_base_settings) or current['revision'] != record['request']['previous_revision']):
                raise ValueError('Protected policy changed during synchronization; review required')
            from src.custody.allocation import Allocation
            Allocation(self.policy).require_accounting_baseline(record['request']['wallet_address'], record['request']['chain_id'], fresh=True)
            if record['request']['total_limit_micro_usd'] < max(current['usage_micro_usd'], Allocation(self.policy).components(record['request']['wallet_address'], record['request']['chain_id'])['committed']):
                raise ValueError('Committed allocation advanced beyond this allowance; review required')
            self.db.execute("UPDATE spending_requests SET state='active',receipt=? WHERE id=?", (canonical(receipt), identifier))
            self.db.execute('INSERT INTO spending_active VALUES(?,?) ON CONFLICT(scope) DO UPDATE SET request_id=excluded.request_id',
                            (self._scope(record['request']['wallet_address'], record['request']['chain_id']), identifier))
            self._event(record, 'active')
            from src.custody.wallet_enrollment import record_activation
            record_activation(self.policy, identifier)
            self.db.commit()
            return self._get(identifier)
        except Exception:
            self.db.rollback()
            raise

    def _delivery_failed(self, identifier, code, *, terminal=False):
        previous = self.db.execute('SELECT attempts FROM spending_delivery WHERE request_id=?', (identifier,)).fetchone()
        attempts = max(5 if terminal else 1, (previous[0] + 1) if previous else 1)
        with self.db:
            self.db.execute('INSERT INTO spending_delivery VALUES(?,?,?,?) ON CONFLICT(request_id) '
                            'DO UPDATE SET attempts=excluded.attempts,retry_at=excluded.retry_at,error_code=excluded.error_code',
                            (identifier, attempts, int(time.time()) + min(300, 2 ** min(attempts, 9)), code))
        if attempts >= 5:
            import logging
            logging.getLogger(__name__).error('Approved spending receipt requires independent delivery review')

    def sync_due(self, identifier):
        """Daemon reconciliation of an already approved receipt; no new authority."""
        record = self._get(identifier)
        if record['state'] != 'approved_pending_sync' or record.get('delivery_status') == 'needs_review':
            return record
        if record.get('retry_at', 0) > int(time.time()):
            return record
        try:
            return self.sync(identifier)
        except ValueError:
            self._delivery_failed(identifier, 'POLICY_RECONCILIATION_REQUIRED', terminal=True)
            return self._get(identifier)
