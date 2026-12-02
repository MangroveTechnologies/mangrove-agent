"""Preflight refuses unsafe deployment inputs before privileged mutations."""
import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.fixture
def setup():
    path = Path(__file__).resolve().parents[3] / 'scripts/setup-custody-macos.py'
    spec = importlib.util.spec_from_file_location('macos_setup', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_runtime_tree_refuses_external_link_without_changing_files(setup, tmp_path):
    runtime = tmp_path / 'runtime'
    runtime.mkdir()
    outside = tmp_path / 'outside'
    outside.write_text('preserve')
    before = outside.stat()
    (runtime / 'escape').symlink_to(outside)
    with pytest.raises(ValueError, match='escapes'):
        setup.inspect_runtime_tree(runtime)
    assert outside.read_text() == 'preserve'
    assert outside.stat().st_mode == before.st_mode
    assert outside.stat().st_uid == before.st_uid


def test_runtime_tree_refuses_special_files(setup, tmp_path):
    os.mkfifo(tmp_path / 'pipe')
    with pytest.raises(ValueError, match='special file'):
        setup.inspect_runtime_tree(tmp_path)


def test_runtime_tree_allows_internal_links_and_reports_needed_protection(setup, tmp_path):
    target = tmp_path / 'python'
    target.write_text('synthetic executable')
    target.chmod(0o777)
    (tmp_path / 'alias').symlink_to(target)
    assert setup.inspect_runtime_tree(tmp_path) is True
    assert target.stat().st_mode & 0o022  # inspection never hardens implicitly


def test_optional_absent_headers_must_still_resolve_inside_runtime(setup, tmp_path):
    runtime = tmp_path / 'runtime'
    runtime.mkdir()
    (runtime / 'PrivateHeaders').symlink_to(runtime / 'absent')
    setup.inspect_runtime_tree(runtime)
    assert not (runtime / 'absent').exists()
    (runtime / 'outside').symlink_to(tmp_path / 'absent-outside')
    with pytest.raises(ValueError, match='escapes'):
        setup.inspect_runtime_tree(runtime)


def test_arbitrary_python_path_is_not_eligible_for_root_protection(setup, tmp_path):
    target = tmp_path / 'python'
    target.touch()
    with pytest.raises(ValueError, match='Python.org framework'):
        setup.runtime_plan(target, protect=True)


def test_install_without_admin_never_runs_preflight_or_mutates(setup, monkeypatch):
    monkeypatch.setattr(setup.os, 'geteuid', lambda: 501)
    preflight = Mock(side_effect=AssertionError('must not run'))
    monkeypatch.setattr(setup, 'preflight', preflight)
    with pytest.raises(ValueError, match='Administrator authentication'):
        setup.install(SimpleNamespace())
    preflight.assert_not_called()


@pytest.mark.parametrize('entry', ['directory', 'dangling_link'])
def test_existing_installation_is_preserved_before_runtime_or_account_work(setup, tmp_path, monkeypatch, entry):
    home = tmp_path / 'custody'
    if entry == 'directory':
        home.mkdir()
        (home / 'preserve').write_text('state sentinel')
    else:
        home.symlink_to(tmp_path / 'missing')
    monkeypatch.setattr(setup, 'HOME', home)
    monkeypatch.setattr(setup, 'PLIST', tmp_path / 'service.plist')
    monkeypatch.setattr(setup.sys, 'platform', 'darwin')
    monkeypatch.setattr(setup, 'account', lambda name: SimpleNamespace(pw_uid=502))
    monkeypatch.setattr(setup, 'runtime_plan', Mock(side_effect=AssertionError('must not run')))
    with pytest.raises(ValueError, match='never overwrites'):
        setup.preflight(SimpleNamespace(agent_user='agent', custody_user='_custody'))
    if entry == 'directory':
        assert (home / 'preserve').read_text() == 'state sentinel'
    else:
        assert home.is_symlink()


def test_sudo_authority_or_policy_error_refuses_before_protection(setup, monkeypatch):
    args = SimpleNamespace(agent_user='agent', custody_user='_custody')
    monkeypatch.setattr(setup.os, 'geteuid', lambda: 0)
    monkeypatch.setenv('SUDO_USER', 'administrator')
    monkeypatch.setattr(setup, 'account', lambda name: SimpleNamespace(pw_uid=501))
    monkeypatch.setattr(setup, 'preflight', lambda args: (None, None, 450, Path('/python'), Path('/runtime'), True))
    guard = Mock(side_effect=ValueError('Account has sudo authority or its policy could not be verified'))
    monkeypatch.setattr(setup, 'installer_module', lambda: SimpleNamespace(require_no_sudo_authority=guard))
    mutation = Mock(side_effect=AssertionError('must not run'))
    monkeypatch.setattr(setup, 'run', mutation)
    with pytest.raises(ValueError, match='sudo authority or its policy'):
        setup.install(args)
    mutation.assert_not_called()
    guard.assert_called_once_with('agent')
