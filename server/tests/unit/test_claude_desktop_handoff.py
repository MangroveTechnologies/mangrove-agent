"""Desktop handoff never opens Terminal or custody during tests."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from src.custody import human_client


def test_desktop_launch_checks_role_and_protected_file(monkeypatch):
    role = Mock()
    check = Mock()
    controller = human_client.RemoteApprovals(SimpleNamespace(require_role=role, call=check))
    ancestors, owned, launch = Mock(), Mock(), Mock()
    monkeypatch.setattr(human_client.sys, 'platform', 'darwin')
    monkeypatch.setattr(human_client, 'check_ancestors', ancestors)
    monkeypatch.setattr(human_client, 'check_owned_path', owned)
    monkeypatch.setattr(human_client.subprocess, 'run', launch)
    controller.open_claude('token', 'wallet')
    check.assert_called_once_with('wallet_launch_check', {'token': 'token', 'wallet_address': 'wallet'})
    role.assert_called_once()
    assert owned.call_args.kwargs == {'owner': 0}
    assert ancestors.call_args.kwargs == {'allowed_owners': {0}}
    assert launch.call_args.args[0] == ['/usr/bin/open', '-a', 'Terminal',
        '/Library/MangroveCustody/client-template/scripts/custody-claude.command']
    launch.reset_mock()
    owned.side_effect = ValueError('untrusted file')
    with pytest.raises(ValueError):
        controller.open_claude('token', 'wallet')
    launch.assert_not_called()
    owned.reset_mock()
    role.side_effect = ValueError('wrong role')
    with pytest.raises(ValueError):
        controller.open_claude('token', 'wallet')
    owned.assert_not_called()


@pytest.mark.parametrize('state', ['setup_required', 'switching', 'waiting_for_agent', 'sync_failed', None])
def test_launch_ui_fails_closed_until_acknowledged(state):
    from src.custody.approval_ui import wallet_launch_status
    assert not wallet_launch_status({'selected_wallet': 'wallet', 'wallet_selection': {
        'wallet': 'wallet', 'token': 'token', 'state': state}})[0]
    assert not wallet_launch_status({'selected_wallet': 'wallet', 'wallet_selection': {
        'wallet': 'other', 'token': 'old-token', 'state': 'ready'}})[0]
    assert wallet_launch_status({'selected_wallet': 'wallet', 'wallet_selection': {
        'wallet': 'wallet', 'token': 'token', 'state': 'ready'}}) == (True, 'Using wallet wallet')


def test_launch_rechecks_selection_and_never_starts_terminal_on_refusal(monkeypatch):
    check = Mock(side_effect=ValueError('selection changed'))
    controller = human_client.RemoteApprovals(SimpleNamespace(require_role=Mock(), call=check))
    monkeypatch.setattr(human_client.sys, 'platform', 'darwin')
    launch = Mock()
    monkeypatch.setattr(human_client.subprocess, 'run', launch)
    with pytest.raises(ValueError):
        controller.open_claude('old-token', 'old-wallet')
    launch.assert_not_called()
