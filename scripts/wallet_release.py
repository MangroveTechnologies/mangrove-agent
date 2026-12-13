"""Build and validate complete public desktop release archives before elevation."""
from __future__ import annotations

import hashlib
import json
import os
import plistlib
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

BUNDLE = Path('scripts/desktop/Mangrove Wallet.app')
BUILT_BUNDLE = Path('desktop/src-tauri/target/release/bundle/macos/Mangrove Wallet.app')
BINARY = Path('Contents/MacOS/mangrove-custody-desktop')
RECEIPT = Path('mangrove-release.json')


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def validate_bundle(bundle, *, require_receipt=True):
    """No executable or private state is opened while checking staged artifacts."""
    if not bundle.is_dir() or bundle.is_symlink():
        raise ValueError('Complete protected desktop bundle is required')
    for path in [bundle, *bundle.rglob('*')]:
        mode = path.lstat().st_mode
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)) or mode & 0o022:
            raise ValueError('Desktop bundle contains unsafe files or permissions')
    binary = bundle / BINARY
    if not binary.is_file() or not binary.stat().st_mode & 0o111:
        raise ValueError('Protected desktop executable is missing or not executable')
    with binary.open('rb') as stream:
        if stream.read(4) not in {b'\xcf\xfa\xed\xfe', b'\xfe\xed\xfa\xcf', b'\xca\xfe\xba\xbe', b'\xbe\xba\xfe\xca'}:
            raise ValueError('Desktop executable is not a macOS release binary')
    try:
        info = plistlib.loads((bundle / 'Contents/Info.plist').read_bytes())
        receipt_path = bundle.parent / RECEIPT
        if require_receipt:
            mode = receipt_path.lstat().st_mode
            if not stat.S_ISREG(mode) or mode & 0o022:
                raise ValueError('Unsafe desktop release metadata')
            receipt = json.loads(receipt_path.read_text())
    except (OSError, ValueError, plistlib.InvalidFileException):
        raise ValueError('Desktop release metadata is missing or invalid') from None
    if info.get('CFBundleExecutable') != BINARY.name or info.get('CFBundleIdentifier') != 'io.mangrove.wallet':
        raise ValueError('Desktop bundle identity does not match the protected wallet')
    if require_receipt and receipt != {'version': 1, 'mode': 'protected-release', 'binary_sha256': digest(binary)}:
        raise ValueError('Desktop release verification does not match the executable')
    return bundle


def seal_bundle(bundle):
    """Probe only a newly built public binary, as the unprivileged build user."""
    validate_bundle(bundle, require_receipt=False)
    binary = bundle / BINARY
    result = subprocess.run([str(binary), '--check-release-package'], check=True,
                            capture_output=True, text=True, timeout=15)
    if result.stdout.strip() != 'mangrove-protected-release-v1':
        raise ValueError('Build is not the protected macOS release configuration')
    receipt = bundle.parent / RECEIPT
    receipt.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({'version': 1, 'mode': 'protected-release',
                          'binary_sha256': digest(binary)}, sort_keys=True) + '\n'
    # Keep verification beside the app so signed bundle resources remain intact.
    with tempfile.NamedTemporaryFile(mode='w', dir=receipt.parent, delete=False) as stream:
        pending = Path(stream.name)
        stream.write(payload)
    try:
        pending.chmod(0o644)
        os.replace(pending, receipt)
    finally:
        pending.unlink(missing_ok=True)
    validate_bundle(bundle)


def validate_source(source):
    validate_bundle(source / BUNDLE)
    for name in ('scripts/custody-approval.py', 'scripts/custody-desktop.py',
                 'server/src/custody/private_ui.py', 'server/src/custody/private_session.py'):
        path = source / name
        if not path.is_file() or path.is_symlink():
            raise ValueError('Complete desktop private-dialog resources are required')


def build_archive(root, revision, output):
    """Build from the immutable Git snapshot, never ignored/stale checkout output."""
    if sys.platform != 'darwin' or os.geteuid() == 0:
        raise ValueError('Build the desktop release as an unprivileged macOS user')
    if output.exists():
        raise ValueError('Release archive already exists')
    with tempfile.TemporaryDirectory(prefix='mangrove-release-') as temporary:
        temporary = Path(temporary)
        archive = temporary / 'tracked.tar'
        subprocess.run(['/usr/bin/git', '-C', str(root), 'archive', '--format=tar',
                        '--output', str(archive), revision], check=True, timeout=120)
        source = temporary / 'source'
        source.mkdir()
        with tarfile.open(archive) as stream:
            members = stream.getmembers()
            for member in members:
                path = Path(member.name)
                if path.is_absolute() or '..' in path.parts or not (member.isfile() or member.isdir()):
                    raise ValueError('Release source contains unsafe archive members')
            stream.extractall(source, members=members, filter='data')
        desktop = source / 'desktop'
        npm = shutil.which('npm')
        if not npm or not shutil.which('cargo'):
            raise ValueError('Desktop release build requires npm, Rust and the macOS build tools')
        # Lockfiles bind both dependency graphs. All build scripts run before elevation.
        subprocess.run([npm, 'ci', '--no-audit', '--no-fund'], cwd=desktop, check=True, timeout=600)
        subprocess.run([npm, 'run', 'tauri', '--', 'build', '--config',
                        'src-tauri/tauri.protected.conf.json', '--features', 'installed-custody',
                        '--bundles', 'app', '--', '--locked'], cwd=desktop, check=True, timeout=1800)
        bundle = source / BUILT_BUNDLE
        seal_bundle(bundle)
        destination = source / BUNDLE
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(bundle, destination)
        shutil.copyfile(bundle.parent / RECEIPT, destination.parent / RECEIPT)
        validate_source(source)
        # Start with the exact tracked archive; append only the verified app.
        shutil.copyfile(archive, output)
        try:
            with tarfile.open(output, 'a', format=tarfile.PAX_FORMAT) as stream:
                stream.add(destination, arcname=str(BUNDLE), recursive=True)
                stream.add(destination.parent / RECEIPT, arcname=str(BUNDLE.parent / RECEIPT))
        except BaseException:
            output.unlink(missing_ok=True)
            raise
