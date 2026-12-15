"""Complete release artifacts, using synthetic binaries and no installed custody."""
import hashlib
import importlib.util
import json
import plistlib
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]


def load_release():
    spec = importlib.util.spec_from_file_location('test_release_helper', ROOT / 'scripts/wallet_release.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def complete_source(root, *, built=False):
    release = load_release()
    bundle = root / (release.BUILT_BUNDLE if built else release.BUNDLE)
    binary = bundle / release.BINARY
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_bytes(b'\xcf\xfa\xed\xfe' + b'synthetic release')
    binary.chmod(0o755)
    (bundle / 'Contents/Info.plist').write_bytes(plistlib.dumps({
        'CFBundleExecutable': release.BINARY.name, 'CFBundleIdentifier': 'io.mangrove.wallet'}))
    receipt = bundle.parent / release.RECEIPT
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text(json.dumps({'version': 1, 'mode': 'protected-release',
                                  'binary_sha256': hashlib.sha256(binary.read_bytes()).hexdigest()}))
    for name in ('scripts/custody-approval.py', 'scripts/custody-desktop.py',
                 'server/src/custody/private_ui.py', 'server/src/custody/private_session.py'):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('# synthetic resource\n')
    return bundle


@pytest.mark.parametrize('fault', ['missing', 'demo', 'changed', 'not_executable', 'wrong_identity', 'symlink', 'writable', 'private_dialog'])
def test_incomplete_or_unsafe_release_refused(tmp_path, fault):
    release = load_release()
    bundle = complete_source(tmp_path)
    binary = bundle / release.BINARY
    if fault == 'missing':
        binary.unlink()
    elif fault == 'demo':
        (bundle.parent / release.RECEIPT).write_text('{}')
    elif fault == 'changed':
        binary.write_bytes(binary.read_bytes() + b'changed')
    elif fault == 'not_executable':
        binary.chmod(0o644)
    elif fault == 'wrong_identity':
        (bundle / 'Contents/Info.plist').write_bytes(plistlib.dumps({'CFBundleIdentifier':'wrong'}))
    elif fault == 'symlink':
        (bundle / 'link').symlink_to(binary)
    elif fault == 'writable':
        binary.chmod(0o777)
    else:
        (tmp_path / 'server/src/custody/private_ui.py').unlink()
    with pytest.raises(ValueError):
        release.validate_source(tmp_path)


def test_complete_release_is_accepted_without_execution(tmp_path):
    release = load_release()
    complete_source(tmp_path)
    release.validate_source(tmp_path)


@pytest.mark.parametrize('rust_on_path', [True, False])
@pytest.mark.parametrize('local_source', [False, True])
def test_normal_archive_builds_exact_snapshot_and_includes_bundle(tmp_path, monkeypatch, rust_on_path, local_source):
    release = load_release()
    monkeypatch.setattr(release.sys, 'platform', 'darwin')
    monkeypatch.setattr(release.os, 'geteuid', lambda: 501)
    monkeypatch.delenv('CARGO_HOME', raising=False)
    monkeypatch.delenv('RUSTUP_HOME', raising=False)
    cargo_bin = str(tmp_path.parent / '.mangrove-build-tools/cargo/bin')
    def which(name, *, path=None):
        if name in ('cargo', 'rustc') and not rust_on_path:
            return cargo_bin + '/' + name if cargo_bin in (path or '').split(':') else None
        return '/tools/' + name
    monkeypatch.setattr(release.shutil, 'which', which)
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        if 'archive' in args:
            seed = tmp_path / 'seed'
            complete_source(seed)
            import shutil
            shutil.rmtree(seed / 'scripts/desktop')
            (seed / 'desktop').mkdir()
            (seed / 'desktop/package.json').write_text('{}')
            with tarfile.open(args[args.index('--output')+1], 'w') as stream:
                for name in ('scripts', 'server', 'desktop'):
                    stream.add(seed / name, arcname=name)
        elif 'build' in args:
            assert kwargs['env']['PATH']
            if not rust_on_path:
                assert kwargs['env']['CARGO_HOME'] == str(tmp_path.parent / '.mangrove-build-tools/cargo')
                assert kwargs['env']['RUSTUP_HOME'] == str(tmp_path.parent / '.mangrove-build-tools/rustup')
                assert kwargs['env']['PATH'].split(':')[0] == cargo_bin
            complete_source(Path(kwargs['cwd']).parent, built=True)
        elif 'ci' in args:
            assert kwargs['env']['PATH']
            if not rust_on_path:
                assert kwargs['env']['PATH'].split(':')[0] == cargo_bin
        return SimpleNamespace(stdout='mangrove-protected-release-v1\n')
    monkeypatch.setattr(release.subprocess, 'run', run)
    out = tmp_path / 'release.tar'
    if local_source:
        monkeypatch.setattr(release, 'capture_local_source', lambda root, archive: run(['fixture', 'archive', '--output', str(archive)]))
    release.build_archive(tmp_path, 'a'*40, out, local_source=local_source)
    with tarfile.open(out) as stream:
        names = stream.getnames()
        assert str(release.BUNDLE / release.BINARY) in names
        assert not any('node_modules' in name or '/target/' in name for name in names)
    if not local_source:
        assert next(call for call in calls if 'archive' in call)[-1] == 'a'*40
    else:
        assert not any(call[0] == '/usr/bin/git' for call in calls)
    assert any('--locked' in call and 'installed-custody' in call for call in calls)


@pytest.fixture
def tool_environment(tmp_path, monkeypatch):
    release = load_release()
    monkeypatch.setenv('PATH', '/system')
    monkeypatch.delenv('CARGO_HOME', raising=False)
    monkeypatch.delenv('RUSTUP_HOME', raising=False)
    monkeypatch.setattr(release.Path, 'home', lambda: tmp_path / 'human')
    available = {('/system', name) for name in ('npm', 'node', 'cargo', 'rustc')}
    def which(name, *, path):
        return next((directory + '/' + name for directory in path.split(':')
                     if (directory, name) in available), None)
    monkeypatch.setattr(release.shutil, 'which', which)
    calls = []
    def run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(stdout='tool version\n')
    monkeypatch.setattr(release.subprocess, 'run', run)
    return release, available, calls


@pytest.mark.parametrize('location', ['workspace', 'home', 'explicit'])
def test_build_finds_rust_outside_terminal_path(tmp_path, monkeypatch, tool_environment, location):
    release, available, calls = tool_environment
    root = tmp_path / 'repo'
    available.difference_update({('/system', name) for name in ('cargo', 'rustc')})
    cargo = (tmp_path / '.mangrove-build-tools/cargo' if location == 'workspace' else
             tmp_path / 'human/.cargo' if location == 'home' else tmp_path / 'custom-cargo')
    if location == 'explicit':
        monkeypatch.setenv('CARGO_HOME', str(cargo))
        monkeypatch.setenv('RUSTUP_HOME', str(tmp_path / 'custom-rustup'))
    available.update({(str(cargo / 'bin'), name) for name in ('cargo', 'rustc')})
    original = dict(release.os.environ)
    env = release.build_environment(root)
    assert env['PATH'].split(':')[0] == str(cargo / 'bin')
    if location == 'workspace':
        assert env['CARGO_HOME'] == str(cargo)
        assert env['RUSTUP_HOME'] == str(tmp_path / '.mangrove-build-tools/rustup')
    if location == 'explicit':
        assert env['RUSTUP_HOME'] == str(tmp_path / 'custom-rustup')
    assert dict(release.os.environ) == original
    assert len(calls) == 5
    assert all(kwargs['env'] == env for _, kwargs in calls)


def test_build_preserves_working_path_and_custom_rust_homes(tmp_path, monkeypatch, tool_environment):
    release, _, _ = tool_environment
    monkeypatch.setenv('CARGO_HOME', '/chosen/cargo')
    monkeypatch.setenv('RUSTUP_HOME', '/chosen/rustup')
    env = release.build_environment(tmp_path)
    assert env['PATH'] == '/system'
    assert env['CARGO_HOME'] == '/chosen/cargo'
    assert env['RUSTUP_HOME'] == '/chosen/rustup'


def test_homebrew_node_is_passed_to_build_environment(tmp_path, tool_environment):
    release, available, _ = tool_environment
    available.difference_update({('/system', name) for name in ('npm', 'node')})
    available.update({('/opt/homebrew/opt/node@20/bin', name) for name in ('npm', 'node')})
    assert release.build_environment(tmp_path)['PATH'].startswith('/opt/homebrew/opt/node@20/bin:')


@pytest.mark.parametrize('name', ['npm', 'node', 'cargo', 'rustc'])
def test_missing_tool_stops_before_snapshot_or_build(tmp_path, monkeypatch, tool_environment, name):
    release, available, calls = tool_environment
    available.remove(('/system', name))
    monkeypatch.setattr(release.sys, 'platform', 'darwin')
    monkeypatch.setattr(release.os, 'geteuid', lambda: 501)
    with pytest.raises(ValueError, match='missing: ' + name):
        release.build_archive(tmp_path, 'a' * 40, tmp_path / 'out.tar')
    assert calls == []
    assert not (tmp_path / 'out.tar').exists()


@pytest.mark.parametrize('name', ['npm', 'cargo', 'rustc', 'xcrun'])
def test_broken_toolchain_has_actionable_error(tmp_path, monkeypatch, tool_environment, name):
    release, _, _ = tool_environment
    def fail(args, **kwargs):
        if Path(args[0]).name == name:
            raise release.subprocess.CalledProcessError(1, args)
        return SimpleNamespace(stdout='ok')
    monkeypatch.setattr(release.subprocess, 'run', fail)
    with pytest.raises(ValueError, match='Command Line Tools' if name == 'xcrun' else name):
        release.build_environment(tmp_path)


def test_explicit_broken_rust_home_is_not_replaced(tmp_path, monkeypatch, tool_environment):
    release, available, _ = tool_environment
    available.difference_update({('/system', name) for name in ('cargo', 'rustc')})
    available.update({(str(tmp_path / '.mangrove-build-tools/cargo/bin'), name)
                      for name in ('cargo', 'rustc')})
    monkeypatch.setenv('CARGO_HOME', '/broken/custom')
    with pytest.raises(ValueError, match='cargo, rustc'):
        release.build_environment(tmp_path / 'repo')


def test_demo_or_debug_binary_cannot_be_sealed(tmp_path, monkeypatch):
    release = load_release()
    bundle = complete_source(tmp_path)
    monkeypatch.setattr(release.subprocess, 'run', lambda *a, **k: SimpleNamespace(stdout='demo'))
    with pytest.raises(ValueError, match='configuration'):
        release.seal_bundle(bundle)


def test_local_capture_excludes_private_state_and_includes_new_code(tmp_path):
    import shutil
    import subprocess
    release = load_release()
    (tmp_path / 'scripts').mkdir()
    shutil.copyfile(ROOT / 'scripts/wallet-local-update.py', tmp_path / 'scripts/wallet-local-update.py')
    subprocess.run(['/usr/bin/git', 'init', str(tmp_path)], check=True, capture_output=True)
    (tmp_path / '.gitignore').write_text('agent-data/\nlocal-config.json\n__pycache__/\n')
    (tmp_path / 'agent-data').mkdir()
    (tmp_path / 'agent-data/wallets.db').write_text('PRIVATE_SENTINEL')
    (tmp_path / 'local-config.json').write_text('PRIVATE_SENTINEL')
    (tmp_path / 'new.py').write_text('PUBLIC_NEW_CODE')
    output = tmp_path.parent / (tmp_path.name + '.tar')
    release.capture_local_source(tmp_path, output)
    with tarfile.open(output) as stream:
        assert stream.extractfile('new.py').read() == b'PUBLIC_NEW_CODE'
        assert not any('agent-data' in name or 'local-config' in name for name in stream.getnames())
    assert b'PRIVATE_SENTINEL' not in output.read_bytes()
    (tmp_path / 'secret.key').write_text('PRIVATE_SENTINEL')
    with pytest.raises(ValueError, match='Private'):
        release.capture_local_source(tmp_path, tmp_path.parent / 'refused.tar')
