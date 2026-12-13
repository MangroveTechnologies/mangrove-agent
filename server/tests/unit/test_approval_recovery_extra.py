"""End-to-end synthetic guided recovery and durable ordering-anchor isolation."""
import time
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.custody import approval_recovery as recovery, receipt_transport
from src.custody.policy import Policy, canonical, digest
from src.custody.spending_approvals import SpendingApprovals
from tests.unit.test_guided_custody import guide, approvals  # noqa: F401
from tests.unit.test_approval_recovery import conflict  # noqa: F401


def test_guided_conflict_resume_requires_new_review_then_activates_without_deposit(guide, monkeypatch):
    g, a = guide
    key = Ed25519PrivateKey.generate()
    a.policy._base_settings['approval_receipt_public_key'] = key.public_key().public_bytes_raw().hex()
    head = 'c' * 64
    posts = []

    def post(url, envelope, timeout_seconds):
        posts.append((url, envelope))
        if url.endswith('/head'):
            body = dict(version=1, **envelope, revision=head, checked_at=int(time.time()))
            body['signature'] = key.sign((recovery.DOMAIN + canonical(body)).encode()).hex()
            return httpx.Response(200, json=body)
        request = envelope['approval']
        body = dict(approval_id=request['approval_id'], revision=digest(request),
                    status='recorded' if request['previous_revision'] == head else 'conflict',
                    recorded_at='2026-12-07T00:00:00+00:00')
        body['signature'] = key.sign(('Mangrove approval acknowledgment v1\n' + canonical(body)).encode()).hex()
        return httpx.Response(200 if body['status'] == 'recorded' else 409, json=body)

    monkeypatch.setattr(receipt_transport, 'post_json', post)
    original = g.plan(25_000_000, 0)['plan']
    rejected = g.approve(original['id'], original['review_digest'])['plan']
    assert rejected['state'] == 'needs_review'
    assert a.store._get(rejected['approval_id'])['state'] == 'superseded'
    original_settings = a.policy.settings
    original_usage = a.store._used()
    assert g.retry(rejected['id'])['plan'] is None
    assert a.policy.settings == original_settings
    assert len(posts) == 2  # one rejected approval, one read-only history snapshot
    fresh = g.plan(25_000_000, 0)['plan']
    assert fresh['state'] == 'draft'
    assert fresh['id'] != rejected['id']
    assert a.policy.settings == original_settings
    assert len(posts) == 2  # planning does not automatically approve
    # A new server head fetched after review must invalidate that review.
    head = 'e' * 64
    recovery.recover(a.store, rejected['approval_id'])
    with pytest.raises(ValueError, match='review again'):
        g.approve(fresh['id'], fresh['review_digest'])
    fresh = g.plan(25_000_000, 0)['plan']
    activated = g.approve(fresh['id'], fresh['review_digest'])['plan']
    assert activated['state'] == 'ready'
    assert activated['summary']['funding_micro_usd'] == 0
    assert a.store._used() == original_usage
    assert a.store._get(rejected['approval_id'])['state'] == 'superseded'
    assert a.policy.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 0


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
