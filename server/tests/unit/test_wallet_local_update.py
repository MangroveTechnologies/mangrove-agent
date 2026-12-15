"""Local candidate packaging only; no sudo, services, or real installation."""
import hashlib
import io
import importlib.util
import json
import tarfile
from pathlib import Path

import pytest


@pytest.fixture
def helper():
    path = Path(__file__).resolve().parents[3] / 'scripts/wallet-local-update.py'
    spec = importlib.util.spec_from_file_location('local_candidate', path)
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


@pytest.mark.parametrize('path', ['../escape', '/tmp/escape', 'server/agent-data/wallets.db',
                                   'server/src/config/local-config.json', '.env', 'secret.pem'])
def test_private_or_unsafe_paths_are_not_packaged(helper, path):
    with pytest.raises(ValueError):
        helper.safe(path)


def test_snapshot_includes_current_uncommitted_bytes_and_embedded_app(helper, tmp_path, monkeypatch):
    root = tmp_path / 'repo'
    root.mkdir()
    code = root / 'scripts/candidate.py'
    code.parent.mkdir()
    code.write_text('local uncommitted code')
    executable = root / helper.BUNDLE / 'Contents/MacOS/mangrove-custody-desktop'
    executable.parent.mkdir(parents=True)
    from tests.unit.test_wallet_release import complete_source
    complete_source(root, built=True)
    from types import SimpleNamespace
    monkeypatch.setattr(helper.subprocess, 'run', lambda *a, **k: SimpleNamespace(stdout='mangrove-protected-release-v1'))
    executable.chmod(0o755)
    monkeypatch.setattr(helper, 'ROOT', root)
    monkeypatch.setattr(helper, 'source_files', lambda: [Path('scripts/candidate.py')])
    out = tmp_path / 'package'
    helper.package(out)
    info = json.loads((out / 'manifest.json').read_text())
    assert info['local_revision'] == hashlib.sha256((out / 'source.tar').read_bytes()).hexdigest()
    with tarfile.open(out / 'source.tar') as stream:
        assert stream.extractfile('scripts/candidate.py').read() == b'local uncommitted code'
        member = stream.getmember(str(helper.DESTINATION / 'Contents/MacOS/mangrove-custody-desktop'))
        assert member.mode == 0o755
    with pytest.raises(ValueError, match='never overwritten'):
        helper.package(out)


def test_install_refuses_nonhuman_terminal_before_reading_candidate(helper, tmp_path, monkeypatch):
    monkeypatch.setattr(helper.sys.stdin, 'isatty', lambda: False)
    with pytest.raises(ValueError, match='human macOS Terminal'):
        helper.install(tmp_path, 'a'*64)


@pytest.mark.parametrize('duplicate', [False, True])
def test_dependency_preflight_compares_exact_candidate_and_installed_lock(helper, tmp_path, duplicate):
    archive = tmp_path / 'source.tar'
    old = tmp_path / 'installed.lock'
    old.write_bytes(b'mangroveai==2.8.1 \\\n    --hash=sha256:old\n')
    with tarfile.open(archive, 'w') as stream:
        for _ in range(2 if duplicate else 1):
            data = b'mangroveai==2.9.0 \\\n    --hash=sha256:new\n'
            member = tarfile.TarInfo('server/requirements-custody.lock')
            member.size = len(data)
            stream.addfile(member, io.BytesIO(data))
    if duplicate:
        with pytest.raises(ValueError, match='one bounded'):
            helper.dependency_changes(archive, old)
    else:
        assert helper.dependency_changes(archive, old) == ['mangroveai: 2.8.1 -> 2.9.0']


@pytest.mark.parametrize('runtime', [False, True])
def test_dependency_change_requires_opt_in_and_separate_confirmation_before_elevation(helper, tmp_path, monkeypatch, runtime):
    from types import SimpleNamespace
    from unittest.mock import Mock
    archive = tmp_path / 'source.tar'
    archive.write_bytes(b'synthetic')
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    monkeypatch.setattr(helper.sys, 'platform', 'darwin')
    monkeypatch.setattr(helper.sys.stdin, 'isatty', lambda: True)
    monkeypatch.setattr(helper.os, 'geteuid', lambda: 501)
    bootstrap = SimpleNamespace(INSTALL=tmp_path, protected_record=lambda: {'human_uid': 501},
                                stage_and_provision=Mock())
    spec = SimpleNamespace(loader=SimpleNamespace(exec_module=lambda _: None))
    monkeypatch.setattr(helper.importlib.util, 'spec_from_file_location', lambda *args: spec)
    monkeypatch.setattr(helper.importlib.util, 'module_from_spec', lambda _: bootstrap)
    monkeypatch.setattr(helper, 'dependency_changes', lambda *_: ['mangroveai: 2.8.1 -> 2.9.0'])
    confirmation = Mock(side_effect=['INSTALL', ''])
    monkeypatch.setattr('builtins.input', confirmation)
    if runtime:
        helper.install(tmp_path, digest, upgrade_dependencies=True)
        assert confirmation.call_count == 2
    else:
        with pytest.raises(ValueError, match='separately approved'):
            helper.install(tmp_path, digest)
        confirmation.assert_not_called()
    bootstrap.stage_and_provision.assert_not_called()


@pytest.mark.parametrize('outcome', ['ready', 'failed', 'cancelled'])
@pytest.mark.parametrize('runtime', [False, True])
def test_installed_update_requires_restricted_agent_handoff(helper, tmp_path, monkeypatch, capsys, outcome, runtime):
    from types import SimpleNamespace
    from unittest.mock import Mock
    import subprocess
    archive = tmp_path / 'source.tar'
    archive.write_bytes(b'synthetic public source')
    expected = hashlib.sha256(archive.read_bytes()).hexdigest()
    monkeypatch.setattr(helper.sys, 'platform', 'darwin')
    monkeypatch.setattr(helper.sys.stdin, 'isatty', lambda: True)
    monkeypatch.setattr(helper.os, 'geteuid', lambda: 501)
    monkeypatch.setattr('builtins.input', lambda prompt: 'UPGRADE RUNTIME' if 'UPGRADE RUNTIME' in prompt else 'INSTALL')
    resume = Mock()
    if outcome == 'failed':
        resume.side_effect = subprocess.CalledProcessError(1, 'su')
    elif outcome == 'cancelled':
        resume.side_effect = KeyboardInterrupt()
    bootstrap = SimpleNamespace(
        protected_record=Mock(return_value={'human_uid': 501, 'revision': expected}),
        stage_and_provision=Mock(), resume_agent=resume, launch_human_approval=Mock(),
        INSTALL=tmp_path,
        PYTHON=Path('/synthetic/python'))
    monkeypatch.setattr(helper, 'dependency_changes', lambda *_: [])
    spec = SimpleNamespace(loader=SimpleNamespace(exec_module=lambda _: None))
    monkeypatch.setattr(helper.importlib.util, 'spec_from_file_location', lambda *args: spec)
    monkeypatch.setattr(helper.importlib.util, 'module_from_spec', lambda _: bootstrap)
    run = Mock()
    monkeypatch.setattr(helper.subprocess, 'run', run)
    if outcome == 'ready':
        helper.install(tmp_path, expected, upgrade_dependencies=runtime)
    else:
        with pytest.raises((subprocess.CalledProcessError, KeyboardInterrupt)):
            helper.install(tmp_path, expected, upgrade_dependencies=runtime)
    bootstrap.stage_and_provision.assert_called_once()
    assert bootstrap.stage_and_provision.call_args.kwargs['operation'] == ('upgrade-runtime' if runtime else 'upgrade')
    resume.assert_called_once_with()
    assert bootstrap.launch_human_approval.call_count == (outcome == 'ready')
    run.assert_called_once_with(['/usr/bin/sudo', '-k'], check=False)
    output = capsys.readouterr().out
    assert ('Wallet software and restricted agent are ready.' in output) == (outcome == 'ready')
    if outcome != 'ready':
        assert 'startup did not complete' in output
        assert 'mangrove-agent account password' in output
