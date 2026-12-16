"""Protected test-channel selection never grants payment authority."""
import json
import uuid

import pytest

from src.custody import guided_setup, runtime
from src.custody.guided_setup import DEFAULT_CHANNEL_SALT, GuidedSetup
from tests.unit.test_guided_custody import guide, deposit, start  # noqa: F401
from tests.unit.test_spending_approvals import approvals  # noqa: F401


def select(g, identifier=None, **changes):
    before = g.status()
    args = dict(identifier=identifier or str(uuid.uuid4()), expected_wallet=before['selected_wallet'],
                expected_channel_salt=before['channel_salt'], expected_service_origin=before['service_origin'])
    args.update(changes)
    return g.new_channel(**args)


def test_selection_archives_ready_plan_and_preserves_limits_history(guide):
    g, a = guide
    old = start(g)
    before = g.status()
    signatures = a.policy.db.execute('SELECT count(*) FROM signatures').fetchone()[0]
    identifier = str(uuid.uuid4())
    result = select(g, identifier)
    assert result['plan'] is None
    assert result['channel_salt'] != DEFAULT_CHANNEL_SALT
    assert result['channel_id'] != before['channel_id']
    assert result['limits'] == before['limits']
    assert result['allocation'] == before['allocation']
    assert a.policy.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == signatures
    record = a.policy.db.execute('SELECT previous_plan FROM guided_channel_selections WHERE identifier=?', (identifier,)).fetchone()
    assert json.loads(record[0]) == old
    assert len(a.posted) == 1  # Only the earlier allowance approval.


def test_retry_after_restart_does_not_replace_plan_or_create_another_channel(guide):
    g, a = guide
    identifier = str(uuid.uuid4())
    initial = select(g, identifier)
    draft = g.plan(10_000_000, 0)['plan']
    again = select(GuidedSetup(a.policy), identifier)
    assert again['channel_id'] == initial['channel_id']
    assert again['plan'] == draft
    assert a.policy.db.execute('SELECT count(*) FROM guided_channel_selections').fetchone()[0] == 1
    # Lost-response retry may still carry the old displayed selection.
    replay = select(g, identifier, expected_channel_salt=DEFAULT_CHANNEL_SALT)
    assert replay['plan'] == draft


def test_pending_setup_and_stale_human_context_cannot_select_channel(guide):
    g, a = guide
    before = g.status()
    for change in ({'expected_wallet': '0x'+'11'*20}, {'expected_channel_salt': '0x'+'11'*32},
                   {'expected_service_origin': 'https://wrong.invalid'}):
        with pytest.raises(ValueError):
            select(g, **change)
    start(g, 5_000_000)
    with pytest.raises(ValueError, match='pending setup'):
        select(g)
    assert g.status()['channel_salt'] == before['channel_salt']
    assert a.policy.db.execute('SELECT count(*) FROM guided_channel_selections').fetchone()[0] == 0


def test_old_selection_id_cannot_switch_back_after_another_human_selection(guide):
    g, _ = guide
    identifier = str(uuid.uuid4())
    first = select(g, identifier)
    second = select(g)
    with pytest.raises(ValueError, match='no longer current'):
        select(g, identifier, expected_channel_salt=first['channel_salt'])
    assert g.status()['channel_salt'] == second['channel_salt']


def test_test_channel_requires_custody_role_and_testnet(guide, monkeypatch):
    g, a = guide
    monkeypatch.setattr(runtime, '_active', False)
    with pytest.raises(Exception, match='isolated custody'):
        select(g)
    monkeypatch.setattr(runtime, '_active', True)
    origin = g._context()[1]
    monkeypatch.setattr(g, '_context', lambda: (8453, origin))
    monkeypatch.setattr(g, '_wallet', lambda *args, **kwargs: type('Wallet', (), {'address': a.wallet})())
    with pytest.raises(ValueError, match='Base Sepolia'):
        select(g)


def test_new_plan_binds_exact_channel_and_rejects_legacy_deposit(guide, monkeypatch):
    g, a = guide
    monkeypatch.setattr(guided_setup, 'read_balances', lambda *args, **kwargs: dict(state='verified',
        wallet_micro_usd=30_000_000, escrow_onchain_micro_usd=0, checked_at=1))
    chosen = select(g)
    plan = start(g, 5_000_000)
    assert plan['summary']['channel_salt'] == chosen['channel_salt']
    wrong = deposit(g, a)
    with pytest.raises(ValueError, match='differs'):
        g.report(plan['id'], 'prepared', wrong['identifier'])
    right = deposit(g, a, salt=chosen['channel_salt'])
    result = g.report(plan['id'], 'prepared', right['identifier'])
    assert result['plan']['deposit_id'] == right['identifier']


def test_balance_uses_selected_channel_but_default_context_stays_legacy(guide, monkeypatch):
    g, a = guide
    before = guided_setup.chain_context(a.wallet)[2]
    chosen = select(g)
    seen = []
    def balances(wallet, service_terms=None):
        seen.append(service_terms)
        return dict(state='verified', wallet_micro_usd=30_000_000, escrow_onchain_micro_usd=0, checked_at=1)
    monkeypatch.setattr(guided_setup, 'read_balances', balances)
    g._balances(a.wallet)
    assert seen[0]['channel_salt'] == chosen['channel_salt']
    assert guided_setup.chain_context(a.wallet)[2] == before


def test_agent_socket_cannot_select_a_test_channel(guide):
    from src.custody.daemon import Broker
    g, a = guide
    broker = object.__new__(Broker)
    broker.settings = {}
    broker.policy = a.policy
    before = g.status()
    with pytest.raises(ValueError, match='not available to the agent'):
        broker.dispatch({'operation': 'guided_new_channel', 'arguments': {
            'identifier': str(uuid.uuid4()), 'expected_wallet': a.wallet,
            'expected_channel_salt': before['channel_salt'], 'expected_service_origin': before['service_origin']}})
    assert g.status()['channel_salt'] == DEFAULT_CHANNEL_SALT


def test_channel_salt_collision_fails_without_discarding_plan(guide, monkeypatch):
    g, a = guide
    old = g.plan(10_000_000, 0)['plan']
    monkeypatch.setattr(guided_setup.secrets, 'token_hex', lambda _: '00'*32)
    with pytest.raises(ValueError, match='distinct test channel'):
        select(g)
    assert g.status()['plan'] == old
    assert a.policy.db.execute('SELECT count(*) FROM guided_channel_selections').fetchone()[0] == 0


def test_missing_service_metadata_does_not_break_status_or_commit_selection(guide, monkeypatch):
    from src.config import app_config
    g, a = guide
    monkeypatch.setattr(app_config, 'X402_BATCH_RECEIVER_AUTHORIZER', None)
    assert g.status()['channel_id'] is None
    with pytest.raises((TypeError, ValueError)):
        select(g)
    assert a.policy.db.execute('SELECT count(*) FROM guided_channel_selections').fetchone()[0] == 0
    assert g.status()['channel_salt'] == DEFAULT_CHANNEL_SALT
