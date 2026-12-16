"""Independent human terminal review; no real custody or external operations."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from src.custody import human_terminal as terminal


@pytest.mark.parametrize('action', ['create', 'approve', 'reject', 'enroll', 'sync', 'audit-retry'])
def test_cancel_never_dispatches_authorization(action, monkeypatch):
    controller = Mock()
    controller.guided_status.return_value = {'chain_id': 84532}
    controller.spending.review.return_value = {'revision': 'reviewed'}
    controller.enrollment_review.return_value = {'review_digest': 'reviewed'}
    controller.audit_poll.return_value = {'state': 'pending'}
    monkeypatch.setattr('builtins.input', lambda _: 'CANCEL')
    args = SimpleNamespace(action=action, mainnet=False, identifier='request', address='wallet', per_payment=1, total=2)
    with pytest.raises(ValueError, match='cancelled'):
        terminal.execute(controller, args)
    for call in [controller.create_wallet, controller.enrollment_approve, controller.spending.approve,
                 controller.spending.reject, controller.spending.sync, controller.audit_retry]:
        call.assert_not_called()


def test_approval_uses_exact_displayed_revision_and_original_request(monkeypatch, capsys):
    controller = Mock()
    record = {'revision': 'exact-original-revision', 'request': {'wallet': 'public', 'total': 25}}
    controller.spending.review.return_value = record
    monkeypatch.setattr('builtins.input', lambda _: 'APPROVE')
    terminal.execute(controller, SimpleNamespace(action='approve', identifier='original-id'))
    assert 'exact-original-revision' in capsys.readouterr().out
    controller.spending.approve.assert_called_once_with('original-id', 'exact-original-revision')
    controller.require_role.assert_called_once()


@pytest.mark.parametrize('mainnet,network', [(False, 'Base Sepolia (test funds)'), (True, 'Base Mainnet (real funds)')])
def test_creation_shows_network_before_separate_confirmation(monkeypatch, capsys, mainnet, network):
    controller = Mock()
    controller.guided_status.return_value = {'chain_id': 8453 if mainnet else 84532}
    def confirm(_):
        assert network in capsys.readouterr().out
        controller.create_wallet.assert_not_called()
        return 'CREATE WALLET'
    monkeypatch.setattr('builtins.input', confirm)
    terminal.execute(controller, SimpleNamespace(action='create', mainnet=mainnet))
    controller.create_wallet.assert_called_once_with(network)


def test_production_creation_defaults_to_active_mainnet_without_flag(monkeypatch):
    controller = Mock()
    controller.guided_status.return_value = {'chain_id': 8453}
    monkeypatch.setattr('builtins.input', lambda _: 'CREATE WALLET')
    terminal.execute(controller, SimpleNamespace(action='create', mainnet=False))
    controller.create_wallet.assert_called_once_with('Base Mainnet (real funds)')


def test_wrong_role_refuses_before_any_read_or_mutation():
    controller = Mock()
    controller.require_role.side_effect = ValueError('wrong identity')
    with pytest.raises(ValueError, match='identity'):
        terminal.execute(controller, SimpleNamespace(action='requests'))
    controller.spending.list_requests.assert_not_called()


def test_noninteractive_terminal_never_connects(monkeypatch):
    monkeypatch.setattr(terminal.sys, 'argv', ['human', '--config', '/protected/policy.json', 'requests'])
    monkeypatch.setattr(terminal.sys.stdin, 'isatty', lambda: False)
    connect = Mock()
    monkeypatch.setattr(terminal, 'initialize', connect)
    with pytest.raises(ValueError, match='independent human terminal'):
        terminal.main()
    connect.assert_not_called()


def test_public_review_escapes_terminal_controls(monkeypatch, capsys):
    monkeypatch.setattr('builtins.input', lambda _: 'CANCEL')
    with pytest.raises(ValueError):
        terminal.confirm({'label': '\x1b[2JPRIVATE'}, 'APPROVE')
    assert '\x1b' not in capsys.readouterr().out
