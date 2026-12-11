"""The custody service and desktop adapter must not load the legacy window."""
import os
import subprocess
import sys
from pathlib import Path


def test_public_desktop_and_human_channel_do_not_import_ui():
    script = '''
import importlib.abc
import sys

class RejectUI(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {'src.custody.approval_ui', 'tkinter', '_tkinter'}:
            raise AssertionError('Unexpected UI dependency: ' + fullname)

sys.meta_path.insert(0, RejectUI())
from src.custody import desktop_wallet, human_channel, human_client, private_ui
from src.custody.human_approvals import HumanApprovals, ReviewedEscrow
assert human_channel.HumanApprovals is HumanApprovals
assert human_channel.ReviewedEscrow is ReviewedEscrow
'''
    result = subprocess.run(
        [sys.executable, '-c', script],
        env={**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[2])},
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_retired_dashboard_command_refuses_before_custody_initialization(monkeypatch):
    from unittest.mock import Mock
    import pytest
    from src.custody import admin
    initialize = Mock(side_effect=AssertionError('No custody access for retired UI'))
    monkeypatch.setattr(admin, 'initialize', initialize)
    monkeypatch.setattr(sys, 'argv', ['custody-admin', '--config', '/synthetic/policy.json', 'approval-screen'])
    with pytest.raises(SystemExit) as failure:
        admin.main()
    assert failure.value.code == 2
    initialize.assert_not_called()
