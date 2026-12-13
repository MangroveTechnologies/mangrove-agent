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
    if fault == 'missing': binary.unlink()
    elif fault == 'demo': (bundle.parent / release.RECEIPT).write_text('{}')
    elif fault == 'changed': binary.write_bytes(binary.read_bytes() + b'changed')
    elif fault == 'not_executable': binary.chmod(0o644)
    elif fault == 'wrong_identity': (bundle / 'Contents/Info.plist').write_bytes(plistlib.dumps({'CFBundleIdentifier':'wrong'}))
    elif fault == 'symlink': (bundle / 'link').symlink_to(binary)
    elif fault == 'writable': binary.chmod(0o777)
    else: (tmp_path / 'server/src/custody/private_ui.py').unlink()
    with pytest.raises(ValueError): release.validate_source(tmp_path)


def test_complete_release_is_accepted_without_execution(tmp_path):
    release = load_release()
    complete_source(tmp_path)
    release.validate_source(tmp_path)


def test_normal_archive_builds_exact_snapshot_and_includes_bundle(tmp_path, monkeypatch):
    release = load_release()
    monkeypatch.setattr(release.sys, 'platform', 'darwin')
    monkeypatch.setattr(release.os, 'geteuid', lambda: 501)
    monkeypatch.setattr(release.shutil, 'which', lambda name: '/tools/' + name)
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
            complete_source(Path(kwargs['cwd']).parent, built=True)
        return SimpleNamespace(stdout='mangrove-protected-release-v1\n')
    monkeypatch.setattr(release.subprocess, 'run', run)
    out = tmp_path / 'release.tar'
    release.build_archive(tmp_path, 'a'*40, out)
    with tarfile.open(out) as stream:
        names = stream.getnames()
        assert str(release.BUNDLE / release.BINARY) in names
        assert not any('node_modules' in name or '/target/' in name for name in names)
    assert calls[0][-1] == 'a'*40
    assert any('--locked' in call and 'installed-custody' in call for call in calls)


def test_demo_or_debug_binary_cannot_be_sealed(tmp_path, monkeypatch):
    release = load_release()
    bundle = complete_source(tmp_path)
    monkeypatch.setattr(release.subprocess, 'run', lambda *a, **k: SimpleNamespace(stdout='demo'))
    with pytest.raises(ValueError, match='configuration'): release.seal_bundle(bundle)
