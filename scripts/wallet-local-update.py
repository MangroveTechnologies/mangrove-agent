"""Package uncommitted public code; install only from the human Terminal.

No Git index/commit changes. Reuses the hash-verified root staging and transactional
custody code updater. Private state and dependencies are never copied or replaced.
"""
import argparse
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = Path('desktop/src-tauri/target/release/bundle/macos/Mangrove Wallet.app')
DESTINATION = Path('scripts/desktop/Mangrove Wallet.app')
DENIED = {'.git', '.venv', 'node_modules', 'agent-data', '__pycache__', 'local-config.json',
          'custody-config.json', 'settings.local.json', 'master.key', 'wallets.db', 'agent.db', '.env'}


def checksum(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def safe(relative):
    path = Path(relative)
    if path.is_absolute() or '..' in path.parts or any(p in DENIED for p in path.parts):
        raise ValueError('Private or unsafe source path refused')
    if path.suffix in {'.pem', '.key', '.db', '.sqlite', '.pyc'}:
        raise ValueError('Private or generated source file refused')
    return path


def source_files():
    raw = subprocess.run(['/usr/bin/git', '-C', str(ROOT), 'ls-files', '-z', '--cached', '--others', '--exclude-standard'],
                         check=True, capture_output=True).stdout
    paths = set()
    for name in raw.decode().split('\0'):
        if not name:
            continue
        relative = safe(name)
        path = ROOT / relative
        if not path.exists() and not path.is_symlink():
            continue  # An intentional tracked deletion stays deleted.
        if path.is_symlink() or not path.is_file() or any(p.is_symlink() for p in path.parents):
            raise ValueError('Source links and special files are refused')
        paths.add(relative)
    return sorted(paths)


def package(output):
    if output.exists():
        raise ValueError('Choose a new candidate directory; existing packages are never overwritten')
    bundle = ROOT / BUNDLE
    spec = importlib.util.spec_from_file_location('wallet_release', Path(__file__).parent / 'wallet_release.py')
    release = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(release)
    release.seal_bundle(bundle)
    entries = {relative: ROOT / relative for relative in source_files()}
    for item in bundle.rglob('*'):
        if item.is_symlink() or not (item.is_dir() or item.is_file()):
            raise ValueError('Bundle links or special files are refused')
        if item.is_file():
            entries[DESTINATION / item.relative_to(bundle)] = item
    entries[DESTINATION.parent / release.RECEIPT] = bundle.parent / release.RECEIPT
    output.mkdir(parents=True, mode=0o700)
    manifest = {}
    archive = output / 'source.tar'
    with tarfile.open(archive, 'w', format=tarfile.PAX_FORMAT) as stream:
        for relative, source in sorted(entries.items()):
            data = source.read_bytes()
            manifest[str(relative)] = hashlib.sha256(data).hexdigest()
            info = tarfile.TarInfo(str(relative))
            info.size = len(data)
            info.mode = 0o755 if source.stat().st_mode & 0o111 else 0o644
            stream.addfile(info, io.BytesIO(data))
    digest = checksum(archive)
    (output / 'manifest.json').write_text(json.dumps({'source_sha256': digest, 'local_revision': digest,
        'files': manifest, 'note': 'Uncommitted local candidate; no Developer ID signing or notarization.'}, indent=2)+'\n')
    # Rechecking prevents packaging a source tree that changed during capture.
    if any(checksum(source) != manifest[str(relative)] for relative, source in entries.items()):
        raise ValueError('Source changed during packaging; discard this candidate')
    print('Candidate:', output)
    print('SHA-256:', digest)
    print('Nothing installed. No Git commit or index change.')


def install(candidate, expected):
    if sys.platform != 'darwin' or os.geteuid() == 0 or not sys.stdin.isatty():
        raise ValueError('Run without sudo in the enrolled human macOS Terminal')
    archive = candidate / 'source.tar'
    if len(expected) != 64 or any(c not in '0123456789abcdef' for c in expected) or checksum(archive) != expected:
        raise ValueError('Candidate does not match the reviewed SHA-256')
    spec = importlib.util.spec_from_file_location('wallet_bootstrap', ROOT / 'scripts/custody_bootstrap.py')
    bootstrap = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bootstrap)
    record = bootstrap.protected_record()
    if os.geteuid() != record.get('human_uid'):
        raise ValueError('Use the enrolled human desktop account')
    print('Install this exact LOCAL candidate:', expected)
    print('Close wallet windows and private dialogs; wait for ongoing actions to finish.')
    print('This restarts custody and replaces public code, including the desktop app.')
    print('Then it updates and starts the restricted agent using your mangrove-agent account password.')
    print('Wallets, policy, approvals, holds and payment history stay in place. No spending is approved.')
    print('The candidate is local only, not Developer ID signed or notarized.')
    if input('Type INSTALL to continue, or press Return to cancel: ').strip() != 'INSTALL':
        print('Cancelled. Nothing installed.')
        return
    try:
        bootstrap.stage_and_provision(archive, expected, None, expected, record.get('routing', {}), '', operation='upgrade')
    finally:
        subprocess.run(['/usr/bin/sudo', '-k'], check=False)
    current = bootstrap.protected_record()
    if current['revision'] != expected:
        raise ValueError('Updated revision was not confirmed; stop for inspection')
    print('Installed local candidate verified:', expected)
    print('Next: synchronize the restricted agent with this installed version.')
    try:
        bootstrap.resume_agent()
    except (subprocess.CalledProcessError, KeyboardInterrupt):
        print('Wallet software was installed, but restricted-agent startup did not complete.')
        print('The password prompt uses your mangrove-agent account password. Wallet permissions were not changed.')
        print('Resume from your Mac Terminal with:')
        print('/usr/bin/su - mangrove-agent -c ' + "'" + str(bootstrap.PYTHON) +
              ' -I /Library/MangroveCustody/client-template/scripts/custody_bootstrap.py resume' + "'")
        raise
    print('Wallet software and restricted agent are ready.')
    print('Opening the updated Mangrove Wallet app.')
    bootstrap.launch_human_approval(current)
    print('Do not approve spending yet. Verify public status first.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    p = sub.add_parser('package')
    p.add_argument('--output', type=Path, required=True)
    p = sub.add_parser('install')
    p.add_argument('--candidate', type=Path, required=True)
    p.add_argument('--sha256', required=True)
    args = parser.parse_args()
    if args.action == 'package':
        package(args.output.resolve())
    else:
        install(args.candidate.resolve(), args.sha256)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('\nUpdate interrupted. Review the last completed step above before resuming.')
        sys.exit(130)
    except (ValueError, OSError, subprocess.CalledProcessError):
        print('Update did not finish. Review the preceding diagnostic; no spending was approved.', file=sys.stderr)
        sys.exit(1)
