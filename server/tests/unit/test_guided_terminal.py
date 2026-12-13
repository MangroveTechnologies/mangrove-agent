"""Human terminal binds original funding plans and escrow reviews without new authority."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from src.custody import human_terminal as terminal


@pytest.fixture
def controller():
    result = Mock()
    result.guided_status.return_value = {
        'plan': {'id': 'original-plan', 'review_digest': 'original-digest', 'summary': {'funding_micro_usd': 5}},
        'chain_id': 84532, 'service_origin': 'https://example.com', 'wallet_selection': {'token': 'original-token'}}
    result.get_escrow_request.return_value = {'revision': 'escrow-revision', 'request': {'exact': 'terms'}}
    return result


@pytest.mark.parametrize('action', ['guided-select', 'guided-approve', 'guided-cancel', 'guided-retry',
                                    'escrow-approve', 'escrow-reject'])
def test_cancel_never_dispatches_guided_mutation(controller, monkeypatch, action):
    monkeypatch.setattr('builtins.input', lambda _: 'CANCEL')
    with pytest.raises(ValueError, match='cancelled'):
        terminal.execute(controller, SimpleNamespace(action=action, identifier='original-plan', address='wallet'))
    for method in ['guided_select_checked', 'guided_approve', 'guided_cancel', 'guided_retry',
                   'approve_escrow_request', 'reject_escrow_request']:
        getattr(controller, method).assert_not_called()


@pytest.mark.parametrize('action,method', [('guided-approve', 'guided_approve'), ('guided-cancel', 'guided_cancel')])
def test_plan_action_uses_exact_reviewed_identity(controller, monkeypatch, action, method):
    monkeypatch.setattr('builtins.input', lambda _: action.upper())
    terminal.execute(controller, SimpleNamespace(action=action, identifier='original-plan'))
    getattr(controller, method).assert_called_once_with('original-plan', 'original-digest')


def test_retry_keeps_original_plan_and_never_plans_replacement(controller, monkeypatch):
    monkeypatch.setattr('builtins.input', lambda _: 'GUIDED-RETRY')
    terminal.execute(controller, SimpleNamespace(action='guided-retry', identifier='original-plan'))
    controller.guided_retry.assert_called_once_with('original-plan')
    controller.guided_plan.assert_not_called()


@pytest.mark.parametrize('action', ['guided-approve', 'guided-cancel', 'guided-retry'])
def test_changed_plan_refuses_before_confirmation(controller, monkeypatch, action):
    prompt = Mock(side_effect=AssertionError('Must not confirm another plan'))
    monkeypatch.setattr('builtins.input', prompt)
    with pytest.raises(ValueError, match='original plan'):
        terminal.execute(controller, SimpleNamespace(action=action, identifier='other-plan'))
    prompt.assert_not_called()


@pytest.mark.parametrize('action,method', [('escrow-approve', 'approve_escrow_request'), ('escrow-reject', 'reject_escrow_request')])
def test_escrow_action_keeps_original_revision(controller, monkeypatch, action, method):
    monkeypatch.setattr('builtins.input', lambda _: action.upper())
    terminal.execute(controller, SimpleNamespace(action=action, identifier='original-deposit'))
    getattr(controller, method).assert_called_once_with('original-deposit', 'escrow-revision')


def test_selection_binds_reviewed_context(controller, monkeypatch):
    monkeypatch.setattr('builtins.input', lambda _: 'SELECT WALLET')
    terminal.execute(controller, SimpleNamespace(action='guided-select', address='wallet'))
    controller.guided_select_checked.assert_called_once_with('wallet', 'original-token')


def test_planning_never_approves_or_retries(controller):
    terminal.execute(controller, SimpleNamespace(action='guided-plan', total=25_000_000, funding=5_000_000))
    controller.guided_plan.assert_called_once_with(25_000_000, 5_000_000)
    controller.guided_approve.assert_not_called()
    controller.guided_retry.assert_not_called()
