"""Deadline-driven expiry recovery. No signing, preparation, or submission."""
import logging
import time

from src.services import batch_payment_service as batch
from src.services import payment_operations, spend_service

_log = logging.getLogger(__name__)


def recover(plan, report, *, now=None):
    """Recover the original deposit after expiry, retaining holds on uncertainty.

    Caller holds the guided progress lock. A durable lease also prevents repeated
    network calls after a crash or restart. Custody independently verifies expiry
    before releasing its allocation. Reporting is retried if only the local half
    completed; no replacement request is made here.
    """
    now = int(time.time()) if now is None else int(now)
    identifier = plan.get('deposit_id')
    if not identifier:
        return
    with spend_service._budget_transaction() as conn:
        row = conn.execute('SELECT request,state FROM x402_batch_deposits WHERE id=?', (identifier,)).fetchone()
        if row is None or row['state'] not in {'approval_required', 'signed', 'submitted', 'review', 'expired'}:
            return
        original = payment_operations.unseal(row['request'])
        deadline = int(original['approval']['arguments']['message']['validBefore'])
        conn.execute('INSERT OR IGNORE INTO x402_deposit_expiry_recovery(deposit_id,next_check) VALUES(?,?)',
                     (identifier, deadline + 15))
        job = conn.execute('SELECT next_check,attempts FROM x402_deposit_expiry_recovery WHERE deposit_id=?',
                           (identifier,)).fetchone()
        if now < max(deadline + 15, job['next_check']):
            return
        # Reserve the next check BEFORE any RPC. Keep this schedule even if RPC
        # or custody is down. Cap at 15 minutes; never busy-poll finality.
        delay = min(900, 60 * 2 ** min(job['attempts'], 4))
        conn.execute('UPDATE x402_deposit_expiry_recovery SET next_check=?,attempts=attempts+1 WHERE deposit_id=?',
                     (now + delay, identifier))
    try:
        result = batch.expire_deposit(identifier)
        if result.get('state') != 'expired':
            return
        report(plan, 'expired', deposit_id=identifier)
        _log.info('Deposit expiry recovery completed; original request retired')
    except Exception:  # No arbitrary provider text, proofs, or tokens in logs.
        _log.warning('Deposit expiry recovery pending; commitments retained and next check delayed')
