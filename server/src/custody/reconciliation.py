"""Resume previously authorized receipt delivery independently of the desktop UI.

This worker has no approval, wallet creation or payment-submission capability.
The daemon's existing dispatch lock serializes its durable database accesses with
signing and human administration; the daemon state lock outlives worker shutdown.
"""
from __future__ import annotations

import logging
import threading
import time

from src.custody.audit_sync import AuditSync
from src.custody.spending_approvals import SpendingApprovals

logger = logging.getLogger(__name__)


class Reconciliation:
    def __init__(self, settings, policy, dispatch_lock, *, interval=5):
        self.settings = settings
        self.policy = policy
        self.dispatch_lock = dispatch_lock
        self.interval = interval
        self.stopping = threading.Event()
        self.thread = None

    def __enter__(self):
        self.thread = threading.Thread(target=self._run, name='custody-reconciliation', daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_error):
        self.stop()

    def stop(self):
        self.stopping.set()
        if self.thread is not None:
            # Each delivery has a short network timeout. Never release the
            # daemon's state lock while this worker can still write its ledger.
            self.thread.join()

    def _run(self):
        while not self.stopping.is_set():
            self.tick()
            self.stopping.wait(self.interval)

    def tick(self):
        # A queued retry must not prevent shutdown while a human/signing request
        # owns the lock. No lock is held during the five-second idle wait.
        while not self.stopping.is_set():
            if self.dispatch_lock.acquire(timeout=0.1):
                break
        else:
            return
        try:
            if self.stopping.is_set():
                return
            try:
                row = self.policy.db.execute('''
                    SELECT r.id FROM spending_requests r
                    LEFT JOIN spending_delivery d ON d.request_id=r.id
                    WHERE r.state='approved_pending_sync'
                      AND coalesce(d.attempts,0)<5 AND coalesce(d.retry_at,0)<=?
                    ORDER BY r.rowid LIMIT 1''', (int(time.time()),)).fetchone()
                if row:
                    SpendingApprovals(self.policy).sync_due(row[0])
            except Exception:  # noqa: BLE001 -- arbitrary errors may contain private data
                logger.error('Previously approved spending synchronization requires inspection')
            if self.stopping.is_set() or self.settings.get('policy', {}).get('audit_enabled') is not True:
                return
            try:
                audit = AuditSync(self.policy, self.settings['state_dir'])
                audit.capture_installation(self.settings.get('installation_consent'))
                audit.capture_events()
                audit.sync_pending(limit=1, dispatch_lock=self.dispatch_lock)
            except Exception:  # noqa: BLE001 -- keep failures visible without echoing private data
                logger.error('Custody audit synchronization requires inspection')
        finally:
            self.dispatch_lock.release()
