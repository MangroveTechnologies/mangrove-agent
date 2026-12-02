"""One-entry-point macOS custody setup. Privilege belongs to the human Terminal.

The offer path never elevates. The human window reviews a clean committed source
snapshot, installs a pinned runtime and invokes the existing protected installer.
Only public routing crosses into a fresh restricted workspace. Wallet operations
and spending-policy changes are deliberately absent.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import pwd
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALL = Path('/Library/MangroveCustody')
POLICY = INSTALL / 'configuration/policy.json'
RECORD = INSTALL / 'setup.json'
TEMPLATE = INSTALL / 'client-template'
AGENT = 'mangrove-agent'
PYTHON = Path('/Library/Frameworks/Python.framework/Versions/3.13/bin/python3.13')
PACKAGE_URL = 'https://www.python.org/ftp/python/3.13.17/python-3.13.17-macos11.pkg'
PACKAGE_SHA256 = '3053592af66128269efab37fe7851a4894920b27c442aeec99ce4d34d17c07e3'
PUBLIC_KEYS = ('X402_MANGROVE_ENVIRONMENT', 'X402_MANGROVE_BASE_URL', 'X402_MANGROVE_KB_BASE_URL')


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def run(*args, **kwargs):
    return subprocess.run([str(a) for a in args], check=True, **kwargs)


def account(name):
    try:
        return pwd.getpwnam(name)
    except KeyError:
        return None


def owned(path, owner, *, private=False):
    sys.path.insert(0, str(ROOT / 'server'))
    from src.custody.transport import check_owned_path
    check_owned_path(path, owner=owner, private=private)


def routing(cfg):
    """Fresh setup is testnet-only; never copy credentials, payer or budgets."""
    from urllib.parse import urlsplit
    result = {k: cfg[k] for k in PUBLIC_KEYS if cfg.get(k)}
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
    result.update(X402_NETWORK='eip155:84532', X402_USDC_CONTRACT='0x036CbD53842c5426634e7929541eC2318f3dCF7e',
                  X402_BATCH_ENABLED=False)
    return result


def offer():
    """Return 20 when setup handed off; never run sudo or wallet operations."""
    if sys.platform != 'darwin':
        return 0
    support = module('bootstrap_setup', ROOT / 'scripts/setup_support.py')
    cfg = support.read_config(ROOT / 'server/src/config/local-config.json')
    if cfg.get('MANGROVE_ACCESS_MODE') != 'x402':
        return 0
    if POLICY.exists():
        owned(POLICY, 0)
        settings = json.loads(POLICY.read_text())
        if settings.get('agent_uid') == os.getuid():
            connector = module('bootstrap_connector', ROOT / 'scripts/connect-custody.py')
            connector.connect(POLICY, ROOT / 'server/src/config/local-config.json')
            return 0
    if cfg.get('CUSTODY_SOCKET'):
        # Do not silently switch a custom installation to the default service.
        return 0
    print('\nProtected wallet setup needs a separate human administrator window.')
    print('It will prepare the accounts, protected runtime and restricted workspace.')
    print('Your existing wallet, credentials and payment records will stay here.')
    if input('Open the guided setup in macOS Terminal? [y/N] ').strip().lower() != 'y':
        return 0
    run('/usr/bin/open', '-a', 'Terminal', ROOT / 'scripts/custody-setup.command')
    print('Continue in the separate Terminal window. This setup has handed off without elevating.')
    return 20


def clean_revision():
    revision = run('/usr/bin/git', '-C', ROOT, 'rev-parse', 'HEAD', capture_output=True, text=True).stdout.strip()
    run('/usr/bin/git', '-C', ROOT, 'diff', '--exit-code', 'HEAD', '--', stdout=subprocess.DEVNULL)
    # New implementation files must also belong to that reviewed snapshot.
    for path in ('scripts/custody_bootstrap.py', 'scripts/custody-setup.command'):
        run('/usr/bin/git', '-C', ROOT, 'cat-file', '-e', revision + ':' + path)
    return revision


def choose_routing(cfg):
    public = routing(cfg)
    environment = public.get('X402_MANGROVE_ENVIRONMENT', 'prod')
    destination = public.get('X402_MANGROVE_BASE_URL') or environment + ' service default'
    print('Current MangroveAI connection:', destination)
    choice = input('Keep this connection [Enter], or type LOCAL to use localhost:5013: ').strip()
    if choice == 'LOCAL':
        public.update(X402_MANGROVE_ENVIRONMENT='local', X402_MANGROVE_BASE_URL='http://127.0.0.1:5013/api/v1')
    elif choice:
        raise ValueError('Connection choice was not recognized; no installation was started.')
    return public


def protected_record():
    for path in (INSTALL, RECORD, POLICY, TEMPLATE):
        owned(path, 0)
    record = json.loads(RECORD.read_text())
    if record.get('version') != 1 or record.get('agent_user') != AGENT:
        raise ValueError('This installation was not provisioned by this guided setup; administrator inspection is required.')
    return record



def prepare_runtime(temporary):
    """Verify a pinned package before sudo; protect the runtime before root Python."""
    if not PYTHON.exists():
        package = temporary / 'python.pkg'
        run('/usr/bin/curl', '--fail', '--location', '--proto', '=https', '--proto-redir', '=https',
            '--tlsv1.2', '--max-time', '300', PACKAGE_URL, '--output', package)
        with package.open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != PACKAGE_SHA256:
                raise ValueError('Python package checksum mismatch; nothing was installed.')
        run('/usr/sbin/pkgutil', '--check-signature', package)
        run('/usr/bin/sudo', '/usr/sbin/installer', '-pkg', package, '-target', '/')
    installer = module('bootstrap_installer', ROOT / 'scripts/setup-custody-macos.py')
    _python, runtime, protect = installer.runtime_plan(PYTHON, protect=True)
    if protect:
        run('/usr/bin/sudo', '/usr/sbin/chown', '-hRP', 'root:wheel', runtime)
        run('/usr/bin/sudo', '/bin/chmod', '-R', '-P', 'go-w', runtime)
        run('/usr/bin/sudo', '/bin/chmod', 'go-w', installer.FRAMEWORK)
    installer.runtime_plan(PYTHON)


def human():
    if sys.platform != 'darwin' or os.geteuid() == 0 or not sys.stdin.isatty():
        raise ValueError('Open guided setup in the independent human macOS Terminal, without sudo.')
    print('HUMAN ADMINISTRATOR SETUP')
    print('Continue only in your independent Terminal, never an AI-controlled/integrated terminal.')
    print('Installation does not restrict an already-open desktop coding client.')
    if INSTALL.exists() or INSTALL.is_symlink():
        record = protected_record()
        print('Reusing the protected installation. Wallets, policy and usage are unchanged.')
    else:
        revision = clean_revision()
        support = module('bootstrap_setup', ROOT / 'scripts/setup_support.py')
        public = choose_routing(support.read_config(ROOT / 'server/src/config/local-config.json'))
        print('Reviewed source revision:', revision)
        print('Fresh restricted workspace: Base Sepolia; batch payments disabled.')
        print('MangroveAI connection:', public.get('X402_MANGROVE_BASE_URL') or
              public.get('X402_MANGROVE_ENVIRONMENT', 'prod') + ' service default')
        print('This creates a standard agent login and a non-login custody account, and protects Python 3.13.')
        print('Existing wallets and credentials are not copied; no spending is authorized.')
        if input('Type INSTALL to authorize this installation: ').strip() != 'INSTALL':
            return
        with tempfile.TemporaryDirectory(prefix='mangrove-custody-') as temporary:
            temporary = Path(temporary)
            snapshot = temporary / 'source.tar'
            run('/usr/bin/git', '-C', ROOT, 'archive', '--format=tar', '--output', snapshot, revision)
            # Public settings are arguments, never credentials or private policy.
            prepare_runtime(temporary)
            run('/usr/bin/sudo', PYTHON, '-I', ROOT / 'scripts/custody_bootstrap.py', 'provision',
                '--snapshot', snapshot, '--revision', revision, '--routing', json.dumps(public))
        record = protected_record()
    # Never launch a coding client through sudo or leave a cached sudo ticket in
    # the terminal handed to the restricted login. su independently authenticates.
    run('/usr/bin/sudo', '-k')
    print('Enter the restricted account password next. Setup continues under that account.')
    launcher = TEMPLATE / 'scripts/custody_bootstrap.py'
    os.execv('/usr/bin/su', ['su', '-', record['agent_user'], '-c',
                           shlex.join([str(PYTHON), '-I', str(launcher), 'resume'])])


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


def provision(snapshot, revision, public):
    if sys.platform != 'darwin' or os.geteuid() != 0 or not sys.stdin.isatty():
        raise ValueError('Provisioning requires the independent human administrator terminal.')
    operator = account(os.environ.get('SUDO_USER', ''))
    if not operator or operator.pw_uid <= 0 or operator.pw_name in {AGENT, '_mangrove_custody'}:
        raise ValueError('A separate human administrator must authorize installation.')
    if INSTALL.exists() or INSTALL.is_symlink():
        raise ValueError('Installation already exists; private state was preserved. Inspect before repair.')
    public = routing(public)
    with tempfile.TemporaryDirectory(prefix='mangrove-reviewed-') as temporary:
        source = Path(temporary)
        extract_source(snapshot, source)
        installer = module('bootstrap_installer', source / 'scripts/setup-custody-macos.py')
        # Check runtime before account creation. Protection remains explicit.
        installer.runtime_plan(PYTHON, protect=True)
        if account(AGENT) is None:
            print('Choose a password for the new restricted agent account at the hidden system prompt.', flush=True)
            run('/usr/sbin/sysadminctl', '-addUser', AGENT, '-fullName', 'Mangrove Agent',
                '-home', '/Users/' + AGENT, '-shell', '/bin/zsh', '-password', '-')
        agent = account(AGENT)
        if agent is None or agent.pw_uid <= 0 or agent.pw_dir != '/Users/' + AGENT or agent.pw_shell != '/bin/zsh':
            raise ValueError('Restricted account does not match the expected login; no account was changed or reused silently.')
        args = argparse.Namespace(agent_user=AGENT, custody_user='_mangrove_custody',
                                  python=str(PYTHON), protect_python_framework=True)
        # Seed only the fresh protected application's public destination/network.
        # Existing policy, private state and approvals are never modified.
        example = source / 'server/src/config/local-example-config.json'
        cfg = json.loads(example.read_text())
        cfg.update(public)
        example.write_text(json.dumps(cfg, indent=2) + '\n')
        installer.install(args)
        shutil.copytree(source, TEMPLATE)
        for path in [TEMPLATE, *TEMPLATE.rglob('*')]:
            path.chmod(0o755 if path.is_dir() or path.stat().st_mode & 0o111 else 0o644)
        record = {'version': 1, 'agent_user': AGENT, 'revision': revision, 'routing': public}
        # Written last: interrupted installs never masquerade as complete.
        with RECORD.open('x') as stream:
            json.dump(record, stream)
        RECORD.chmod(0o644)


def resume():
    record = protected_record()
    connector = module('bootstrap_connector', TEMPLATE / 'scripts/connect-custody.py')
    settings = connector.inspect_policy(POLICY)
    connector.verify_socket(settings)
    agent = pwd.getpwuid(os.geteuid())
    if agent.pw_name != record['agent_user'] or Path.home() != Path(agent.pw_dir):
        raise ValueError('Restricted login identity/home does not match custody installation.')
    workspace = Path(agent.pw_dir) / 'MangroveAgent'
    marker = workspace / '.custody-workspace.json'
    if workspace.exists() or workspace.is_symlink():
        owned(workspace, agent.pw_uid, private=True)
        owned(marker, agent.pw_uid, private=True)
        if json.loads(marker.read_text()) != {'revision': record['revision']}:
            raise ValueError('Workspace source differs; stop for an explicit upgrade. Existing data was preserved.')
    else:
        os.umask(0o077)
        shutil.copytree(TEMPLATE, workspace)
        workspace.chmod(0o700)
        marker.write_text(json.dumps({'revision': record['revision']}))
    support = module('bootstrap_setup', workspace / 'scripts/setup_support.py')
    config = workspace / 'server/src/config/local-config.json'
    if not config.exists():
        # A separate port avoids interfering with the administrator's old agent.
        run(PYTHON, '-I', workspace / 'scripts/setup_support.py', 'configure', '--auth', 'x402',
            '--yes', '--url', 'http://127.0.0.1:9083')
        cfg = support.read_config(config)
        cfg.update(record['routing'])
        support.atomic_config(cfg, config)
    connector.connect(POLICY, config)
    print('Restricted workspace:', workspace)
    print('Run coding clients from this account. Existing desktop clients retain their original privileges.')
    os.chdir(workspace)
    env = {'HOME': agent.pw_dir, 'USER': agent.pw_name, 'LOGNAME': agent.pw_name, 'SHELL': '/bin/zsh',
           'PATH': str(PYTHON.parent) + ':/usr/bin:/bin:/usr/sbin:/sbin', 'TERM': os.environ.get('TERM', 'xterm-256color')}
    # No privileged or inherited credential environment reaches the agent.
    run('/bin/bash', workspace / 'scripts/setup.sh', '--auth', 'x402', '--no-mcp', '--skip-tour', env=env)
    print('Setup finished. This shell remains the restricted agent account.')
    print('Start your coding client here using its own sign-in.')
    os.execve('/bin/zsh', ['zsh', '-l'], env)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['offer', 'human', 'provision', 'resume'])
    parser.add_argument('--snapshot', type=Path)
    parser.add_argument('--revision')
    parser.add_argument('--routing')
    args = parser.parse_args()
    try:
        if args.action == 'offer':
            return offer()
        if args.action == 'human':
            human()
        elif args.action == 'provision':
            provision(args.snapshot, args.revision, json.loads(args.routing))
        else:
            resume()
    except (ValueError, OSError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        # Public fixed diagnostics only; subprocesses never carry wallet secrets.
        print('Guided custody setup stopped:', str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
