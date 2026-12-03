"""Presentation must distinguish permission, funding and unavailable evidence."""
import pytest

from src.custody.approval_ui import allowance_summary, funding_summary, guided_context_actions, guided_review_summary


def test_allowance_preserves_used_amount_and_does_not_offer_per_payment_edit():
    text = allowance_summary({'limits': {'total_micro_usd': 10_000_000, 'used_micro_usd': 7_000_000,
                                        'remaining_micro_usd': 3_000_000, 'max_payment_micro_usd': 100_000}})
    assert 'Current total allowance: 10 USDC' in text
    assert 'Already used: 7 USDC' in text
    assert 'Remaining allowance: 3 USDC' in text
    assert '0.1 USDC · protected policy setting' in text
    assert 'does not move any funds' in text


@pytest.mark.parametrize('state', ['unavailable', 'not_checked'])
def test_unverified_balances_are_unavailable_even_if_stale_numbers_exist(state):
    text = funding_summary({'balance': {'state': state, 'wallet_micro_usd': 0, 'escrow_onchain_micro_usd': 1_000_000}})
    assert text.count('Unavailable') == 2
    assert '0 USDC' not in text and '1 USDC' not in text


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
