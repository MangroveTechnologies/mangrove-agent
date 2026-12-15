"""Synthetic exact setup review and funds-backed budget checks."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.custody import desktop_setup
from tests.unit.test_guided_custody import guide  # noqa: F401
from tests.unit.test_spending_approvals import approvals  # noqa: F401


@pytest.fixture
def budget_guide(guide, monkeypatch):  # noqa: F811
    from src.custody.allocation import Allocation
    g, a = guide
    original = Allocation.snapshot
    evidence = dict(accounting_state='current', actual_spent_micro_usd=2_500_000,
                    escrow_allocation_micro_usd=4_500_000, pending_deposit_micro_usd=0,
                    exposure_hold_micro_usd=0, committed_micro_usd=7_000_000)
    monkeypatch.setattr(Allocation, 'snapshot', lambda self, wallet=None, chain=None:
                        {**original(self, wallet, chain), **evidence})
    status = g.status
    def checked():
        value = status()
        value['financial_summary'].update(accounting_state='current', restricted_escrow_micro_usd=0)
        return value
    monkeypatch.setattr(g, 'status', checked)
    monkeypatch.setattr(g, '_balances', lambda wallet: dict(state='verified', wallet_micro_usd=12_000_000))
    return g, a, evidence


def test_remaining_budget_is_bound_to_original_approval_and_preserves_usage(budget_guide):
    g, a, _ = budget_guide
    before = g.status()['limits']['used_micro_usd']
    plan = g.budget_plan(12_000_000, 0)['plan']
    assert plan['summary']['total_limit_micro_usd'] == 14_500_000
    assert plan['summary']['budget_review']['remaining_budget_micro_usd'] == 12_000_000
    assert a.posted == []
    approved = g.approve(plan['id'], plan['review_digest'])
    assert approved['limits']['used_micro_usd'] == before
    assert approved['limits']['total_micro_usd'] == 14_500_000
    assert g.approve(plan['id'], plan['review_digest']) == approved
    assert len(a.posted) == 1


def test_budget_cannot_exceed_verified_funds_or_release_escrow(budget_guide):
    g, a, _ = budget_guide
    for budget in (4_000_000, 16_500_001):
        with pytest.raises(ValueError):
            g.budget_plan(budget, 0)
    assert a.posted == []


@pytest.mark.parametrize('change', [dict(accounting_state='stale'), dict(actual_spent_micro_usd=None),
                                    dict(exposure_hold_micro_usd=1), dict(pending_deposit_micro_usd=1)])
def test_missing_accounting_or_existing_holds_never_become_zero(budget_guide, change):
    g, a, evidence = budget_guide
    evidence.update(change)
    with pytest.raises(ValueError):
        g.budget_plan(12_000_000, 0)
    assert a.posted == []


def test_approval_rechecks_cash_and_rejects_changed_review(budget_guide, monkeypatch):
    g, a, _ = budget_guide
    plan = g.budget_plan(12_000_000, 0)['plan']
    monkeypatch.setattr(g, '_balances', lambda wallet: dict(state='verified', wallet_micro_usd=1_000_000))
    with pytest.raises(ValueError):
        g.approve(plan['id'], plan['review_digest'])
    assert a.posted == []
    assert g._load()['plan']['state'] == 'draft'


def test_approval_rechecks_actual_spending(budget_guide):
    g, a, evidence = budget_guide
    plan = g.budget_plan(12_000_000, 0)['plan']
    evidence['actual_spent_micro_usd'] += 1
    with pytest.raises(ValueError, match='Spending changed'):
        g.approve(plan['id'], plan['review_digest'])
    assert a.posted == []


def test_deposit_still_has_independent_policy_and_allocation_guards(budget_guide):
    g, a, _ = budget_guide
    # 9M remaining + 2.5M spent cannot contain 7M already committed + 5M deposit.
    with pytest.raises(ValueError):
        g.budget_plan(9_000_000, 5_000_000)
    assert a.posted == []


def test_review_projection_has_no_private_or_unrelated_fields(budget_guide):
    g, _, _ = budget_guide
    current = g.budget_plan(12_000_000, 0)
    current['private_key'] = 'secret'
    current['plan']['summary']['signature'] = 'secret'
    public = desktop_setup.project(current)
    assert 'secret' not in str(public)
    assert public['plan']['budget'] == '12000000'
    assert public['plan']['total'] == '14500000'
    assert public['plan']['deposit'] == '0'


@pytest.mark.parametrize('payload', [dict(operation='sign'), dict(operation='read', path='/tmp/x'),
                                      dict(operation='prepare', budget=True, deposit='0'),
                                      dict(operation='prepare', budget='1e6', deposit='0'),
                                      dict(operation='approve', id='../x', digest='a')])
def test_adapter_rejects_generic_or_malformed_requests(payload):
    controller = Mock()
    with pytest.raises((ValueError, TypeError)):
        desktop_setup.dispatch(controller, payload)
    controller.guided_budget_plan.assert_not_called()
    controller.guided_approve.assert_not_called()


def test_exact_funding_identity_cannot_be_substituted(budget_guide):
    g, _, _ = budget_guide
    current = g.budget_plan(12_000_000, 0)
    controller = SimpleNamespace(guided_status=lambda: deepcopy(current), approve_escrow_request=Mock())
    with pytest.raises(ValueError, match='terms changed'):
        desktop_setup.dispatch(controller, dict(operation='deposit', id='other', digest='other'))
    controller.approve_escrow_request.assert_not_called()


def test_accounting_expiring_during_balance_read_refuses_review(budget_guide, monkeypatch):
    g, a, evidence = budget_guide
    def slow_balance(wallet):
        evidence['accounting_state'] = 'stale'
        return dict(state='verified', wallet_micro_usd=12_000_000)
    monkeypatch.setattr(g, '_balances', slow_balance)
    with pytest.raises(ValueError, match='Accounting changed'):
        g.budget_plan(12_000_000, 0)
    assert a.posted == []


def test_public_exact_deposit_uses_original_request_and_verified_terms(budget_guide):
    from tests.unit.test_guided_custody import deposit
    g, a, _ = budget_guide
    draft = g.budget_plan(12_000_000, 5_000_000)['plan']
    plan = g.approve(draft['id'], draft['review_digest'])['plan']
    record = deposit(g, a)
    current = g.report(plan['id'], 'prepared', record['identifier'])
    projected = desktop_setup.project(current)['plan']['funding']
    assert projected['id'] == record['identifier']
    assert projected['digest'] == record['revision']
    assert projected['amount'] == '5000000'
    assert projected['fee'] == '1'
    assert projected['wallet'] == a.wallet.lower()
    assert projected['token'] == record['request']['arguments']['domain']['verifyingContract'].lower()
    assert 'signature' not in str(projected)
    current['plan']['funding_request']['request']['arguments']['message']['value'] += 1
    with pytest.raises(ValueError, match='do not match'):
        desktop_setup.project(current)


def test_setup_projection_shows_only_allowlisted_failure_details(budget_guide):
    g, _, _ = budget_guide
    current = g.budget_plan(12_000_000, 0)
    current['plan'].update(state='needs_review', error_code='DEPOSIT_REVIEW_STATE_CONFLICT')
    shown = desktop_setup.project(current)['plan']
    assert shown['errorCode'] == 'DEPOSIT_REVIEW_STATE_CONFLICT'
    assert 'attach a prepared deposit review' in shown['errorMessage']
    current['plan']['error_code'] = 'synthetic-private-error'
    shown = desktop_setup.project(current)['plan']
    assert shown['errorCode'] is None and shown['errorMessage'] is None
    assert 'synthetic-private-error' not in str(shown)
