"""Set up the restricted payment agent and open its wallet wizard without elevation.

Run from a reviewed, published Git checkout as the installed custody policy's
agent user. A fresh installation defaults to Base Sepolia; --network mainnet
explicitly selects real USDC. No wallet or payment is automatic.
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import pwd
import secrets
import socket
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

REPOSITORY = 'https://github.com/MangroveTechnologies/mangrove-agent.git'
POLICY = Path('/Library/MangroveCustody/configuration/policy.json')
MARKER = '.payment-setup.json'
CONFIG = Path('server/src/config/local-config.json')
NETWORKS = {
    'testnet': ('eip155:84532', '0x036CbD53842c5426634e7929541eC2318f3dCF7e'),
    'mainnet': ('eip155:8453', '0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913'),
}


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
    custody.check_owned_path(home, owner=os.geteuid())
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


def configure(target: Path, selected_network: str | None) -> dict:
    path = target / CONFIG
    if path.exists() or path.is_symlink():
        custody.check_owned_path(path, owner=os.geteuid(), private=True)
        cfg = read_config(path)
        require_auth(cfg)
        network(cfg)
        if selected_network and cfg.get('X402_NETWORK') != NETWORKS[selected_network][0]:
            raise SetupError('The saved payment network differs. Rerun without --network to resume it; no network was changed.')
        if cfg.get('MANGROVE_ACCESS_MODE') != 'x402':
            raise SetupError('The saved access mode is not x402. Existing configuration was preserved.')
        return cfg
    cfg = read_config(target / 'server/src/config/local-example-config.json')
    chain, asset = NETWORKS[selected_network or 'testnet']
    cfg.update(AUTH_ENABLED=True, API_KEYS=secrets.token_urlsafe(32), MANGROVE_API_KEY='',
               MANGROVE_ACCESS_MODE='x402', X402_NETWORK=chain, X402_USDC_CONTRACT=asset,
               X402_PAYER_WALLET='', LOCAL_AGENT_URL=f'http://127.0.0.1:{free_port()}')
    atomic_config(cfg, path)
    return cfg


def prepare(policy: Path, target: Path, selected_network: str | None, *, source=ROOT, home=None) -> Path:
    # All identity/service checks precede clone, config, dependency or wallet work.
    settings = custody.inspect_policy(policy)
    custody.verify_socket(settings)
    home = home or Path(pwd.getpwuid(os.geteuid()).pw_dir)
    destination(home, target)
    revision = source_revision(source)
    provision(source, target, revision)
    cfg = configure(target, selected_network)
    custody.connect(policy, target / CONFIG)
    print(f'Custody connected. Payment network: {network(cfg)[2]}.', flush=True)
    print(f'Agent installation: {target}', flush=True)
    print(f'Local agent: {cfg["LOCAL_AGENT_URL"]}', flush=True)
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--policy', type=Path, default=POLICY)
    parser.add_argument('--directory', type=Path, help='New directory directly inside the restricted account home')
    parser.add_argument('--network', choices=NETWORKS, help='Fresh installations default to testnet; reruns preserve the saved network')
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
        command = ['/bin/bash', str(target / 'scripts/setup.sh'), '--auth', 'x402', '--yes', '--no-mcp', '--skip-tour']
        if not args.prepare_only:
            command.append('--wallet-setup')
        result = subprocess.run(command, cwd=target, check=False)
        if result.returncode:
            print('Setup did not finish. Rerun this launcher to resume; saved wallet operations are not repeated.', file=sys.stderr)
        else:
            print('Local setup checks passed. No paid call was made. Wallet backup, funding, and protected signing policy still determine payment readiness.')
        return result.returncode
    except SetupError as exc:
        # SetupError contains only messages authored here or in setup_support.
        print(f'Setup stopped: {exc}', file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError):
        print('Setup stopped. Use the protected policy\'s restricted account, a running custody service, and a published source checkout. '
              'No administrator access was requested. Existing wallet state was preserved.', file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
