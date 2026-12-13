"""End-to-end synthetic guided recovery and durable ordering-anchor isolation."""
import time
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.custody import approval_recovery as recovery, receipt_transport
from src.custody.policy import Policy, canonical, digest
from src.custody.spending_approvals import SpendingApprovals
from tests.unit.test_spending_approvals import approvals  # noqa: F401
from tests.unit.test_approval_recovery import conflict  # noqa: F401




def test_recovery_anchor_survives_restart_but_not_service_change(conflict, monkeypatch):
    a = conflict
    recovery.recover(a.store, a.identifier)
    db_path = Path(a.policy.db.execute('PRAGMA database_list').fetchone()[2])
    restarted = Policy(a.policy._base_settings, db_path.parent)
    try:
        store = SpendingApprovals(restarted)
        assert store.status(a.wallet, 84532)['revision'] == a.head
        assert store.status(a.wallet, 84532)['total_limit_micro_usd'] == 10_000_000
        monkeypatch.setattr(SpendingApprovals, '_destination', lambda _: (
            'https://changed.example', 'https://changed.example/api/v1/wallet-approvals/receipts'))
        assert store.status(a.wallet, 84532)['revision'] == digest(restarted.approval_base_settings)
    finally:
        restarted.db.close()


def test_recovery_cannot_change_other_wallet_revision(conflict):
    a = conflict
    recovery.recover(a.store, a.identifier)
    other_wallet = '0x' + 'ab' * 20
    assert recovery.previous_revision(a.store, other_wallet, 84532, 'd' * 64) == 'd' * 64
    assert recovery.previous_revision(a.store, a.wallet, 8453, 'd' * 64) == 'd' * 64


def test_recovery_checks_uncertain_requests_older_than_public_history_page(conflict):
    import uuid
    a = conflict
    # Model an uncertain signed approval older than the public latest-100 page.
    pending = a.store.propose(str(uuid.uuid4()), a.wallet, 84532, 25_000_000)
    a.policy.db.execute("UPDATE spending_requests SET state='approved_pending_sync' WHERE id=?", (pending['approval_id'],))
    source = a.policy.db.execute('SELECT request,revision,base_revision FROM spending_requests WHERE id=?',
                                (pending['approval_id'],)).fetchone()
    for _ in range(101):
        a.policy.db.execute("INSERT INTO spending_requests VALUES(?,?,?,?,'rejected',NULL,NULL)",
                            (str(uuid.uuid4()), *source))
    a.policy.db.commit()
    assert all(r['state'] != 'approved_pending_sync' for r in a.store.list_requests())
    with pytest.raises(ValueError, match='pending'):
        recovery.recover(a.store, a.identifier)
    assert a.policy.db.execute('SELECT count(*) FROM spending_recovery_heads').fetchone()[0] == 0
