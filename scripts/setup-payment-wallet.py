"""Set up the restricted payment agent and open its wallet wizard without elevation.

Run from a reviewed, published Git checkout as the installed custody policy's
agent user. Production and dev use Base Mainnet; a local service starts on Base
Sepolia. No wallet or payment is automatic.
"""
from __future__ import annotations

import argparse
import ctypes
import importlib.util
import os
import pwd
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from setup_support import SetupError, atomic_config, network, read_config, require_auth  # noqa: E402

SPEC = importlib.util.spec_from_file_location('connect_custody', ROOT / 'scripts/connect-custody.py')
custody = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(custody)
from src.custody.transport import _mac_acl_library, check_no_extended_acl  # noqa: E402

REPOSITORY = 'https://github.com/MangroveTechnologies/mangrove-agent.git'
POLICY = Path('/Library/MangroveCustody/configuration/policy.json')
MARKER = '.payment-setup.json'
CONFIG = Path('server/src/config/local-config.json')
NETWORKS = {
    'testnet': ('eip155:84532', '0x036CbD53842c5426634e7929541eC2318f3dCF7e'),
    'mainnet': ('eip155:8453', '0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913'),
}


def check_home(home: Path, *, owner: int) -> None:
    """Validate an ordinary client home without treating it as custody storage.

    macOS creates login homes with a non-inheriting everyone-deny-delete ACE.
    That ACE grants no access. Accept only this exact default; protected custody
    paths, the client installation, and private config retain their ACL checks.
    """
    info = home.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner or info.st_mode & 0o022:
        raise SetupError('The restricted account home must be an owned directory, without group/other write access or symlinks.')
    try:
        check_no_extended_acl(home)
        return
    except ValueError:
        if sys.platform != 'darwin':
            raise SetupError('The restricted account home has an unsupported or unreadable ACL. No permissions were changed.') from None
    library = _mac_acl_library()
    library.acl_to_text.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ssize_t)]
    library.acl_to_text.restype = ctypes.c_void_p
    acl = library.acl_get_file(os.fsencode(home), 0x100)
    if not acl:
        raise SetupError('Cannot inspect the restricted account home ACL. No permissions were changed.')
    text = None
    try:
        text = library.acl_to_text(acl, None)
        default = b'!#acl 1\ngroup:ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C:everyone:12:deny:delete\n'
        if not text or ctypes.string_at(text) != default:
            raise SetupError('The restricted account home has an unsupported ACL. Only the standard macOS deny-delete rule is accepted; no permissions were changed.')
    finally:
        if text:
            library.acl_free(text)
        library.acl_free(acl)


def checked_step(label, function, *args, **kwargs):
    """Name the failing operation without printing credentials or remote output."""
    try:
        return function(*args, **kwargs)
    except SetupError:
        raise
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        detail = ''
        if isinstance(exc, OSError) and exc.errno is not None:
            detail = f' (OS error {exc.errno})'
        elif isinstance(exc, subprocess.CalledProcessError):
            detail = f' (command exit {exc.returncode})'
        raise SetupError(f'{label} failed{detail}. No administrator access was requested; existing wallet state was preserved.') from None


def git(root: Path, *args: str) -> str:
    # Trust only the checkout from which the human invoked this launcher. Do not
    # change global safe.directory or read/copy its local credentials/config.
    result = subprocess.run(['git', '-c', f'safe.directory={root}', '-C', str(root), *args],
                            check=True, capture_output=True, text=True)
    return result.stdout.strip()


def source_revision(source: Path) -> str:
    if git(source, 'status', '--porcelain', '--untracked-files=no'):
        raise SetupError('The source checkout has uncommitted changes. Use a reviewed, published commit.')
    return git(source, 'rev-parse', '--verify', 'HEAD')


def destination(home: Path, target: Path) -> None:
    # One owned directory directly below the real account home; no aliases or
    # nested paths that could traverse another installation's state.
    if not home.is_absolute() or home.resolve() != home or target.parent != home or target.name in {'', '.', '..'}:
        raise SetupError('Choose a new installation directory directly inside the restricted account home.')
    check_home(home, owner=os.geteuid())
    if target.exists() or target.is_symlink():
        custody.check_owned_path(target, owner=os.geteuid(), private=True)
        custody.check_owned_path(target / MARKER, owner=os.geteuid(), private=True)


def provision(source: Path, target: Path, revision: str, *, repository=REPOSITORY) -> None:
    if target.exists():
        saved = read_config(target / MARKER)
        if saved != {'version': 1, 'revision': revision} or git(target, 'rev-parse', 'HEAD') != revision:
            raise SetupError('This installation uses a different version. Existing files were preserved; no automatic upgrade was made.')
        if git(target, 'status', '--porcelain', '--untracked-files=no'):
            raise SetupError('The installed source has local edits. Resolve those before resuming setup.')
        return
    print('Installing the reviewed source in the restricted account...', flush=True)
    # Download only public Git source, never local ignored files, Git config,
    # credentials, wallet databases, master keys, or recovery checkpoints.
    # An interrupted clone never becomes the active installation.
    with tempfile.TemporaryDirectory(prefix='.mangrove-setup-', dir=target.parent) as temporary:
        staged = Path(temporary) / 'agent'
        subprocess.run(['git', 'clone', '--quiet', '--no-local', '--no-checkout', '--', repository, str(staged)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        git(staged, 'fetch', '--quiet', 'origin', revision)
        git(staged, 'checkout', '--detach', revision)
        # Refuse an accidental invocation from an unpublished/untracked launcher.
        if (staged / 'scripts/setup-payment-wallet.py').read_bytes() != (source / 'scripts/setup-payment-wallet.py').read_bytes():
            raise SetupError('The launcher does not match the published source. No installation was activated.')
        staged.chmod(0o700)
        atomic_config({'version': 1, 'revision': revision}, staged / MARKER)
        staged.rename(target)


def free_port() -> int:
    for port in (9082, *range(9083, 9103)):
        with socket.socket() as listener:
            try:
                listener.bind(('127.0.0.1', port))
            except OSError:
                continue
            return port
    raise SetupError('No free local agent port was found between 9082 and 9102. Existing services were left running.')


def configure(target: Path, selected_network: str | None, *, public_routing=None) -> dict:
    from setup_support import resolve_payment_network
    path = target / CONFIG
    if path.exists() or path.is_symlink():
        custody.check_owned_path(path, owner=os.geteuid(), private=True)
        cfg = read_config(path)
        require_auth(cfg)
        resolve_payment_network(cfg)
        network(cfg)
        if selected_network and cfg.get('X402_NETWORK') != NETWORKS[selected_network][0]:
            raise SetupError('The saved payment network differs. Rerun without --network to resume it; no network was changed.')
        if cfg.get('MANGROVE_ACCESS_MODE') != 'x402':
            raise SetupError('The saved access mode is not x402. Existing configuration was preserved.')
        return cfg
    cfg = read_config(target / 'server/src/config/local-example-config.json')
    public = public_routing or {}
    # The example file's network is not a choice; the service environment
    # selects the default unless the human or protected routing names one.
    requested = NETWORKS[selected_network][0] if selected_network else public.get('X402_NETWORK')
    unchosen = {key: value for key, value in cfg.items() if key != 'X402_NETWORK'}
    chain, asset, _ = resolve_payment_network({**unchosen, **public}, requested)
    cfg.update(AUTH_ENABLED=True, API_KEYS=secrets.token_urlsafe(32), MANGROVE_API_KEY='',
               MANGROVE_ACCESS_MODE='x402', X402_NETWORK=chain, X402_USDC_CONTRACT=asset,
               X402_PAYER_WALLET='', LOCAL_AGENT_URL=f'http://127.0.0.1:{free_port()}')
    if public_routing:
        cfg.update(public_routing)
    atomic_config(cfg, path)
    return cfg


def installed_routing():
    """Public routing of the protected installation, which owns its environment and network."""
    from src.custody.agent_scope import INSTALL, installed_record
    if not (INSTALL / 'setup.json').exists():
        return None
    return installed_record()['routing']


def prepare(policy: Path, target: Path, selected_network: str | None, *, source=ROOT, home=None) -> Path:
    # All identity/service checks precede clone, config, dependency or wallet work.
    settings = checked_step('Protected policy and restricted-account verification', custody.inspect_policy, policy)
    checked_step('Custody socket connection and peer verification', custody.verify_socket, settings)
    home = home or Path(pwd.getpwuid(os.geteuid()).pw_dir)
    checked_step('Client home and installation-directory verification', destination, home, target)
    revision = checked_step('Reading the reviewed source checkout', source_revision, source)
    checked_step('Installing the exact published source commit', provision, source, target, revision)
    routing = checked_step('Reading the protected installation network', installed_routing)
    cfg = checked_step('Preparing private local configuration', configure, target, selected_network,
                       public_routing=routing)
    if routing is not None and cfg.get('X402_NETWORK') != routing.get('X402_NETWORK'):
        raise SetupError('Agent and protected custody networks differ; no wallet was selected')
    checked_step('Connecting local configuration to custody', custody.connect, policy, target / CONFIG)
    print(f'Custody connected. Payment network: {network(cfg)[2]}.', flush=True)
    print(f'Agent installation: {target}', flush=True)
    print(f'Local agent: {cfg["LOCAL_AGENT_URL"]}', flush=True)
    return target


def prepare_installed(policy: Path, template: Path, record: dict, *, owned, history: Path) -> Path:
    """Use the same client configuration/start path for a human-reviewed snapshot.

    The administrator owns this source and its version. Existing snapshots retain
    their path and durable state; updates use the protected historical manifest.
    This path never fetches a replacement revision or silently adopts a directory.
    """
    settings = custody.inspect_policy(policy)
    custody.verify_socket(settings)
    agent = pwd.getpwuid(os.geteuid())
    home = Path(agent.pw_dir)
    if agent.pw_name != record['agent_user'] or Path.home() != home:
        raise SetupError('Restricted login identity/home does not match custody installation.')
    check_home(home, owner=os.geteuid())
    owned(template, 0)
    helper_path = template / 'scripts/custody_upgrade.py'
    owned(helper_path, 0)
    spec = importlib.util.spec_from_file_location('payment_workspace_upgrade', helper_path)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    helper.revision(record['revision'])
    helper.manifest(template, verify=owned)
    workspace_name = record.get('workspace_name', 'MangroveAgent')
    if workspace_name not in {'MangroveAgent', 'MangroveAgent-mainnet', 'MangroveAgent-sepolia'}:
        raise SetupError('Invalid protected network workspace')
    target = home / workspace_name
    marker = target / '.custody-workspace.json'
    if target.exists() or target.is_symlink():
        owned(target, os.geteuid(), private=True)
        owned(marker, os.geteuid(), private=True)
        helper.update_workspace(target, template, history, record['revision'], marker, owned)
    else:
        # Activate a complete source snapshot atomically. Interrupted copies do
        # not leave a half-installed destination requiring another repair tool.
        with tempfile.TemporaryDirectory(prefix='.mangrove-setup-', dir=home) as temporary:
            staged = Path(temporary) / 'agent'
            shutil.copytree(template, staged, ignore=shutil.ignore_patterns(
                *helper.EXCLUDED, *helper.PRIVATE_CONFIGS, '*.pyc'))
            staged.chmod(0o700)
            atomic_config({'revision': record['revision']}, staged / marker.name)
            staged.rename(target)
    cfg = configure(target, None, public_routing=record['routing'])
    if cfg.get('X402_NETWORK') != record['routing'].get('X402_NETWORK'):
        raise SetupError('Agent and protected custody networks differ; no wallet was selected')
    custody.connect(policy, target / CONFIG)
    return target


def start(target: Path, *, interactive=False, python=None, quiet=False):
    """Single startup path; no inherited credentials or administrator environment."""
    agent = pwd.getpwuid(os.geteuid())
    interpreter = Path(python or sys.executable)
    env = {'HOME': agent.pw_dir, 'USER': agent.pw_name, 'LOGNAME': agent.pw_name,
           'SHELL': '/bin/zsh', 'PATH': str(interpreter.parent) + ':/usr/bin:/bin:/usr/sbin:/sbin',
           'TERM': os.environ.get('TERM', 'xterm-256color')}
    command = ['/bin/bash', str(target / 'scripts/setup.sh'), '--auth', 'x402', '--yes', '--no-mcp', '--skip-tour']
    if interactive:
        command.append('--wallet-setup')
    options = {'stdout': subprocess.PIPE, 'stderr': subprocess.STDOUT, 'text': True} if quiet else {}
    result = subprocess.run(command, cwd=target, env=env, check=False, **options)
    if result.returncode and quiet and result.stdout:
        print(result.stdout, file=sys.stderr, end='')
    return result.returncode


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--policy', type=Path, default=POLICY)
    parser.add_argument('--directory', type=Path, help='New directory directly inside the restricted account home')
    parser.add_argument('--network', choices=NETWORKS, help='Production and dev require mainnet; a local service may use testnet')
    parser.add_argument('--prepare-only', action='store_true', help='Start and verify the agent, then stop before interactive wallet onboarding')
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        parser.error('Python 3.11 or later is required.')
    if not args.prepare_only and not sys.stdin.isatty():
        parser.error('Run in an interactive terminal, or use --prepare-only (no wallet actions).')
    if any(os.environ.get(key) for key in ('MANGROVE_AGENT_HOME', 'BARE_PORT', 'BASE_URL', 'BARE_HOST')):
        parser.error('Run without plugin-home or server-address environment overrides; saved configuration selects the instance.')
    os.umask(0o077)
    home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    target = args.directory or home / 'mangrove-agent'
    try:
        prepare(args.policy, target, args.network, home=home)
        code = start(target, interactive=not args.prepare_only)
        if code:
            print('Setup did not finish. Rerun this launcher to resume; saved wallet operations are not repeated.', file=sys.stderr)
        else:
            print('Local setup checks passed. No paid call was made. Wallet backup, funding, and protected signing policy still determine payment readiness.')
        return code
    except SetupError as exc:
        # SetupError contains only messages authored here or in setup_support.
        print(f'Setup stopped: {exc}', file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError):
        print('Setup stopped. Use the protected policy\'s restricted account, a running custody service, and a published source checkout. '
              'No administrator access was requested. Existing wallet state was preserved.', file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
