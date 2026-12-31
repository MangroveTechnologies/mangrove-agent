"""Build and validate complete public desktop release archives before elevation."""
from __future__ import annotations

import fcntl
import hashlib
import json
import importlib.util
import io
import os
import platform
import plistlib
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
from pathlib import Path

BUNDLE = Path('scripts/desktop/Mangrove Wallet.app')
BUILT_BUNDLE = Path('desktop/src-tauri/target/release/bundle/macos/Mangrove Wallet.app')
BINARY = Path('Contents/MacOS/mangrove-custody-desktop')
RECEIPT = Path('mangrove-release.json')
# Official release checksum manifests, reviewed 2026-12-09. No runtime "latest".
# https://nodejs.org/dist/v22.24.0/SHASUMS256.txt
# https://static.rust-lang.org/dist/rust-1.100.1-{aarch64,x86_64}-apple-darwin.tar.xz.sha256
NODE_VERSION = '22.24.0'
RUST_VERSION = '1.100.1'
TOOL_HASHES = {
    'arm64': ('3c50870c74752340f1413be9b5005f1b1d71dbbe8e1a890a9425568614a75b5b',
              'd3ef86b9c27587497485824d8d485146c6759041c6f343e81f962213b3ea6752'),
    'x86_64': ('c31d8e8e0312aa534472f9bbc08745cc00df11ec32038a29a52c34a486478741',
               'fcc73fde72f0b89120cf4a163cd0632da8c1b244a962af74c37ae7c330180de4'),
}


def tool_packages():
    arch = platform.machine()
    if arch not in TOOL_HASHES:
        raise ValueError('Automatic build tool installation supports Apple Silicon and Intel Macs only.')
    node_arch, rust_arch = ('arm64', 'aarch64') if arch == 'arm64' else ('x64', 'x86_64')
    node = f'node-v{NODE_VERSION}-darwin-{node_arch}'
    rust = f'rust-{RUST_VERSION}-{rust_arch}-apple-darwin'
    return {
        'Node/npm': (node, f'https://nodejs.org/dist/v{NODE_VERSION}/{node}.tar.gz', TOOL_HASHES[arch][0]),
        'Rust': (rust, f'https://static.rust-lang.org/dist/{rust}.tar.xz', TOOL_HASHES[arch][1]),
    }


def tools_home():
    return Path.home() / '.mangrove-build-tools'


def checked_tool_directory(path):
    if path.is_symlink():
        raise ValueError('Build tool directory must not be a symlink')
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('Build tool directory must be private and owned by the human user')


def download_tool(url, expected, destination):
    subprocess.run(['/usr/bin/curl', '--disable', '--fail', '--location', '--proto', '=https',
                    '--proto-redir', '=https', '--tlsv1.2', '--connect-timeout', '30',
                    '--max-time', '600', '--max-filesize', '1073741824',
                    '--output', str(destination), url], check=True, timeout=610)
    if digest(destination) != expected:
        raise ValueError('Build tool download failed SHA-256 verification; nothing was installed')


NORMAL_TOOL_TIMEOUT = 30
FIRST_START_TIMEOUT = 180
PENDING_VALIDATION = '.pending-validation'


class ToolCheckTimeout(ValueError):
    """A slow tool is not evidence of a missing or corrupt installation."""


def probe_tool(command, env, *, first_start=False):
    timeout = FIRST_START_TIMEOUT if first_start else NORMAL_TOOL_TIMEOUT
    stopped = threading.Event()

    def progress():
        while not stopped.wait(15):
            print(f'Still checking {Path(command).name}; allowing up to {timeout} seconds.', flush=True)

    thread = threading.Thread(target=progress, daemon=True)
    thread.start()
    try:
        subprocess.run([str(command), '--version'], env=env, check=True,
                       capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ToolCheckTimeout(f'{Path(command).name} version check timed out after {timeout} seconds. '
                               'Installed files were preserved. Run setup again to retry validation; '
                               'a timeout does not authorize reinstalling tools.') from None
    finally:
        stopped.set()
        thread.join()


def validate_tools(prefix, commands, *, first_start=False, env=None):
    env = env or {'HOME': str(Path.home()), 'PATH': str(prefix / 'bin') + ':/usr/bin:/bin:/usr/sbin:/sbin'}
    for command in commands:
        probe_tool(prefix / 'bin' / command, env, first_start=first_start)


def install_tool(name, package, home):
    stem, url, expected = package
    destination = home / stem
    if destination.exists() or destination.is_symlink():
        raise ValueError(f'Existing {name} installation is unusable; inspect {destination} before retrying.')
    with tempfile.TemporaryDirectory(prefix='.install-', dir=home) as temporary:
        temporary = Path(temporary)
        archive = temporary / 'download.tar'
        download_tool(url, expected, archive)
        source = temporary / 'source'
        source.mkdir(mode=0o700)
        with tarfile.open(archive) as stream:
            members = stream.getmembers()
            if any(Path(m.name).is_absolute() or '..' in Path(m.name).parts or
                   not Path(m.name).parts or Path(m.name).parts[0] != stem for m in members):
                raise ValueError('Unsafe build tool archive paths')
            # Allows the official npm internal symlinks, refuses links escaping source.
            stream.extractall(source, members=members, filter='data')
        prefix = source / stem
        if name == 'Rust':
            prefix = temporary / 'installed'
            # The pinned standalone installer performs no network download or profile edits.
            subprocess.run(['/bin/sh', str(source / stem / 'install.sh'),
                            '--prefix=' + str(prefix), '--disable-ldconfig',
                            '--components=rustc,cargo,rust-std-' +
                            ('aarch64' if platform.machine() == 'arm64' else 'x86_64') + '-apple-darwin'],
                           env={'HOME': str(Path.home()), 'PATH': '/usr/bin:/bin:/usr/sbin:/sbin'},
                           check=True, timeout=600)
        prefix.chmod(0o700)
        commands = ('node', 'npm') if name == 'Node/npm' else ('cargo', 'rustc')
        try:
            validate_tools(prefix, commands, first_start=True)
        except ToolCheckTimeout:
            # Extraction/installation completed; preserve it without claiming validation.
            (prefix / PENDING_VALIDATION).touch(mode=0o600)
            os.rename(prefix, destination)
            raise
        # Failed downloads/installers/nonzero checks never publish a target.
        os.rename(prefix, destination)


def install_missing_tools(problems):
    if sys.platform != 'darwin' or os.geteuid() == 0 or not sys.stdin.isatty():
        raise ValueError('Approve missing build tools in your own macOS Terminal, without sudo.')
    packages = tool_packages()
    requested = [name for name, commands in (('Node/npm', {'node', 'npm'}),
                                            ('Rust', {'cargo', 'rustc'})) if commands.intersection(problems)]
    print('\nWallet build prerequisites need attention: ' + ', '.join(problems))
    print(f'Install missing tools under {tools_home()} (no shell profile changes):')
    for name in requested:
        print('  ' + packages[name][1] + '\n  SHA-256: ' + packages[name][2])
    if 'Apple Command Line Tools' in problems:
        print('  Open Apple\'s Command Line Tools installation dialog; complete it and rerun setup.')
    print('This installs developer tools only. Wallet installation and spending require separate approvals.')
    if input('Type INSTALL TOOLS to approve, or press Return to cancel: ').strip() != 'INSTALL TOOLS':
        raise ValueError('Build tool installation cancelled. Custody services were not changed.')
    # Handle Apple's dialog first so an incomplete system prerequisite stops all other work.
    if 'Apple Command Line Tools' in problems:
        subprocess.run(['/usr/bin/xcode-select', '--install'], check=True, timeout=30)
        raise ValueError('Complete the Apple installation dialog, then run scripts/setup.sh again. '
                         'No custody services were changed.')
    home = tools_home()
    home.mkdir(mode=0o700, exist_ok=True)
    checked_tool_directory(home)
    descriptor = os.open(home / '.install.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('Unsafe build tool installation lock')
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Another build tool installation is running; wait for it to finish.') from None
        for name in requested:
            install_tool(name, packages[name], home)
    finally:
        os.close(descriptor)


def build_environment(root, *, install=False):
    """Resolve user build tools without changing login files or elevated PATHs."""
    env = os.environ.copy()
    env.setdefault('PATH', os.defpath)

    def locate(name):
        return shutil.which(name, path=env.get('PATH', os.defpath))

    def prepend(directory):
        env['PATH'] = str(directory) + os.pathsep + env.get('PATH', os.defpath)

    # Private, versioned installs are reused on rerun, without writing shell profiles.
    home = tools_home()
    if home.exists() or home.is_symlink():
        checked_tool_directory(home)
        for name, (stem, _, _) in tool_packages().items():
            directory = home / stem
            if directory.exists() or directory.is_symlink():
                checked_tool_directory(directory)
                pending = directory / PENDING_VALIDATION
                if pending.exists() or pending.is_symlink():
                    info = pending.lstat()
                    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                            or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size != 0):
                        raise ValueError('Unsafe pending build tool validation marker')
                    commands = ('node', 'npm') if name == 'Node/npm' else ('cargo', 'rustc')
                    validate_tools(directory, commands, first_start=True)
                    pending.unlink(missing_ok=True)
                prepend(directory / 'bin')

    # Terminal.app does not necessarily inherit the launching shell's PATH.
    if not locate('npm') or not locate('node'):
        for directory in ('/opt/homebrew/bin', '/usr/local/bin',
                          '/opt/homebrew/opt/node@22/bin', '/usr/local/opt/node@22/bin',
                          '/opt/homebrew/opt/node@20/bin', '/usr/local/opt/node@20/bin'):
            if all(shutil.which(name, path=directory) for name in ('npm', 'node')):
                prepend(directory)
                break
    if not locate('cargo') or not locate('rustc'):
        cargo_home = Path(env.get('CARGO_HOME', str(Path.home() / '.cargo')))
        if all(shutil.which(name, path=str(cargo_home / 'bin')) for name in ('cargo', 'rustc')):
            prepend(cargo_home / 'bin')
        elif 'CARGO_HOME' not in env and 'RUSTUP_HOME' not in env:
            # Same explicit workspace toolchain used by run-wallet-preview.sh.
            tools = root.parent / '.mangrove-build-tools'
            if all(shutil.which(name, path=str(tools / 'cargo/bin')) for name in ('cargo', 'rustc')):
                env['CARGO_HOME'] = str(tools / 'cargo')
                env['RUSTUP_HOME'] = str(tools / 'rustup')
                prepend(tools / 'cargo/bin')

    missing = [name for name in ('node', 'npm', 'cargo', 'rustc') if not locate(name)]
    if missing and not install:
        raise ValueError('Wallet source build is missing: ' + ', '.join(missing) +
                         '. Install Node.js/npm and Rust, or add their bin directories to your '
                         'Terminal PATH. Run setup again from the same checkout; do not use sudo.')
    for name in ('node', 'npm', 'cargo', 'rustc'):
        if name in missing:
            continue
        try:
            probe_tool(locate(name), env)
        except (OSError, subprocess.SubprocessError):
            if install:
                missing.append(name)
                continue
            raise ValueError(f'Wallet source build cannot run {name}. Repair that toolchain '
                             'in your own Terminal, then run setup again without sudo.') from None
    try:
        subprocess.run(['/usr/bin/xcrun', '--find', 'clang'], env=env, check=True,
                       capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        raise ToolCheckTimeout('Apple Command Line Tools check timed out after 30 seconds. '
                               'Run setup again to retry; existing tools were preserved.') from None
    except (OSError, subprocess.SubprocessError):
        if install:
            missing.append('Apple Command Line Tools')
        else:
            raise ValueError('Wallet source build requires Apple Command Line Tools. Run '
                             'xcode-select --install in your own Terminal, complete installation, '
                             'then run setup again.') from None
    if missing:
        install_missing_tools(missing)
        return build_environment(root)
    return env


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


def build_archive(root, revision, output, *, install_tools=False, local_source=False):
    """Build a frozen public snapshot, never ignored/stale checkout output."""
    if sys.platform != 'darwin' or os.geteuid() == 0:
        raise ValueError('Build the desktop release as an unprivileged macOS user')
    if output.exists():
        raise ValueError('Release archive already exists')
    build_env = build_environment(root, install=install_tools)
    with tempfile.TemporaryDirectory(prefix='mangrove-release-') as temporary:
        temporary = Path(temporary)
        archive = temporary / 'tracked.tar'
        if local_source:
            capture_local_source(root, archive)
        else:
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
        npm = shutil.which('npm', path=build_env['PATH'])
        # Lockfiles bind both dependency graphs. All build scripts run before elevation.
        subprocess.run([npm, 'ci', '--no-audit', '--no-fund'], cwd=desktop, env=build_env, check=True, timeout=600)
        subprocess.run([npm, 'run', 'tauri', '--', 'build', '--config',
                        'src-tauri/tauri.protected.conf.json', '--features', 'installed-custody',
                        '--bundles', 'app', '--', '--locked'], cwd=desktop, env=build_env, check=True, timeout=1800)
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


def capture_local_source(root, archive):
    """Freeze public local files before building; never include ignored state."""
    spec = importlib.util.spec_from_file_location('release_local_package', root / 'scripts/wallet-local-update.py')
    package = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(package)
    paths = package.source_files()
    hashes = {}
    with tarfile.open(archive, 'w', format=tarfile.PAX_FORMAT) as stream:
        for relative in paths:
            source = root / relative
            data = source.read_bytes()
            hashes[relative] = hashlib.sha256(data).hexdigest()
            entry = tarfile.TarInfo(str(relative))
            entry.size = len(data)
            entry.mode = 0o755 if source.stat().st_mode & 0o111 else 0o644
            stream.addfile(entry, io.BytesIO(data))
    if (paths != package.source_files() or any(
            hashlib.sha256((root / name).read_bytes()).hexdigest() != digest
            for name, digest in hashes.items())):
        raise ValueError('Local source changed during capture; rerun setup. Nothing installed.')
