"""Actual ledger checks before a network may be paused."""
import json

import pytest

from src.custody.network_transition import require_idle
from src.custody.policy import Policy
from tests.unit.test_custody_allocation import allocation, channel, prepare, sign  # noqa: F401


def test_empty_profile_can_switch_without_creating_an_allowance(tmp_path):
    policy = Policy({}, tmp_path)
    require_idle(policy)
    assert policy.db.execute('SELECT count(*) FROM spending_requests').fetchone()[0] == 0


@pytest.mark.parametrize('state', ['pending', 'approved_pending_sync'])
def test_pending_approval_blocks_switch(tmp_path, state):
    policy = Policy({}, tmp_path)
    policy.db.execute('INSERT INTO spending_requests VALUES(?,?,?,?,?,?,?)',
                      ('request', '{}', 'revision', 'base', state, None, None))
    with pytest.raises(ValueError, match='pending approvals'):
        require_idle(policy)


def test_unsynced_audit_blocks_but_retained_synced_history_does_not(tmp_path):
    policy = Policy({}, tmp_path)
    policy.db.execute('CREATE TABLE custody_audit_outbox (state TEXT)')
    policy.db.execute("INSERT INTO custody_audit_outbox VALUES('pending')")
    with pytest.raises(ValueError, match='audit delivery'):
        require_idle(policy)
    policy.db.execute("UPDATE custody_audit_outbox SET state='synced'")
    require_idle(policy)


def test_uncertain_funding_plan_is_not_discarded(tmp_path):
    policy = Policy({}, tmp_path)
    policy.db.execute('CREATE TABLE guided_wallet_setup (id INTEGER, value TEXT)')
    body = json.dumps({'plan': {'state': 'funding_submitting', 'deposit_id': 'original'}})
    policy.db.execute('INSERT INTO guided_wallet_setup VALUES(1,?)', (body,))
    with pytest.raises(ValueError, match='funding plan'):
        require_idle(policy)
    assert policy.db.execute('SELECT value FROM guided_wallet_setup').fetchone()[0] == body


def test_signed_deposit_blocks_even_after_approval_leaves_queue(allocation):  # noqa: F811
    a, channel_data, _ = allocation
    args, _ = prepare(a, channel_data)
    sign(a, args)
    a.db.execute("UPDATE escrow_review_requests SET state='approved'")
    with pytest.raises(ValueError, match='outstanding escrow'):
        require_idle(a.policy)
