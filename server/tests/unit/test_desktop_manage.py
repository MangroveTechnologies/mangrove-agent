"""Only synthetic records; never access an installed custody service."""
from copy import deepcopy
from unittest.mock import Mock

import pytest

from src.custody.desktop_manage import dispatch

WALLET = '0x' + '11'*20
TOKEN = 'a'*64
DIGEST = 'b'*64


@pytest.fixture
def controller():
    c = Mock()
    c.guided_status.return_value = dict(selected_wallet=WALLET, chain_id=84532, wallet_selection={'token': TOKEN})
    c.spending.history_page.return_value = {'records': [], 'next': None}
    c.escrow_history_page.return_value = {'records': [], 'next': None}
    c.audit_poll.return_value = {'enabled': True, 'counts': {}, 'retryable': 0}
    c.spending.list_requests.return_value = []
    c.list_escrow_requests.return_value = []
    c.spending.review.return_value = dict(approval_id='original', revision=DIGEST, state='pending', request=dict(
        wallet_address=WALLET, chain_id=84532, service_origin='https://example.test',
        total_limit_micro_usd=12000000, max_payment_micro_usd=100000, usage_micro_usd=2000000,
        expires_at=2000000000, private_marker='must-never-leave'))
    return c


def request(**values):
    return dict(wallet=WALLET, chainId=84532, token=TOKEN, **values)


def test_exact_review_does_not_project_raw_service_fields(controller):
    r = dispatch(controller, request(operation='review', kind='spending', id='original'))['review']
    assert 'must-never-leave' not in str(r)
    assert {'label': 'Lifetime limit (USDC)', 'value': '12.000000'} in r['fields']
    assert r['digest'] == DIGEST
    controller.spending.approve.assert_not_called()


@pytest.mark.parametrize('decision,method', [('approve', 'approve'), ('reject', 'reject')])
def test_original_digest_is_passed_to_existing_custody_method(controller, decision, method):
    dispatch(controller, request(operation='decide', kind='spending', id='original', digest=DIGEST, decision=decision))
    getattr(controller.spending, method).assert_called_once_with('original', DIGEST)


@pytest.mark.parametrize('change', [dict(wallet='0x'+'22'*20), dict(chainId=8453), dict(token='stale'), dict(secret='no')])
def test_changed_scope_or_extra_fields_refuse_before_mutation(controller, change):
    r = request(operation='decide', kind='spending', id='original', digest=DIGEST, decision='approve')
    r.update(change)
    with pytest.raises(ValueError):
        dispatch(controller, r)
    controller.spending.approve.assert_not_called()


def test_role_check_precedes_status(controller):
    controller.require_role.side_effect = PermissionError()
    with pytest.raises(PermissionError):
        dispatch(controller, request(operation='read'))
    controller.guided_status.assert_not_called()


def test_cross_wallet_record_and_stale_digest_refused(controller):
    r = request(operation='decide', kind='spending', id='original', digest='changed', decision='approve')
    with pytest.raises(ValueError):
        dispatch(controller, r)
    r['digest'] = DIGEST
    controller.spending.review.return_value['request']['wallet_address'] = '0x'+'22'*20
    with pytest.raises(ValueError):
        dispatch(controller, r)
    controller.spending.approve.assert_not_called()


def test_failure_is_never_automatically_retried(controller):
    controller.spending.approve.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        dispatch(controller, request(operation='decide',kind='spending',id='original',digest=DIGEST,decision='approve'))
    controller.spending.approve.assert_called_once_with('original', DIGEST)


def test_channel_selection_uses_original_identity_and_custody_eligibility(controller):
    dispatch(controller, request(operation='channel',id='original',channel='0x'+'44'*32))
    controller.guided_select_channel.assert_called_once_with('original', '0x'+'44'*32, TOKEN)


def test_history_filters_wallet_and_network(controller):
    good = controller.spending.review.return_value
    wrong = deepcopy(good)
    wrong['request']['chain_id'] = 8453
    controller.spending.history_page.return_value = {'records': [good, wrong], 'next': None}
    assert len(dispatch(controller, request(operation='read'))['records']) == 1


def test_plan_recovery_preserves_original_terms_and_separate_deposit(controller):
    controller.guided_status.return_value['plan'] = dict(id='setup-original', review_digest=DIGEST,
        state='needs_review', can_cancel=True, summary=dict(wallet_address=WALLET,chain_id=84532,
        service_origin='https://example.test',payee='0x'+'22'*20,total_limit_micro_usd=12000000,
        max_payment_micro_usd=100000,used_micro_usd=2000000,remaining_micro_usd=10000000,
        funding_micro_usd=5000000,funding_charge_micro_usdc=1,channel_id='0x'+'44'*32,
        receiver_authorizer='0x'+'33'*20,withdraw_delay_seconds=86400))
    result = dispatch(controller, request(operation='review', kind='plan', id='setup-original'))['review']
    assert result['actions'] == ['cancel', 'retry']
    assert {'label': 'Funding charge (USDC)', 'value': '0.000001'} in result['fields']
    dispatch(controller, request(operation='decide',kind='plan',id='setup-original',digest=DIGEST,decision='retry'))
    controller.guided_retry.assert_called_once_with('setup-original')
    controller.approve_escrow_request.assert_not_called()


def test_deposit_review_contains_exact_public_authorization_terms(controller):
    config = dict(payer=WALLET,payerAuthorizer=WALLET,receiver='0x'+'22'*20,
                  receiverAuthorizer='0x'+'33'*20,token='0x'+'55'*20,withdrawDelay=86400,salt='0x'+'66'*32)
    terms = dict(arguments=dict(wallet_address=WALLET,domain=dict(chainId=84532,verifyingContract=config['token'],name='USDC',version='2'),
        message=dict(value=5000000,to='0x'+'77'*20,validAfter=0,validBefore=2000000000,nonce='0x'+'88'*32,**{'from':WALLET}),
        channel_config=config), funding_charge=dict(amount_micro_usdc=1,cumulative_micro_usdc=2), signature='never-return')
    controller.get_escrow_request.return_value = dict(identifier='deposit-original',revision=DIGEST,state='pending',request=terms)
    result = dispatch(controller, request(operation='review',kind='deposit',id='deposit-original'))['review']
    assert 'never-return' not in str(result)
    assert {'label':'Channel salt','value':config['salt']} in result['fields']
    dispatch(controller, request(operation='decide',kind='deposit',id='deposit-original',digest=DIGEST,decision='reject'))
    controller.reject_escrow_request.assert_called_once_with('deposit-original',DIGEST)
    controller.approve_escrow_request.assert_not_called()


def ready_for_launch(controller):
    current = controller.guided_status.return_value
    current['wallet_selection']['state'] = 'ready'
    current['financial_summary'] = dict(accounting_state='current',accounting_expires_at=4102444800,
                                       selected_channel_credit_micro_usd=1000000,blocking_reasons=[],
        wallet_address=WALLET, chain_id=84532, approved_lifetime_micro_usd=5000000, remaining_permission_micro_usd=5000000)
    current['limits'] = {'max_payment_micro_usd': 1000000}
    return current


def test_claude_uses_existing_checked_restricted_terminal_launcher(controller):
    ready_for_launch(controller)
    assert dispatch(controller, request(operation='claude')) == {'records': [], 'review': None}
    controller.open_claude.assert_called_once_with(TOKEN, WALLET)
    controller.guided_balance.assert_not_called()


@pytest.mark.parametrize('change', [dict(accounting_state='stale'), dict(accounting_expires_at=0),
    dict(selected_channel_credit_micro_usd=0), dict(selected_channel_credit_micro_usd=None),
    dict(blocking_reasons=['commitments_exceed_allowance'])])
def test_claude_refuses_ineligible_financial_status(controller, change):
    current = ready_for_launch(controller)
    current['financial_summary'].update(change)
    from src.custody.launch_eligibility import require_financial_ready
    controller.open_claude.side_effect = lambda *_: require_financial_ready(current)
    with pytest.raises(ValueError):
        dispatch(controller, request(operation='claude'))
    controller.open_claude.assert_called_once_with(TOKEN, WALLET)
    controller.approve_escrow_request.assert_not_called()
    controller.guided_approve.assert_not_called()


def test_claude_refuses_stale_wallet_context_and_missing_acknowledgement(controller):
    current = ready_for_launch(controller)
    current['wallet_selection']['state'] = 'waiting_for_agent'
    from src.custody.launch_eligibility import require_financial_ready
    controller.open_claude.side_effect = lambda *_: require_financial_ready(current)
    with pytest.raises(ValueError):
        dispatch(controller, request(operation='claude'))
    controller.open_claude.assert_called_once_with(TOKEN, WALLET)
    current['wallet_selection']['state'] = 'ready'
    with pytest.raises(ValueError):
        dispatch(controller, {**request(operation='claude'),'token':'stale'})
    controller.open_claude.assert_called_once_with(TOKEN, WALLET)


def test_history_cursor_and_scope_reach_storage(controller):
    controller.spending.history_page.return_value = {'records': [], 'next': 37}
    result = dispatch(controller, request(operation='history', kind='spending', before=81))
    controller.spending.history_page.assert_called_once_with(WALLET, 84532, 81)
    controller.escrow_history_page.assert_not_called()
    assert result['pages'] == {'spending': 37, 'deposit': None}


def test_audit_status_is_allowlisted_and_retry_is_explicit(controller):
    controller.audit_poll.return_value = {'enabled': True, 'counts': {'needs_review': 2}, 'retryable': 1,
                                         'issues': [{'private': 'do-not-project'}]}
    result = dispatch(controller, request(operation='read'))
    assert result['audit']['needs_review'] == 2
    assert 'do-not-project' not in str(result)
    controller.audit_retry.assert_not_called()
    dispatch(controller, request(operation='audit_retry'))
    controller.audit_retry.assert_called_once_with()


def test_audit_outage_does_not_hide_approval_history(controller):
    controller.audit_poll.side_effect = OSError('private endpoint')
    result = dispatch(controller, request(operation='read'))
    assert result['audit'] is None
    assert result['records'] == []


def test_return_action_uses_human_channel_with_exact_context_and_identity(controller):
    controller.refund_action.return_value = None
    result = dispatch(controller, request(operation='refund', action='read', channel='0x'+'44'*32, id=None, digest=None))
    assert result == {'records': [], 'review': None, 'refund': None}
    controller.refund_action.assert_called_once_with('read', '0x'+'44'*32, TOKEN, None, None)
    with pytest.raises(ValueError):
        dispatch(controller, {**request(operation='refund', action='approve', channel='0x'+'44'*32,
                                       id='original', digest=DIGEST), 'token': 'stale'})
    assert controller.refund_action.call_count == 1
