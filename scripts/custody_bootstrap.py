"""One-entry-point macOS custody setup. Privilege belongs to the human Terminal.

The offer path never elevates. The human window reviews a committed release or
explicit local build, installs a pinned runtime and invokes the protected installer.
Only public routing crosses into a fresh restricted workspace. Wallet operations
and spending-policy changes are deliberately absent.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
import plistlib
import pwd
import secrets
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_network_spec = importlib.util.spec_from_file_location('bootstrap_network_policy', ROOT / 'server/src/custody/network_policy.py')
_network_policy = importlib.util.module_from_spec(_network_spec)
_network_spec.loader.exec_module(_network_policy)
INSTALL = Path('/Library/MangroveCustody')
POLICY = INSTALL / 'configuration/policy.json'
RECORD = INSTALL / 'setup.json'
CUSTODY_PLIST = Path('/Library/LaunchDaemons/io.mangrove.custody.plist')
INSTALL_LOG_DIR = Path('/var/log')
TEMPLATE = INSTALL / 'client-template'
AGENT = 'mangrove-agent'
AGENT_HOME = Path('/Users') / AGENT
PYTHON = Path('/Library/Frameworks/Python.framework/Versions/3.13/bin/python3.13')
LOCAL_SOURCE_REVISION = 'reviewed-local-source'
PACKAGE_URL = 'https://www.python.org/ftp/python/3.13.17/python-3.13.17-macos11.pkg'
PACKAGE_SHA256 = '3053592af66128269efab37fe7851a4894920b27c442aeec99ce4d34d17c07e3'
PUBLIC_KEYS = ('X402_MANGROVE_ENVIRONMENT', 'X402_MANGROVE_BASE_URL', 'X402_MANGROVE_KB_BASE_URL',
               'X402_PAY_TO', 'X402_BATCH_RECEIVER_AUTHORIZER', 'X402_BATCH_WITHDRAW_DELAY', 'CUSTODY_SERVICE_METADATA')


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def validate_release(source):
    module('wallet_release', ROOT / 'scripts/wallet_release.py').validate_source(source)


def build_release_archive(revision, output):
    module('wallet_release', ROOT / 'scripts/wallet_release.py').build_archive(
        ROOT, revision, output, install_tools=True)


def run(*args, **kwargs):
    return subprocess.run([str(a) for a in args], check=True, **kwargs)


class UncommittedSourceError(ValueError):
    """A mutable checkout cannot be installed as its committed revision."""


def account(name):
    try:
        return pwd.getpwnam(name)
    except KeyError:
        return None


def ensure_agent_home(agent):
    """Create only a missing fixed-path restricted home; never adopt user data."""
    if os.geteuid() != 0:
        raise ValueError('Restricted home preparation requires independent administrator authorization')
    if (agent is None or agent.pw_name != AGENT or agent.pw_uid <= 0
            or agent.pw_dir != str(AGENT_HOME) or agent.pw_shell != '/bin/zsh'):
        raise ValueError('Restricted account does not match the expected home and login')
    for parent in AGENT_HOME.parents:
        owned(parent, 0)
    try:
        AGENT_HOME.mkdir(mode=0o700)
    except FileExistsError:
        # Existing directories are verified, not recursively chowned or reset.
        # Reuse the launcher's exact macOS login-home ACL exception. This
        # accepts no access-granting ACE and never changes home permissions.
        launcher = module('payment_home_check', ROOT / 'scripts/setup-payment-wallet.py')
        launcher.check_home(AGENT_HOME, owner=agent.pw_uid)
        if not AGENT_HOME.is_dir():
            raise ValueError('Restricted account home must be a protected directory')
        return
    descriptor = os.open(AGENT_HOME, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchown(descriptor, agent.pw_uid, agent.pw_gid)
        os.fchmod(descriptor, 0o700)
    finally:
        os.close(descriptor)
    owned(AGENT_HOME, agent.pw_uid, private=True)


def owned(path, owner, *, private=False):
    """Bootstrap ownership check with no imports from the mutable checkout."""
    path = Path(path)
    info = path.lstat()
    if (info.st_uid != owner or info.st_mode & (0o077 if private else 0o022)
            or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))):
        raise ValueError('Expected a protected regular installation path')
    listing = run('/bin/ls', '-lde', path, capture_output=True, text=True).stdout
    if not listing or len(listing.splitlines()) != 1 or '+' in listing.split()[0]:
        raise ValueError('Extended installation ACLs are unsupported')


def routing(cfg):
    """Mainnet-only production; explicit developer configuration selects its chain."""
    import re
    from urllib.parse import urlsplit
    result = {k: cfg[k] for k in PUBLIC_KEYS if k in cfg and cfg[k] is not None and cfg[k] != ''}
    if result.get('X402_MANGROVE_ENVIRONMENT', 'prod') not in {'local', 'dev', 'prod'}:
        raise ValueError('Unsupported MangroveAI environment.')
    for key in ('X402_MANGROVE_BASE_URL', 'X402_MANGROVE_KB_BASE_URL'):
        if key not in result:
            continue
        value = result[key]
        if not isinstance(value, str) or len(value) > 2048 or any(ord(c) < 33 or ord(c) > 126 for c in value):
            raise ValueError('Invalid public service URL.')
        url = urlsplit(value)
        if (url.username or url.password or url.query or url.fragment or not url.hostname
                or (url.scheme != 'https' and not (url.scheme == 'http' and url.hostname in {'localhost', '127.0.0.1'}))):
            raise ValueError('Service URL must use HTTPS or loopback HTTP, without credentials.')
        _ = url.port
    for key in ('X402_PAY_TO', 'X402_BATCH_RECEIVER_AUTHORIZER'):
        if key in result:
            value = result[key]
            if not isinstance(value, str) or not re.fullmatch(r'0x[0-9a-fA-F]{40}', value) or int(value, 16) == 0:
                raise ValueError('Invalid public service receiver')
            result[key] = value.lower()
    if 'X402_BATCH_WITHDRAW_DELAY' in result:
        delay = result['X402_BATCH_WITHDRAW_DELAY']
        if type(delay) is not int or not 900 <= delay <= 2592000:
            raise ValueError('Invalid public service withdrawal delay')
    network, token, _ = _network_policy.resolve(cfg.get('X402_MANGROVE_ENVIRONMENT'), cfg.get('X402_NETWORK'))
    result.update(X402_NETWORK=network, X402_USDC_CONTRACT=token, X402_BATCH_ENABLED=False)
    if 'CUSTODY_SERVICE_METADATA' in result:
        metadata = result['CUSTODY_SERVICE_METADATA']
        fields = {'version', 'algorithm', 'public_key', 'service_origin', 'chain_id',
                  'pay_to', 'receiver_authorizer', 'withdraw_delay_seconds', 'signature', 'challenge'}
        if (not isinstance(metadata, dict) or set(metadata) != fields
                or type(metadata['version']) is not int or metadata['version'] != 1
                or metadata['algorithm'] != 'Ed25519'
                or not isinstance(metadata['challenge'], str) or not re.fullmatch('[0-9a-f]{64}', metadata['challenge'])
                or not isinstance(metadata['public_key'], str) or not re.fullmatch('[0-9a-f]{64}', metadata['public_key'])
                or not isinstance(metadata['signature'], str) or not re.fullmatch('[0-9a-f]{128}', metadata['signature'])
                or type(metadata['chain_id']) is not int or metadata['chain_id'] != int(network.split(':')[1])
                or type(metadata['withdraw_delay_seconds']) is not int):
            raise ValueError('Invalid signed custody service metadata')
        destination = urlsplit(result.get('X402_MANGROVE_BASE_URL', ''))
        if (metadata['service_origin'] != f'{destination.scheme}://{destination.netloc}'
                or metadata['pay_to'] != result.get('X402_PAY_TO')
                or metadata['receiver_authorizer'] != result.get('X402_BATCH_RECEIVER_AUTHORIZER')
                or metadata['withdraw_delay_seconds'] != result.get('X402_BATCH_WITHDRAW_DELAY')):
            raise ValueError('Signed custody service metadata differs from reviewed routing')
        # Shape/binding only here: isolated custody has the verified crypto
        # dependency and checks the signature against its pin before permissions.
        result['CUSTODY_SERVICE_METADATA'] = dict(metadata)
    return result


def fresh_local_install(cfg):
    """Allow account-only local retries; never adopt installed private state."""
    plist = CUSTODY_PLIST
    if (cfg.get('X402_MANGROVE_ENVIRONMENT') not in {'local', 'dev'}
            or INSTALL.exists() or INSTALL.is_symlink() or plist.exists() or plist.is_symlink()):
        return False
    agent, custody = account(AGENT), account('_mangrove_custody')
    if agent is None:
        return custody is None and not AGENT_HOME.exists() and not AGENT_HOME.is_symlink()
    if (agent.pw_name != AGENT or agent.pw_uid <= 0 or agent.pw_uid == os.getuid()
            or agent.pw_dir != str(AGENT_HOME) or agent.pw_shell != '/bin/zsh'):
        return False
    if custody and (custody.pw_name != '_mangrove_custody' or custody.pw_uid <= 0
            or custody.pw_uid in {agent.pw_uid, os.getuid()} or custody.pw_gid != 20
            or custody.pw_dir != '/var/empty' or custody.pw_shell not in {'/usr/bin/false', '/sbin/nologin'}):
        return False
    # This only opens the human setup window. Root preflight independently
    # checks groups, sudo authority, ownership and existing state before reuse.
    if AGENT_HOME.is_symlink():
        return False
    if AGENT_HOME.exists():
        info = AGENT_HOME.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != agent.pw_uid or info.st_mode & 0o022:
            return False
    return True


def review_fresh_source(public):
    try:
        return clean_revision()
    except UncommittedSourceError:
        if public.get('X402_MANGROVE_ENVIRONMENT') not in {'local', 'dev'}:
            raise
        print('This development checkout contains local changes.')
        print('Setup can build those public source files into a verified local package.')
        print('This is not a published release. Wallet data and credentials are excluded.')
        print('Building does not approve installation or spending.')
        if input('Type BUILD LOCAL to build these changes, or press Return to cancel: ').strip() != 'BUILD LOCAL':
            raise KeyboardInterrupt
        return None


def offer():
    """Return 20 when setup handed off; never run sudo or wallet operations."""
    if sys.platform != 'darwin':
        return 0
    support = module('bootstrap_setup', ROOT / 'scripts/setup_support.py')
    cfg = support.read_config(ROOT / 'server/src/config/local-config.json')
    if cfg.get('MANGROVE_ACCESS_MODE') != 'x402':
        return 0
    configured_socket = cfg.get('CUSTODY_SOCKET')
    managed_socket = str(INSTALL / 'run/agent.sock')
    if configured_socket and configured_socket != managed_socket:
        # Never inspect, replace or redirect a custom custody connection.
        return 0
    if configured_socket and not POLICY.exists() and not fresh_local_install(cfg):
        raise ValueError('The configured managed custody installation is missing. Existing configuration was preserved; administrator inspection is required.')
    installed_revision = None
    if POLICY.exists():
        owned(POLICY, 0)
        settings = json.loads(POLICY.read_text())
        if configured_socket and (settings.get('socket_path') != managed_socket
                                  or (cfg.get('CUSTODY_UID') is not None
                                      and cfg['CUSTODY_UID'] != settings.get('custody_uid'))):
            raise ValueError('The configured custody endpoint does not match the protected installation. No connection was changed.')
        if settings.get('agent_uid') == os.getuid():
            connector = module('bootstrap_connector', ROOT / 'scripts/connect-custody.py')
            connector.connect(POLICY, ROOT / 'server/src/config/local-config.json')
            return 0
        record = protected_record(allow_pending=True)
        installed_revision = record.get('revision')
        if (record.get('human_uid') != os.getuid()
                or settings.get('human_uid') != os.getuid()):
            raise ValueError('Run setup from the enrolled human desktop account to update or open the managed wallet app.')
        print('\nYour existing wallets and payment history will be kept.')
        print('Next: check for updates and open wallet setup in a separate Terminal.')
    else:
        print('\nNext: a separate Terminal will create the protected accounts')
        print('and start wallet setup. Administrator approval is required.')
    if input('Continue? [y/N] ').strip().lower() not in {'y', 'yes'}:
        return 0
    expected = run('/usr/bin/git', '-C', ROOT, 'rev-parse', 'HEAD', capture_output=True, text=True).stdout.strip()
    if cfg.get('X402_MANGROVE_ENVIRONMENT') in {'local', 'dev'}:
        try:
            clean_revision()
        except UncommittedSourceError:
            expected = LOCAL_SOURCE_REVISION
    if installed_revision:
        # The human may explicitly keep the installed version during review.
        # Both outcomes still require all protected installation checks below.
        expected = (expected, installed_revision)
    print('Continue installation in the separate Terminal window. Completion will be detected automatically.')
    wait_for_installation(expected)
    return 20


def verify_installation(expected_revision=None):
    """Read-only installation check, never wallet readiness or human consent."""
    record = protected_record()
    revisions = (expected_revision,) if isinstance(expected_revision, str) else expected_revision
    if revisions and LOCAL_SOURCE_REVISION in revisions and record.get('revision') not in revisions:
        digest = record.get('source_sha256', '')
        if (not isinstance(digest, str) or len(digest) != 64
                or any(char not in '0123456789abcdef' for char in digest)
                or record.get('revision') != digest
                or record.get('routing', {}).get('X402_MANGROVE_ENVIRONMENT') not in {'local', 'dev'}):
            raise ValueError('The reviewed local source installation is not ready.')
        expected_revision = None
    revisions = (expected_revision,) if isinstance(expected_revision, str) else expected_revision
    if revisions and record.get('revision') not in revisions:
        raise ValueError('The requested software revision is not installed yet.')
    settings = json.loads(POLICY.read_text())
    agent, custody = account(AGENT), account('_mangrove_custody')
    if (agent is None or custody is None or min(agent.pw_uid, custody.pw_uid) <= 0
            or agent.pw_uid == custody.pw_uid or settings.get('agent_uid') != agent.pw_uid
            or settings.get('custody_uid') != custody.pw_uid
            or record.get('human_uid') != os.getuid() or settings.get('human_uid') != os.getuid()
            or os.getuid() in {agent.pw_uid, custody.pw_uid}):
        raise ValueError('The enrolled installation identities could not be verified.')
    for key in ('socket_path', 'human_socket_path'):
        path = Path(settings.get(key, ''))
        if not path.is_absolute():
            raise ValueError('The protected service endpoints are not ready.')
        info = path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != custody.pw_uid:
            raise ValueError('The protected service endpoints are not ready.')
    job = run('/bin/launchctl', 'print', 'system/io.mangrove.custody',
              capture_output=True, text=True, timeout=5)
    if 'state = running' not in [line.strip() for line in job.stdout.splitlines()]:
        raise ValueError('The custody service is not running yet.')
    desktop = run('/bin/launchctl', 'print', f'gui/{os.getuid()}/io.mangrove.wallet-approvals',
                  capture_output=True, text=True, timeout=5)
    if 'state = running' not in [line.strip() for line in desktop.stdout.splitlines()]:
        raise ValueError('The independent approval app has not started yet.')


class SetupAttempt:
    """Public completion only; never installation authority or terminal capture."""

    def __enter__(self):
        # Darwin AF_UNIX paths are limited to 104 bytes; its default TMPDIR can
        # already consume most of that. mkdtemp creates a private owned directory.
        self.temporary = tempfile.TemporaryDirectory(prefix='mg-setup-', dir='/tmp')
        self.directory = Path(self.temporary.name)
        self.token = secrets.token_hex(32)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.connection = None
        self.buffer = b''
        self.started = False
        self.status = None
        try:
            address = self.directory / 'outcome'
            self.listener.bind(str(address))
            address.chmod(0o600)
            self.listener.listen(1)
            self.listener.setblocking(False)
            launcher = self.directory / 'Setup.command'
            launcher.write_text('#!/bin/bash\nexec ' + shlex.join([
                '/bin/bash', str(ROOT / 'scripts/custody-setup.command'),
                '--attempt', str(address), '--attempt-token', self.token]) + '\n')
            launcher.chmod(0o700)
            run('/usr/bin/open', '-a', 'Terminal', launcher, timeout=15)
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *_):
        if self.connection is not None:
            self.connection.close()
        self.listener.close()
        self.temporary.cleanup()

    def outcome(self):
        if self.status:
            return self.status
        if self.connection is None:
            try:
                self.connection, _ = self.listener.accept()
            except BlockingIOError:
                return None
            if sys.platform == 'darwin':
                import ctypes
                libc = ctypes.CDLL(None, use_errno=True)
                uid_value, gid_value = ctypes.c_uint(), ctypes.c_uint()
                if libc.getpeereid(self.connection.fileno(), ctypes.byref(uid_value), ctypes.byref(gid_value)):
                    raise ValueError('Cannot verify the setup completion peer')
                uid = uid_value.value
            elif sys.platform.startswith('linux'):
                import struct
                _, uid, _ = struct.unpack('3i', self.connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            else:
                raise ValueError('Cannot verify the setup completion peer')
            if uid != os.getuid():
                raise ValueError('Unexpected setup completion peer')
            self.connection.setblocking(False)
        try:
            data = self.connection.recv(2049)
        except BlockingIOError:
            return None
        if not data:
            raise ValueError('The administrator setup window closed before completion. Run scripts/setup.sh again.')
        self.buffer += data
        if len(self.buffer) > 2048:
            raise ValueError('Invalid setup completion message')
        while b'\n' in self.buffer:
            line, self.buffer = self.buffer.split(b'\n', 1)
            try:
                message = json.loads(line)
            except (ValueError, UnicodeError):
                raise ValueError('Invalid setup completion message') from None
            if (not isinstance(message, dict) or message.get('token') != self.token
                    or message.get('root') != str(ROOT)):
                raise ValueError('Setup completion belongs to a different attempt')
            status = message.get('status')
            if not self.started and status == 'started':
                self.started = True
            elif self.started and self.status is None and status in {'success', 'failed', 'cancelled'}:
                self.status = status
            else:
                raise ValueError('Invalid setup completion sequence')
        if self.status and self.buffer:
            raise ValueError('Invalid trailing setup completion data')
        return self.status


def wait_for_installation(expected_revision=None):
    print('Waiting for protected setup and the approval app. Ctrl-C stops waiting only; the administrator window stays independent.')
    with SetupAttempt() as attempt:
        deadline = time.monotonic() + 1800
        launch_deadline = time.monotonic() + 60
        next_notice = time.monotonic() + 30
        ready_deadline = None
        while time.monotonic() < deadline:
            status = attempt.outcome()
            if status in {'failed', 'cancelled'}:
                raise ValueError(f'Administrator setup {status}. Review that window, then run scripts/setup.sh again.')
            if not attempt.started and time.monotonic() >= launch_deadline:
                raise ValueError('The administrator setup window did not start within 60 seconds. Run scripts/setup.sh again.')
            if status == 'success':
                # A public success message cannot replace root-owned readiness.
                if ready_deadline is None:
                    ready_deadline = time.monotonic() + 30
                try:
                    verify_installation(expected_revision)
                except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError):
                    if time.monotonic() >= ready_deadline:
                        raise ValueError('Administrator setup completed, but protected readiness was not verified '
                                         'within 30 seconds. Check the administrator window and rerun setup.') from None
                    time.sleep(0.2)
                    continue
                print('Protected installation and running custody service verified.')
                print('Next: continue wallet setup in the independent approval window. The local agent URL is shown in the administrator Terminal.')
                print('Wallet creation, backup and spending still need their separate approvals there.')
                return
            if time.monotonic() >= next_notice:
                print('Still waiting. Complete any prompt in the administrator window. No approval is assumed here.')
                next_notice = time.monotonic() + 30
            time.sleep(0.2)
    raise ValueError('Setup completion was not verified within 30 minutes. Check the administrator window; no wallet action was authorized.')


@contextmanager
def human_attempt(address=None, token=None):
    """Keep the child independent if the waiting parent exits or disconnects."""
    channel = None

    def report(status):
        if channel is not None:
            try:
                channel.sendall((json.dumps({'token': token, 'root': str(ROOT), 'status': status}) + '\n').encode())
            except OSError:
                pass  # Completion reporting must never cancel or mask installation.

    try:
        if address:
            address = Path(address)
            try:
                owned(address.parent, os.getuid(), private=True)
                info = address.lstat()
            except FileNotFoundError:
                yield
                return
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError('Unsafe setup completion channel')
            channel = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            channel.settimeout(1)
            try:
                channel.connect(str(address))
            except OSError:
                channel.close()
                channel = None
        report('started')
        try:
            yield
        except (KeyboardInterrupt, EOFError):
            report('cancelled')
            raise
        except BaseException as error:
            cancelled = isinstance(error, subprocess.CalledProcessError) and error.returncode in {-2, 130}
            report('cancelled' if cancelled else 'failed')
            raise
        else:
            report('success')
    finally:
        if channel is not None:
            channel.close()


@contextmanager
def human_setup_lock():
    require_human_terminal()
    data = ROOT / 'agent-data'
    data.mkdir(mode=0o700, exist_ok=True)
    owned(data, os.getuid(), private=True)
    fd = os.open(data / '.custody-human.guard', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size != 0):
            raise ValueError('Unsafe administrator setup guard')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Another administrator setup window is active. Finish or cancel that window first.') from None
        yield
    finally:
        os.close(fd)


def clean_revision():
    try:
        revision = run('/usr/bin/git', '-C', ROOT, 'rev-parse', 'HEAD', capture_output=True, text=True).stdout.strip()
    except subprocess.CalledProcessError:
        raise ValueError('Cannot read the setup source revision. Use a valid Mangrove Git checkout; no installation was started.') from None
    try:
        run('/usr/bin/git', '-C', ROOT, 'diff', '--quiet', '--no-ext-diff', 'HEAD', '--',
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.CalledProcessError as error:
        if error.returncode != 1:
            raise ValueError('Cannot verify the setup source. No installation was started.') from None
        raise UncommittedSourceError(
            'This checkout has uncommitted changes. Standard setup installs a committed source snapshot, '
            'so these changes cannot be installed through setup.sh. Use a clean release checkout for installation '
            'or the reviewed local-candidate update workflow for development. Your files and wallet state are unchanged.') from None
    # New implementation files must also belong to that reviewed snapshot.
    for path in ('scripts/custody_bootstrap.py', 'scripts/custody-setup.command'):
        run('/usr/bin/git', '-C', ROOT, 'cat-file', '-e', revision + ':' + path)
    return revision


def choose_routing(cfg):
    # Ordinary setup defaults to the reviewed production service. An explicit
    # developer configuration is preserved; branch names never grant authority.
    public = routing(cfg)
    public.setdefault('X402_MANGROVE_ENVIRONMENT', 'prod')
    return public


def approve_installation(details=None):
    while True:
        answer = input('[INSTALL]  [DETAILS]  [CANCEL] (default: cancel): ').strip()
        if answer.upper() == 'DETAILS':
            print('\nTechnical details')
            for label, value in (details or {}).items():
                print(f'{label}: {value}')
            print('Viewing details does not approve installation.\n')
            continue
        if answer == 'INSTALL':
            return True
        if not answer or answer.upper() in {'CANCEL', 'N', 'NO'}:
            print('Installation cancelled. No installation was started. Run scripts/setup.sh to begin again.')
            return False
        print('No approval recorded. Type INSTALL, DETAILS, or CANCEL.')


def protected_record(*, allow_pending=False):
    if (INSTALL / '.network-migration.json').exists() or (INSTALL / '.network-migration.json').is_symlink():
        raise ValueError('Resume the approved network migration before starting the desktop or agent')
    pending = INSTALL / '.code-upgrade'
    for path in (INSTALL, RECORD, POLICY):
        owned(path, 0)
    if pending.exists() or pending.is_symlink():
        owned(pending, 0, private=True)
        if not allow_pending:
            raise ValueError('A protected code update needs recovery before desktop startup')
    if TEMPLATE.exists() or TEMPLATE.is_symlink() or not pending.exists():
        owned(TEMPLATE, 0)
    record = json.loads(RECORD.read_text())
    if record.get('version') != 1 or record.get('agent_user') != AGENT:
        raise ValueError('This installation was not provisioned by this guided setup; administrator inspection is required.')
    return record



# These programs are passed literally to system interpreters. Privileged startup
# never reopens a helper from the mutable checkout, and never evaluates data as code.
ROOT_STAGE = r"""set -eu
[ "$(/usr/bin/id -u)" -eq 0 ] || { echo 'Protected staging requires administrator authorization.' >&2; exit 1; }
umask 077
snapshot=$1; expected=$2; package=$3; package_hash=$4; revision=$5; public=$6
extractor=$7; verifier=$8; receipt_key=$9; operation=${10}
case "$operation" in provision|upgrade|upgrade-runtime) ;; *) echo 'Unknown reviewed setup action.' >&2; exit 1;; esac
[ "$operation" = provision ] || [ "$package" = '-' ] || { echo 'Update cannot replace the Python framework.' >&2; exit 1; }
python=/Library/Frameworks/Python.framework/Versions/3.13/bin/python3.13
runtime=/Library/Frameworks/Python.framework/Versions/3.13
stage=$(/usr/bin/mktemp -d /private/tmp/mangrove-stage.XXXXXXXX)
trap '/bin/rm -rf "$stage"' EXIT HUP INT TERM
/bin/cp "$snapshot" "$stage/source.tar"
actual=$(/usr/bin/shasum -a 256 "$stage/source.tar")
[ "${actual%% *}" = "$expected" ] || { echo 'Approved source changed; installation refused.' >&2; exit 1; }
if [ "$package" != '-' ]; then
  [ ! -e "$runtime" ] && [ ! -L "$runtime" ] || { echo 'Runtime appeared during approval; restart review.' >&2; exit 1; }
  /usr/bin/perl -T -e "$verifier" -- parents
  /bin/cp "$package" "$stage/python.pkg"
  actual=$(/usr/bin/shasum -a 256 "$stage/python.pkg")
  [ "${actual%% *}" = "$package_hash" ] || { echo 'Runtime package changed; installation refused.' >&2; exit 1; }
  /usr/sbin/pkgutil --check-signature "$stage/python.pkg"
  /usr/sbin/installer -pkg "$stage/python.pkg" -target /
  /usr/bin/perl -T -e "$verifier" -- fresh
else
  /usr/bin/perl -T -e "$verifier" -- existing
fi
"$python" -I -S -c "$extractor" "$stage/source.tar" "$expected" "$stage/source"
cd "$stage/source"
"$python" -I -S "$stage/source/scripts/custody_bootstrap.py" "$operation" \
  --snapshot "$stage/source.tar" --snapshot-sha256 "$expected" --revision "$revision" \
  --routing "$public" --approval-receipt-public-key "$receipt_key"
"""

# A system Perl process validates Python before Python itself can execute. -T and
# a clean environment prevent module/path injection. Existing mutable runtimes
# are refused; only a freshly installed verified package may have write bits
# removed. Symlinks cannot lead outside this version's runtime.
RUNTIME_VERIFY = r"""use strict; use warnings; use Cwd qw(abs_path); use File::Find; use File::Basename qw(dirname);
$ENV{PATH} = '/usr/bin:/bin:/usr/sbin:/sbin'; delete @ENV{qw(IFS CDPATH ENV BASH_ENV)};
my $mode = shift @ARGV;
my $runtime = '/Library/Frameworks/Python.framework/Versions/3.13';
sub check {
  my ($path, $fresh) = @_;
  my @st = lstat($path); die "Missing protected runtime path\n" unless @st;
  die "Runtime owner is not root\n" unless $st[4] == 0;
  open my $ls, '-|', '/bin/ls', '-lde', $path or die "Cannot inspect runtime ACL\n";
  my @lines = <$ls>; close $ls or die "Cannot inspect runtime ACL\n";
  die "Runtime ACL is unsupported\n" if @lines != 1 || $lines[0] =~ /^\S*\+/;
  if (-l _) {
    my $target = abs_path($path);
    if (!defined($target)) {
      $target = readlink($path); $target = dirname($path).'/'.$target unless $target =~ m{^/};
      my @parts; for my $part (split m{/}, $target) { next if $part eq '' || $part eq '.'; if ($part eq '..') { pop @parts; } else { push @parts, $part; } }
      $target = '/'.join('/', @parts);
    }
    die "Runtime link escapes its version\n" unless $target eq $runtime || index($target, $runtime.'/') == 0;
  } else {
    die "Unexpected runtime file type\n" unless -f _ || -d _;
    die "Existing runtime is writable; independent repair required\n" if !$fresh && ($st[2] & 0022);
    push @main::protect, [$path, $st[2] & 07777 & ~0022] if $fresh;
  }
}
our @protect;
for my $path ('/', '/Library', '/Library/Frameworks', '/Library/Frameworks/Python.framework', '/Library/Frameworks/Python.framework/Versions') {
  next if $mode eq 'parents' && !-e $path && !-l $path;
  die "Runtime ancestor must not be a symlink\n" if -l $path;
  check($path, $mode eq 'fresh' && $path eq '/Library/Frameworks/Python.framework/Versions');
}
if ($mode ne 'parents') {
  find({no_chdir=>1, wanted=>sub { my ($safe) = $File::Find::name =~ m{\A(/[^\0\r\n]*)\z}; die "Invalid runtime path\n" unless defined($safe); check($safe, $mode eq 'fresh'); }}, $runtime);
}
for my $item (@protect) { chmod($item->[1], $item->[0]) or die "Cannot protect freshly installed runtime\n"; }
"""

EXTRACT_APPROVED = r"""import hashlib,os,pathlib,sys,tarfile
archive, expected, target = sys.argv[1:]
with open(archive,'rb') as stream:
    if hashlib.file_digest(stream,'sha256').hexdigest()!=expected:
        raise SystemExit('Approved source changed')
with tarfile.open(archive) as source:
    members=source.getmembers()
    for member in members:
        path=pathlib.PurePosixPath(member.name)
        if path.is_absolute() or '..' in path.parts or not (member.isfile() or member.isdir()) or any(p in {'.git','.venv','agent-data','__pycache__'} for p in path.parts) or path.name in {'local-config.json','master.key','wallets.db','agent.db','settings.local.json'}:
            raise SystemExit('Unsafe approved archive')
    pathlib.Path(target).mkdir(mode=0o700)
    source.extractall(target,members=members,filter='data')
for parent,dirs,files in os.walk(target):
    os.chmod(parent,0o700)
    for name in files:
        item=pathlib.Path(parent)/name
        os.chmod(item,0o700 if item.stat().st_mode & 0o111 else 0o600)
"""


def prepare_runtime(temporary):
    """Download without privilege; root independently verifies its staged copy."""
    if PYTHON.exists():
        return None
    package = temporary / 'python.pkg'
    run('/usr/bin/curl', '--disable', '--fail', '--location', '--proto', '=https', '--proto-redir', '=https',
        '--tlsv1.2', '--max-time', '300', PACKAGE_URL, '--output', package)
    with package.open('rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != PACKAGE_SHA256:
            raise ValueError('Python package checksum mismatch; nothing was installed.')
    return package


def stage_and_provision(snapshot, expected, package, revision, public, receipt_key, *, operation='provision'):
    # Clean environment, literal programs, and separate positional data arguments.
    # No sudo command executes any checkout or user-temporary Python script.
    print('\nAuthorize wallet software installation\n', flush=True)
    print('Use the password for your Mac administrator account at the next prompt.', flush=True)
    print('This allows macOS to install the protected wallet service. It does not approve spending.', flush=True)
    print('Typing stays hidden (no dots). Press Return when finished, or Ctrl+C to cancel.', flush=True)
    run('/usr/bin/sudo', '-p', 'Mac administrator password for %p: ', '/usr/bin/env', '-i', 'PATH=/usr/bin:/bin:/usr/sbin:/sbin',
        'SUDO_USER=' + pwd.getpwuid(os.getuid()).pw_name, '/bin/sh', '-c', ROOT_STAGE,
        'mangrove-custody-stage', snapshot, expected, package or '-', PACKAGE_SHA256,
        revision, json.dumps(public), EXTRACT_APPROVED, RUNTIME_VERIFY, receipt_key, operation)


def receipt_public_key(public):
    """TLS binds the service pin; loopback requires an independent human copy."""
    import re
    from urllib.parse import urlsplit
    base = public.get('X402_MANGROVE_BASE_URL')
    if not base:
        catalog = json.loads((ROOT / 'server/src/config/mangrove-endpoints.json').read_text())
        base = catalog['environments'][public.get('X402_MANGROVE_ENVIRONMENT', 'prod')]['base_url']
    parsed = urlsplit(base)
    if (parsed.path.rstrip('/') != '/api/v1' or parsed.username or parsed.password
            or parsed.query or parsed.fragment or not parsed.hostname
            or (parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in {'localhost', '127.0.0.1'}))):
        raise ValueError('Expected the reviewed HTTPS or loopback MangroveAI /api/v1 destination')
    network, token, _ = _network_policy.resolve(public.get('X402_MANGROVE_ENVIRONMENT'), public.get('X402_NETWORK'))
    public.update(X402_NETWORK=network, X402_USDC_CONTRACT=token)
    if network not in {'eip155:84532', 'eip155:8453'}:
        raise ValueError('Unsupported reviewed payment network')
    # Pin the resolved public route as well as its key; mutable catalog defaults
    # cannot cause the protected installer to select a different destination.
    public['X402_MANGROVE_BASE_URL'] = base.rstrip('/')
    print('Server:', public['X402_MANGROVE_BASE_URL'])
    independent_pin = None
    if parsed.scheme == 'http':
        print('Local testing only: verify the server using its public key. This is not an API key.')
        independent_pin = input('Server public key (64 hex characters, copied directly from your backend): ').strip().lower()
        if not re.fullmatch('[0-9a-f]{64}', independent_pin):
            raise ValueError('An independently verified LOCAL server public key is required; no installation was started')
    challenge = secrets.token_hex(32)
    try:
        response = run('/usr/bin/curl', '--disable', '--fail', '--silent', '--show-error', '--proto', '=' + parsed.scheme,
                       '--tlsv1.2', '--max-time', '15', '--max-filesize', '4096', '--noproxy', '*',
                       '--write-out', '\n%{http_code}',
                       public['X402_MANGROVE_BASE_URL'] + '/wallet-approvals/public-key?challenge=' + challenge,
                       capture_output=True, text=True, env={'PATH': '/usr/bin:/bin:/usr/sbin:/sbin'})
    except subprocess.CalledProcessError as error:
        # Report structured curl/HTTP outcomes, never arbitrary response bodies,
        # stderr, or command arguments from an untrusted remote service.
        output = error.stdout if isinstance(error.stdout, str) else ''
        status = output.rsplit('\n', 1)[-1].strip()
        if error.returncode == 22 and re.fullmatch(r'[45][0-9]{2}', status):
            reason = 'HTTP ' + status
            if status == '404':
                reason += ' (approval-key endpoint not found)'
        else:
            reason = {6: 'DNS lookup failed', 7: 'connection failed',
                      28: 'request timed out', 35: 'TLS connection failed',
                      60: 'TLS certificate verification failed',
                      63: 'response exceeded the size limit'}.get(
                          error.returncode, 'request failed (curl exit ' + str(error.returncode) + ')')
        raise ValueError('Cannot verify the approval service: ' + reason
                         + '. No installation was started. Check the selected server and its approval-key endpoint.') from None
    body, status = response.stdout.rsplit('\n', 1)
    if status != '200':
        raise ValueError('Approval service did not provide its key; no installation was started')
    metadata = json.loads(body)
    if (not isinstance(metadata, dict) or type(metadata.get('version')) is not int
            or metadata.get('version') != 1 or metadata.get('algorithm') != 'Ed25519'):
        raise ValueError('Unsupported approval service key')
    if metadata.get('challenge') != challenge:
        raise ValueError('Approval service metadata is not fresh for this installation; no installation was started')
    if (type(metadata.get('chain_id')) is not int or metadata['chain_id'] != int(network.split(':')[1])
            or metadata.get('service_origin') != f'{parsed.scheme}://{parsed.netloc}'):
        raise ValueError('Approval service network or origin differs from the reviewed setup; no installation was started')
    value = metadata.get('public_key', '')
    if not isinstance(value, str) or not re.fullmatch('[0-9a-fA-F]{64}', value):
        raise ValueError('A verified server approval public key is required; no installation was started')
    if independent_pin is not None and value.lower() != independent_pin:
        raise ValueError('LOCAL server key does not match the independently supplied key; no installation was started')
    receivers = {'X402_PAY_TO': metadata.get('pay_to'),
                 'X402_BATCH_RECEIVER_AUTHORIZER': metadata.get('receiver_authorizer'),
                 'X402_BATCH_WITHDRAW_DELAY': metadata.get('withdraw_delay_seconds')}
    if any(value is None for value in receivers.values()):
        raise ValueError('Approval service payment receiver metadata is unavailable; no installation was started')
    validated = routing({**receivers, 'X402_MANGROVE_ENVIRONMENT': public.get('X402_MANGROVE_ENVIRONMENT'),
                         'X402_NETWORK': network})
    public.update({key: validated[key] for key in receivers})
    public['CUSTODY_SERVICE_METADATA'] = metadata
    routing(public)  # Validate the signed envelope shape and every copied term.
    print('Server metadata checked.')
    # HTTP metadata is not authenticated by knowing the public key. Custody
    # verifies the full signed envelope against the independent pin before any
    # spending permission can be reviewed or granted.
    return independent_pin if independent_pin is not None else value.lower()


def human_owned(path, owner):
    """Human LaunchAgent paths cannot grant another identity mutation access.

    macOS home/Library directories commonly have a deny-delete ACL. Deny-only
    ACLs grant nothing; allow entries or unrecognized ACL output fail closed.
    """
    import re
    path = Path(path)
    info = path.lstat()
    if (info.st_uid != owner or info.st_mode & 0o022
            or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))):
        raise ValueError('Human approval startup path has unsafe ownership or permissions')
    lines = run('/bin/ls', '-lde', path, capture_output=True, text=True).stdout.splitlines()
    if not lines or any(not re.fullmatch(r'\s*\d+: .+ deny [a-z_, ]+', line) for line in lines[1:]):
        raise ValueError('Human approval startup ACL grants or unknown ACLs are unsupported')
    if '+' in lines[0].split()[0] and len(lines) == 1:
        raise ValueError('Human approval startup ACL could not be inspected')


def _matching_launch_agent(description, path, arguments):
    """Match the loaded service, not just a similarly named plist on disk."""
    import re
    lines = [line.strip() for line in description.splitlines()]
    if 'path = ' + str(path) not in lines or 'program = ' + arguments[0] not in lines:
        return False
    block = re.search(r'^\s*arguments = \{\s*\n(.*?)^\s*\}', description, re.MULTILINE | re.DOTALL)
    return block is not None and [line.strip() for line in block[1].splitlines() if line.strip()] == arguments


def launch_human_approval(record):
    """Register one normal-user desktop process; never grant the agent authority."""
    uid = os.getuid()
    if os.geteuid() != uid or uid <= 0 or record.get('human_uid') != uid:
        raise ValueError('Reopen setup from the enrolled human desktop account without sudo')
    app = INSTALL / 'app'
    python = app / '.venv/bin/python'
    launcher = app / 'scripts/custody-approval.py'
    resolved_python = python.resolve(strict=True)
    for path in (app, resolved_python, launcher, POLICY):
        owned(path, 0)
    for parent in (*resolved_python.parents, *launcher.parents):
        owned(parent, 0)
    human = pwd.getpwuid(uid)
    home = Path(human.pw_dir)
    if not home.is_absolute():
        raise ValueError('Human account home must be absolute')
    human_owned(home, uid)
    for parent in home.parents:
        owned(parent, 0)
    directory = home
    for component in ('Library', 'LaunchAgents'):
        directory = directory / component
        if not directory.exists() and not directory.is_symlink():
            directory.mkdir(mode=0o700)
        human_owned(directory, uid)
    label = 'io.mangrove.wallet-approvals'
    plist = directory / (label + '.plist')
    arguments = [str(python), '-I', str(launcher), '--config', str(POLICY)]
    definition = {'Label': label, 'ProgramArguments': arguments, 'RunAtLoad': True,
                  'KeepAlive': {'SuccessfulExit': False}, 'ThrottleInterval': 10,
                  'ProcessType': 'Interactive',
                  'EnvironmentVariables': {'HOME': human.pw_dir, 'USER': human.pw_name,
                                           'LOGNAME': human.pw_name, 'PATH': '/usr/bin:/bin:/usr/sbin:/sbin'}}
    if not plist.exists() and not plist.is_symlink():
        descriptor, temporary = tempfile.mkstemp(prefix='.mangrove-wallet-', dir=directory)
        try:
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(plistlib.dumps(definition))
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temporary, plist)  # Atomic creation; never replace an existing job.
            except FileExistsError:
                pass  # Verify the concurrent winner below; never overwrite it.
        finally:
            Path(temporary).unlink(missing_ok=True)
    human_owned(plist, uid)
    if plistlib.loads(plist.read_bytes()) != definition:
        raise ValueError('A different approval startup entry exists; administrator review is required')
    target = f'gui/{uid}/{label}'
    try:
        loaded = run('/bin/launchctl', 'print', target, capture_output=True, text=True)
    except subprocess.CalledProcessError as error:
        if error.returncode != 113:  # launchctl's explicit absent-service result
            raise ValueError('Cannot inspect the human desktop startup service') from None
        run('/bin/launchctl', 'bootstrap', f'gui/{uid}', plist)
        loaded = run('/bin/launchctl', 'print', target, capture_output=True, text=True)
    if not _matching_launch_agent(loaded.stdout, plist, arguments):
        raise ValueError('The loaded approval startup entry differs from the protected application')
    if 'state = running' not in [line.strip() for line in loaded.stdout.splitlines()]:
        # No -k: never terminate or duplicate an already running approval window.
        run('/bin/launchctl', 'kickstart', target)
    else:
        # The protected launcher installs an initialization-safe wake handler.
        # Showing a window never approves the displayed request.
        run('/bin/launchctl', 'kill', 'SIGUSR1', target)


def review_code_update(record):
    """Normal setup offers a reviewed code update without changing wallet policy."""
    current = run('/usr/bin/git', '-C', ROOT, 'rev-parse', 'HEAD', capture_output=True, text=True).stdout.strip()
    local = record.get('routing', {}).get('X402_MANGROVE_ENVIRONMENT') in {'local', 'dev'}
    if current == record['revision'] and not local and not (INSTALL / '.code-upgrade').exists():
        return record
    try:
        source_revision = clean_revision()
    except UncommittedSourceError:
        if (INSTALL / '.code-upgrade').exists() or (INSTALL / '.code-upgrade').is_symlink():
            raise ValueError('An interrupted update needs recovery. This checkout has uncommitted changes; '
                             'use the original reviewed update source to recover before continuing. Wallet state is preserved.') from None
        print('\nWallet software is already installed on this Mac.')
        print('This checkout contains local development edits. That does not mean a newer release is available.')
        print('Continue setup using the installed software. This choice does not install the local edits or approve spending.')
        print('If your configured network differs, setup will ask you to review that switch separately.')
        print('Developers: to install local edits, use scripts/wallet-local-update.py as described in docs/custody.md.')
        if local:
            print('Or choose BUILD LOCAL here to build the changes, then review UPDATE before installation.')
        while True:
            answer = input(('[BUILD LOCAL] / ' if local else '') + '[CONTINUE] setup using installed software / [CANCEL] (default: cancel): ').strip().upper()
            if answer == 'BUILD LOCAL' and local:
                source_revision = None
                break
            if answer == 'CONTINUE':
                return record
            if answer in {'', 'CANCEL'}:
                raise KeyboardInterrupt
            print('Enter BUILD LOCAL, CONTINUE or CANCEL.' if local else 'Enter CONTINUE or CANCEL.')
    with tempfile.TemporaryDirectory(prefix='mangrove-custody-update-') as temporary:
        snapshot = Path(temporary) / 'source.tar'
        if source_revision is None:
            module('wallet_release', ROOT / 'scripts/wallet_release.py').build_archive(
                ROOT, None, snapshot, install_tools=True, local_source=True)
        else:
            build_release_archive(source_revision, snapshot)
        with snapshot.open('rb') as stream:
            expected = hashlib.file_digest(stream, 'sha256').hexdigest()
        source_revision = source_revision or expected
        print('1/3 Update wallet software')
        print('Version:', record['revision'][:12], '->', source_revision[:12])
        print('Source SHA-256:', expected)
        print('Restarts wallet services and prepares the private agent home if missing.')
        print('Wallets, approvals and spending history are preserved. No spending is approved.')
        if input('Type UPDATE to authorize this code update, or press Enter to keep the installed version: ').strip() != 'UPDATE':
            if (INSTALL / '.code-upgrade').exists():
                raise ValueError('The interrupted update remains pending independent recovery')
            return record
        try:
            stage_and_provision(snapshot, expected, None, source_revision, record.get('routing', {}), '', operation='upgrade')
        except Exception:
            # Recovery restores old code, never private state. Reopen only if the
            # root updater finished recovery and no partial journal remains.
            run('/usr/bin/sudo', '-k')
            if not (INSTALL / '.code-upgrade').exists():
                launch_human_approval(protected_record())
            raise
    return protected_record()


def review_network_update(record):
    """A changed local config proposes a switch in the independent human Terminal."""
    support = module('network_setup', ROOT / 'scripts/setup_support.py')
    cfg = support.read_config(ROOT / 'server/src/config/local-config.json')
    desired, _, label = _network_policy.resolve(cfg.get('X402_MANGROVE_ENVIRONMENT'), cfg.get('X402_NETWORK'))
    current = record['routing']
    if cfg.get('X402_MANGROVE_BASE_URL', current.get('X402_MANGROVE_BASE_URL')) != current.get('X402_MANGROVE_BASE_URL'):
        raise ValueError('Network migration cannot change the protected backend destination')
    if cfg.get('X402_MANGROVE_ENVIRONMENT', current.get('X402_MANGROVE_ENVIRONMENT')) != current.get('X402_MANGROVE_ENVIRONMENT'):
        raise ValueError('Network migration cannot change the protected service environment')
    if desired == current.get('X402_NETWORK'):
        return record
    launcher = INSTALL / 'app/scripts/custody-network.py'
    owned(launcher, 0)
    print('Your local configuration requests ' + label + '.')
    print('The installed migration will verify the backend and ask for a separate network approval.')
    print('This switches the protected wallet profile; it does not install software, transfer funds or approve spending.')
    print('At the next prompt, enter your Mac administrator login password, not your mangrove-agent account password or a wallet key.', flush=True)
    print('Typing stays hidden (no dots). Press Return when finished, or Ctrl+C to cancel.', flush=True)
    run('/usr/bin/sudo', '-p', 'Mac administrator password for %p: ', INSTALL / 'app/.venv/bin/python', '-I', launcher,
        '--network', 'mainnet' if desired == 'eip155:8453' else 'sepolia')
    updated = protected_record()
    if updated['routing'].get('X402_NETWORK') != desired:
        raise ValueError('The requested protected network switch did not complete')
    return updated


def require_human_terminal():
    if sys.platform != 'darwin' or os.geteuid() == 0 or not sys.stdin.isatty():
        raise ValueError('Open guided setup in the independent human macOS Terminal, without sudo.')


def human():
    require_human_terminal()
    print('SET UP MANGROVE\n')
    print('Administrator approval - use your own Terminal.')
    if INSTALL.exists() or INSTALL.is_symlink():
        record = review_code_update(protected_record(allow_pending=True))
        record = review_network_update(record)
        print('Protected wallet service ready.')
    else:
        support = module('bootstrap_setup', ROOT / 'scripts/setup_support.py')
        public = choose_routing(support.read_config(ROOT / 'server/src/config/local-config.json'))
        revision = review_fresh_source(public)
        receipt_key = receipt_public_key(public)
        with tempfile.TemporaryDirectory(prefix='mangrove-custody-') as temporary:
            temporary = Path(temporary)
            snapshot = temporary / 'source.tar'
            if revision is None:
                module('wallet_release', ROOT / 'scripts/wallet_release.py').build_archive(
                    ROOT, None, snapshot, install_tools=True, local_source=True)
            else:
                build_release_archive(revision, snapshot)
            with snapshot.open('rb') as stream:
                expected = hashlib.file_digest(stream, 'sha256').hexdigest()
            revision = revision or expected
            package = prepare_runtime(temporary)
            print('\nInstall wallet protection\n')
            print('Network   ' + _network_policy.NETWORKS[public['X402_NETWORK']][1])
            print('Server    ' + public['X402_MANGROVE_BASE_URL'])
            print('\nSetup will guide you through these steps:')
            print('1. Authorize installation with your Mac administrator password.')
            print('2. Create a separate password for the mangrove-agent account.')
            print('3. Enter that new password again to start your restricted agent.')
            print('4. Continue wallet setup in the protected wallet app.')
            print('The _mangrove_custody service account has no interactive login; no password is requested for it.')
            print('\nNext: create a wallet, approve spending, then open Claude.')
            print('No wallet is created and no funds move during installation.\n')
            details = {
                'Source revision': revision,
                'Source SHA-256': expected,
                'Server public verification key': receipt_key,
                'Payment receiver': public['X402_PAY_TO'],
                'Escrow withdrawal waiting period': str(public['X402_BATCH_WITHDRAW_DELAY']) + ' seconds',
                'System accounts': 'mangrove-agent (restricted login), _mangrove_custody (key custody)',
                'Initial batch payments': 'Disabled until separately configured and approved',
                'Existing wallets and credentials': 'Not copied into the new installation',
                'Background behavior': 'Closing hides the wallet window; Quit stops desktop notifications. Previously approved synchronization continues in custody.',
            }
            if not approve_installation(details):
                raise KeyboardInterrupt
            stage_and_provision(snapshot, expected, package, revision, public, receipt_key)
        record = protected_record()
    # Never launch a coding client through sudo or leave a cached sudo ticket in
    # the terminal handed to the restricted login. su independently authenticates.
    run('/usr/bin/sudo', '-k')
    resume_agent()
    print('Opening wallet setup')
    launch_human_approval(record)
    print('Done. Continue in the wallet app. This window will close.')


def extract_source(snapshot, destination):
    """Accept only regular tracked source; no links, devices or private state."""
    with tarfile.open(snapshot) as archive:
        members = archive.getmembers()
        for member in members:
            path = Path(member.name)
            if (path.is_absolute() or '..' in path.parts or not (member.isfile() or member.isdir())
                    or any(part in {'.git', '.venv', 'agent-data', '__pycache__'} for part in path.parts)
                    or path.name in {'local-config.json', 'master.key', 'wallets.db', 'agent.db', 'settings.local.json'}):
                raise ValueError('Source archive contains an unsafe path or private state.')
        archive.extractall(destination, members=members, filter='data')


def install_with_progress(installer, args):
    """Keep noninteractive installer diagnostics in a private administrator log.

    Password prompts occur outside this function, directly on the human TTY.
    Both Python output and child stdout/stderr are redirected, then restored
    even on failure. No secret input or terminal session is captured.
    """
    fd, name = tempfile.mkstemp(prefix='mangrove-custody-install-', suffix='.log', dir=INSTALL_LOG_DIR)
    log_path = Path(name)
    print('Installing wallet protection… This may take a few minutes.', flush=True)
    print('Technical log:', log_path, flush=True)
    try:
        with os.fdopen(fd, 'w', buffering=1) as log:
            sys.stdout.flush()
            sys.stderr.flush()
            saved_out, saved_err = os.dup(1), os.dup(2)
            try:
                os.dup2(log.fileno(), 1)
                os.dup2(log.fileno(), 2)
                with redirect_stdout(log), redirect_stderr(log):
                    try:
                        installer.install(args)
                    except Exception as error:
                        print('Installation failed:', type(error).__name__, str(error), file=log)
                        raise
            finally:
                os.dup2(saved_out, 1)
                os.dup2(saved_err, 2)
                os.close(saved_out)
                os.close(saved_err)
    except Exception:
        raise ValueError('Wallet protection installation did not complete. Review the administrator-only log: '
                         + str(log_path) + '. Installation may be partial; review the log before retrying.') from None
    print('\nWallet protection installed\n', flush=True)
    print('✓ Protected accounts created')
    print('✓ Custody service running')
    print('✓ Account isolation checks passed', flush=True)


def provision(snapshot, revision, public, snapshot_sha256=None, approval_receipt_public_key=None,
              *, protect_python_framework=False):
    if sys.platform != 'darwin' or os.geteuid() != 0 or not sys.stdin.isatty():
        raise ValueError('Provisioning requires the independent human administrator terminal.')
    operator = account(os.environ.get('SUDO_USER', ''))
    if not operator or operator.pw_uid <= 0 or operator.pw_name in {AGENT, '_mangrove_custody'}:
        raise ValueError('A separate human administrator must authorize installation.')
    if INSTALL.exists() or INSTALL.is_symlink():
        raise ValueError('Installation already exists; private state was preserved. Inspect before repair.')
    if not snapshot_sha256:
        raise ValueError('An approved source digest is required')
    owned(snapshot, 0, private=True)
    owned(Path(snapshot).parent, 0, private=True)
    with Path(snapshot).open('rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != snapshot_sha256:
            raise ValueError('Approved source changed; no accounts were created')
    public = routing(public)
    with tempfile.TemporaryDirectory(prefix='mangrove-reviewed-', dir=Path(snapshot).parent) as temporary:
        source = Path(temporary)
        extract_source(snapshot, source)
        validate_release(source)
        installer = module('bootstrap_installer', source / 'scripts/setup-custody-macos.py')
        # Check runtime before account creation. Protection remains explicit.
        installer.runtime_plan(PYTHON, protect=protect_python_framework)
        if account(AGENT) is None:
            print('\nCreate the restricted agent account\n', flush=True)
            print('Account: mangrove-agent', flush=True)
            print('Choose a NEW password for this account and save it in your password manager.', flush=True)
            print('You will use it to start Mangrove Agent and whenever you open Claude from the wallet app.', flush=True)
            print('At the password prompt, type your new password and press Return; confirm it if macOS asks.', flush=True)
            print('Typing stays hidden (no dots). This is an account password, not a wallet recovery phrase.', flush=True)
            run('/usr/sbin/sysadminctl', '-addUser', AGENT, '-fullName', 'Mangrove Agent',
                '-home', '/Users/' + AGENT, '-shell', '/bin/zsh', '-password', '-')
        else:
            print('The mangrove-agent account already exists. Keep using its existing password; setup will not reset it.', flush=True)
        agent = account(AGENT)
        if agent is None or agent.pw_uid <= 0 or agent.pw_dir != '/Users/' + AGENT or agent.pw_shell != '/bin/zsh':
            raise ValueError('Restricted account does not match the expected login; no account was changed or reused silently.')
        ensure_agent_home(agent)
        args = argparse.Namespace(agent_user=AGENT, custody_user='_mangrove_custody',
                                  python=str(PYTHON), protect_python_framework=protect_python_framework,
                                  human_user=operator.pw_name, approval_receipt_public_key=approval_receipt_public_key,
                                  source_revision=revision)
        # Seed only the fresh protected application's public destination/network.
        # Existing policy, private state and approvals are never modified.
        example = source / 'server/src/config/local-example-config.json'
        cfg = json.loads(example.read_text())
        cfg.update(public)
        example.write_text(json.dumps(cfg, indent=2) + '\n')
        install_with_progress(installer, args)
        shutil.copytree(source, TEMPLATE)
        for path in [TEMPLATE, *TEMPLATE.rglob('*')]:
            path.chmod(0o755 if path.is_dir() or path.stat().st_mode & 0o111 else 0o644)
        record = {'version': 1, 'agent_user': AGENT, 'revision': revision, 'routing': public, 'human_uid': operator.pw_uid,
                  'source_sha256': snapshot_sha256}
        # Written last: interrupted installs never masquerade as complete.
        with RECORD.open('x') as stream:
            json.dump(record, stream)
        RECORD.chmod(0o644)


def upgrade(snapshot, source_revision, snapshot_sha256, *, upgrade_dependencies=False):
    """Execute only from a hash-verified root-private staged source tree."""
    if sys.platform != 'darwin' or os.geteuid() != 0 or not sys.stdin.isatty():
        raise ValueError('Code update requires the independent human administrator terminal')
    for path in (ROOT, Path(snapshot).parent):
        owned(path, 0, private=True)
    owned(snapshot, 0, private=True)
    with Path(snapshot).open('rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != snapshot_sha256:
            raise ValueError('Approved update source changed; no installed code was replaced')
    record = protected_record(allow_pending=True)
    operator = account(os.environ.get('SUDO_USER', ''))
    if operator is None or operator.pw_uid != record.get('human_uid'):
        raise ValueError('Code updates require the enrolled human administrator')
    agent = account(AGENT)
    settings = json.loads(POLICY.read_text())
    if agent is None or agent.pw_uid != settings.get('agent_uid'):
        raise ValueError('Restricted account identity differs from the installed custody policy')
    validate_release(ROOT)
    ensure_agent_home(agent)
    helper = module('custody_code_upgrade', ROOT / 'scripts/custody_upgrade.py')
    helper.ProtectedUpgrade(INSTALL, ROOT, owned, run,
                            upgrade_dependencies=upgrade_dependencies).apply(source_revision, snapshot_sha256)


def agent_password_prompt(purpose):
    """Explain the native su prompt without reading or capturing a password."""
    print('\n' + purpose + '\n', flush=True)
    print('Account: mangrove-agent', flush=True)
    print('At "Password:", enter the mangrove-agent password you created during Mangrove setup.', flush=True)
    print('Use that account password, not your Mac login password or Claude password.', flush=True)
    print('Typing stays hidden (no dots). Press Return when finished, or Ctrl+C to cancel.', flush=True)


def resume_agent():
    agent_password_prompt('Start or update your restricted Mangrove Agent')
    print('The agent will check its installed code and restart if needed. Wallet permissions stay unchanged.', flush=True)
    launcher = TEMPLATE / 'scripts/custody_bootstrap.py'
    run('/usr/bin/su', '-', AGENT, '-c',
        shlex.join([str(PYTHON), '-I', str(launcher), 'resume']))


def resume():
    record = protected_record()
    print('Preparing your restricted workspace…', flush=True)
    launcher = module('payment_wallet_setup', TEMPLATE / 'scripts/setup-payment-wallet.py')
    lifecycle = module('agent_lifecycle', TEMPLATE / 'scripts/agent_lifecycle.py')
    target = AGENT_HOME / record.get('workspace_name', 'MangroveAgent')
    with lifecycle.coordinate(AGENT_HOME, target):
        workspace = launcher.prepare_installed(POLICY, TEMPLATE, record, owned=owned, history=INSTALL / 'source-history')
        print('Starting the local agent… First startup may take a few minutes.', flush=True)
        code = launcher.start(workspace, python=PYTHON, quiet=True)
        if code:
            raise ValueError('Restricted agent startup failed. Resume setup after resolving the displayed error; existing state was preserved.')
    config = json.loads((workspace / 'server/src/config/local-config.json').read_text())
    from urllib.parse import urlsplit
    endpoint = config.get('LOCAL_AGENT_URL', '')
    parsed = urlsplit(endpoint)
    if (parsed.scheme != 'http' or parsed.hostname != '127.0.0.1' or not parsed.port
            or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment
            or endpoint != f'http://127.0.0.1:{parsed.port}'):
        raise ValueError('The started local agent URL is invalid')
    print('Restricted agent ready. Local agent: ' + endpoint, flush=True)


def claude_terminal():
    """Human-only Terminal handoff; never run Claude with human authority."""
    record = protected_record()
    settings = json.loads(POLICY.read_text())
    if (sys.platform != 'darwin' or not sys.stdin.isatty() or os.geteuid() == 0
            or os.geteuid() != record.get('human_uid')
            or os.geteuid() != settings.get('human_uid')):
        raise ValueError('Open Claude from the enrolled human desktop Terminal')
    launcher = TEMPLATE / 'scripts/custody_bootstrap.py'
    owned(launcher, 0)
    check = INSTALL / 'app/scripts/custody-claude-check.py'
    owned(check, 0)
    run(INSTALL / 'app/.venv/bin/python', '-I', check, '--config', POLICY)
    agent_password_prompt('Open Claude with your Mangrove wallet')
    print('After this account login, Claude may ask you to sign in separately on first use.', flush=True)
    run('/usr/bin/su', '-', AGENT, '-c', shlex.join([str(PYTHON), '-I', str(launcher), 'claude-session']))


def claude_session():
    """Start existing constrained chat with only the restricted user's environment."""
    record = protected_record()
    settings = json.loads(POLICY.read_text())
    agent = account(AGENT)
    if (agent is None or os.geteuid() != agent.pw_uid
            or agent.pw_uid != settings.get('agent_uid') or agent.pw_uid == 0
            or Path.home() != AGENT_HOME or agent.pw_dir != str(AGENT_HOME)):
        raise ValueError('Claude must run in the installed restricted account')
    resume()
    workspace_name = record.get('workspace_name', 'MangroveAgent')
    if workspace_name not in {'MangroveAgent', 'MangroveAgent-mainnet', 'MangroveAgent-sepolia'}:
        raise ValueError('Invalid protected network workspace')
    workspace = AGENT_HOME / workspace_name
    env = {'HOME': str(AGENT_HOME), 'USER': AGENT, 'LOGNAME': AGENT,
           'SHELL': '/bin/zsh', 'TERM': 'xterm-256color',
           'PATH': ':'.join([str(PYTHON.parent), str(AGENT_HOME / '.local/bin'),
                             str(AGENT_HOME / '.npm-global/bin'), '/opt/homebrew/bin',
                             '/usr/local/bin', '/usr/bin', '/bin', '/usr/sbin', '/sbin']),
           'SETUP_PYTHON': str(PYTHON)}
    run('/bin/bash', workspace / 'scripts/chat.sh', cwd=workspace, env=env)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['offer', 'human', 'provision', 'upgrade', 'upgrade-runtime', 'resume', 'claude', 'claude-session'])
    parser.add_argument('--managed-wait', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--attempt', type=Path)
    parser.add_argument('--attempt-token')
    parser.add_argument('--snapshot', type=Path)
    parser.add_argument('--revision')
    parser.add_argument('--snapshot-sha256')
    parser.add_argument('--approval-receipt-public-key')
    parser.add_argument('--routing')
    parser.add_argument('--protect-python-framework', action='store_true',
                        help='Explicitly authorize protecting the Python.org runtime during provisioning')
    args = parser.parse_args()
    if args.protect_python_framework and args.action != 'provision':
        parser.error('--protect-python-framework is only valid with provision')
    if args.managed_wait and args.action != 'offer':
        parser.error('--managed-wait is only valid for the setup waiter')
    if bool(args.attempt) != bool(args.attempt_token) or (args.attempt and args.action != 'human'):
        parser.error('Completion channel is only valid for a human setup attempt')
    if args.action in {'offer', 'human'}:
        def interrupted(signum, frame):
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, interrupted)
        signal.signal(signal.SIGHUP, interrupted)
    try:
        if args.action == 'offer':
            return offer()
        if args.action == 'human':
            with human_attempt(args.attempt, args.attempt_token), human_setup_lock():
                human()
        elif args.action == 'provision':
            provision(args.snapshot, args.revision, json.loads(args.routing), args.snapshot_sha256, args.approval_receipt_public_key,
                      protect_python_framework=args.protect_python_framework)
        elif args.action in {'upgrade', 'upgrade-runtime'}:
            upgrade(args.snapshot, args.revision, args.snapshot_sha256,
                    upgrade_dependencies=args.action == 'upgrade-runtime')
        elif args.action == 'claude':
            claude_terminal()
        elif args.action == 'claude-session':
            claude_session()
        else:
            resume()
    except (KeyboardInterrupt, EOFError):
        print('\nSetup flow interrupted. Installation completion has not been confirmed.', file=sys.stderr)
        return 130
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as error:
        if isinstance(error, subprocess.CalledProcessError) and error.returncode in {-2, 130}:
            print('\nSetup flow interrupted. Installation completion has not been confirmed.', file=sys.stderr)
            return 130
        # Public fixed diagnostics only; subprocesses never carry wallet secrets.
        detail = ('A verified setup step failed; inspect the preceding diagnostic. Existing wallet state was not replaced.'
                  if isinstance(error, subprocess.CalledProcessError) else str(error))
        print('Guided custody setup stopped:', detail, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
