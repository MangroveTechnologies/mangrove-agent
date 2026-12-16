"""Fail closed before an administrator pauses a custody network profile."""
import json


class NetworkTransitionBlocked(ValueError):
    """Known outstanding-work refusal, distinct from a failed inspection."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def require_idle(policy):
    from src.custody.allocation import Allocation

    db = policy.db
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table, code, query in (
        ('spending_requests', 'PENDING_SPENDING_APPROVAL', "SELECT 1 FROM spending_requests WHERE state IN ('pending','approved_pending_sync') LIMIT 1"),
        ('escrow_review_requests', 'PENDING_ESCROW_APPROVAL', "SELECT 1 FROM escrow_review_requests WHERE state='pending' LIMIT 1"),
        ('custody_audit_outbox', 'PENDING_AUDIT_DELIVERY', "SELECT 1 FROM custody_audit_outbox WHERE state!='synced' LIMIT 1"),
    ):
        if table in tables and db.execute(query).fetchone():
            raise NetworkTransitionBlocked(code, 'Resolve pending approvals and audit delivery on the current network before switching')
    if 'guided_wallet_setup' in tables:
        row = db.execute('SELECT value FROM guided_wallet_setup WHERE id=1').fetchone()
        plan = (json.loads(row[0]).get('plan') if row else None) or {}
        if plan and plan.get('state') not in {'ready', 'cancelled', 'rejected', 'expired'}:
            raise NetworkTransitionBlocked('UNFINISHED_FUNDING_PLAN', 'Resolve the current funding plan before switching networks')
    scopes = {(wallet, chain) for wallet, chain in db.execute('SELECT wallet,chain FROM wallet_enrollments')}
    # Include unattributed legacy commitments even when no wallet is selected.
    scopes.add((None, None))
    for wallet, chain in scopes:
        parts = Allocation(policy).components(wallet, chain)
        if any(parts[key] for key in ('pending', 'confirmed', 'legacy', 'unattributed', 'uncovered', 'external')):
            raise NetworkTransitionBlocked('OUTSTANDING_ESCROW_OR_EXPOSURE', 'Recover outstanding escrow or uncertain commitments before switching networks')
