"""Presentation must distinguish permission, funding and unavailable evidence."""
import pytest
from src.custody.approval_ui import allowance_summary, funding_summary, guided_context_actions, guided_review_summary


@pytest.mark.parametrize('state', [None, 'not_checked', 'wallet_mismatch', 'current'])
def test_balance_and_accounting_first_check_is_not_a_failure(state):
    from src.custody.approval_ui import balance_card_value, allocation_summary
    from src.custody.presentation import grouped_sections
    assert balance_card_value(None, 'wallet_micro_usd') == 'Not checked'
    assert balance_card_value({'state': 'not_checked', 'wallet_micro_usd': 900}, 'wallet_micro_usd') == 'Not checked'
    assert balance_card_value({'state': 'unavailable', 'wallet_micro_usd': 900}, 'wallet_micro_usd') == 'Could not load'
    assert balance_card_value({'state': 'verified', 'wallet_micro_usd': 1_000_000}, 'wallet_micro_usd') == '1 USDC'
    text = 'Wallet: synthetic\n' + allocation_summary({'allocation': {
        'accounting_state': state, 'actual_spent_micro_usd': None}})
    warnings, groups = grouped_sections(text, 'overview')
    if state in {'not_checked', 'wallet_mismatch'}:
        assert not warnings
        assert 'Refresh balance' in str(groups)
    else:
        assert 'Needs attention' in dict(warnings)


def test_failed_accounting_refresh_remains_visible_before_first_verified_result():
    from src.custody.approval_ui import allocation_summary
    from src.custody.presentation import compact_rows
    text = allocation_summary({'allocation': {'accounting_state': 'not_checked', 'actual_spent_micro_usd': None},
                               'accounting_refresh': {'state': 'unavailable'}})
    assert 'Refresh failed' in dict(compact_rows(text))


@pytest.mark.parametrize('state', ['permissions_pending', 'funding_requested', 'funding_review', 'funding_submitting', 'needs_review', 'unknown'])
def test_in_progress_amounts_are_immutable(state):
    from src.custody.approval_ui import request_locked
    assert request_locked({'state': state, 'summary': {'funding_micro_usd': 10_000_000}})
    assert not request_locked({'state': 'draft'})
    assert not request_locked({'state': 'ready'})
    assert not request_locked(None)


def test_allocation_example_does_not_count_deposit_as_tool_spending():
    from src.custody.approval_ui import allocation_summary
    allocation = dict(total_micro_usd=10_000_000, actual_spent_micro_usd=0,
                      escrow_allocation_micro_usd=6_000_000, pending_deposit_micro_usd=0,
                      exposure_hold_micro_usd=0, unallocated_micro_usd=4_000_000)
    text = allocation_summary({'allocation': allocation})
    assert 'Actually spent on tools: 0 USDC' in text
    assert 'Remaining allocated escrow: 6 USDC' in text
    assert 'Allowance not yet allocated: 4 USDC' in text
    allocation.update(actual_spent_micro_usd=2_000_000, escrow_allocation_micro_usd=4_000_000)
    text = allocation_summary({'allocation': allocation})
    assert 'Actually spent on tools: 2 USDC' in text
    assert 'Remaining allocated escrow: 4 USDC' in text
    assert 'Allowance not yet allocated: 4 USDC' in text


def test_unverified_accounting_never_uses_exposure_as_actual_charges():
    from src.custody.approval_ui import allocation_summary
    text = allocation_summary({'allocation': {'actual_spent_micro_usd': None, 'direct_exposure_micro_usd': 7_000_000}})
    assert 'Actually spent on tools: Unavailable' in text
    assert 'Actually spent on tools: 7' not in text


def test_allowance_preserves_used_amount_and_does_not_offer_per_payment_edit():
    text = allowance_summary({'limits': {'total_micro_usd': 10_000_000, 'used_micro_usd': 7_000_000,
                                        'remaining_micro_usd': 3_000_000, 'max_payment_micro_usd': 100_000}})
    assert 'Current total allowance: 10 USDC' in text
    assert 'Previously authorized exposure: 7 USDC' in text
    assert 'Remaining signing allowance: 3 USDC' in text
    assert '0.1 USDC · protected policy setting' in text
    assert 'does not move any funds' in text


@pytest.mark.parametrize('state', ['unavailable', 'not_checked'])
def test_unverified_balances_are_unavailable_even_if_stale_numbers_exist(state):
    text = funding_summary({'balance': {'state': state, 'wallet_micro_usd': 0, 'escrow_onchain_micro_usd': 1_000_000}})
    assert text.count('Unavailable') == 2
    assert 'Selected wallet balance: 0 USDC' not in text and 'Unclaimed escrow on chain: 1 USDC' not in text


def test_onchain_escrow_is_not_presented_as_available_tool_credit():
    text = funding_summary({'balance': {'state': 'verified', 'wallet_micro_usd': 9_000_000,
                                       'escrow_onchain_micro_usd': 2_000_000}})
    assert 'Selected wallet balance: 9 USDC' in text
    assert 'Unclaimed escrow on chain: 2 USDC' in text
    assert 'not a promise of available tool credit' in text


@pytest.mark.parametrize('record,expected', [
    ({'state': 'pending'}, ('approve', 'reject')),
    ({'state': 'approved_pending_sync', 'delivery_status': 'needs_review'}, ('retry',)),
    ({'state': 'approved_pending_sync', 'delivery_status': 'retry_pending'}, ()),
    ({'state': 'active'}, ()), ({'state': 'approved'}, ()), ({'state': 'rejected'}, ()),
])
def test_only_pending_or_needs_review_states_offer_decision_controls(record, expected):
    assert guided_context_actions(record) == expected


def test_final_review_keeps_spending_and_funding_approvals_distinct():
    plan = {'summary': {'wallet_address': 'wallet', 'chain_id': 84532, 'service_origin': 'https://example.com',
                        'payee': 'recipient', 'total_limit_micro_usd': 25_000_000, 'used_micro_usd': 7_000_000,
                        'remaining_micro_usd': 18_000_000, 'max_payment_micro_usd': 100_000,
                        'funding_micro_usd': 5_000_000, 'withdraw_delay_seconds': 86400}}
    text = guided_review_summary(plan)
    assert 'Remaining under this allowance: 18 USDC' in text
    assert 'Requested deposit: 5 USDC' in text
    assert 'This does not transfer funds' in text
    assert 'approve the exact deposit separately' in text
    assert 'Approve the allowance first' not in guided_review_summary(plan, include_next_steps=False)


@pytest.mark.parametrize('state,connected,expected', [
    ('needs_review', True, 'still blocked'),
    ('funding_requested', False, 'disconnected'),
    ('funding_requested', True, 'Waiting for the restricted agent'),
    ('funding_review', True, 'separate review'),
    ('permissions_pending', True, 'acknowledge'),
])
def test_recovery_feedback_explains_result(state, connected, expected):
    from src.custody.approval_ui import recovery_feedback
    assert expected in recovery_feedback({'plan': {'state': state}, 'agent_connected': connected})


def test_escrow_summary_is_human_readable_without_duplicate_raw_request():
    from src.custody.approval_ui import escrow_summary
    request = {'arguments': {'wallet_address': 'wallet', 'domain': {'chainId': 84532},
                            'channel_config': {'receiver': 'recipient', 'withdrawDelay': 86400},
                            'message': {'value': 10_000_000, 'to': 'contract', 'validBefore': 2_000_000_000}}}
    summary = escrow_summary(request)
    assert '10 USDC' in summary and 'Base Sepolia (test funds)' in summary
    assert 'Recipient: recipient' in summary and '24 hours (86400 seconds)' in summary
    assert 'Exact request for verification' not in summary and 'channel_config' not in summary
    assert len(summary.splitlines()) < 15


def test_pending_overview_does_not_promise_spendable_credit():
    from src.custody.approval_ui import wallet_setup_status
    for state in ('permissions_pending', 'funding_requested', 'funding_submitting'):
        text = wallet_setup_status({'plan': {'state': state}})
        assert text.startswith('Pending ·')
        assert 'Paid tools require active permission and available funds.' in text
    assert wallet_setup_status({'plan': {'state': 'funding_review'}}).startswith('Action needed')
    assert wallet_setup_status({'plan': {'state': 'needs_review'}}).startswith('Needs attention')


def test_included_status_is_distinct_from_finalized_and_remains_locked():
    from src.custody.approval_ui import wallet_setup_status, request_locked, setup_just_completed
    plan = {'id': 'same', 'state': 'funding_finalizing'}
    text = wallet_setup_status({'plan': plan})
    assert text.startswith('Finalizing ·')
    assert 'available credit within your approved limits' in text
    assert 'collection continue in the background' in text
    assert request_locked(plan)
    assert not setup_just_completed({'plan': {'id': 'same', 'state': 'funding_submitting'}}, {'plan': plan})


@pytest.mark.parametrize('used,committed,proposed,blocked', [
    (120001, 8000000, 5000000, True),
    (120001, 8000000, 8000000, False),
    (9000000, 8000000, 8000000, True),
    (0, 0, 0, True),
    (0, 0, 5000000, False),
])
def test_total_limit_accounts_for_commitments_before_funding(used, committed, proposed, blocked):
    from src.custody.approval_ui import spending_limit_error
    snapshot = {'limits': {'used_micro_usd': used}, 'allocation': {'committed_micro_usd': committed}}
    error = spending_limit_error(snapshot, proposed)
    assert bool(error) is blocked
    if blocked:
        assert 'total of at least' in error
