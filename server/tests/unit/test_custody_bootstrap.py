"""Guided setup tests never elevate, open Terminal, install packages or use keys."""
import importlib.util
import io
import json
import os
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def guide(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location('guided_custody', ROOT / 'scripts/custody_bootstrap.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'ROOT', tmp_path / 'source')
    monkeypatch.setattr(module, 'INSTALL', tmp_path / 'installed')
    monkeypatch.setattr(module, 'POLICY', tmp_path / 'installed/policy.json')
    monkeypatch.setattr(module, 'RECORD', tmp_path / 'installed/setup.json')
    monkeypatch.setattr(module, 'TEMPLATE', tmp_path / 'installed/template')
    monkeypatch.setattr(module, 'run', Mock(side_effect=AssertionError('No real subprocess')))
    return module


def test_public_routing_excludes_secrets_wallets_budgets_and_batch(guide):
    cfg = {'API_KEYS': 'secret', 'MANGROVE_API_KEY': 'secret', 'X402_PAYER_WALLET': 'wallet',
           'X402_NETWORK': 'eip155:8453', 'X402_BATCH_ENABLED': True, 'X402_SPEND_CAP_USD': 999,
           'X402_MANGROVE_ENVIRONMENT': 'local', 'X402_MANGROVE_BASE_URL': 'http://127.0.0.1:5013/api/v1'}
    result = guide.routing(cfg)
    assert result == {'X402_NETWORK': 'eip155:84532', 'X402_BATCH_ENABLED': False,
                      'X402_USDC_CONTRACT': '0x036CbD53842c5426634e7929541eC2318f3dCF7e',
                      'X402_MANGROVE_ENVIRONMENT': 'local', 'X402_MANGROVE_BASE_URL': cfg['X402_MANGROVE_BASE_URL']}
    assert cfg['X402_BATCH_ENABLED'] is True


@pytest.mark.parametrize('url', ['https://user:password@host/api/v1', 'http://external.example/api/v1',
                                'https://host/api/v1?key=secret', 'https://host/\x1b[2J', 'https://host:bad/api/v1'])
def test_routing_refuses_credentials_unsafe_transport_and_controls(guide, url):
    with pytest.raises(ValueError):
        guide.routing({'X402_MANGROVE_BASE_URL': url})


@pytest.mark.parametrize('mode', ['api-key', 'oauth'])
def test_nonwallet_offer_never_prompts_or_launches(guide, monkeypatch, mode):
    monkeypatch.setattr(guide.sys, 'platform', 'darwin')
    monkeypatch.setattr(guide, 'module', lambda *a: SimpleNamespace(read_config=lambda _: {'MANGROVE_ACCESS_MODE': mode}))
    monkeypatch.setattr('builtins.input', Mock(side_effect=AssertionError('No prompts')))
    assert guide.offer() == 0
    guide.run.assert_not_called()


@pytest.mark.parametrize('answer,expected', [('n', 0), ('', 0), ('y', 20)])
def test_offer_only_opens_independent_terminal_after_consent(guide, monkeypatch, answer, expected):
    monkeypatch.setattr(guide.sys, 'platform', 'darwin')
    monkeypatch.setattr(guide, 'module', lambda *a: SimpleNamespace(read_config=lambda _: {'MANGROVE_ACCESS_MODE': 'x402'}))
    monkeypatch.setattr('builtins.input', lambda _: answer)
    guide.run.side_effect = None
    assert guide.offer() == expected
    if expected:
        guide.run.assert_called_once_with('/usr/bin/open', '-a', 'Terminal', guide.ROOT / 'scripts/custody-setup.command')
    else:
        guide.run.assert_not_called()


def test_custom_custody_is_never_replaced(guide, monkeypatch):
    monkeypatch.setattr(guide.sys, 'platform', 'darwin')
    monkeypatch.setattr(guide, 'module', lambda *a: SimpleNamespace(read_config=lambda _: {
        'MANGROVE_ACCESS_MODE': 'x402', 'CUSTODY_SOCKET': '/custom/service.sock'}))
    assert guide.offer() == 0
    guide.run.assert_not_called()


def test_restricted_account_connects_without_admin_or_terminal(guide, monkeypatch):
    guide.POLICY.parent.mkdir()
    guide.POLICY.write_text(json.dumps({'agent_uid': os.getuid()}))
    monkeypatch.setattr(guide, 'owned', lambda *a: None)
    monkeypatch.setattr(guide.sys, 'platform', 'darwin')
    connector = Mock()
    support = SimpleNamespace(read_config=lambda _: {'MANGROVE_ACCESS_MODE': 'x402'})
    monkeypatch.setattr(guide, 'module', lambda name, path: support if name == 'bootstrap_setup' else connector)
    assert guide.offer() == 0
    connector.connect.assert_called_once_with(guide.POLICY, guide.ROOT / 'server/src/config/local-config.json')
    guide.run.assert_not_called()


@pytest.mark.parametrize('name,kind', [('../escape', 'file'), ('/escape', 'file'), ('source/link', 'symlink'),
                                      ('source/link', 'hardlink'), ('agent-data/agent.db', 'file'),
                                      ('server/src/config/local-config.json', 'file'), ('.git/config', 'file')])
def test_archive_refuses_links_traversal_and_private_state_before_extracting(guide, tmp_path, name, kind):
    archive = tmp_path / 'source.tar'
    with tarfile.open(archive, 'w') as output:
        first = tarfile.TarInfo('would-have-been-written')
        first.size = 1
        output.addfile(first, io.BytesIO(b'x'))
        entry = tarfile.TarInfo(name)
        if kind in {'symlink', 'hardlink'}:
            entry.type = tarfile.SYMTYPE if kind == 'symlink' else tarfile.LNKTYPE
            entry.linkname = '/outside'
        output.addfile(entry)
    destination = tmp_path / 'unpacked'
    destination.mkdir()
    with pytest.raises(ValueError, match='unsafe path'):
        guide.extract_source(archive, destination)
    assert list(destination.iterdir()) == []


def test_regular_source_archive_extracts(guide, tmp_path):
    archive = tmp_path / 'source.tar'
    with tarfile.open(archive, 'w') as output:
        entry = tarfile.TarInfo('scripts/setup.sh')
        entry.size = 5
        output.addfile(entry, io.BytesIO(b'hello'))
    guide.extract_source(archive, tmp_path / 'unpacked')
    assert (tmp_path / 'unpacked/scripts/setup.sh').read_text() == 'hello'


@pytest.mark.parametrize('root,tty', [(False, True), (True, False)])
def test_provision_requires_separate_interactive_admin_before_any_mutation(guide, monkeypatch, root, tty):
    monkeypatch.setattr(guide.sys, 'platform', 'darwin')
    monkeypatch.setattr(guide.os, 'geteuid', lambda: 0 if root else 501)
    monkeypatch.setattr(guide.sys.stdin, 'isatty', lambda: tty)
    with pytest.raises(ValueError, match='independent human'):
        guide.provision(None, 'revision', {})
    guide.run.assert_not_called()


def test_existing_install_is_never_overwritten_or_account_password_reset(guide, monkeypatch):
    monkeypatch.setattr(guide.sys, 'platform', 'darwin')
    monkeypatch.setattr(guide.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(guide.sys.stdin, 'isatty', lambda: True)
    monkeypatch.setattr(guide, 'account', lambda _: SimpleNamespace(pw_uid=501, pw_name='human'))
    guide.INSTALL.mkdir()
    sentinel = guide.INSTALL / 'private-state'
    sentinel.write_text('preserve')
    with pytest.raises(ValueError, match='already exists'):
        guide.provision(None, 'revision', {})
    assert sentinel.read_text() == 'preserve'
    guide.run.assert_not_called()


def test_unmanaged_or_partial_install_cannot_be_reused(guide, monkeypatch):
    monkeypatch.setattr(guide, 'owned', lambda *a: None)
    guide.INSTALL.mkdir()
    guide.RECORD.write_text(json.dumps({'version': 99, 'agent_user': guide.AGENT}))
    with pytest.raises(ValueError, match='not provisioned'):
        guide.protected_record()


def test_reuse_revokes_admin_ticket_then_switches_via_su(guide, monkeypatch):
    monkeypatch.setattr(guide.sys, 'platform', 'darwin')
    monkeypatch.setattr(guide.os, 'geteuid', lambda: 501)
    monkeypatch.setattr(guide.sys.stdin, 'isatty', lambda: True)
    guide.INSTALL.mkdir()
    monkeypatch.setattr(guide, 'protected_record', lambda: {'agent_user': guide.AGENT})
    guide.run.side_effect = None
    execute = Mock(side_effect=RuntimeError('exec intercepted'))
    monkeypatch.setattr(guide.os, 'execv', execute)
    with pytest.raises(RuntimeError, match='exec intercepted'):
        guide.human()
    guide.run.assert_called_once_with('/usr/bin/sudo', '-k')
    args = execute.call_args.args
    assert args[0] == '/usr/bin/su' and args[1][:3] == ['su', '-', guide.AGENT]
    assert 'resume' in args[1][-1] and 'sudo' not in args[1][-1]


def test_fresh_provision_creates_account_and_reuses_existing_installer(guide, monkeypatch, tmp_path):
    monkeypatch.setattr(guide.sys, 'platform', 'darwin')
    monkeypatch.setattr(guide.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(guide.sys.stdin, 'isatty', lambda: True)
    monkeypatch.setenv('SUDO_USER', 'human')
    created = []
    agent = SimpleNamespace(pw_uid=502, pw_name=guide.AGENT, pw_dir='/Users/' + guide.AGENT, pw_shell='/bin/zsh')
    monkeypatch.setattr(guide, 'account', lambda name: (agent if created else None) if name == guide.AGENT
                        else SimpleNamespace(pw_uid=501, pw_name='human'))
    def extract(snapshot, destination):
        config = destination / 'server/src/config/local-example-config.json'
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({'AUTH_ENABLED': True}))
    monkeypatch.setattr(guide, 'extract_source', extract)
    def install(args):
        assert args.agent_user == guide.AGENT and args.protect_python_framework
        assert created == [guide.AGENT]
        guide.INSTALL.mkdir()
    installer = SimpleNamespace(runtime_plan=Mock(), install=Mock(side_effect=install))
    monkeypatch.setattr(guide, 'module', lambda *a: installer)
    def run(*args, **kwargs):
        assert args == ('/usr/sbin/sysadminctl', '-addUser', guide.AGENT, '-fullName', 'Mangrove Agent',
                        '-home', '/Users/' + guide.AGENT, '-shell', '/bin/zsh', '-password', '-')
        assert not guide.RECORD.exists()
        created.append(guide.AGENT)
    guide.run.side_effect = run
    guide.provision(tmp_path / 'snapshot', 'revision', {'X402_MANGROVE_ENVIRONMENT': 'local'})
    record = json.loads(guide.RECORD.read_text())
    assert record['revision'] == 'revision' and record['agent_user'] == guide.AGENT
    assert record['routing']['X402_BATCH_ENABLED'] is False
    assert guide.RECORD.stat().st_mode & 0o777 == 0o644
    assert (guide.TEMPLATE / 'server/src/config/local-example-config.json').exists()
    installer.install.assert_called_once()


def test_failed_install_never_writes_completion_record(guide, monkeypatch, tmp_path):
    monkeypatch.setattr(guide.sys, 'platform', 'darwin')
    monkeypatch.setattr(guide.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(guide.sys.stdin, 'isatty', lambda: True)
    monkeypatch.setenv('SUDO_USER', 'human')
    agent = SimpleNamespace(pw_uid=502, pw_name=guide.AGENT, pw_dir='/Users/' + guide.AGENT, pw_shell='/bin/zsh')
    monkeypatch.setattr(guide, 'account', lambda name: agent if name == guide.AGENT
                        else SimpleNamespace(pw_uid=501, pw_name='human'))
    def extract(snapshot, destination):
        config = destination / 'server/src/config/local-example-config.json'
        config.parent.mkdir(parents=True)
        config.write_text('{}')
    monkeypatch.setattr(guide, 'extract_source', extract)
    installer = SimpleNamespace(runtime_plan=Mock(), install=Mock(side_effect=ValueError('native install failed')))
    monkeypatch.setattr(guide, 'module', lambda *a: installer)
    with pytest.raises(ValueError, match='native install failed'):
        guide.provision(tmp_path / 'snapshot', 'revision', {})
    assert not guide.RECORD.exists()
    guide.run.assert_not_called()  # no password reset for the existing account


def test_resume_preserves_existing_config_and_uses_clean_restricted_environment(guide, monkeypatch, tmp_path):
    home = tmp_path / 'agent-home'
    workspace = home / 'MangroveAgent'
    workspace.mkdir(parents=True)
    marker = workspace / '.custody-workspace.json'
    marker.write_text(json.dumps({'revision': 'revision'}))
    config = workspace / 'server/src/config/local-config.json'
    config.parent.mkdir(parents=True)
    config.write_text('{"API_KEYS":"synthetic", "X402_SPEND_CAP_USD":1}')
    before = config.read_bytes()
    monkeypatch.setattr(guide, 'owned', lambda *a, **k: None)
    monkeypatch.setattr(guide, 'protected_record', lambda: {'agent_user': guide.AGENT, 'revision': 'revision'})
    monkeypatch.setattr(guide.pwd, 'getpwuid', lambda _: SimpleNamespace(pw_name=guide.AGENT, pw_dir=str(home), pw_uid=502))
    monkeypatch.setattr(Path, 'home', lambda: home)
    connector = Mock()
    connector.inspect_policy.return_value = {'agent_uid': 502}
    support = Mock(side_effect=AssertionError('No config read or overwrite'))
    monkeypatch.setattr(guide, 'module', lambda name, _: connector if name == 'bootstrap_connector' else support)
    monkeypatch.setattr(guide.os, 'chdir', lambda _: None)
    monkeypatch.setenv('SUDO_USER', 'human')
    monkeypatch.setenv('API_KEYS', 'must-not-inherit')
    execute = Mock(side_effect=RuntimeError('exec intercepted'))
    monkeypatch.setattr(guide.os, 'execve', execute)
    guide.run.side_effect = None
    with pytest.raises(RuntimeError, match='exec intercepted'):
        guide.resume()
    assert config.read_bytes() == before
    connector.verify_socket.assert_called_once()
    connector.connect.assert_called_once_with(guide.POLICY, config)
    args, kwargs = guide.run.call_args
    assert args[:2] == ('/bin/bash', workspace / 'scripts/setup.sh')
    assert 'SUDO_USER' not in kwargs['env'] and 'API_KEYS' not in kwargs['env']
    assert kwargs['env']['USER'] == guide.AGENT
    assert execute.call_args.args[:2] == ('/bin/zsh', ['zsh', '-l'])


def test_shell_handoff_exits_before_starting_agent_in_admin_checkout(tmp_path):
    """Use the actual shell entry point; all Python/OS work is intercepted."""
    import subprocess

    repo = tmp_path / 'checkout'
    scripts = repo / 'scripts'
    scripts.mkdir(parents=True)
    import shutil
    shutil.copy2(ROOT / 'scripts/setup.sh', scripts / 'setup.sh')
    binary = tmp_path / 'bin'
    binary.mkdir()
    events = tmp_path / 'events'
    # setup.sh asks the interpreter to validate inputs and configure; the fake
    # accepts those and returns the documented handoff status for the helper.
    python = binary / 'python3.13'
    python.write_text('#!/bin/bash\n'
                      'case "$*" in *custody_bootstrap.py*) echo handoff >> "$EVENTS"; exit 20;; esac\n'
                      'if [ \"$1\" = - ]; then cat >/dev/null; fi\nexit 0\n')
    python.chmod(0o755)
    # stdin must be a PTY to exercise the interactive branch, but no real helper
    # is run and no user credentials or system privileges are involved.
    import pty
    master, slave = pty.openpty()
    try:
        proc = subprocess.Popen(['bash', scripts / 'setup.sh', '--auth', 'x402', '--no-mcp'], cwd=repo,
                                env={**os.environ, 'PATH': str(binary) + ':/usr/bin:/bin', 'EVENTS': str(events)},
                                stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        stdout, stderr = proc.communicate(timeout=15)
        assert proc.returncode == 0, (stdout, stderr)
        assert events.read_text() == 'handoff\n'
        assert not (repo / '.venv').exists()
        assert not (repo / 'agent-data/.setup.lock').exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        os.close(master)
        os.close(slave)


def test_bad_package_checksum_never_runs_privileged_installer(guide, monkeypatch, tmp_path):
    monkeypatch.setattr(guide, 'PYTHON', tmp_path / 'missing-python')
    def download(*args, **kwargs):
        assert args[0] == '/usr/bin/curl'
        Path(args[-1]).write_bytes(b'wrong package')
    guide.run.side_effect = download
    with pytest.raises(ValueError, match='checksum mismatch'):
        guide.prepare_runtime(tmp_path)
    guide.run.assert_called_once()


def test_existing_runtime_is_protected_before_root_python_can_run(guide, monkeypatch, tmp_path):
    python = tmp_path / 'python'
    python.touch()
    monkeypatch.setattr(guide, 'PYTHON', python)
    runtime = tmp_path / 'runtime'
    parent = tmp_path / 'versions'
    installer = SimpleNamespace(FRAMEWORK=parent, runtime_plan=Mock(return_value=(python, runtime, True)))
    monkeypatch.setattr(guide, 'module', lambda *a: installer)
    guide.run.side_effect = None
    guide.prepare_runtime(tmp_path)
    assert [call.args for call in guide.run.call_args_list] == [
        ('/usr/bin/sudo', '/usr/sbin/chown', '-hRP', 'root:wheel', runtime),
        ('/usr/bin/sudo', '/bin/chmod', '-R', '-P', 'go-w', runtime),
        ('/usr/bin/sudo', '/bin/chmod', 'go-w', parent),
    ]
    assert installer.runtime_plan.call_args.args == (python,)
    assert not installer.runtime_plan.call_args.kwargs


@pytest.mark.parametrize('choice', ['', 'LOCAL'])
def test_human_can_select_local_backend_without_config_editing(guide, monkeypatch, choice):
    monkeypatch.setattr('builtins.input', lambda _: choice)
    cfg = {'X402_MANGROVE_ENVIRONMENT': 'dev'}
    result = guide.choose_routing(cfg)
    assert result['X402_NETWORK'] == 'eip155:84532'
    assert result['X402_BATCH_ENABLED'] is False
    if choice:
        assert result['X402_MANGROVE_BASE_URL'] == 'http://127.0.0.1:5013/api/v1'
        assert result['X402_MANGROVE_ENVIRONMENT'] == 'local'
    else:
        assert result['X402_MANGROVE_ENVIRONMENT'] == 'dev'
    assert cfg == {'X402_MANGROVE_ENVIRONMENT': 'dev'}


def test_unrecognized_connection_choice_fails_before_installation(guide, monkeypatch):
    monkeypatch.setattr('builtins.input', lambda _: 'unrecognized')
    with pytest.raises(ValueError, match='no installation'):
        guide.choose_routing({})
    guide.run.assert_not_called()
