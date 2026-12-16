"""Synthetic durable setup tests: no installed state, live chain, or real funds."""
import time
import uuid
from types import SimpleNamespace

import httpx
import pytest
from x402.mechanisms.evm.batch_settlement.constants import (
    ERC3009_DEPOSIT_COLLECTOR_ADDRESS,
    RECEIVE_AUTHORIZATION_TYPES,
)
from x402.mechanisms.evm.batch_settlement.encoding import build_erc3009_deposit_nonce
from x402.mechanisms.evm.batch_settlement.types import ChannelConfig
from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id

from src.custody import accounting_chain, guided_setup, runtime
from src.custody.action_requests import ActionRequests
from src.custody.guided_setup import GuidedSetup
from tests.unit.test_spending_approvals import approvals  # noqa: F401 -- shared synthetic crypto fixture

READ_BALANCES = guided_setup.read_balances


@pytest.fixture
def guide(approvals, monkeypatch):  # noqa: F811 -- pytest fixture injection
    from src.config import app_config
    from src.services import wallet_manager
    a = approvals
    for name, value in dict(X402_NETWORK='eip155:84532', X402_PAY_TO='0x'+'22'*20,
                            X402_BATCH_RECEIVER_AUTHORIZER='0x'+'22'*20, X402_BATCH_WITHDRAW_DELAY=86400).items():
        monkeypatch.setattr(app_config, name, value)
    monkeypatch.setattr(wallet_manager, 'list_wallets', lambda: [SimpleNamespace(address=a.wallet, chain='evm', chain_id=84532, backup_confirmed_at=1)])
    a.policy._base_settings['x402_batch'].update(receiver='0x'+'22'*20, receiver_authorizer='0x'+'22'*20,
        withdraw_delay_seconds=86400, max_deposit_micro_usd=50_000_000, lifetime_deposit_micro_usd=50_000_000)
    monkeypatch.setattr(guided_setup, 'read_balances', lambda _: dict(state='verified', wallet_micro_usd=30_000_000,
        escrow_onchain_micro_usd=0, checked_at=int(time.time())))
    g = GuidedSetup(a.policy)
    g.select(a.wallet)
    return g, a


def start(g, funding=0, total=25_000_000):
    plan = g.plan(total, funding)['plan']
    return g.approve(plan['id'], plan['review_digest'])['plan']


def test_wallet_switch_clears_previous_wallet_read_status(guide):
    g, a = guide
    value = g._load()
    value.update(selected_wallet='0x' + 'ab' * 20, balance={'state': 'verified', 'wallet_micro_usd': 900},
                 accounting_refresh={'state': 'unavailable', 'checked_at': 1})
    g._save(value)
    result = g.select(a.wallet)
    assert result['balance']['state'] == 'not_checked'
    assert result['balance']['wallet_micro_usd'] is None
    assert result['accounting_refresh'] is None


def deposit(g, a, **changes):
    config = dict(payer=a.wallet, payerAuthorizer=a.wallet, receiver='0x'+'22'*20,
                  receiverAuthorizer='0x'+'22'*20, token='0x036CbD53842c5426634e7929541eC2318f3dCF7e',
                  withdrawDelay=86400, salt='0x'+'00'*32)
    config.update(changes)
    channel = compute_channel_id(ChannelConfig.from_dict(config), 84532)
    salt = '0x'+'44'*32
    args = dict(wallet_address=a.wallet, channel_config=config, deposit_salt=salt,
                domain=dict(name='USDC', version='2', chainId=84532, verifyingContract=config['token']),
                primary_type='ReceiveWithAuthorization', types=RECEIVE_AUTHORIZATION_TYPES,
                message=dict(from_=a.wallet))
    args['message'] = {'from': a.wallet, 'to': ERC3009_DEPOSIT_COLLECTOR_ADDRESS, 'value': 5_000_000,
                       'validAfter': 0, 'validBefore': int(time.time())+300, 'nonce': build_erc3009_deposit_nonce(channel, salt)}
    request = dict(operation='sign_batch_payment', arguments=args)
    if g._load()['plan']['summary'].get('funding_mode') == 'standalone_funding':
        request['funding_charge'] = dict(kind='escrow_funding', amount_micro_usdc=1, cumulative_micro_usdc=1)
    return ActionRequests(a.policy).propose_escrow(str(uuid.uuid4()), request)


def test_draft_has_no_authority_and_ready_skip_preserves_guards(guide):
    g, a = guide
    draft = g.plan(25_000_000, 0)['plan']
    assert a.posted == []
    assert g.status()['limits']['total_micro_usd'] == 10_000_000
    with pytest.raises(ValueError, match='not authorized'):
        g.report(draft['id'], 'confirmed')
    done = g.approve(draft['id'], draft['review_digest'])
    assert done['plan']['state'] == 'ready'
    assert done['limits'] == dict(total_micro_usd=25_000_000, used_micro_usd=7_000_000,
        remaining_micro_usd=18_000_000, max_payment_micro_usd=1_000_000)
    assert g.approve(draft['id'], draft['review_digest']) == done
    assert len(a.posted) == 1
    assert a.policy.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 0


def test_only_verified_ack_activates_and_retry_keeps_identity(guide, monkeypatch):
    from src.custody import receipt_transport
    g, a = guide
    post = receipt_transport.post_json
    monkeypatch.setattr(receipt_transport, 'post_json', lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError('offline')))
    plan = start(g)
    assert plan['state'] == 'permissions_pending'
    assert g.status()['limits']['total_micro_usd'] == 10_000_000
    assert g.plan(25_000_000, 0)['plan']['id'] == plan['id']
    monkeypatch.setattr(receipt_transport, 'post_json', post)
    done = g.retry(plan['id'])['plan']
    assert done['state'] == 'ready' and done['approval_id'] == plan['approval_id']
    assert a.policy.db.execute('SELECT count(*) FROM spending_requests').fetchone()[0] == 1


def test_restart_before_receipt_creation_resumes_original_identity(guide, monkeypatch):
    g, a = guide
    original = g.spending.propose
    monkeypatch.setattr(g.spending, 'propose', lambda *a: (_ for _ in ()).throw(OSError('stopped')))
    draft = g.plan(25_000_000, 0)['plan']
    with pytest.raises(OSError):
        g.approve(draft['id'], draft['review_digest'])
    assert g.status()['plan']['state'] == 'needs_review'
    monkeypatch.setattr(g.spending, 'propose', original)
    done = g.retry(draft['id'])['plan']
    assert done['state'] == 'ready'
    assert done['approval_id'] == str(uuid.uuid5(uuid.UUID(draft['id']), 'allowance'))


@pytest.mark.parametrize('changes', [dict(receiver='0x'+'33'*20), dict(receiverAuthorizer='0x'+'33'*20),
                                   dict(withdrawDelay=172800), dict(salt='0x'+'11'*32)])
def test_funding_must_match_reviewed_destination(guide, changes):
    g, a = guide
    plan = start(g, 5_000_000)
    record = deposit(g, a, **changes)
    with pytest.raises(ValueError, match='differs'):
        g.report(plan['id'], 'prepared', record['identifier'])


def test_separate_exact_approval_and_chain_proof_required(guide, monkeypatch):
    from src.services import batch_payment_service
    g, a = guide
    plan = start(g, 5_000_000)
    record = deposit(g, a)
    g.report(plan['id'], 'prepared', record['identifier'])
    for phase in ('submitted', 'included', 'confirmed'):
        with pytest.raises(ValueError, match='needs human approval'):
            g.report(plan['id'], phase, record['identifier'], '0x'+'aa'*32)
    g.check_funding_approval(record['identifier'], record['revision'])
    ActionRequests(a.policy).mark_escrow(record['identifier'], record['revision'], 'approved')
    assert g.report(plan['id'], 'submitted', record['identifier'])['plan']['state'] == 'funding_submitting'
    monkeypatch.setattr(batch_payment_service, 'confirm_deposit_transaction', lambda *a, **k: (_ for _ in ()).throw(ValueError('unconfirmed')))
    with pytest.raises(ValueError, match='unconfirmed'):
        g.report(plan['id'], 'confirmed', record['identifier'], '0x'+'aa'*32)
    assert g.status()['plan']['state'] == 'funding_submitting'
    calls = []
    monkeypatch.setattr(batch_payment_service, 'confirm_deposit_transaction', lambda *a, **k: calls.append(a))
    assert g.report(plan['id'], 'confirmed', record['identifier'], '0x'+'aa'*32)['plan']['state'] == 'ready'
    g.report(plan['id'], 'confirmed', record['identifier'], '0x'+'aa'*32)
    assert len(calls) == 1
    with pytest.raises(ValueError, match='already complete'):
        g.report(plan['id'], 'submitted', record['identifier'])


def test_unavailable_balance_is_not_zero_and_blocks_funding(guide, monkeypatch):
    g, _ = guide
    monkeypatch.setattr(guided_setup, 'read_balances', lambda _: (_ for _ in ()).throw(ValueError('offline')))
    assert g.balance()['balance']['wallet_micro_usd'] is None
    assert g.balance()['balance']['state'] == 'unavailable'
    with pytest.raises(ValueError, match='could not refresh'):
        g.plan(25_000_000, 5_000_000)
    assert g.plan(25_000_000, 0)['plan']['state'] == 'draft'


def test_guards_rechecked_before_approval(guide, monkeypatch):
    g, a = guide
    draft = g.plan(25_000_000, 0)['plan']
    a.policy._add_usage('x402', 1_000_000)
    a.policy.db.commit()
    with pytest.raises(ValueError, match='changed'):
        g.approve(draft['id'], draft['review_digest'])
    assert not a.posted
    monkeypatch.setattr(runtime, '_active', False)
    for action in (lambda: g.select(a.wallet), lambda: g.plan(25_000_000, 0),
                   lambda: g.approve(draft['id'], draft['review_digest']), lambda: g.retry(draft['id'])):
        with pytest.raises(Exception, match='isolated custody'):
            action()


def test_expired_unsigned_funding_keeps_id_for_new_review(guide, monkeypatch):
    g, a = guide
    plan = start(g, 5_000_000)
    record = deposit(g, a)
    g.report(plan['id'], 'prepared', record['identifier'])
    monkeypatch.setattr(time, 'time', lambda: record['request']['arguments']['message']['validBefore']+1)
    assert g.status()['plan']['state'] == 'needs_review'
    resumed = g.retry(plan['id'])['plan']
    assert resumed['state'] == 'funding_requested' and resumed['deposit_id'] == record['identifier']


@pytest.mark.parametrize('signing_started', [False, True])
def test_first_tool_approval_waits_without_submission_and_expiry_preserves_signing_history(guide, monkeypatch, signing_started):
    g, a = guide
    plan = start(g, 5_000_000)
    # Existing saved plans keep their historical behavior after a code update.
    saved = g._load()
    saved['plan']['summary']['funding_mode'] = 'first_paid_tool'
    g._save(saved)
    plan = saved['plan']
    assert plan['summary']['funding_mode'] == 'first_paid_tool'
    record = deposit(g, a)
    g.report(plan['id'], 'prepared', record['identifier'])
    ActionRequests(a.policy).mark_escrow(record['identifier'], record['revision'], 'approved')
    queued = g.status()['plan']
    assert queued['state'] == 'funding_queued'
    assert a.policy.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 0
    if signing_started:
        replay = a.policy.db.execute('SELECT replay_key FROM allowance_deposits WHERE identifier=?',
                                     (record['identifier'],)).fetchone()[0]
        with a.policy.db:
            a.policy.db.execute('INSERT INTO signatures(replay_key,digest,policy_digest,result) VALUES(?,?,?,NULL)',
                                (replay, 'synthetic-digest', 'synthetic-policy'))
    monkeypatch.setattr(time, 'time', lambda: record['request']['arguments']['message']['validBefore'] + 1)
    review = ActionRequests(a.policy).get_escrow(record['identifier'])
    assert review['signing_started'] is signing_started
    assert review['revision'] == record['revision']
    assert g.status()['plan']['state'] == 'needs_review'
    resumed = g.retry(plan['id'])['plan']
    assert resumed['deposit_id'] == record['identifier']
    assert resumed['state'] == ('funding_submitting' if signing_started else 'funding_requested')
    assert a.policy.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == int(signing_started)


def test_readonly_rpc_refuses_wrong_chain(guide, monkeypatch):
    monkeypatch.setattr(accounting_chain, 'PublicChain', lambda _: lambda method, params: '0x1')
    with pytest.raises(ValueError, match='identity'):
        READ_BALANCES(guide[1].wallet)


def test_new_enrollment_recovers_after_policy_saved_before_receipt(guide, monkeypatch):
    from src.custody.spending_approvals import SpendingApprovals
    g, a = guide
    a.policy._base_settings.pop('x402')
    a.policy._base_settings.pop('x402_batch')
    original = SpendingApprovals.propose
    draft = g.plan(25_000_000, 0)['plan']
    monkeypatch.setattr(SpendingApprovals, 'propose', lambda *a: (_ for _ in ()).throw(OSError('stopped')))
    with pytest.raises(OSError):
        g.approve(draft['id'], draft['review_digest'])
    assert a.policy.db.execute('SELECT count(*) FROM wallet_enrollment').fetchone()[0] == 1
    assert g.status()['limits']['total_micro_usd'] == 0
    monkeypatch.setattr(SpendingApprovals, 'propose', original)
    done = g.retry(draft['id'])
    assert done['plan']['state'] == 'ready'
    assert done['limits']['used_micro_usd'] == 7_000_000
    assert len(a.posted) == 1


@pytest.mark.parametrize('funding', [1, 4_999_999, 30_000_001, 51_000_000])
def test_invalid_or_unfunded_amount_cannot_be_reviewed(guide, funding):
    with pytest.raises(ValueError):
        guide[0].plan(25_000_000, funding)


def test_deposit_ceiling_rechecked_after_usage_changes(guide):
    g, a = guide
    plan = start(g, 5_000_000)
    record = deposit(g, a)
    g.report(plan['id'], 'prepared', record['identifier'])
    a.policy._add_usage('x402_deposits', 49_000_000)
    a.policy.db.commit()
    with pytest.raises(ValueError, match='ceiling'):
        g.check_funding_approval(record['identifier'], record['revision'])
    assert ActionRequests(a.policy).get_escrow(record['identifier'])['state'] == 'pending'


def test_public_balance_reads_exact_selected_wallet_and_token(guide, monkeypatch):
    from eth_abi import encode

    from src.custody.guided_setup import chain_context
    wallet = guide[1].wallet
    chain, token, _ = chain_context(wallet)
    calls = []
    def rpc(method, params):
        calls.append((method, params))
        if method == 'eth_chainId':
            return hex(chain)
        if method == 'eth_getBlockByNumber':
            return {'number': '0x100'}
        if params[0]['to'].lower() == token.lower():
            assert params[0]['data'] == '0x70a08231' + wallet[2:].rjust(64, '0')
            return '0x' + encode(['uint256'], [20_000_000]).hex()
        return '0x' + encode(['uint128', 'uint128'], [3_000_000, 1_000_000]).hex()
    monkeypatch.setattr(accounting_chain, 'PublicChain', lambda _: rpc)
    result = READ_BALANCES(wallet)
    assert result['wallet_micro_usd'] == 20_000_000
    assert result['escrow_onchain_micro_usd'] == 2_000_000
    assert all(params[1] == '0x100' for method, params in calls if method == 'eth_call')


def test_preparation_error_stops_silent_wait_and_retry_preserves_original_plan(guide):
    g, a = guide
    plan = start(g, funding=5_000_000)
    failed = g.report(plan['id'], 'error', error_code='PREPARATION_UNAVAILABLE')['plan']
    assert failed['state'] == 'needs_review'
    assert failed['error_code'] == 'PREPARATION_UNAVAILABLE'
    restored = g.retry(plan['id'])['plan']
    assert restored['id'] == plan['id']
    assert restored['summary'] == plan['summary']
    assert restored['state'] == 'funding_requested'
    assert a.policy.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 0


def test_recovery_of_prepared_deposit_still_requires_exact_human_approval(guide):
    g, a = guide
    plan = start(g, funding=5_000_000)
    record = deposit(g, a)
    g.report(plan['id'], 'prepared', record['identifier'])
    g.report(plan['id'], 'error', error_code='PREPARATION_UNAVAILABLE')
    resumed = g.retry(plan['id'])['plan']
    assert resumed['state'] == 'funding_review'
    assert resumed['deposit_id'] == record['identifier']
    assert resumed['funding_request']['state'] == 'pending'
    with pytest.raises(ValueError, match='human approval'):
        g.report(plan['id'], 'submitted', record['identifier'])
    assert a.policy.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 0


def test_retry_rechecks_late_active_permission_without_new_approval(guide):
    g, a = guide
    plan = start(g, 5_000_000)
    saved = g._load()
    saved['plan'].update(state='needs_review', error_code='PERMISSION_REVIEW_REQUIRED')
    g._save(saved)
    posted = len(a.posted)
    result = g.retry(plan['id'])['plan']
    assert result['state'] == 'funding_requested'
    assert result['id'] == plan['id']
    assert len(a.posted) == posted


def test_retry_returns_existing_pending_deposit_to_exact_review(guide):
    g, a = guide
    plan = start(g, 5_000_000)
    record = deposit(g, a)
    g.report(plan['id'], 'prepared', record['identifier'])
    saved = g._load()
    saved['plan'].update(state='needs_review', error_code='FUNDING_REVIEW_REQUIRED')
    g._save(saved)
    result = g.retry(plan['id'])['plan']
    assert result['state'] == 'funding_review'
    assert result['deposit_id'] == record['identifier']
    assert ActionRequests(a.policy).get_escrow(record['identifier'])['state'] == 'pending'


def test_included_report_preserves_hold_until_independent_finality(guide, monkeypatch):
    from src.services import batch_payment_service
    from src.custody.allocation import Allocation
    g, a = guide
    plan = start(g, 5_000_000)
    record = deposit(g, a)
    identifier = record['identifier']
    tx = '0x' + 'aa' * 32
    g.report(plan['id'], 'prepared', identifier)
    ActionRequests(a.policy).mark_escrow(identifier, record['revision'], 'approved')
    finalized = []
    monkeypatch.setattr(Allocation, 'confirmed', lambda *args: finalized.append(args))
    monkeypatch.setattr(batch_payment_service, 'verify_included_deposit_transaction',
                        lambda *a, **k: (_ for _ in ()).throw(ValueError('not canonical')))
    with pytest.raises(ValueError, match='not canonical'):
        g.report(plan['id'], 'included', identifier, tx)
    assert g.status()['plan']['state'] != 'funding_finalizing'
    checked = []
    monkeypatch.setattr(batch_payment_service, 'verify_included_deposit_transaction', lambda *a, **k: checked.append(a))
    result = g.report(plan['id'], 'included', identifier, tx)['plan']
    assert result['state'] == 'funding_finalizing' and result['transaction'] == tx
    assert checked[0][0] == tx and checked[0][3] == 'eip155:84532'
    assert not finalized
    assert g.report(plan['id'], 'submitted', identifier)['plan']['state'] == 'funding_finalizing'
    for phase in ('included', 'confirmed'):
        with pytest.raises(ValueError, match='original deposit transaction'):
            g.report(plan['id'], phase, identifier, '0x' + 'bb' * 32)
    monkeypatch.setattr(batch_payment_service, 'confirm_deposit_transaction',
                        lambda *a, **k: (_ for _ in ()).throw(ValueError('not finalized')))
    with pytest.raises(ValueError, match='not finalized'):
        g.report(plan['id'], 'confirmed', identifier, tx)
    assert g.status()['plan']['state'] == 'funding_finalizing' and not finalized
    monkeypatch.setattr(batch_payment_service, 'confirm_deposit_transaction', lambda *a, **k: None)
    assert g.report(plan['id'], 'confirmed', identifier, tx)['plan']['state'] == 'ready'
    assert len(finalized) == 1


def test_failed_refresh_retains_last_read_but_funding_rechecks_chain(guide, monkeypatch):
    from src.custody import accounting_refresh, channel_recovery
    g, _ = guide
    monkeypatch.setattr(accounting_refresh, 'refresh_accounting', lambda *args: 'unavailable')
    monkeypatch.setattr(channel_recovery, 'recover_automatically', lambda *args: False)
    first = g.balance()['balance']
    assert first['state'] == 'verified'
    monkeypatch.setattr(guided_setup, 'read_balances', lambda _: (_ for _ in ()).throw(ValueError('offline')))
    failed = g.balance()
    assert failed['balance']['last_verified'] == first
    assert failed['balance']['wallet_micro_usd'] is None
    assert failed['financial_summary']['wallet_balance_micro_usd'] is None
    restarted = GuidedSetup(g.policy)
    assert restarted.status()['balance']['last_verified'] == first
    with pytest.raises(ValueError, match='could not refresh'):
        restarted.plan(25_000_000, 5_000_000)


def test_refresh_failure_persists_safe_code_without_changing_draft(guide, monkeypatch):
    from src.custody import accounting_refresh, channel_recovery
    g, _ = guide
    before = g.status().get('plan')
    def unavailable(*args):
        raise accounting_refresh.AccountingRefreshFailed('ACCOUNTING_SIGNATURE_INVALID')
    monkeypatch.setattr(accounting_refresh, 'refresh_accounting', unavailable)
    monkeypatch.setattr(channel_recovery, 'recover_automatically', lambda *args: False)
    failed = g.balance()
    assert failed['accounting_refresh']['error_code'] == 'ACCOUNTING_SIGNATURE_INVALID'
    assert failed.get('plan') == before
    assert GuidedSetup(g.policy).status()['accounting_refresh'] == failed['accounting_refresh']


@pytest.mark.parametrize('index,replacement', [(0, 'other-wallet'), (1, 8453), (2, 'https://other.example'), (3, 'other-channel')])
def test_cached_balance_cannot_cross_wallet_network_service_or_channel(guide, monkeypatch, index, replacement):
    from src.custody import accounting_refresh, channel_recovery
    g, _ = guide
    monkeypatch.setattr(accounting_refresh, 'refresh_accounting', lambda *args: 'unavailable')
    monkeypatch.setattr(channel_recovery, 'recover_automatically', lambda *args: False)
    g.balance()
    value = g._load()
    value['balance']['scope'][index] = replacement
    g._save(value)
    assert g.status()['balance']['state'] == 'not_checked'
    monkeypatch.setattr(guided_setup, 'read_balances', lambda _: (_ for _ in ()).throw(ValueError('offline')))
    failed = g.balance()['balance']
    assert failed['state'] == 'unavailable'
    assert 'last_verified' not in failed


def test_desktop_wallet_selection_requires_current_context_token(guide):
    g, a = guide
    before = g.status()
    with pytest.raises(ValueError, match='selection changed'):
        g.select_checked(a.wallet, 'stale-context')
    assert g.status()['selected_wallet'] == before['selected_wallet']
    result = g.select_checked(a.wallet, before['wallet_selection']['token'])
    assert result['selected_wallet'] == a.wallet.lower()
    assert result['limits'] == before['limits']
    assert a.posted == []


def test_duplicate_prepared_report_and_late_failure_do_not_regress_progress(guide):
    g, a = guide
    plan = start(g, 5_000_000)
    record = deposit(g, a)
    g.report(plan['id'], 'prepared', record['identifier'])
    g.check_funding_approval(record['identifier'], record['revision'])
    ActionRequests(a.policy).mark_escrow(record['identifier'], record['revision'], 'approved')
    g.report(plan['id'], 'submitted', record['identifier'])
    assert g.status()['plan']['state'] == 'funding_submitting'
    result = g.report(plan['id'], 'prepared', record['identifier'])
    assert result['plan']['state'] == 'funding_submitting'
    result = g.report(plan['id'], 'error', error_code='DEPOSIT_REVIEW_STATE_CONFLICT', expected_state='funding_requested')
    assert result['plan']['state'] == 'funding_submitting'
    assert result['plan']['deposit_id'] == record['identifier']
    assert g.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 0


def test_original_review_links_after_failure_without_approval_or_replacement(guide):
    g, a = guide
    plan = start(g, 5_000_000)
    record = deposit(g, a)
    g.report(plan['id'], 'error', error_code='DEPOSIT_REVIEW_STATE_CONFLICT', expected_state='funding_requested')
    recovered = g.retry(plan['id'])
    assert recovered['plan']['id'] == plan['id']
    result = g.report(plan['id'], 'prepared', record['identifier'])
    assert result['plan']['deposit_id'] == record['identifier']
    assert result['plan']['funding_request']['state'] == 'pending'
    assert g.db.execute('SELECT count(*) FROM escrow_review_requests').fetchone()[0] == 1
    assert g.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 0


def test_protected_cancelled_report_clears_only_linked_plan_and_keeps_history(guide):
    g, a = guide
    plan = start(g, 5_000_000)
    record = deposit(g, a)
    identifier = record['identifier']
    g.report(plan['id'], 'prepared', identifier)
    queue = ActionRequests(a.policy)
    with pytest.raises(ValueError, match='Protected cancellation'):
        g.report(plan['id'], 'cancelled', identifier)
    assert g.status()['plan']['id'] == plan['id']
    queue.cancel(identifier, record['revision'])
    with pytest.raises(ValueError, match='original deposit'):
        g.report(plan['id'], 'cancelled', str(uuid.uuid4()))
    assert g.report(plan['id'], 'cancelled', identifier)['plan'] is None
    assert queue.get_escrow(identifier)['state'] == 'cancelled'
    assert queue.get_escrow(identifier)['request'] == record['request']
    assert g.status()['selected_wallet'] == a.wallet.lower()


def test_identical_fresh_enrollment_has_distinct_durable_installation_identity(guide, tmp_path):
    from src.custody.policy import Policy
    from src.custody.wallet_enrollment import Enrollment
    g, a = guide
    base = {'approval_receipt_public_key': a.policy._base_settings['approval_receipt_public_key']}
    (tmp_path / 'first').mkdir()
    (tmp_path / 'second').mkdir()
    first = Policy(base, tmp_path / 'first')
    second = Policy(base, tmp_path / 'second')
    try:
        old = Enrollment(first).review(a.wallet, 1_000_000, 10_000_000)
        again = Enrollment(first).review(a.wallet, 1_000_000, 10_000_000)
        fresh = Enrollment(second).review(a.wallet, 1_000_000, 10_000_000)
        assert old == again
        assert old['installation_nonce'] != fresh['installation_nonce']
        assert old['review_digest'] != fresh['review_digest']
        assert {k:v for k,v in old.items() if k not in {'installation_nonce','review_digest'}} == {
            k:v for k,v in fresh.items() if k not in {'installation_nonce','review_digest'}}
    finally:
        first.db.close()
        second.db.close()
    restarted = Policy(base, tmp_path / 'first')
    try:
        assert Enrollment(restarted).review(a.wallet, 1_000_000, 10_000_000) == old
    finally:
        restarted.db.close()


def test_nonce_upgrade_preserves_legacy_approved_enrollment_crash_identity(guide, monkeypatch):
    import json
    import uuid
    from src.custody.policy import canonical, digest
    from src.custody.spending_approvals import SpendingApprovals
    g, a = guide
    a.policy._base_settings.pop('x402')
    a.policy._base_settings.pop('x402_batch')
    original = SpendingApprovals.propose
    draft = g.plan(25_000_000, 0)['plan']
    monkeypatch.setattr(SpendingApprovals, 'propose', lambda *a: (_ for _ in ()).throw(OSError('stopped')))
    with pytest.raises(OSError):
        g.approve(draft['id'], draft['review_digest'])
    # Synthetic pre-upgrade durable records, before any request/signature exists.
    raw = a.policy.db.execute('SELECT review FROM wallet_enrollment WHERE id=1').fetchone()[0]
    legacy = json.loads(raw)
    legacy.pop('installation_nonce')
    a.policy.db.execute('UPDATE wallet_enrollment SET review=? WHERE id=1', (canonical(legacy),))
    a.policy.db.commit()
    value = g._load()
    plan = value['plan']
    plan['enrollment'] = {**legacy, 'review_digest': digest(legacy)}
    original_id = str(uuid.uuid5(uuid.NAMESPACE_URL, 'mangrove-enrollment:' + digest(legacy)))
    plan['approval_id'] = original_id
    g._save(value)
    monkeypatch.setattr(SpendingApprovals, 'propose', original)
    done = g.retry(draft['id'])
    assert done['plan']['state'] == 'ready'
    assert done['plan']['approval_id'] == original_id
    assert len(a.posted) == 1
    assert a.posted[0]['approval']['approval_id'] == original_id
