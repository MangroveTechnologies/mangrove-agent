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




def test_launch_rechecks_selection_and_never_starts_terminal_on_refusal(monkeypatch):
    check = Mock(side_effect=ValueError('selection changed'))
    controller = human_client.RemoteApprovals(SimpleNamespace(require_role=Mock(), call=check))
    monkeypatch.setattr(human_client.sys, 'platform', 'darwin')
    launch = Mock()
    monkeypatch.setattr(human_client.subprocess, 'run', launch)
    with pytest.raises(ValueError):
        controller.open_claude('old-token', 'old-wallet')
    launch.assert_not_called()


def test_terminal_preflight_defers_to_authoritative_launch_gate(monkeypatch, capsys):
    import importlib.util
    import sys
    from pathlib import Path
    path = Path(__file__).resolve().parents[3] / 'scripts/custody-claude-check.py'
    spec = importlib.util.spec_from_file_location('claude_check_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.sys = SimpleNamespace(flags=SimpleNamespace(isolated=True), path=list(sys.path))
    controller = Mock()
    controller.guided_status.return_value = {'selected_wallet': 'synthetic-public-wallet',
        'wallet_selection': {'token': 'current-token', 'state': 'sync_failed'},
        'financial_summary': {'accounting_state': 'stale'}}
    controller.client.call.return_value = {'wallet': 'synthetic-public-wallet'}
    monkeypatch.setattr(human_client, 'initialize', lambda _: controller)
    monkeypatch.setattr(sys, 'argv', [str(path), '--config', '/synthetic/policy'])
    module.main()
    controller.client.call.assert_called_once_with('wallet_launch_check',
        {'token': 'current-token', 'wallet_address': 'synthetic-public-wallet'})
    assert 'Paid requests still require verified funds' in capsys.readouterr().out
    controller.client.call.side_effect = ValueError('eligibility refused')
    with pytest.raises(SystemExit, match='Claude launch refused'):
        module.main()
    assert capsys.readouterr().out == ''


def test_terminal_preflight_reports_only_allowlisted_launch_reason(monkeypatch):
    import importlib.util
    import sys
    from pathlib import Path
    from src.custody.launch_eligibility import LaunchRefused
    path = Path(__file__).resolve().parents[3] / 'scripts/custody-claude-check.py'
    spec = importlib.util.spec_from_file_location('claude_check_reason', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.sys = SimpleNamespace(flags=SimpleNamespace(isolated=True), path=list(sys.path))
    controller = Mock()
    controller.guided_status.return_value = {'selected_wallet':'wallet', 'wallet_selection':{'token':'token'}}
    controller.client.call.side_effect = LaunchRefused('LAUNCH_INCLUSION_UNAVAILABLE')
    monkeypatch.setattr(human_client, 'initialize', lambda _: controller)
    monkeypatch.setattr(sys, 'argv', [str(path), '--config', '/synthetic/policy'])
    with pytest.raises(SystemExit, match='LAUNCH_INCLUSION_UNAVAILABLE'):
        module.main()
