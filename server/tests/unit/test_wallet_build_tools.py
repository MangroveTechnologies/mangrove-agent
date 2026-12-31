"""Synthetic prerequisite installation: no downloads, sudo or system changes."""
import hashlib
import importlib.util
import io
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


def load_release():
    path = Path(__file__).resolve().parents[3] / 'scripts/wallet_release.py'
    spec = importlib.util.spec_from_file_location('build_tools_under_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def tools(tmp_path, monkeypatch):
    module = load_release()
    human = tmp_path / 'human'
    human.mkdir(mode=0o700)
    monkeypatch.setattr(module.Path, 'home', lambda: human)
    monkeypatch.setattr(module.sys, 'platform', 'darwin')
    monkeypatch.setattr(module.os, 'geteuid', lambda: 501)
    monkeypatch.setattr(module.sys, 'stdin', SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(module.platform, 'machine', lambda: 'arm64')
    monkeypatch.setattr(module.subprocess, 'run', Mock(return_value=SimpleNamespace(stdout='version')))
    return module


@pytest.mark.parametrize('answer', ['', 'yes', 'INSTALL', 'cancel'])
def test_decline_never_downloads_or_creates_tools(tools, monkeypatch, answer):
    monkeypatch.setattr('builtins.input', lambda _: answer)
    with pytest.raises(ValueError, match='cancelled'):
        tools.install_missing_tools(['cargo', 'npm'])
    tools.subprocess.run.assert_not_called()
    assert not tools.tools_home().exists()


@pytest.mark.parametrize('condition', ['root', 'noninteractive', 'linux', 'unsupported_arch'])
def test_automatic_install_is_human_macos_only(tools, monkeypatch, condition):
    if condition == 'root':
        monkeypatch.setattr(tools.os, 'geteuid', lambda: 0)
    elif condition == 'noninteractive':
        monkeypatch.setattr(tools.sys, 'stdin', SimpleNamespace(isatty=lambda: False))
    elif condition == 'linux':
        monkeypatch.setattr(tools.sys, 'platform', 'linux')
    else:
        monkeypatch.setattr(tools.platform, 'machine', lambda: 'unknown')
    prompt = Mock(side_effect=AssertionError('must refuse before prompt'))
    monkeypatch.setattr('builtins.input', prompt)
    with pytest.raises(ValueError):
        tools.install_missing_tools(['cargo'])
    prompt.assert_not_called()
    tools.subprocess.run.assert_not_called()
    assert not tools.tools_home().exists()


def test_approval_installs_only_requested_groups_without_sudo(tools, monkeypatch, capsys):
    monkeypatch.setattr('builtins.input', lambda _: 'INSTALL TOOLS')
    install = Mock()
    monkeypatch.setattr(tools, 'install_tool', install)
    tools.install_missing_tools(['cargo', 'rustc'])
    assert [call.args[0] for call in install.call_args_list] == ['Rust']
    assert install.call_args.args[1] == tools.tool_packages()['Rust']
    assert tools.tools_home().stat().st_mode & 0o777 == 0o700
    tools.subprocess.run.assert_not_called()
    output = capsys.readouterr().out
    assert 'SHA-256:' in output and 'separate approvals' in output


def test_apple_dialog_stops_before_other_installs(tools, monkeypatch):
    monkeypatch.setattr('builtins.input', lambda _: 'INSTALL TOOLS')
    install = Mock()
    monkeypatch.setattr(tools, 'install_tool', install)
    with pytest.raises(ValueError, match='Complete the Apple installation dialog'):
        tools.install_missing_tools(['npm', 'Apple Command Line Tools'])
    tools.subprocess.run.assert_called_once_with(['/usr/bin/xcode-select', '--install'], check=True, timeout=30)
    install.assert_not_called()
    assert not tools.tools_home().exists()


@pytest.mark.parametrize('unsafe', ['symlink', 'writable', 'file'])
def test_unsafe_install_directory_is_refused(tools, monkeypatch, tmp_path, unsafe):
    home = tools.tools_home()
    if unsafe == 'symlink':
        home.symlink_to(tmp_path, target_is_directory=True)
    elif unsafe == 'writable':
        home.mkdir(mode=0o777)
        home.chmod(0o777)
    else:
        home.write_text('not a directory')
    monkeypatch.setattr('builtins.input', lambda _: 'INSTALL TOOLS')
    install = Mock()
    monkeypatch.setattr(tools, 'install_tool', install)
    with pytest.raises((ValueError, FileExistsError)):
        tools.install_missing_tools(['npm'])
    install.assert_not_called()


def test_concurrent_install_is_refused(tools, monkeypatch):
    monkeypatch.setattr('builtins.input', lambda _: 'INSTALL TOOLS')
    monkeypatch.setattr(tools.fcntl, 'flock', Mock(side_effect=BlockingIOError))
    install = Mock()
    monkeypatch.setattr(tools, 'install_tool', install)
    with pytest.raises(ValueError, match='Another build tool installation'):
        tools.install_missing_tools(['npm'])
    install.assert_not_called()


def test_checksum_mismatch_cannot_extract_or_run_installer(tools, monkeypatch):
    home = tools.tools_home()
    home.mkdir(mode=0o700)
    def fake_download(args, **kwargs):
        Path(args[args.index('--output') + 1]).write_bytes(b'corrupt archive')
    tools.subprocess.run.side_effect = fake_download
    with pytest.raises(ValueError, match='SHA-256'):
        tools.install_tool('Rust', tools.tool_packages()['Rust'], home)
    assert tools.subprocess.run.call_count == 1
    assert list(home.iterdir()) == []
    command = tools.subprocess.run.call_args.args[0]
    assert command[0] == '/usr/bin/curl'
    assert command[1] == '--disable'  # Ignore ~/.curlrc before processing other options.
    assert '--proto-redir' in command and '--max-time' in command


def synthetic_archive(destination, stem, fault=None):
    with tarfile.open(destination, 'w') as stream:
        for name in ('bin/node', 'bin/npm'):
            member = tarfile.TarInfo(stem + '/' + name)
            member.mode = 0o755
            member.size = 4
            stream.addfile(member, io.BytesIO(b'test'))
        if fault:
            member = tarfile.TarInfo('../escape' if fault == 'traversal' else stem + '/escape')
            if fault == 'symlink':
                member.type = tarfile.SYMTYPE
                member.linkname = '/outside'
            elif fault == 'device':
                member.type = tarfile.CHRTYPE
            stream.addfile(member)


@pytest.mark.parametrize('fault', ['traversal', 'symlink', 'device'])
def test_unsafe_archive_is_refused_before_execution(tools, monkeypatch, fault):
    home = tools.tools_home()
    home.mkdir(mode=0o700)
    stem = tools.tool_packages()['Node/npm'][0]
    monkeypatch.setattr(tools, 'download_tool', lambda url, checksum, path: synthetic_archive(path, stem, fault))
    with pytest.raises((ValueError, tarfile.FilterError)):
        tools.install_tool('Node/npm', tools.tool_packages()['Node/npm'], home)
    tools.subprocess.run.assert_not_called()
    assert list(home.iterdir()) == []


def test_install_publishes_only_verified_complete_tools(tools, monkeypatch):
    home = tools.tools_home()
    home.mkdir(mode=0o700)
    package = tools.tool_packages()['Node/npm']
    monkeypatch.setattr(tools, 'download_tool', lambda url, checksum, path: synthetic_archive(path, package[0]))
    tools.install_tool('Node/npm', package, home)
    assert (home / package[0] / 'bin/npm').is_file()
    assert (home / package[0]).stat().st_mode & 0o777 == 0o700
    assert [Path(call.args[0][0]).name for call in tools.subprocess.run.call_args_list] == ['node', 'npm']
    with pytest.raises(ValueError, match='Existing'):
        tools.install_tool('Node/npm', package, home)


def test_failed_post_install_check_leaves_no_partial_install(tools, monkeypatch):
    home = tools.tools_home()
    home.mkdir(mode=0o700)
    package = tools.tool_packages()['Node/npm']
    monkeypatch.setattr(tools, 'download_tool', lambda url, checksum, path: synthetic_archive(path, package[0]))
    tools.subprocess.run.side_effect = tools.subprocess.CalledProcessError(1, 'node')
    with pytest.raises(tools.subprocess.CalledProcessError):
        tools.install_tool('Node/npm', package, home)
    assert list(home.iterdir()) == []


@pytest.mark.parametrize('arch', ['arm64', 'x86_64'])
def test_pins_are_exact_official_release_archives(tools, monkeypatch, arch):
    monkeypatch.setattr(tools.platform, 'machine', lambda: arch)
    for stem, url, checksum in tools.tool_packages().values():
        assert url.startswith(('https://nodejs.org/dist/v22.24.0/', 'https://static.rust-lang.org/dist/rust-1.100.1-'))
        assert stem in url and 'latest' not in url
        assert len(bytes.fromhex(checksum)) == hashlib.sha256().digest_size


def test_approved_install_rechecks_before_building(tools, monkeypatch, tmp_path):
    available = {'node', 'npm'}
    monkeypatch.setattr(tools.shutil, 'which', lambda name, **kwargs: '/tools/' + name if name in available else None)
    def install(problems):
        assert problems == ['cargo', 'rustc']
        available.update(problems)
    installer = Mock(side_effect=install)
    monkeypatch.setattr(tools, 'install_missing_tools', installer)
    tools.build_environment(tmp_path, install=True)
    installer.assert_called_once()
    assert sum(call.args[0] == ['/tools/cargo', '--version']
               for call in tools.subprocess.run.call_args_list) == 1


def test_working_tools_never_prompt_or_install(tools, monkeypatch, tmp_path):
    monkeypatch.setattr(tools.shutil, 'which', lambda name, **kwargs: '/tools/' + name)
    installer = Mock(side_effect=AssertionError('no installation needed'))
    monkeypatch.setattr(tools, 'install_missing_tools', installer)
    tools.build_environment(tmp_path, install=True)
    installer.assert_not_called()


def test_noninteractive_builder_never_installs_missing_tools(tools, monkeypatch, tmp_path):
    monkeypatch.setattr(tools.shutil, 'which', lambda name, **kwargs: None)
    installer = Mock(side_effect=AssertionError('must remain opt-in'))
    monkeypatch.setattr(tools, 'install_missing_tools', installer)
    with pytest.raises(ValueError, match='missing'):
        tools.build_archive(tmp_path, 'a' * 40, tmp_path / 'source.tar')
    installer.assert_not_called()
    tools.subprocess.run.assert_not_called()


def test_failed_install_stops_before_git_snapshot(tools, monkeypatch, tmp_path):
    monkeypatch.setattr(tools.shutil, 'which', lambda name, **kwargs: None)
    monkeypatch.setattr(tools, 'install_missing_tools', Mock(side_effect=ValueError('download failed')))
    with pytest.raises(ValueError, match='download failed'):
        tools.build_archive(tmp_path, 'a' * 40, tmp_path / 'source.tar', install_tools=True)
    assert not any('archive' in call.args[0] for call in tools.subprocess.run.call_args_list)
    assert not (tmp_path / 'source.tar').exists()


def test_completed_managed_tools_are_reused_without_installing(tools, monkeypatch, tmp_path):
    home = tools.tools_home()
    home.mkdir(mode=0o700)
    packages = tools.tool_packages()
    for stem, _, _ in packages.values():
        (home / stem).mkdir(mode=0o700)
    def which(name, *, path):
        group = 'Node/npm' if name in ('node', 'npm') else 'Rust'
        directory = str(home / packages[group][0] / 'bin')
        return directory + '/' + name if directory in path.split(':') else '/broken/' + name
    monkeypatch.setattr(tools.shutil, 'which', which)
    installer = Mock(side_effect=AssertionError('completed installation must be reused'))
    monkeypatch.setattr(tools, 'install_missing_tools', installer)
    first = tools.build_environment(tmp_path, install=True)
    second = tools.build_environment(tmp_path, install=True)
    assert first == second
    assert all(not call.args[0][0].startswith('/broken/') for call in tools.subprocess.run.call_args_list)
    installer.assert_not_called()


def test_symlink_install_lock_never_touches_target(tools, monkeypatch, tmp_path):
    home = tools.tools_home()
    home.mkdir(mode=0o700)
    target = tmp_path / 'unrelated'
    target.write_text('unchanged')
    (home / '.install.lock').symlink_to(target)
    monkeypatch.setattr('builtins.input', lambda _: 'INSTALL TOOLS')
    install = Mock()
    monkeypatch.setattr(tools, 'install_tool', install)
    with pytest.raises(OSError):
        tools.install_missing_tools(['cargo'])
    install.assert_not_called()
    assert target.read_text() == 'unchanged'


def test_broken_existing_tools_are_detected_before_approval(tools, monkeypatch, tmp_path):
    monkeypatch.setattr(tools.shutil, 'which', lambda name, **kwargs: '/tools/' + name)
    def run(args, **kwargs):
        if args[0] == '/tools/cargo':
            raise tools.subprocess.CalledProcessError(1, args)
        return SimpleNamespace(stdout='version')
    tools.subprocess.run.side_effect = run
    installer = Mock(side_effect=ValueError('human declined'))
    monkeypatch.setattr(tools, 'install_missing_tools', installer)
    with pytest.raises(ValueError, match='human declined'):
        tools.build_environment(tmp_path, install=True)
    installer.assert_called_once_with(['cargo'])


@pytest.mark.parametrize('group,commands', [('Node/npm', ('node', 'npm')), ('Rust', ('cargo', 'rustc'))])
def test_simulated_40_second_first_start_publishes_once(tools, monkeypatch, group, commands):
    home = tools.tools_home()
    home.mkdir(mode=0o700)
    package = tools.tool_packages()[group]
    downloads = Mock(side_effect=lambda url, checksum, path: synthetic_archive(path, package[0]))
    monkeypatch.setattr(tools, 'download_tool', downloads)
    seen = []
    def run(args, **kwargs):
        if args[0] == '/bin/sh':
            prefix = Path(next(arg.removeprefix('--prefix=') for arg in args if arg.startswith('--prefix=')))
            (prefix / 'bin').mkdir(parents=True)
            for command in commands:
                (prefix / 'bin' / command).write_text('synthetic')
            return SimpleNamespace(stdout='installed')
        seen.append(Path(args[0]).name)
        if kwargs['timeout'] < 40:
            raise tools.subprocess.TimeoutExpired(args, kwargs['timeout'])
        return SimpleNamespace(stdout='version')
    tools.subprocess.run.side_effect = run
    tools.install_tool(group, package, home)
    assert seen == list(commands)
    assert (home / package[0]).is_dir()
    tools.subprocess.run.side_effect = None
    monkeypatch.setattr(tools.shutil, 'which', lambda name, **kw: str(home / package[0] / 'bin' / name))
    installer = Mock(side_effect=AssertionError('completed tool must be reused'))
    monkeypatch.setattr(tools, 'install_missing_tools', installer)
    tools.build_environment(home, install=True)
    downloads.assert_called_once()
    installer.assert_not_called()


def test_timed_out_complete_candidate_is_revalidated_without_download(tools, monkeypatch):
    home = tools.tools_home()
    home.mkdir(mode=0o700)
    package = tools.tool_packages()['Node/npm']
    downloads = Mock(side_effect=lambda url, checksum, path: synthetic_archive(path, package[0]))
    monkeypatch.setattr(tools, 'download_tool', downloads)
    tools.subprocess.run.side_effect = tools.subprocess.TimeoutExpired('node', 180)
    with pytest.raises(tools.ToolCheckTimeout, match='180 seconds'):
        tools.install_tool('Node/npm', package, home)
    target = home / package[0]
    assert (target / 'bin/node').is_file()
    assert (target / tools.PENDING_VALIDATION).stat().st_mode & 0o777 == 0o600
    monkeypatch.setattr(tools.shutil, 'which', lambda name, **kw: str(target / 'bin' / name))
    installer = Mock(side_effect=AssertionError('never reinstall timed out tools'))
    monkeypatch.setattr(tools, 'install_missing_tools', installer)
    tools.subprocess.run.side_effect = None
    tools.build_environment(home, install=True)
    assert not (target / tools.PENDING_VALIDATION).exists()
    assert [call.kwargs['timeout'] for call in tools.subprocess.run.call_args_list[:3]] == [180, 180, 180]
    downloads.assert_called_once()
    installer.assert_not_called()


def test_slow_existing_tool_never_requests_reinstallation(tools, monkeypatch, tmp_path):
    monkeypatch.setattr(tools.shutil, 'which', lambda name, **kw: '/tools/' + name)
    tools.subprocess.run.side_effect = tools.subprocess.TimeoutExpired('node', 30)
    installer = Mock()
    monkeypatch.setattr(tools, 'install_missing_tools', installer)
    with pytest.raises(tools.ToolCheckTimeout, match='30 seconds'):
        tools.build_environment(tmp_path, install=True)
    installer.assert_not_called()


def test_pending_candidate_must_validate_before_build_environment_is_returned(tools, monkeypatch, tmp_path):
    home = tools.tools_home()
    home.mkdir(mode=0o700)
    target = home / tools.tool_packages()['Rust'][0]
    target.mkdir(mode=0o700)
    pending = target / tools.PENDING_VALIDATION
    pending.touch(mode=0o600)
    tools.subprocess.run.side_effect = tools.subprocess.TimeoutExpired('cargo', 180)
    with pytest.raises(tools.ToolCheckTimeout):
        tools.build_environment(tmp_path, install=True)
    assert pending.exists()
    assert tools.subprocess.run.call_args.kwargs['timeout'] == 180


@pytest.mark.parametrize('fault', ['symlink', 'writable', 'contents', 'hardlink'])
def test_unsafe_pending_validation_marker_is_refused(tools, monkeypatch, tmp_path, fault):
    home = tools.tools_home()
    home.mkdir(mode=0o700)
    target = home / tools.tool_packages()['Rust'][0]
    target.mkdir(mode=0o700)
    pending = target / tools.PENDING_VALIDATION
    if fault == 'symlink':
        pending.symlink_to(tmp_path / 'other')
    else:
        pending.touch(mode=0o600)
        if fault == 'writable':
            pending.chmod(0o666)
        elif fault == 'contents':
            pending.write_text('unexpected')
        else:
            (target / 'alias').hardlink_to(pending)
    with pytest.raises(ValueError, match='Unsafe pending'):
        tools.build_environment(tmp_path)
    tools.subprocess.run.assert_not_called()


def test_hung_probe_is_bounded_and_kills_only_owned_child(tmp_path):
    import os
    import subprocess
    import sys
    import time
    module = load_release()
    module.NORMAL_TOOL_TIMEOUT = 1
    command = tmp_path / 'hung-tool'
    pidfile = tmp_path / 'child.pid'
    command.write_text('#!' + sys.executable + '\nimport os,time\n'
                       + 'open(' + repr(str(pidfile)) + ', "w").write(str(os.getpid()))\ntime.sleep(60)\n')
    command.chmod(0o700)
    unrelated = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
    started = time.monotonic()
    try:
        with pytest.raises(module.ToolCheckTimeout):
            module.probe_tool(command, os.environ.copy())
        assert time.monotonic() - started < 3
        with pytest.raises(ProcessLookupError):
            os.kill(int(pidfile.read_text()), 0)
        assert unrelated.poll() is None
    finally:
        unrelated.terminate()
        unrelated.wait(timeout=3)
