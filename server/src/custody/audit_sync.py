"""Durable public audit outbox. Optional audit delivery never grants spending.

Call only inside custody after explicit installation enrollment. The identity
key remains in private custody state. Sync failures are visible as pending or
needs_review; no event is falsely reported synchronized on an unsigned reply.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.custody import receipt_transport, runtime
from src.custody.audit_protocol import ACK_DOMAIN, EVENT_DOMAIN, canonical, revision, valid_uuid, validate_event, verify
from src.custody.spending_approvals import SpendingApprovals
from src.custody.transport import check_owned_path


def record_local_event(policy, action_id, action, outcome, details, *, event_id=None, at=None, commit=True):
    """Append only validated public terms. Set commit=False inside caller transaction."""
    runtime.require()
    event = dict(id=event_id or str(uuid4()), action_id=action_id, at=int(time.time()) if at is None else at,
                 action=action, outcome=outcome, details=details)
    validate_event(event)
    policy.db.execute('''CREATE TABLE IF NOT EXISTS human_action_events (
        id TEXT PRIMARY KEY, action_id TEXT NOT NULL, at INTEGER NOT NULL,
        action TEXT NOT NULL, outcome TEXT NOT NULL, public_details TEXT NOT NULL)''')
    values = (event['id'], action_id, event['at'], action, outcome, canonical(details))
    previous = policy.db.execute('SELECT id,action_id,at,action,outcome,public_details FROM human_action_events WHERE id=?',
                                 (event['id'],)).fetchone()
    if previous and tuple(previous) != values:
        raise ValueError('Audit event identity already belongs to different terms')
    policy.db.execute('INSERT OR IGNORE INTO human_action_events VALUES(?,?,?,?,?,?)', values)
    if commit:
        policy.db.commit()
    return event['id']


logger = logging.getLogger(__name__)


class AuditSync:
    def __init__(self, policy, state_dir):
        runtime.require()
        self.policy, self.db, self.state_dir = policy, policy.db, Path(state_dir)
        self.enabled = policy._base_settings.get('audit_enabled') is True
        self.db.execute('''CREATE TABLE IF NOT EXISTS custody_audit_outbox (
            event_id TEXT PRIMARY KEY, envelope TEXT, state TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, retry_at INTEGER NOT NULL DEFAULT 0,
            error_code TEXT, acknowledgment TEXT)''')
        self.db.commit()

    def capture_installation(self, consent):
        """Called by the initialized installed daemon, never a speculative installer."""
        runtime.require()
        if not self.enabled or not consent:
            return
        details = {'platform': consent['platform'], 'consent_version': consent['consent_version']}
        if 'source_revision' in consent:
            details['source_revision'] = consent['source_revision']
        for outcome in ('approved', 'completed'):
            identifier = str(uuid5(NAMESPACE_URL, 'mangrove-installation:' + consent['id'] + ':' + outcome))
            at = consent['at']
            if outcome == 'completed':
                # Keep the original completion time on daemon restarts.
                row = self.db.execute('SELECT at FROM human_action_events WHERE id=?', (identifier,)).fetchone()
                at = row[0] if row else int(time.time())
            record_local_event(self.policy, consent['id'], 'installation', outcome, details,
                               event_id=identifier, at=at)
        self.capture_events()

    def _key(self):
        runtime.require()
        if not self.enabled:
            raise ValueError('Device audit enrollment was not approved')
        check_owned_path(self.state_dir, owner=os.geteuid(), private=True)
        path = self.state_dir / 'audit-device.key'
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            pass
        else:
            key = Ed25519PrivateKey.generate().private_bytes_raw()
            with os.fdopen(fd, 'wb') as stream:
                stream.write(key)
                stream.flush()
                os.fsync(stream.fileno())
            del key
        check_owned_path(path, owner=os.geteuid(), private=True)
        # Protected custody owns the directory; no untrusted actor can replace it.
        raw = path.read_bytes()
        if len(raw) != 32:
            raise ValueError('Device audit identity needs administrator recovery')
        return Ed25519PrivateKey.from_private_bytes(raw)

    def enqueue(self, event):
        runtime.require()
        if not self.enabled:
            return False
        validate_event(event)
        previous = self.db.execute('SELECT envelope FROM custody_audit_outbox WHERE event_id=?', (event['id'],)).fetchone()
        if previous:
            if previous[0] is not None and json.loads(previous[0])['event'] != event:
                raise ValueError('Audit identity already belongs to different terms')
            return False
        key = self._key()
        public = key.public_key().public_bytes_raw()
        origin, _ = SpendingApprovals(self.policy)._destination()
        body = {'version': 1, 'device_id': hashlib.sha256(public).hexdigest(),
                'public_key': public.hex(), 'service_origin': origin, 'event': event}
        envelope = {**body, 'signature': key.sign((EVENT_DOMAIN + canonical(body)).encode('ascii')).hex()}
        with self.db:
            self.db.execute('INSERT INTO custody_audit_outbox(event_id,envelope,state) VALUES(?,?,?)',
                            (event['id'], canonical(envelope), 'pending'))
        return True

    def capture_events(self, limit=100):
        """Capture committed human events; one malformed row cannot hide later rows."""
        runtime.require()
        if not self.enabled:
            return 0
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='human_action_events'").fetchone():
            return 0
        rows = self.db.execute('''SELECT e.id,e.action_id,e.at,e.action,e.outcome,e.public_details
            FROM human_action_events e LEFT JOIN custody_audit_outbox o ON e.id=o.event_id
            WHERE o.event_id IS NULL ORDER BY e.rowid LIMIT ?''', (min(max(int(limit), 1), 100),)).fetchall()
        count = 0
        for identifier, action_id, at, action, outcome, details in rows:
            try:
                event = dict(id=identifier, action_id=action_id, at=at, action=action, outcome=outcome,
                             details=json.loads(details))
                count += self.enqueue(event)
            except (ValueError, TypeError, OSError):
                # No raw details or key material in error state. Keep local
                # source intact for independent human reconciliation.
                logger.error('Custody audit capture requires review')
                with self.db:
                    self.db.execute('INSERT OR IGNORE INTO custody_audit_outbox(event_id,state,error_code) VALUES(?,?,?)',
                                    (identifier, 'needs_review', 'capture_failed'))
        return count

    def status(self):
        runtime.require()
        return {'enabled': self.enabled, 'provenance': 'self_enrolled_device',
                'retryable': self.db.execute("SELECT count(*) FROM custody_audit_outbox WHERE state='needs_review' AND envelope IS NOT NULL AND error_code IN ('delivery_unavailable','invalid_acknowledgment')").fetchone()[0],
                'counts': dict(self.db.execute('SELECT state,count(*) FROM custody_audit_outbox GROUP BY state').fetchall()),
                'issues': [dict(event_id=r[0] if valid_uuid(r[0]) else None, state=r[1], error_code=r[2]) for r in self.db.execute(
                    "SELECT event_id,state,error_code FROM custody_audit_outbox WHERE error_code IS NOT NULL ORDER BY rowid LIMIT 20").fetchall()]}

    def retry(self):
        """Explicit human retry of delivery failures, never malformed events."""
        runtime.require()
        with self.db:
            self.db.execute("UPDATE custody_audit_outbox SET state='pending',attempts=0,retry_at=0 "
                            "WHERE state='needs_review' AND envelope IS NOT NULL AND error_code IN ('delivery_unavailable','invalid_acknowledgment')")
        return self.status()

    def sync_pending(self, limit=10, *, dispatch_lock=None):
        runtime.require()
        if not self.enabled:
            return self.status()
        self.capture_events()
        rows = self.db.execute("SELECT event_id,envelope,attempts FROM custody_audit_outbox WHERE state='pending' "
                               'AND retry_at<=? ORDER BY rowid LIMIT ?',
                               (int(time.time()), min(max(int(limit), 1), 10))).fetchall()
        # One bounded batch; each attempt has a short timeout and no redirects.
        for identifier, raw, attempts in rows:
            error = 'delivery_unavailable'
            ack = None
            try:
                envelope = json.loads(raw)
                origin, receipt_url = SpendingApprovals(self.policy)._destination()
                error = 'configuration_changed'
                if origin != envelope['service_origin']:
                    raise ValueError('Protected destination changed')
                error = 'invalid_local_event'
                body = verify(envelope, origin)
                error = 'receipt_key_unavailable'
                pin = SpendingApprovals(self.policy)._receipt_key()
                error = 'delivery_unavailable'
                # Only immutable public audit payload delivery runs unlocked.
                # All SQLite reads, receipt validation and writes remain serialized.
                if dispatch_lock is not None:
                    dispatch_lock.release()
                try:
                    response = receipt_transport.post_json(receipt_url.rsplit('/', 1)[0] + '/events', envelope, timeout_seconds=3)
                finally:
                    if dispatch_lock is not None:
                        dispatch_lock.acquire()
                if SpendingApprovals(self.policy)._destination() != (origin, receipt_url):
                    error = 'configuration_changed'
                    raise ValueError('Audit destination changed during delivery')
                if response.status_code not in {200, 409}:
                    response.raise_for_status()
                error = 'invalid_acknowledgment'
                ack = response.json()
                fields = ('device_id', 'event_id', 'revision', 'status', 'recorded_at')
                signed = {field: ack[field] for field in fields}
                pin.verify(bytes.fromhex(ack['signature']), (ACK_DOMAIN + canonical(signed)).encode('ascii'))
                if (ack['device_id'] != envelope['device_id'] or ack['event_id'] != identifier
                        or ack['revision'] != revision(body) or ack['status'] not in {'recorded', 'conflict'}
                        or not isinstance(ack['recorded_at'], str)):
                    raise ValueError('Audit acknowledgment does not match')
                error = None if ack['status'] == 'recorded' else 'conflict'
            except (httpx.HTTPError, ValueError, TypeError, KeyError, InvalidSignature):
                ack = None
            attempts += 1
            state = 'synced' if error is None else 'needs_review' if attempts >= 5 or error in {'conflict', 'configuration_changed', 'receipt_key_unavailable', 'invalid_local_event'} else 'pending'
            if state == 'needs_review':
                logger.error('Custody audit delivery requires review: %s', error)
            with self.db:
                self.db.execute("UPDATE custody_audit_outbox SET state=?,attempts=?,retry_at=?,error_code=?,acknowledgment=? WHERE event_id=? AND state='pending' AND attempts=? AND envelope=?",
                                (state, attempts, int(time.time()) + min(300, 2**attempts), error,
                                 canonical(ack) if ack else None, identifier, attempts - 1, raw))
        return self.status()
