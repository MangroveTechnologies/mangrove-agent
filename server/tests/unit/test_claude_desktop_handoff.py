"""Desktop handoff never opens Terminal or custody during tests."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from src.custody import human_client


def test_desktop_launch_checks_role_and_protected_file(monkeypatch):
    role = Mock()
    controller = human_client.RemoteApprovals(SimpleNamespace(require_role=role))
    ancestors, owned, launch = Mock(), Mock(), Mock()
    monkeypatch.setattr(human_client.sys, 'platform', 'darwin')
    monkeypatch.setattr(human_client, 'check_ancestors', ancestors)
    monkeypatch.setattr(human_client, 'check_owned_path', owned)
    monkeypatch.setattr(human_client.subprocess, 'run', launch)
    controller.open_claude()
    role.assert_called_once()
    assert owned.call_args.kwargs == {'owner': 0}
    assert ancestors.call_args.kwargs == {'allowed_owners': {0}}
    assert launch.call_args.args[0] == ['/usr/bin/open', '-a', 'Terminal',
        '/Library/MangroveCustody/client-template/scripts/custody-claude.command']
    launch.reset_mock()
    owned.side_effect = ValueError('untrusted file')
    with pytest.raises(ValueError):
        controller.open_claude()
    launch.assert_not_called()
    owned.reset_mock()
    role.side_effect = ValueError('wrong role')
    with pytest.raises(ValueError):
        controller.open_claude()
    owned.assert_not_called()
