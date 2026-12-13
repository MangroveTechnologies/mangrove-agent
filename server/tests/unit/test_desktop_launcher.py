"""Desktop entry tests never open an app or access custody."""
import importlib.util
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[3]

@pytest.fixture
def launcher():
    spec = importlib.util.spec_from_file_location('desktop_entry', ROOT / 'scripts/custody-approval.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_missing_bundle_refuses_instead_of_opening_legacy(launcher, tmp_path):
    with pytest.raises(ValueError, match='new wallet app is missing'):
        launcher.verify_bundle(tmp_path, Mock())


def test_bundle_validates_all_paths_before_launch(launcher, tmp_path):
    bundle = tmp_path / 'scripts/desktop/Mangrove Wallet.app'
    binary = bundle / 'Contents/MacOS/mangrove-custody-desktop'
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b'synthetic')
    check = Mock()
    assert launcher.verify_bundle(tmp_path, check) == bundle
    assert (binary, 0) in [c.args for c in check.call_args_list]
    check.side_effect = ValueError('unsafe ownership')
    with pytest.raises(ValueError, match='unsafe ownership'):
        launcher.verify_bundle(tmp_path, check)


def test_app_waits_until_quit_and_wake_reopens_same_bundle(launcher, monkeypatch):
    bundle = Path('/protected/Mangrove Wallet.app')
    handlers = {}
    monkeypatch.setattr(launcher.signal, 'getsignal', lambda _: None)
    monkeypatch.setattr(launcher.signal, 'signal', lambda sig, handler: handlers.update({sig: handler}))
    child = Mock()
    calls = 0
    def wait(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            handlers[launcher.signal.SIGUSR1](None, None)
            raise subprocess.TimeoutExpired('synthetic', .25)
        return 0
    child.wait.side_effect = wait
    popen = Mock(return_value=child)
    run = Mock()
    monkeypatch.setattr(launcher.subprocess, 'Popen', popen)
    monkeypatch.setattr(launcher.subprocess, 'run', run)
    launcher.run_desktop(bundle)
    assert popen.call_args.args[0] == ['/usr/bin/open', '-W', str(bundle)]
    assert run.call_args.args[0] == ['/usr/bin/open', str(bundle)]
    assert '-n' not in run.call_args.args[0]


def test_launch_failure_is_not_success(launcher, monkeypatch):
    child = Mock()
    child.wait.return_value = 1
    monkeypatch.setattr(launcher.subprocess, 'Popen', Mock(return_value=child))
    monkeypatch.setattr(launcher.signal, 'signal', Mock())
    with pytest.raises(ValueError, match='could not be opened'):
        launcher.run_desktop(Path('/protected/Mangrove Wallet.app'))
