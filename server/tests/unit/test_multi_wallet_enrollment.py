"""Complete synthetic human enrollments, switching and durable migration."""
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from eth_account import Account
from eth_account.messages import encode_defunct

from src.custody import receipt_transport, wallet_enrollment, wallet_selection
from src.custody.policy import Policy, canonical, digest
from src.custody.spending_approvals import DOMAIN
from tests.unit.test_guided_custody import approvals, guide, start  # noqa: F401


@pytest.fixture
def multi(guide, monkeypatch):  # noqa: F811
    from src.config import app_config
    from src.services import wallet_manager
    from src.shared.clients import mangrove
    g, a = guide
    first = Account.from_key(wallet_manager._load_secret(a.wallet))
    second = Account.create()
    accounts = {item.address.lower(): item for item in (first, second)}
    monkeypatch.setattr(wallet_manager, 'list_wallets', lambda: [SimpleNamespace(
        address=item.address, chain='evm', chain_id=84532, backup_confirmed_at=1) for item in accounts.values()])
    monkeypatch.setattr(wallet_manager, '_load_secret', lambda wallet: accounts[wallet.lower()].key.hex())
    monkeypatch.setattr(mangrove, '_payment_destination', lambda _: {'base_url': 'https://service.example/api/v1'})
    key = Ed25519PrivateKey.generate()
    a.accounting_key = key
    metadata = dict(app_config.CUSTODY_SERVICE_METADATA)
    metadata.pop('signature')
    metadata['public_key'] = key.public_key().public_bytes_raw().hex()
    metadata['signature'] = key.sign(('Mangrove custody enrollment v1\n' + canonical(metadata)).encode()).hex()
    monkeypatch.setattr(app_config, 'CUSTODY_SERVICE_METADATA', metadata)
    a.policy._base_settings = {'approval_receipt_public_key': metadata['public_key']}

    def post(url, json, timeout_seconds):
        if url.endswith('/head'):
            import time
            body = dict(version=1, **json, revision=None, checked_at=int(time.time()))
            body['signature'] = key.sign(('Mangrove approval head v1\n' + canonical(body)).encode()).hex()
            return httpx.Response(200, json=body, request=httpx.Request('POST', url))
        request = json['approval']
        assert Account.recover_message(encode_defunct(text=DOMAIN + canonical(request)),
                                       signature=json['signature']).lower() == request['wallet_address']
        a.posted.append(json)
        body = dict(approval_id=request['approval_id'], revision=digest(request),
                    status='recorded', recorded_at='2026-12-07T00:00:00+00:00')
        body['signature'] = key.sign(('Mangrove approval acknowledgment v1\n' + canonical(body)).encode()).hex()
        return httpx.Response(200, json=body, request=httpx.Request('POST', url))

    monkeypatch.setattr(receipt_transport, 'post_json', post)
    return g, a, second.address.lower()


def enroll_both(multi):
    g, a, second = multi
    assert start(g, total=25_000_000)['state'] == 'ready'
    first_settings = a.policy.settings
    g.select(second)
    assert start(g, total=30_000_000)['state'] == 'ready'
    return first_settings, a.policy.settings


def ledger(policy):
    return {table: policy.db.execute('SELECT * FROM ' + table).fetchall() for table in (
        'usage', 'signatures', 'slot_claims', 'allowance_deposits', 'spending_requests', 'spending_active')}


def test_switch_restores_exact_permissions_without_new_approval_or_deposit(multi):
    g, a, second = multi
    first_settings, second_settings = enroll_both(multi)
    before = ledger(a.policy)
    for wallet, expected in ((a.wallet, first_settings), (second, second_settings), (a.wallet, first_settings)):
        state = g.select(wallet)
        assert a.policy.settings == expected
        assert state['plan'] is None
        assert state['wallet_selection']['state'] == 'waiting_for_agent'
        assert a.policy.settings['identity_wallets'] == [wallet]
        token = state['wallet_selection']['token']
        with pytest.raises(ValueError):
            wallet_selection.require_ready(a.policy)
        wallet_selection.acknowledge(a.policy, token=token, wallet_address=wallet)
        assert wallet_selection.require_ready(a.policy)['wallet'] == wallet
        with pytest.raises(ValueError):
            wallet_selection.require_ready(a.policy, wallet_address=second if wallet == a.wallet else a.wallet)
    assert ledger(a.policy) == before
    assert len(a.posted) == 2
    assert a.policy.db.execute('SELECT count(*) FROM wallet_enrollments').fetchone()[0] == 2


def test_retained_permissions_survive_restart_and_do_not_reset_global_usage(multi, tmp_path):
    g, a, second = multi
    first_settings, _ = enroll_both(multi)
    # A larger spend while B is selected remains counted when A is restored.
    a.policy._add_usage('x402', 2_000_000)
    a.policy.db.commit()
    restarted = Policy(dict(a.policy._base_settings), tmp_path)
    try:
        from src.custody.guided_setup import GuidedSetup
        state = GuidedSetup(restarted).select(a.wallet)
        assert restarted.settings == first_settings
        assert state['limits']['used_micro_usd'] == 9_000_000
        assert state['limits']['remaining_micro_usd'] == 16_000_000
        assert state['wallet_selection']['state'] != 'ready'
    finally:
        restarted.db.close()


def test_migration_keeps_current_only_and_is_idempotent(multi):
    g, a, second = multi
    assert start(g)['state'] == 'ready'
    original = a.policy.settings
    a.policy.db.execute('DROP TABLE wallet_enrollments')
    a.policy.db.commit()
    wallet_enrollment.initialize(a.policy.db)
    wallet_enrollment.initialize(a.policy.db)
    a.policy.db.commit()
    assert a.policy.settings == original
    assert a.policy.db.execute('SELECT count(*) FROM wallet_enrollments').fetchone()[0] == 1
    assert g.select(second)['wallet_selection']['reason'] == 'permission_required'
    assert len(a.posted) == 1


def test_changed_root_policy_invalidates_retained_allowance(multi):
    g, a, second = multi
    enroll_both(multi)
    a.policy._base_settings['new_root_revision'] = 'changed'
    state = g.select(a.wallet)
    assert state['wallet_selection']['state'] == 'setup_required'
    assert a.policy.settings['x402']['lifetime_micro_usd'] == 0
    assert a.policy.settings['x402_batch']['max_deposit_micro_usd'] == 0
    assert a.policy.settings['identity_wallets'] == []


def test_retained_record_cannot_cross_chain_or_origin(multi):
    g, a, second = multi
    enroll_both(multi)
    before = a.policy.settings
    with a.policy.db:
        assert not wallet_enrollment.activate_retained(a.policy, a.wallet, 8453, 'https://service.example')
        assert not wallet_enrollment.activate_retained(a.policy, a.wallet, 84532, 'https://other.example')
    assert a.policy.settings == before


def test_failed_selection_rolls_back_policy_and_ui_together(multi):
    g, a, second = multi
    enroll_both(multi)
    before = a.policy.settings
    a.policy.db.execute("CREATE TRIGGER reject_selection BEFORE UPDATE ON guided_wallet_setup BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END")
    a.policy.db.commit()
    with pytest.raises(Exception, match='synthetic failure'):
        g.select(a.wallet)
    assert a.policy.settings == before
    assert g._load()['selected_wallet'] == second


def test_pending_receipt_prevents_switch_without_losing_terms(multi, monkeypatch):
    g, a, second = multi
    start(g)
    g.select(second)
    original_post = receipt_transport.post_json
    def unavailable_receipt(url, payload, timeout_seconds):
        if url.endswith('/head'):
            return original_post(url, payload, timeout_seconds)
        raise httpx.ConnectError('offline')
    monkeypatch.setattr(receipt_transport, 'post_json', unavailable_receipt)
    assert start(g)['state'] == 'permissions_pending'
    before = ledger(a.policy)
    with pytest.raises(ValueError, match='Finish the existing setup'):
        g.select(a.wallet)
    assert ledger(a.policy) == before
    assert g._load()['selected_wallet'] == second


def test_saved_enrollment_without_verified_receipt_cannot_enable_spending(multi):
    g, a, second = multi
    enroll_both(multi)
    with a.policy.db:
        a.policy.db.execute("UPDATE spending_requests SET state='superseded' WHERE json_extract(request,'$.wallet_address')=?", (a.wallet,))
    state = g.select(a.wallet)
    assert state['wallet_selection']['state'] == 'setup_required'
    assert a.policy.settings['x402']['lifetime_micro_usd'] == 0
    assert a.policy.settings['x402_batch']['lifetime_deposit_micro_usd'] == 0
    with pytest.raises(ValueError):
        wallet_selection.acknowledge(a.policy, token=state['wallet_selection']['token'], wallet_address=a.wallet)


def test_reactivation_requires_human_custody_runtime(multi, monkeypatch):
    from src.custody import runtime
    from src.shared.errors import SigningError
    g, a, second = multi
    enroll_both(multi)
    before = a.policy.settings
    monkeypatch.setattr(runtime, '_active', False)
    with pytest.raises(SigningError):
        wallet_enrollment.activate_retained(a.policy, a.wallet, 84532, 'https://service.example')
    assert a.policy.settings == before




def test_switch_does_not_refill_exhausted_lifetime_allowance(multi):
    g, a, second = multi
    enroll_both(multi)
    a.policy._add_usage('x402', 19_000_000)
    a.policy.db.commit()
    state = g.select(a.wallet)
    assert state['limits']['used_micro_usd'] == 26_000_000
    assert state['limits']['remaining_micro_usd'] == 0
    assert state['wallet_selection']['reason'] == 'limit_reached'
    with pytest.raises(ValueError):
        wallet_selection.acknowledge(a.policy, token=state['wallet_selection']['token'], wallet_address=a.wallet)


def test_wallet_history_isolated_through_enrollment_ack_switch_and_restart(multi, tmp_path):
    from src.custody.guided_setup import GuidedSetup
    from src.custody.spending_approvals import SpendingApprovals
    g, a, second = multi
    assert start(g, total=25_000_000)['state'] == 'ready'
    first_slot = 'x402:' + a.wallet + ':84532:' + 'ab' * 32
    with a.policy.db:
        a.policy._reserve(first_slot, [('x402', 18_000_000, 25_000_000)])
        a.policy._confirm_released(first_slot, [('x402', 18_000_000, 25_000_000)])
    assert a.policy._global_budget_usage('x402') == 25_000_000
    assert g.select(second)['limits']['used_micro_usd'] == 7_000_000  # Unattributed legacy hold stays reserved.
    assert start(g, total=10_000_000)['state'] == 'ready'
    state = g.status()
    wallet_selection.acknowledge(a.policy, token=state['wallet_selection']['token'], wallet_address=second)
    assert wallet_selection.require_ready(a.policy)['wallet'] == second
    second_slot = 'x402:' + second + ':84532:' + 'cd' * 32
    with a.policy.db:
        a.policy._reserve(second_slot, [('x402', 1_000_000, 10_000_000)])
        a.policy._confirm_released(second_slot, [('x402', 1_000_000, 10_000_000)])
    assert g.status()['limits']['remaining_micro_usd'] == 2_000_000
    assert g.status()['allocation']['committed_micro_usd'] == 8_000_000
    before = ledger(a.policy)
    restarted = Policy(dict(a.policy._base_settings), tmp_path)
    try:
        guide = GuidedSetup(restarted)
        assert guide.select(a.wallet)['limits']['used_micro_usd'] == 25_000_000
        other = guide.select(second)
        assert other['limits']['used_micro_usd'] == 8_000_000
        assert other['financial_summary']['unattributed_hold_micro_usd'] == 7_000_000
        assert SpendingApprovals(restarted).status(second, 84532)['remaining_micro_usd'] == 2_000_000
        assert ledger(restarted) == before
    finally:
        restarted.db.close()
