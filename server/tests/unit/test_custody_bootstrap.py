"""Guided setup tests never elevate, open Terminal, install packages or use keys."""
import hashlib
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
    monkeypatch.setattr(module, 'CUSTODY_PLIST', tmp_path / 'custody.plist')
    monkeypatch.setattr(module, 'INSTALL_LOG_DIR', tmp_path)
    monkeypatch.setattr(module, 'POLICY', tmp_path / 'installed/policy.json')
    monkeypatch.setattr(module, 'RECORD', tmp_path / 'installed/setup.json')
    monkeypatch.setattr(module, 'TEMPLATE', tmp_path / 'installed/template')
    monkeypatch.setattr(module, 'run', Mock(side_effect=AssertionError('No real subprocess')))
    monkeypatch.setattr(module.secrets, 'token_hex', lambda count: '01'*count)
    monkeypatch.setattr(module.signal, 'signal', Mock())
    return module


def test_guided_build_enables_human_prerequisite_approval(guide, monkeypatch, tmp_path):
    release = SimpleNamespace(build_archive=Mock())
    monkeypatch.setattr(guide, 'module', lambda name, path: release)
    output = tmp_path / 'source.tar'
    guide.build_release_archive('a' * 40, output)
    release.build_archive.assert_called_once_with(guide.ROOT, 'a' * 40, output, install_tools=True)


def test_public_routing_excludes_secrets_wallets_budgets_and_batch(guide):
    cfg = {'API_KEYS': 'secret', 'MANGROVE_API_KEY': 'secret', 'X402_PAYER_WALLET': 'wallet',
           'X402_NETWORK': 'eip155:8453', 'X402_BATCH_ENABLED': True, 'X402_SPEND_CAP_USD': 999,
           'X402_MANGROVE_ENVIRONMENT': 'local', 'X402_MANGROVE_BASE_URL': 'http://127.0.0.1:5013/api/v1'}
    result = guide.routing(cfg)
    assert result == {'X402_NETWORK': 'eip155:8453', 'X402_BATCH_ENABLED': False,
                      'X402_USDC_CONTRACT': '0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913',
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


@pytest.mark.parametrize('answer,expected', [('n', 0), ('', 0), ('y', 20), ('yes', 20)])
def test_offer_only_opens_independent_terminal_after_consent(guide, monkeypatch, answer, expected):
    monkeypatch.setattr(guide.sys, 'platform', 'darwin')
    monkeypatch.setattr(guide, 'module', lambda *a: SimpleNamespace(read_config=lambda _: {'MANGROVE_ACCESS_MODE': 'x402'}))
    monkeypatch.setattr('builtins.input', lambda _: answer)
    guide.run.side_effect = None
    waiting = Mock()
    monkeypatch.setattr(guide, 'wait_for_installation', waiting)
    assert guide.offer() == expected
    assert waiting.call_count == bool(expected)
    if expected:
        assert guide.run.call_args.args[:4] == ('/usr/bin/git', '-C', guide.ROOT, 'rev-parse')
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
    monkeypatch.setattr(guide, 'protected_record', lambda **kw: {'agent_user': guide.AGENT})
    monkeypatch.setattr(guide, 'review_code_update', lambda record: record)
    monkeypatch.setattr(guide, 'review_network_update', lambda record: record)
    monkeypatch.setattr(guide, 'launch_human_approval', Mock())
    guide.run.side_effect = None
    guide.human()
    assert guide.run.call_args_list[0].args == ('/usr/bin/sudo', '-k')
    args = guide.run.call_args_list[1].args
    assert args[:4] == ('/usr/bin/su', '-', guide.AGENT, '-c')
    assert 'resume' in args[-1] and 'sudo' not in args[-1]
    guide.launch_human_approval.assert_called_once()



@pytest.mark.parametrize('protect_python_framework', [False, True])
def test_fresh_provision_creates_account_and_reuses_existing_installer(guide, monkeypatch, tmp_path, capsys, protect_python_framework):
    monkeypatch.setattr(guide, 'ensure_agent_home', Mock())
    monkeypatch.setattr(guide.sys, 'platform', 'darwin')
    monkeypatch.setattr(guide.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(guide.sys.stdin, 'isatty', lambda: True)
    monkeypatch.setenv('SUDO_USER', 'human')
    created = []
    agent = SimpleNamespace(pw_uid=502, pw_name=guide.AGENT, pw_dir='/Users/' + guide.AGENT, pw_shell='/bin/zsh')
    monkeypatch.setattr(guide, 'account', lambda name: (agent if created else None) if name == guide.AGENT
                        else SimpleNamespace(pw_uid=501, pw_name='human'))
    def extract(snapshot, destination):
        from tests.unit.test_wallet_release import complete_source
        complete_source(destination)
        config = destination / 'server/src/config/local-example-config.json'
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({'AUTH_ENABLED': True}))
    monkeypatch.setattr(guide, 'extract_source', extract)
    def install(args):
        assert args.agent_user == guide.AGENT
        assert args.protect_python_framework is protect_python_framework
        assert args.human_user == 'human' and args.source_revision == 'revision'
        assert created == [guide.AGENT]
        guide.INSTALL.mkdir()
    installer = SimpleNamespace(runtime_plan=Mock(), install=Mock(side_effect=install))
    from tests.unit.test_wallet_release import load_release
    monkeypatch.setattr(guide, 'module', lambda name, path: load_release() if name == 'wallet_release' else installer)
    def run(*args, **kwargs):
        prompts = capsys.readouterr().out
        assert 'Choose a NEW password' in prompts
        assert 'Account: mangrove-agent' in prompts
        assert 'Typing stays hidden' in prompts
        assert not kwargs  # Native password entry stays on the human TTY.
        assert args == ('/usr/sbin/sysadminctl', '-addUser', guide.AGENT, '-fullName', 'Mangrove Agent',
                        '-home', '/Users/' + guide.AGENT, '-shell', '/bin/zsh', '-password', '-')
        assert not guide.RECORD.exists()
        created.append(guide.AGENT)
    guide.run.side_effect = run
    snapshot = tmp_path / 'snapshot'
    snapshot.write_bytes(b'approved')
    monkeypatch.setattr(guide, 'owned', lambda *a, **kw: None)
    guide.provision(snapshot, 'revision', {'X402_MANGROVE_ENVIRONMENT': 'local'}, hashlib.sha256(b'approved').hexdigest(),
                    **({'protect_python_framework': True} if protect_python_framework else {}))
    installer.runtime_plan.assert_called_once_with(guide.PYTHON, protect=protect_python_framework)
    record = json.loads(guide.RECORD.read_text())
    assert record['revision'] == 'revision' and record['agent_user'] == guide.AGENT
    assert record['routing']['X402_BATCH_ENABLED'] is False
    assert guide.RECORD.stat().st_mode & 0o777 == 0o644
    assert (guide.TEMPLATE / 'server/src/config/local-example-config.json').exists()
    installer.install.assert_called_once()


def test_failed_install_never_writes_completion_record(guide, monkeypatch, tmp_path):
    monkeypatch.setattr(guide, 'ensure_agent_home', Mock())
    monkeypatch.setattr(guide.sys, 'platform', 'darwin')
    monkeypatch.setattr(guide.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(guide.sys.stdin, 'isatty', lambda: True)
    monkeypatch.setenv('SUDO_USER', 'human')
    agent = SimpleNamespace(pw_uid=502, pw_name=guide.AGENT, pw_dir='/Users/' + guide.AGENT, pw_shell='/bin/zsh')
    monkeypatch.setattr(guide, 'account', lambda name: agent if name == guide.AGENT
                        else SimpleNamespace(pw_uid=501, pw_name='human'))
    def extract(snapshot, destination):
        from tests.unit.test_wallet_release import complete_source
        complete_source(destination)
        config = destination / 'server/src/config/local-example-config.json'
        config.parent.mkdir(parents=True)
        config.write_text('{}')
    monkeypatch.setattr(guide, 'extract_source', extract)
    installer = SimpleNamespace(runtime_plan=Mock(), install=Mock(side_effect=ValueError('native install failed')))
    from tests.unit.test_wallet_release import load_release
    monkeypatch.setattr(guide, 'module', lambda name, path: load_release() if name == 'wallet_release' else installer)
    snapshot = tmp_path / 'snapshot'
    snapshot.write_bytes(b'approved')
    monkeypatch.setattr(guide, 'owned', lambda *a, **kw: None)
    with pytest.raises(ValueError, match='installation did not complete'):
        guide.provision(snapshot, 'revision', {}, hashlib.sha256(b'approved').hexdigest())
    assert 'native install failed' in next(tmp_path.glob('mangrove-custody-install-*.log')).read_text()
    assert not guide.RECORD.exists()
    guide.run.assert_not_called()  # no password reset for the existing account


@pytest.mark.parametrize('startup_failure', [False, True])
def test_resume_delegates_to_single_restricted_launcher(guide, monkeypatch, tmp_path, startup_failure):
    record = {'agent_user': guide.AGENT, 'revision': 'revision'}
    monkeypatch.setattr(guide, 'protected_record', lambda: record)
    launcher = Mock()
    workspace = tmp_path / 'existing-workspace'
    (workspace / 'server/src/config').mkdir(parents=True)
    (workspace / 'server/src/config/local-config.json').write_text(json.dumps({'LOCAL_AGENT_URL': 'http://127.0.0.1:9082'}))
    launcher.prepare_installed.return_value = workspace
    launcher.start.return_value = 1 if startup_failure else 0
    from contextlib import nullcontext
    lifecycle = Mock()
    lifecycle.coordinate.side_effect = lambda *args: nullcontext()
    load = Mock(side_effect=[launcher, lifecycle])
    monkeypatch.setattr(guide, 'module', load)
    if startup_failure:
        with pytest.raises(ValueError, match='startup failed'):
            guide.resume()
    else:
        guide.resume()
    assert load.call_count == 2
    lifecycle.coordinate.assert_called_once_with(guide.AGENT_HOME, guide.AGENT_HOME / 'MangroveAgent')
    launcher.prepare_installed.assert_called_once_with(guide.POLICY, guide.TEMPLATE, record,
        owned=guide.owned, history=guide.INSTALL / 'source-history')
    launcher.start.assert_called_once_with(workspace, python=guide.PYTHON, quiet=True)
    guide.run.assert_not_called()


@pytest.mark.parametrize('handoff_status,expected', [(20, 0), (1, 1), (130, 130)])
def test_shell_handoff_exits_before_starting_agent_in_admin_checkout(tmp_path, handoff_status, expected):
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
                      f'case "$*" in *custody_bootstrap.py*) echo handoff >> "$EVENTS"; exit {handoff_status};; esac\n'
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
        assert proc.returncode == expected, (stdout, stderr)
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


def test_existing_runtime_is_never_mutated_or_loaded_before_consent(guide, monkeypatch, tmp_path):
    python = tmp_path / 'python'
    python.touch()
    monkeypatch.setattr(guide, 'PYTHON', python)
    monkeypatch.setattr(guide, 'module', Mock(side_effect=AssertionError('No mutable checkout imports')))
    assert guide.prepare_runtime(tmp_path) is None
    guide.run.assert_not_called()



@pytest.mark.parametrize('cfg,environment', [({}, 'prod'), ({'X402_MANGROVE_ENVIRONMENT': 'dev'}, 'dev'),
    ({'X402_MANGROVE_ENVIRONMENT': 'local', 'X402_MANGROVE_BASE_URL': 'http://127.0.0.1:5013/api/v1'}, 'local')])
def test_connection_defaults_to_production_without_prompt_and_preserves_explicit_override(guide, monkeypatch, cfg, environment):
    monkeypatch.setattr('builtins.input', Mock(side_effect=AssertionError('No environment prompt')))
    before = dict(cfg)
    result = guide.choose_routing(cfg)
    assert result['X402_MANGROVE_ENVIRONMENT'] == environment
    assert result['X402_NETWORK'] == ('eip155:84532' if environment == 'local' else 'eip155:8453')
    assert cfg == before
    guide.run.assert_not_called()


def test_custom_socket_precedes_matching_default_installation(guide, monkeypatch):
    monkeypatch.setattr(guide.sys, 'platform', 'darwin')
    guide.POLICY.parent.mkdir()
    guide.POLICY.write_text(json.dumps({'agent_uid': os.getuid()}))
    monkeypatch.setattr(guide, 'owned', Mock(side_effect=AssertionError('Default policy must not be used')))
    monkeypatch.setattr(guide, 'module', lambda *a: SimpleNamespace(read_config=lambda _: {
        'MANGROVE_ACCESS_MODE': 'x402', 'CUSTODY_SOCKET': '/custom/service.sock'}))
    assert guide.offer() == 0
    guide.run.assert_not_called()


def test_privileged_entry_is_literal_system_shell_not_checkout_code(guide, monkeypatch, tmp_path):
    monkeypatch.setattr(guide.pwd, 'getpwuid', lambda _: SimpleNamespace(pw_name='human'))
    guide.run.side_effect = None
    guide.stage_and_provision(tmp_path / 'source.tar', 'a'*64, None, 'revision', {}, 'b'*64)
    arguments = guide.run.call_args.args
    assert arguments[:5] == ('/usr/bin/sudo', '-p', 'Mac administrator password for %p: ', '/usr/bin/env', '-i')
    assert arguments[7:10] == ('/bin/sh', '-c', guide.ROOT_STAGE)
    assert str(guide.ROOT / 'scripts') not in repr(arguments)
    assert arguments[12] == 'a'*64
    assert guide.EXTRACT_APPROVED in arguments and guide.RUNTIME_VERIFY in arguments
    assert 'stage/source/scripts/custody_bootstrap.py' in guide.ROOT_STAGE
    assert 'chown' not in guide.ROOT_STAGE


def test_source_replacement_after_consent_fails_before_runtime_or_extraction(guide, tmp_path):
    import subprocess
    snapshot = tmp_path / 'source.tar'
    snapshot.write_bytes(b'reviewed source')
    expected = hashlib.sha256(snapshot.read_bytes()).hexdigest()
    snapshot.write_bytes(b'replaced after approval')
    # Only ID and staging directory are adapted. No privileged operation is
    # reachable: the real shell must fail at the copied-source hash check.
    program = guide.ROOT_STAGE.replace('/usr/bin/id -u', 'printf 0').replace(
        '/private/tmp/mangrove-stage.XXXXXXXX', str(tmp_path / 'stage.XXXXXXXX'))
    result = subprocess.run(['/bin/sh', '-c', program, 'test', str(snapshot), expected,
                             '-', guide.PACKAGE_SHA256, 'revision', '{}', 'DO NOT RUN', 'DO NOT RUN', 'b'*64, 'provision'],
                            capture_output=True, text=True)
    assert result.returncode == 1
    assert 'Approved source changed' in result.stderr
    assert list(tmp_path.glob('stage.*')) == []


def test_package_replacement_fails_before_package_installer(guide, tmp_path):
    import subprocess
    snapshot = tmp_path / 'source.tar'
    snapshot.write_bytes(b'source')
    package = tmp_path / 'python.pkg'
    package.write_bytes(b'replacement package')
    program = guide.ROOT_STAGE.replace('/usr/bin/id -u', 'printf 0').replace(
        '/private/tmp/mangrove-stage.XXXXXXXX', str(tmp_path / 'stage.XXXXXXXX')).replace(
        '/Library/Frameworks/Python.framework/Versions/3.13', str(tmp_path / 'absent-runtime')).replace(
        '/usr/bin/perl -T -e "$verifier" -- parents', ':')
    result = subprocess.run(['/bin/sh', '-c', program, 'test', str(snapshot), hashlib.sha256(b'source').hexdigest(),
                             str(package), 'a'*64, 'revision', '{}', 'DO NOT RUN', 'DO NOT RUN', 'b'*64, 'provision'],
                            capture_output=True, text=True)
    assert result.returncode == 1
    assert 'Runtime package changed' in result.stderr
    assert list(tmp_path.glob('stage.*')) == []


def test_fixed_extractor_checks_digest_and_archive_before_writing(guide, tmp_path):
    import subprocess
    import sys
    snapshot = tmp_path / 'source.tar'
    with tarfile.open(snapshot, 'w') as archive:
        member = tarfile.TarInfo('../escape')
        member.size = 3
        archive.addfile(member, io.BytesIO(b'bad'))
    target = tmp_path / 'extracted'
    expected = hashlib.sha256(snapshot.read_bytes()).hexdigest()
    result = subprocess.run([sys.executable, '-I', '-S', '-c', guide.EXTRACT_APPROVED,
                             str(snapshot), expected, str(target)], capture_output=True, text=True)
    assert result.returncode != 0 and 'Unsafe approved archive' in result.stderr
    assert not target.exists() and not (tmp_path / 'escape').exists()


def test_source_digest_required_before_any_account_mutation(guide, monkeypatch):
    monkeypatch.setattr(guide.sys, 'platform', 'darwin')
    monkeypatch.setattr(guide.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(guide.sys.stdin, 'isatty', lambda: True)
    monkeypatch.setattr(guide, 'account', lambda _: SimpleNamespace(pw_uid=501, pw_name='human'))
    with pytest.raises(ValueError, match='source digest'):
        guide.provision(None, 'revision', {})
    guide.run.assert_not_called()


def test_https_pin_is_resolved_without_proxy_redirect_or_agent_endpoint(guide, monkeypatch):
    monkeypatch.setattr("builtins.input", Mock(side_effect=AssertionError("HTTPS must not request a manual key")))
    guide.run.side_effect = None
    guide.run.return_value = SimpleNamespace(stdout=json.dumps({'version': 1, 'algorithm': 'Ed25519', 'challenge': '01'*32, 'public_key': 'ab'*32, 'chain_id': 84532, 'service_origin': 'https://service.example', 'pay_to': '0x'+'11'*20, 'receiver_authorizer': '0x'+'22'*20, 'withdraw_delay_seconds': 86400, 'signature': 'aa'*64})+'\n200')
    public = {'X402_MANGROVE_ENVIRONMENT': 'local', 'X402_MANGROVE_BASE_URL': 'https://service.example/api/v1'}
    assert guide.receipt_public_key(public) == 'ab'*32
    args = guide.run.call_args.args
    assert args[-1] == 'https://service.example/api/v1/wallet-approvals/public-key?challenge=' + '01'*32
    assert '--location' not in args and '--noproxy' in args and '--proto' in args
    assert args[1] == '--disable'
    assert guide.run.call_args.kwargs['env'] == {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin'}
    assert 'https' in args[args.index('--proto')+1]


@pytest.mark.parametrize('status,body', [('302', '{}'), ('200', '{"version":2}'), ('200', '{"version":1,"algorithm":"Ed25519","public_key":"bad"}')])
def test_bad_or_redirected_key_refuses_before_installation(guide, status, body):
    guide.run.side_effect = None
    guide.run.return_value = SimpleNamespace(stdout=body+'\n'+status)
    with pytest.raises(ValueError):
        guide.receipt_public_key({'X402_MANGROVE_ENVIRONMENT': 'dev', 'X402_MANGROVE_BASE_URL': 'https://service.example/api/v1'})
    assert len(guide.run.call_args_list) == 1


def test_local_key_is_independent_human_input_not_untrusted_http(guide, monkeypatch):
    monkeypatch.setattr('builtins.input', lambda _: 'AB'*32)
    guide.run.side_effect = None
    guide.run.return_value = SimpleNamespace(stdout=json.dumps({
        'version': 1, 'algorithm': 'Ed25519', 'challenge': '01'*32, 'public_key': 'ab'*32,
        'chain_id': 84532, 'service_origin': 'http://127.0.0.1:5013', 'pay_to': '0x'+'11'*20, 'receiver_authorizer': '0x'+'22'*20, 'withdraw_delay_seconds': 86400, 'signature': 'aa'*64})+'\n200')
    assert guide.receipt_public_key({'X402_MANGROVE_ENVIRONMENT': 'local', 'X402_MANGROVE_BASE_URL': 'http://127.0.0.1:5013/api/v1'}) == 'ab'*32
    assert guide.run.call_count == 1


def desktop_fixture(guide, monkeypatch, tmp_path, *, loaded=False, running=False):
    import plistlib
    app = guide.INSTALL / 'app'
    python = app / '.venv/bin/python'
    python.parent.mkdir(parents=True)
    python.touch()
    home = tmp_path / 'human'
    home.mkdir()
    monkeypatch.setattr(guide, 'owned', Mock())
    monkeypatch.setattr(guide.pwd, 'getpwuid', lambda _: SimpleNamespace(pw_name='human', pw_dir=str(home)))
    registered = [loaded]
    calls = []
    def command(*args, **kwargs):
        calls.append(args)
        if args[0] == '/bin/ls':
            return SimpleNamespace(stdout='drwx------ human staff path\n')
        assert args[0] == '/bin/launchctl'
        if args[1] == 'print':
            if not registered[0]:
                raise guide.subprocess.CalledProcessError(113, args)
            plist = home / 'Library/LaunchAgents/io.mangrove.wallet-approvals.plist'
            definition = plistlib.loads(plist.read_bytes())
            arguments = definition['ProgramArguments']
            return SimpleNamespace(stdout='path = '+str(plist)+'\nprogram = '+arguments[0]+
                                   '\narguments = {\n'+'\n'.join(arguments)+'\n}\nstate = '+('running' if running else 'waiting')+'\n')
        if args[1] == 'bootstrap':
            assert not registered[0]
            registered[0] = True
        return SimpleNamespace(stdout='')
    guide.run.side_effect = command
    monkeypatch.setattr(guide.subprocess, 'Popen', Mock(side_effect=AssertionError('No duplicate desktop process')))
    return home, calls


def test_desktop_launch_registers_only_protected_code_in_human_domain(guide, monkeypatch, tmp_path):
    import plistlib
    home, calls = desktop_fixture(guide, monkeypatch, tmp_path)
    monkeypatch.setenv('PYTHONPATH', '/untrusted')
    guide.launch_human_approval({'human_uid': os.getuid()})
    plist = home / 'Library/LaunchAgents/io.mangrove.wallet-approvals.plist'
    definition = plistlib.loads(plist.read_bytes())
    assert definition['ProgramArguments'] == [str(guide.INSTALL / 'app/.venv/bin/python'), '-I',
                                             str(guide.INSTALL / 'app/scripts/custody-approval.py'), '--config', str(guide.POLICY)]
    assert definition['RunAtLoad'] is True and definition['KeepAlive'] == {'SuccessfulExit': False}
    assert definition['EnvironmentVariables']['USER'] == 'human'
    assert 'PYTHONPATH' not in definition['EnvironmentVariables']
    assert plist.stat().st_uid == os.getuid() and plist.stat().st_mode & 0o777 == 0o600
    assert ('/bin/launchctl', 'bootstrap', f'gui/{os.getuid()}', plist) in calls
    assert ('/bin/launchctl', 'kickstart', f'gui/{os.getuid()}/io.mangrove.wallet-approvals') in calls
    assert not list(plist.parent.glob('.mangrove-wallet-*'))


def test_registered_running_desktop_is_woken_not_duplicated(guide, monkeypatch, tmp_path):
    _home, calls = desktop_fixture(guide, monkeypatch, tmp_path)
    guide.launch_human_approval({'human_uid': os.getuid()})
    # Existing registered job now reports running; never bootstrap or restart it.
    original = guide.run.side_effect
    def running_command(*args, **kwargs):
        result = original(*args, **kwargs)
        if args[:2] == ('/bin/launchctl', 'print'):
            result.stdout = result.stdout.replace('state = waiting', 'state = running')
        return result
    guide.run.side_effect = running_command
    calls.clear()
    guide.launch_human_approval({'human_uid': os.getuid()})
    launch = [args for args in calls if args[0] == '/bin/launchctl']
    assert [args[1] for args in launch] == ['print', 'kill']
    assert launch[-1][2] == 'SIGUSR1'
    assert not any('-k' in args for args in launch)


@pytest.mark.parametrize('target', ['Library', 'Library/LaunchAgents', 'Library/LaunchAgents/io.mangrove.wallet-approvals.plist'])
def test_desktop_startup_rejects_symlink_components(guide, monkeypatch, tmp_path, target):
    home, calls = desktop_fixture(guide, monkeypatch, tmp_path)
    path = home / target
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(tmp_path / 'outside')
    with pytest.raises(ValueError, match='ownership'):
        guide.launch_human_approval({'human_uid': os.getuid()})
    assert not any(args[0] == '/bin/launchctl' for args in calls)


def test_different_existing_plist_is_preserved_and_not_loaded(guide, monkeypatch, tmp_path):
    home, calls = desktop_fixture(guide, monkeypatch, tmp_path)
    path = home / 'Library/LaunchAgents/io.mangrove.wallet-approvals.plist'
    path.parent.mkdir(parents=True)
    path.write_bytes(guide.plistlib.dumps({'Label': 'other'}))
    before = path.read_bytes()
    with pytest.raises(ValueError, match='different approval startup'):
        guide.launch_human_approval({'human_uid': os.getuid()})
    assert path.read_bytes() == before
    assert not any(args[0] == '/bin/launchctl' for args in calls)


def test_loaded_job_arguments_must_match_before_waking(guide, monkeypatch, tmp_path):
    _home, calls = desktop_fixture(guide, monkeypatch, tmp_path, loaded=True, running=True)
    original = guide.run.side_effect
    def wrong_arguments(*args, **kwargs):
        result = original(*args, **kwargs)
        if args[:2] == ('/bin/launchctl', 'print'):
            result.stdout = result.stdout.replace('\n-I\n', '\n-c\n')
        return result
    guide.run.side_effect = wrong_arguments
    with pytest.raises(ValueError, match='loaded approval startup'):
        guide.launch_human_approval({'human_uid': os.getuid()})
    assert not any(args[1] in {'bootstrap', 'kickstart', 'kill'} for args in calls if args[0] == '/bin/launchctl')


@pytest.mark.parametrize('acl,allowed', [(' 0: ABCDEF deny delete', True),
                                        (' 0: agent allow write', False),
                                        ('unexpected ACL output', False)])
def test_human_startup_accepts_only_deny_acl_entries(guide, tmp_path, acl, allowed):
    home = tmp_path / 'home'
    home.mkdir(mode=0o700)
    guide.run.side_effect = None
    guide.run.return_value = SimpleNamespace(stdout='drwx------@ human staff home\n'+acl+'\n')
    if allowed:
        guide.human_owned(home, os.getuid())
    else:
        with pytest.raises(ValueError, match='ACL'):
            guide.human_owned(home, os.getuid())


def test_human_startup_rejects_wrong_owner_and_root_launch(guide, monkeypatch, tmp_path):
    home = tmp_path / 'home'
    home.mkdir()
    with pytest.raises(ValueError, match='ownership'):
        guide.human_owned(home, os.getuid()+1)
    monkeypatch.setattr(guide.os, 'geteuid', lambda: 0)
    with pytest.raises(ValueError, match='without sudo'):
        guide.launch_human_approval({'human_uid': os.getuid()})
    guide.run.assert_not_called()


def test_other_human_cannot_reopen_enrolled_desktop(guide, monkeypatch):
    launched = Mock()
    monkeypatch.setattr(guide.subprocess, 'Popen', launched)
    with pytest.raises(ValueError, match='enrolled human'):
        guide.launch_human_approval({'human_uid': os.getuid()+1})
    launched.assert_not_called()


def test_runtime_verifier_refuses_writable_existing_code_before_protection(guide, tmp_path):
    import subprocess
    import sys
    if sys.platform != 'darwin':
        pytest.skip('macOS system runtime verifier uses BSD ACL inspection')
    framework = tmp_path / 'Framework'
    runtime = framework / 'Versions/3.13'
    runtime.mkdir(parents=True)
    executable = runtime / 'python'
    executable.write_text('untrusted')
    executable.chmod(0o777)
    program = guide.RUNTIME_VERIFY.replace('/Library/Frameworks/Python.framework', str(framework))
    start = program.index("for my $path ('/'")
    end = program.index(') {', start)
    program = program[:start]+f"for my $path ('{framework}', '{framework}/Versions'"+program[end:]
    program = program.replace('$st[4] == 0', f'$st[4] == {os.getuid()}')
    result = subprocess.run(['/usr/bin/perl', '-T', '-e', program, '--', 'existing'], capture_output=True, text=True)
    assert result.returncode != 0 and 'Existing runtime is writable' in result.stderr
    assert executable.stat().st_mode & 0o777 == 0o777


@pytest.mark.parametrize('mode,listing,allowed', [(0o600, '-rw------- 1 human staff file', True),
                                                (0o600, '-rw-------+ 1 human staff file', False),
                                                (0o666, '-rw-rw-rw- 1 human staff file', False)])
def test_bootstrap_owned_guard_never_imports_checkout_after_consent(guide, monkeypatch, tmp_path, mode, listing, allowed):
    path = tmp_path / 'protected'
    path.write_text('public')
    path.chmod(mode)
    monkeypatch.setattr(guide, 'module', Mock(side_effect=AssertionError('Never load checkout helpers')))
    guide.run.side_effect = None
    guide.run.return_value = SimpleNamespace(stdout=listing)
    if allowed:
        guide.owned(path, os.getuid(), private=True)
    else:
        with pytest.raises(ValueError):
            guide.owned(path, os.getuid(), private=True)


@pytest.mark.parametrize('chain,origin', [(8453, 'https://service.example'), (84532, 'https://other.example'), (True, 'https://service.example'), (None, None)])
def test_service_network_or_origin_mismatch_refuses_without_mainnet_switch(guide, chain, origin):
    guide.run.side_effect = None
    guide.run.return_value = SimpleNamespace(stdout=json.dumps({
        'version': 1, 'algorithm': 'Ed25519', 'challenge': '01'*32, 'public_key': 'ab'*32,
        'chain_id': chain, 'service_origin': origin})+'\n200')
    public = {'X402_MANGROVE_ENVIRONMENT': 'local', 'X402_MANGROVE_BASE_URL': 'https://service.example/api/v1', 'X402_NETWORK': 'eip155:84532'}
    with pytest.raises(ValueError, match='network or origin'):
        guide.receipt_public_key(public)
    assert public['X402_NETWORK'] == 'eip155:84532'
    assert guide.run.call_count == 1  # only public metadata GET; no privilege or account calls


def test_loopback_metadata_cannot_replace_independent_pin(guide, monkeypatch):
    monkeypatch.setattr('builtins.input', lambda _: 'ab'*32)
    guide.run.side_effect = None
    guide.run.return_value = SimpleNamespace(stdout=json.dumps({
        'version': 1, 'algorithm': 'Ed25519', 'challenge': '01'*32, 'public_key': 'cd'*32,
        'chain_id': 84532, 'service_origin': 'http://127.0.0.1:5013', 'pay_to': '0x'+'11'*20, 'receiver_authorizer': '0x'+'22'*20, 'withdraw_delay_seconds': 86400, 'signature': 'aa'*64})+'\n200')
    with pytest.raises(ValueError, match='independently supplied'):
        guide.receipt_public_key({'X402_MANGROVE_ENVIRONMENT': 'local', 'X402_MANGROVE_BASE_URL': 'http://127.0.0.1:5013/api/v1'})



def test_receivers_are_taken_from_service_metadata_not_example_defaults(guide):
    guide.run.side_effect = None
    guide.run.return_value = SimpleNamespace(stdout=json.dumps({
        'version': 1, 'algorithm': 'Ed25519', 'challenge': '01'*32, 'public_key': 'ab'*32,
        'chain_id': 84532, 'service_origin': 'https://service.example',
        'pay_to': '0x'+'11'*20, 'receiver_authorizer': '0x'+'22'*20, 'withdraw_delay_seconds': 900, 'signature': 'aa'*64})+'\n200')
    public = {'X402_MANGROVE_ENVIRONMENT': 'local', 'X402_MANGROVE_BASE_URL': 'https://service.example/api/v1',
              'X402_PAY_TO': '0x'+'33'*20, 'X402_BATCH_WITHDRAW_DELAY': 86400}
    guide.receipt_public_key(public)
    protected = guide.routing(public)
    assert protected['X402_PAY_TO'] == '0x'+'11'*20
    assert protected['X402_BATCH_RECEIVER_AUTHORIZER'] == '0x'+'22'*20
    assert protected['X402_BATCH_WITHDRAW_DELAY'] == 900
    assert protected['X402_NETWORK'] == 'eip155:84532' and protected['X402_BATCH_ENABLED'] is False


@pytest.mark.parametrize('field,value', [('X402_PAY_TO', 'bad'), ('X402_PAY_TO', '0x'+'00'*20),
                                        ('X402_BATCH_RECEIVER_AUTHORIZER', 'bad'),
                                        ('X402_BATCH_WITHDRAW_DELAY', True), ('X402_BATCH_WITHDRAW_DELAY', 0),
                                        ('X402_BATCH_WITHDRAW_DELAY', 899), ('X402_BATCH_WITHDRAW_DELAY', 2592001)])
def test_public_receiver_routing_rejects_malformed_server_terms(guide, field, value):
    with pytest.raises(ValueError):
        guide.routing({field: value})



def signed_routing():
    metadata = {'version': 1, 'algorithm': 'Ed25519', 'challenge': '01'*32, 'public_key': 'ab'*32,
                'chain_id': 84532, 'service_origin': 'https://service.example',
                'pay_to': '0x'+'11'*20, 'receiver_authorizer': '0x'+'22'*20,
                'withdraw_delay_seconds': 900, 'signature': 'aa'*64}
    return {'X402_MANGROVE_ENVIRONMENT': 'local', 'X402_MANGROVE_BASE_URL': 'https://service.example/api/v1',
            'X402_PAY_TO': metadata['pay_to'], 'X402_BATCH_RECEIVER_AUTHORIZER': metadata['receiver_authorizer'],
            'X402_BATCH_WITHDRAW_DELAY': 900, 'CUSTODY_SERVICE_METADATA': metadata}


@pytest.mark.parametrize('network', ['eip155:8453', 'eip155:84532'])
def test_local_configuration_proposes_reviewed_installed_network_switch(guide, monkeypatch, network, capsys):
    old = 'eip155:84532' if network == 'eip155:8453' else 'eip155:8453'
    cfg = {'X402_NETWORK': network, 'X402_MANGROVE_ENVIRONMENT': 'local',
           'X402_MANGROVE_BASE_URL': 'http://127.0.0.1:5013/api/v1'}
    record = {'routing': {**cfg, 'X402_NETWORK': old}}
    result = {'routing': cfg}
    monkeypatch.setattr(guide, 'module', lambda *_: SimpleNamespace(read_config=lambda _: cfg))
    monkeypatch.setattr(guide, 'owned', lambda *_: None)
    monkeypatch.setattr(guide, 'protected_record', lambda: result)
    guide.run.side_effect = None
    assert guide.review_network_update(record) == result
    guide.run.assert_called_once_with('/usr/bin/sudo', '-p', 'Mac administrator password for %p: ',
        guide.INSTALL / 'app/.venv/bin/python', '-I',
        guide.INSTALL / 'app/scripts/custody-network.py', '--network',
        'mainnet' if network == 'eip155:8453' else 'sepolia')
    output = capsys.readouterr().out
    assert 'Mac administrator login password' in output
    assert 'not your mangrove-agent account password or a wallet key' in output
    assert 'does not install software, transfer funds or approve spending' in output


def test_production_testnet_override_is_rejected_before_server_lookup_or_elevation(guide):
    cfg = {'X402_MANGROVE_ENVIRONMENT': 'prod', 'X402_NETWORK': 'eip155:84532',
           'X402_MANGROVE_BASE_URL': 'https://service.example/api/v1'}
    with pytest.raises(ValueError, match='Production'):
        guide.routing(cfg)
    with pytest.raises(ValueError, match='Production'):
        guide.receipt_public_key(cfg)
    guide.run.assert_not_called()


def test_reviewed_signed_envelope_survives_protected_and_workspace_routing(guide):
    public = signed_routing()
    result = guide.routing(public)
    assert result['CUSTODY_SERVICE_METADATA'] == public['CUSTODY_SERVICE_METADATA']
    assert result['CUSTODY_SERVICE_METADATA'] is not public['CUSTODY_SERVICE_METADATA']
    assert result['X402_BATCH_ENABLED'] is False


@pytest.mark.parametrize('field,value', [('signature', 'bad'), ('public_key', 'bad'), ('chain_id', True),
                                        ('chain_id', 8453), ('pay_to', '0x'+'33'*20),
                                        ('receiver_authorizer', '0x'+'33'*20), ('withdraw_delay_seconds', True),
                                        ('withdraw_delay_seconds', 86400), ('service_origin', 'https://other.example'),
                                        ('unknown', 'value')])
def test_signed_metadata_shape_and_copied_terms_cannot_diverge(guide, field, value):
    public = signed_routing()
    public['CUSTODY_SERVICE_METADATA'][field] = value
    with pytest.raises(ValueError, match='metadata'):
        guide.routing(public)


@pytest.mark.parametrize('challenge', [None, '02'*32, 'bad'])
def test_metadata_replay_or_missing_nonce_is_refused_before_install(guide, challenge):
    guide.run.side_effect = None
    metadata = signed_routing()['CUSTODY_SERVICE_METADATA']
    metadata['challenge'] = challenge
    guide.run.return_value = SimpleNamespace(stdout=json.dumps(metadata)+'\n200')
    with pytest.raises(ValueError, match='not fresh'):
        guide.receipt_public_key({'X402_MANGROVE_ENVIRONMENT': 'dev', 'X402_MANGROVE_BASE_URL': 'https://service.example/api/v1'})
    assert guide.run.call_count == 1


def test_persisted_enrollment_metadata_requires_a_real_freshness_challenge(guide):
    public = signed_routing()
    public['CUSTODY_SERVICE_METADATA']['challenge'] = None
    with pytest.raises(ValueError, match='metadata'):
        guide.routing(public)


@pytest.mark.parametrize('answers,approved', [(['yes', 'INSTALL'], True), (['yes', 'CANCEL'], False), ([''], False)])
def test_installation_consent_reprompts_without_treating_yes_as_authority(guide, monkeypatch, capsys, answers, approved):
    responses = iter(answers)
    monkeypatch.setattr('builtins.input', lambda _: next(responses))
    assert guide.approve_installation() is approved
    output = capsys.readouterr().out
    if answers[0] == 'yes':
        assert 'No approval recorded' in output
    if not approved:
        assert 'Installation cancelled' in output
    guide.run.assert_not_called()


def test_terminal_launcher_preserves_failure_and_shows_recovery(tmp_path):
    import subprocess
    interpreter = tmp_path / 'python3.13'
    interpreter.write_text('#!/bin/bash\nif [ "$1" = "-c" ]; then exit 0; fi\necho "Synthetic setup failure" >&2\nexit 7\n')
    interpreter.chmod(0o700)
    result = subprocess.run(['/bin/bash', str(ROOT / 'scripts/custody-setup.command')],
                            env={'PATH': str(tmp_path) + ':/usr/bin:/bin'}, input='', capture_output=True, text=True)
    assert result.returncode == 7
    assert 'Synthetic setup failure' in result.stderr
    assert 'stopped before completion' in result.stderr
    assert 'run scripts/setup.sh again' in result.stderr


def fake_attempt(guide, monkeypatch, outcomes, *, started=True):
    attempt = Mock(started=started)
    attempt.outcome.side_effect = outcomes
    attempt.__enter__ = Mock(return_value=attempt)
    attempt.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(guide, 'SetupAttempt', Mock(return_value=attempt))
    return attempt


def test_handoff_automatically_checks_current_success_then_protected_state(guide, monkeypatch, capsys):
    fake_attempt(guide, monkeypatch, [None, 'success'])
    verify = Mock()
    monkeypatch.setattr(guide, 'verify_installation', verify)
    monkeypatch.setattr(guide.time, 'sleep', Mock())
    guide.wait_for_installation('reviewed-revision')
    verify.assert_called_once_with('reviewed-revision')
    output = capsys.readouterr().out
    assert 'running custody service verified' in output
    assert 'independent approval window' in output
    assert '9083' not in output
    guide.run.assert_not_called()


@pytest.mark.parametrize('outcome', ['failed', 'cancelled'])
def test_old_ready_install_cannot_complete_failed_current_attempt(guide, monkeypatch, outcome):
    fake_attempt(guide, monkeypatch, [outcome])
    verify = Mock()
    monkeypatch.setattr(guide, 'verify_installation', verify)
    with pytest.raises(ValueError, match=outcome):
        guide.wait_for_installation()
    verify.assert_not_called()


def test_public_success_cannot_replace_protected_verification(guide, monkeypatch):
    attempt = fake_attempt(guide, monkeypatch, [])
    attempt.outcome.side_effect = None
    attempt.outcome.return_value = 'success'
    monkeypatch.setattr(guide.time, 'monotonic', Mock(side_effect=[0, 0, 0, 0, 0, 31]))
    monkeypatch.setattr(guide, 'verify_installation', Mock(side_effect=ValueError('wrong owner')))
    with pytest.raises(ValueError, match='protected readiness was not verified'):
        guide.wait_for_installation()


def test_handoff_interrupt_does_not_confirm_completion(guide, monkeypatch, capsys):
    attempt = fake_attempt(guide, monkeypatch, [None])
    monkeypatch.setattr(guide.time, 'sleep', Mock(side_effect=KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        guide.wait_for_installation()
    attempt.__exit__.assert_called_once()
    assert 'service verified' not in capsys.readouterr().out
    guide.run.assert_not_called()


def test_handoff_timeout_does_not_claim_success(guide, monkeypatch):
    fake_attempt(guide, monkeypatch, [])
    monkeypatch.setattr(guide.time, 'monotonic', Mock(side_effect=[0, 0, 0, 1801]))
    with pytest.raises(ValueError, match='not verified'):
        guide.wait_for_installation()
    guide.run.assert_not_called()


def test_handoff_launch_is_bounded(guide, monkeypatch):
    fake_attempt(guide, monkeypatch, [None], started=False)
    monkeypatch.setattr(guide.time, 'monotonic', Mock(side_effect=[0, 0, 0, 61, 61]))
    with pytest.raises(ValueError, match='did not start within 60 seconds'):
        guide.wait_for_installation()


@pytest.mark.parametrize('fault', ['none', 'identity', 'socket', 'service', 'desktop'])
@pytest.mark.parametrize('revisions', [None, ('new-revision', 'installed-candidate')])
def test_installation_check_requires_enrolled_roles_sockets_and_running_service(guide, monkeypatch, fault, revisions):
    monkeypatch.setattr(guide, 'protected_record', lambda: {'human_uid': os.getuid(), 'revision': 'installed-candidate'})
    guide.POLICY.parent.mkdir(parents=True)
    guide.POLICY.write_text(json.dumps({'human_uid': os.getuid(), 'agent_uid': 123456,
        'custody_uid': 123457 if fault != 'identity' else 9,
        'socket_path': '/test/agent.sock', 'human_socket_path': '/test/human.sock'}))
    monkeypatch.setattr(guide, 'account', lambda name: SimpleNamespace(pw_uid=123456 if name==guide.AGENT else 123457))
    monkeypatch.setattr(guide.Path, 'lstat', lambda self: SimpleNamespace(
        st_mode=guide.stat.S_IFREG if fault=='socket' else guide.stat.S_IFSOCK, st_uid=123457))
    guide.run.side_effect = None
    guide.run.return_value = SimpleNamespace(stdout='state = waiting' if fault=='service' else '  state = running\n')
    if fault == 'desktop':
        guide.run.side_effect = [SimpleNamespace(stdout='state = running'), SimpleNamespace(stdout='state = waiting')]
    if fault == 'none':
        guide.verify_installation(revisions)
        assert guide.run.call_args.kwargs['timeout'] == 5
    else:
        with pytest.raises(ValueError):
            guide.verify_installation(revisions)


@pytest.mark.parametrize('failure', ['keyboard', 'child_signal', 'child_status'])
def test_interrupted_setup_has_normal_message_and_interrupt_status(guide, monkeypatch, capsys, failure):
    error = KeyboardInterrupt() if failure == 'keyboard' else guide.subprocess.CalledProcessError(
        -2 if failure == 'child_signal' else 130, 'synthetic-child')
    monkeypatch.setattr(guide.sys, 'platform', 'darwin')
    monkeypatch.setattr(guide.os, 'geteuid', lambda: 501)
    monkeypatch.setattr(guide.sys, 'argv', ['custody_bootstrap.py', 'human'])
    monkeypatch.setattr(guide, 'human', Mock(side_effect=error))
    guide.ROOT.mkdir()
    monkeypatch.setattr(guide.sys.stdin, 'isatty', lambda: True)
    guide.run.side_effect = None
    guide.run.return_value = SimpleNamespace(stdout='drwx------ user staff agent-data\n')
    assert guide.main() == 130
    guide.human.assert_called_once_with()
    output = capsys.readouterr().err
    assert 'Setup flow interrupted' in output
    assert 'completion has not been confirmed' in output
    assert 'Traceback' not in output
    assert 'verified setup step failed' not in output


def test_terminal_launcher_does_not_report_interrupt_as_failure(tmp_path):
    import subprocess
    interpreter = tmp_path / 'python3.13'
    interpreter.write_text('#!/bin/bash\nif [ "$1" = "-c" ]; then exit 0; fi\necho "Setup flow interrupted." >&2\nexit 130\n')
    interpreter.chmod(0o700)
    result = subprocess.run(['/bin/bash', str(ROOT / 'scripts/custody-setup.command')],
                            env={'PATH': str(tmp_path) + ':/usr/bin:/bin'}, input='', capture_output=True, text=True)
    assert result.returncode == 130
    assert 'Setup flow interrupted' in result.stderr
    assert 'Read the error above' not in result.stderr
    assert 'Traceback' not in result.stderr


def test_existing_revision_does_not_request_update(guide):
    record = {'revision': 'a'*40}
    guide.run.side_effect = None
    guide.run.return_value = SimpleNamespace(stdout='a'*40)
    assert guide.review_code_update(record) is record


@pytest.mark.parametrize('accept', [True, False])
def test_reviewed_update_requires_consent_and_stages_exact_digest(guide, monkeypatch, accept):
    record = {'revision': 'a'*40, 'routing': {'X402_NETWORK': 'eip155:84532'}}
    updated = {**record, 'revision': 'b'*40}
    def run(*args, **kwargs):
        if 'archive' in args:
            args[args.index('--output') + 1].write_bytes(b'approved archive')
        return SimpleNamespace(stdout='b'*40)
    guide.run.side_effect = run
    monkeypatch.setattr(guide, 'clean_revision', lambda: 'b'*40)
    monkeypatch.setattr(guide, 'build_release_archive', lambda revision, output: output.write_bytes(b'approved archive'))
    monkeypatch.setattr('builtins.input', lambda _: 'UPDATE' if accept else '')
    staged = Mock()
    monkeypatch.setattr(guide, 'stage_and_provision', staged)
    monkeypatch.setattr(guide, 'protected_record', lambda: updated)
    result = guide.review_code_update(record)
    if accept:
        assert result == updated
        args = staged.call_args.args
        assert args[1] == hashlib.sha256(b'approved archive').hexdigest()
        assert args[2:6] == (None, 'b'*40, record['routing'], '')
        assert staged.call_args.kwargs == {'operation': 'upgrade'}
    else:
        assert result is record
        staged.assert_not_called()


def test_restricted_start_failure_keeps_ui_handoff_incomplete(guide, monkeypatch):
    import subprocess
    monkeypatch.setattr(guide.sys, 'platform', 'darwin')
    monkeypatch.setattr(guide.os, 'geteuid', lambda: 501)
    monkeypatch.setattr(guide.sys.stdin, 'isatty', lambda: True)
    guide.INSTALL.mkdir()
    monkeypatch.setattr(guide, 'protected_record', lambda **kw: {'agent_user': guide.AGENT})
    monkeypatch.setattr(guide, 'review_code_update', lambda record: record)
    monkeypatch.setattr(guide, 'review_network_update', lambda record: record)
    launch = Mock()
    monkeypatch.setattr(guide, 'launch_human_approval', launch)
    guide.run.side_effect = [None, subprocess.CalledProcessError(1, 'synthetic restricted setup')]
    with pytest.raises(subprocess.CalledProcessError):
        guide.human()
    launch.assert_not_called()


def test_terminal_launcher_exits_cleanly_without_return_prompt_on_success(tmp_path):
    import subprocess
    interpreter = tmp_path / 'python3.13'
    interpreter.write_text('#!/bin/bash\nexit 0\n')
    interpreter.chmod(0o700)
    result = subprocess.run(['/bin/bash', str(ROOT / 'scripts/custody-setup.command')],
        env={'PATH': str(tmp_path)+':/usr/bin:/bin'}, input='', capture_output=True, text=True, timeout=5)
    assert result.returncode == 0
    assert 'Press Return' not in result.stdout + result.stderr


def test_missing_restricted_home_is_created_privately_without_password_reset(guide, monkeypatch, tmp_path):
    home = tmp_path / 'restricted-home'
    monkeypatch.setattr(guide, 'AGENT_HOME', home)
    monkeypatch.setattr(guide.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(guide, 'owned', Mock())
    chown = Mock()
    monkeypatch.setattr(guide.os, 'fchown', chown)
    agent = SimpleNamespace(pw_name=guide.AGENT, pw_uid=502, pw_gid=20, pw_dir=str(home), pw_shell='/bin/zsh')
    guide.ensure_agent_home(agent)
    assert home.is_dir() and home.stat().st_mode & 0o777 == 0o700
    assert chown.call_args.args[1:] == (502, 20)
    guide.owned.assert_called_with(home, 502, private=True)
    (home / 'existing-data').write_text('preserve')
    home_check = Mock()
    monkeypatch.setattr(guide, 'module', lambda *a: SimpleNamespace(check_home=home_check))
    guide.ensure_agent_home(agent)
    home_check.assert_called_once_with(home, owner=502)
    assert (home / 'existing-data').read_text() == 'preserve'
    chown.assert_called_once()
    guide.run.assert_not_called()


@pytest.mark.parametrize('kind', ['symlink', 'file', 'wrong_owner'])
def test_existing_home_is_never_adopted_or_replaced(guide, monkeypatch, tmp_path, kind):
    home = tmp_path / 'restricted-home'
    target = tmp_path / 'unrelated'
    target.mkdir()
    if kind == 'symlink':
        home.symlink_to(target, target_is_directory=True)
    elif kind == 'file':
        home.write_text('preserve')
    else:
        home.mkdir()
    monkeypatch.setattr(guide, 'AGENT_HOME', home)
    monkeypatch.setattr(guide.os, 'geteuid', lambda: 0)
    def verify(path, owner, **kwargs):
        if path == home and (home.is_symlink() or kind == 'wrong_owner'):
            raise ValueError('Existing home ownership refused')
    monkeypatch.setattr(guide, 'owned', verify)
    monkeypatch.setattr(guide, 'module', lambda *a: SimpleNamespace(check_home=verify))
    chown = Mock()
    monkeypatch.setattr(guide.os, 'fchown', chown)
    agent = SimpleNamespace(pw_name=guide.AGENT, pw_uid=502, pw_gid=20, pw_dir=str(home), pw_shell='/bin/zsh')
    with pytest.raises(ValueError):
        guide.ensure_agent_home(agent)
    chown.assert_not_called()
    assert target.is_dir()
    if kind == 'file':
        assert home.read_text() == 'preserve'


@pytest.fixture
def managed_offer(guide, monkeypatch):
    monkeypatch.setattr(guide.sys, 'platform', 'darwin')
    monkeypatch.setattr(guide.os, 'getuid', lambda: 501)
    settings = {'agent_uid': 502, 'custody_uid': 503, 'human_uid': 501,
                'socket_path': str(guide.INSTALL / 'run/agent.sock')}
    cfg = {'MANGROVE_ACCESS_MODE': 'x402', 'CUSTODY_SOCKET': settings['socket_path'], 'CUSTODY_UID': 503}
    guide.POLICY.parent.mkdir()
    guide.POLICY.write_text(json.dumps(settings))
    monkeypatch.setattr(guide, 'owned', lambda *args: None)
    monkeypatch.setattr(guide, 'protected_record', Mock(return_value={'human_uid': 501}))
    connector = Mock()
    support = SimpleNamespace(read_config=lambda _: cfg)
    monkeypatch.setattr(guide, 'module', lambda name, path: support if name == 'bootstrap_setup' else connector)
    guide.run.side_effect = None
    guide.run.return_value = SimpleNamespace(stdout='reviewed-revision\n')
    monkeypatch.setattr(guide, 'wait_for_installation', Mock())
    return cfg, settings, connector


@pytest.mark.parametrize('consent', ['y', 'n'])
def test_managed_socket_enters_normal_setup_handoff_only_after_consent(guide, managed_offer, monkeypatch, consent):
    cfg, settings, connector = managed_offer
    before = dict(cfg)
    monkeypatch.setattr('builtins.input', lambda _: consent)
    assert guide.offer() == (20 if consent == 'y' else 0)
    assert cfg == before
    connector.connect.assert_not_called()
    guide.protected_record.assert_called_once_with(allow_pending=True)
    if consent == 'y':
        assert guide.run.call_args.args[:4] == ('/usr/bin/git', '-C', guide.ROOT, 'rev-parse')
        guide.wait_for_installation.assert_called_once_with('reviewed-revision')
    else:
        guide.run.assert_not_called()
        guide.wait_for_installation.assert_not_called()


def test_configured_managed_agent_reconnects_without_human_handoff(guide, managed_offer, monkeypatch):
    cfg, settings, connector = managed_offer
    monkeypatch.setattr(guide.os, 'getuid', lambda: 502)
    monkeypatch.setattr('builtins.input', Mock(side_effect=AssertionError('Agent cannot authorize setup')))
    assert guide.offer() == 0
    connector.connect.assert_called_once_with(guide.POLICY, guide.ROOT / 'server/src/config/local-config.json')
    guide.run.assert_not_called()
    guide.protected_record.assert_not_called()


@pytest.mark.parametrize('mismatch', ['socket', 'custody_uid', 'human_uid', 'record_uid', 'missing_policy'])
def test_managed_mismatch_never_launches_or_rewrites_connection(guide, managed_offer, monkeypatch, mismatch):
    cfg, settings, connector = managed_offer
    if mismatch == 'socket':
        settings['socket_path'] = '/other/agent.sock'
    elif mismatch == 'custody_uid':
        cfg['CUSTODY_UID'] = 999
    elif mismatch == 'human_uid':
        settings['human_uid'] = 999
    elif mismatch == 'record_uid':
        guide.protected_record.return_value = {'human_uid': 999}
    guide.POLICY.write_text(json.dumps(settings))
    if mismatch == 'missing_policy':
        guide.POLICY.unlink()
    before = dict(cfg)
    monkeypatch.setattr('builtins.input', Mock(side_effect=AssertionError('No approval prompt on mismatch')))
    with pytest.raises(ValueError):
        guide.offer()
    assert cfg == before
    connector.connect.assert_not_called()
    guide.run.assert_not_called()


def test_custom_socket_skips_managed_record_even_for_enrolled_human(guide, managed_offer, monkeypatch):
    cfg, _, connector = managed_offer
    cfg['CUSTODY_SOCKET'] = '/custom/service.sock'
    monkeypatch.setattr('builtins.input', Mock(side_effect=AssertionError('No custom service handoff')))
    assert guide.offer() == 0
    guide.protected_record.assert_not_called()
    connector.connect.assert_not_called()
    guide.run.assert_not_called()


def test_claude_handoff_uses_restricted_account(guide, monkeypatch, capsys):
    guide.POLICY.parent.mkdir(parents=True)
    guide.POLICY.write_text(json.dumps({'human_uid': 501}))
    monkeypatch.setattr(guide, 'protected_record', lambda: {'human_uid': 501})
    monkeypatch.setattr(guide, 'owned', Mock())
    monkeypatch.setattr(guide.sys, 'platform', 'darwin')
    monkeypatch.setattr(guide.sys, 'stdin', SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(guide.os, 'geteuid', lambda: 501)
    guide.run.side_effect = None
    guide.claude_terminal()
    args = guide.run.call_args.args
    assert args[:3] == ('/usr/bin/su', '-', 'mangrove-agent')
    assert 'claude-session' in args[-1]
    prompts = capsys.readouterr().out
    assert 'At "Password:", enter the mangrove-agent password you created during Mangrove setup.' in prompts
    assert 'Typing stays hidden (no dots)' in prompts
    assert 'sign in separately' in prompts
    assert guide.run.call_args.kwargs == {}
    monkeypatch.setattr(guide.os, 'geteuid', lambda: 502)
    guide.run.reset_mock()
    with pytest.raises(ValueError, match='enrolled human'):
        guide.claude_terminal()
    guide.run.assert_not_called()


def test_claude_session_clean_environment_and_existing_chat(guide, monkeypatch):
    guide.POLICY.parent.mkdir(parents=True)
    guide.POLICY.write_text(json.dumps({'agent_uid': 502}))
    monkeypatch.setattr(guide, 'protected_record', lambda: {})
    monkeypatch.setattr(guide, 'account', lambda _: SimpleNamespace(pw_uid=502, pw_dir=str(guide.AGENT_HOME)))
    monkeypatch.setattr(guide.os, 'geteuid', lambda: 502)
    monkeypatch.setattr(guide.Path, 'home', lambda: guide.AGENT_HOME)
    monkeypatch.setattr(guide, 'resume', Mock())
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'must-not-inherit')
    guide.run.side_effect = None
    guide.claude_session()
    guide.resume.assert_called_once()
    assert str(guide.run.call_args.args[1]).endswith('/MangroveAgent/scripts/chat.sh')
    env = guide.run.call_args.kwargs['env']
    assert 'ANTHROPIC_API_KEY' not in env
    assert env['HOME'] == '/Users/mangrove-agent'
    monkeypatch.setattr(guide.os, 'geteuid', lambda: 501)
    guide.run.reset_mock()
    with pytest.raises(ValueError, match='restricted account'):
        guide.claude_session()
    guide.run.assert_not_called()


@pytest.mark.parametrize('code,output,reason', [
    (22, 'sensitive body\n404', 'HTTP 404 (approval-key endpoint not found)'),
    (22, '\n503', 'HTTP 503'),
    (6, '\n000', 'DNS lookup failed'),
    (28, '\n000', 'request timed out'),
    (60, '\n000', 'TLS certificate verification failed'),
    (22, 'untrusted status', 'curl exit 22'),
])
def test_approval_key_failure_reports_safe_diagnostic(guide, code, output, reason):
    guide.run.side_effect = guide.subprocess.CalledProcessError(
        code, ['curl', 'private-command'], output=output, stderr='sensitive stderr')
    with pytest.raises(ValueError) as result:
        guide.receipt_public_key({'X402_MANGROVE_ENVIRONMENT': 'dev', 'X402_MANGROVE_BASE_URL': 'https://service.example/api/v1'})
    message = str(result.value)
    assert reason in message
    assert 'No installation was started' in message
    assert 'sensitive' not in message
    assert 'private-command' not in message


@pytest.mark.parametrize('decision,approved', [('INSTALL', True), ('CANCEL', False), ('', False)])
def test_installation_details_do_not_grant_consent(guide, monkeypatch, capsys, decision, approved):
    replies = iter(['DETAILS', decision])
    monkeypatch.setattr('builtins.input', lambda _: next(replies))
    assert guide.approve_installation({'Source revision': 'reviewed-revision'}) is approved
    output = capsys.readouterr().out
    assert 'Source revision: reviewed-revision' in output
    assert 'Viewing details does not approve installation.' in output
    guide.run.assert_not_called()


def test_installation_technical_details_hidden_until_requested(guide, monkeypatch, capsys):
    monkeypatch.setattr('builtins.input', lambda _: 'CANCEL')
    assert guide.approve_installation({'Source SHA-256': 'technical-value'}) is False
    assert 'technical-value' not in capsys.readouterr().out
    guide.run.assert_not_called()



def test_guided_install_logs_diagnostics_and_reports_success_after_checks(guide, capfd):
    def install(args):
        print('low-level configuration diagnostic')
        guide.subprocess.run(['/bin/sh', '-c', 'echo child-diagnostic; echo child-error-diagnostic >&2'], check=True)
    guide.install_with_progress(SimpleNamespace(install=install), SimpleNamespace())
    output = capfd.readouterr()
    assert 'Wallet protection installed' in output.out
    assert 'Account isolation checks passed' in output.out
    assert 'low-level configuration diagnostic' not in output.out
    assert 'child-diagnostic' not in output.out
    assert 'child-error-diagnostic' not in output.err
    logs = list(guide.INSTALL_LOG_DIR.glob('mangrove-custody-install-*.log'))
    assert len(logs) == 1
    assert logs[0].stat().st_mode & 0o777 == 0o600
    log = logs[0].read_text()
    assert 'low-level configuration diagnostic' in log
    assert 'child-diagnostic' in log and 'child-error-diagnostic' in log
    print('terminal restored')
    assert 'terminal restored' in capfd.readouterr().out


def test_guided_install_failure_preserves_log_without_success_claim(guide, capfd):
    def install(args):
        print('private diagnostic details')
        raise ValueError('synthetic socket check failed')
    with pytest.raises(ValueError, match='administrator-only log'):
        guide.install_with_progress(SimpleNamespace(install=install), SimpleNamespace())
    output = capfd.readouterr()
    assert 'Wallet protection installed' not in output.out
    assert 'Account isolation checks passed' not in output.out
    assert 'private diagnostic details' not in output.out
    log = next(guide.INSTALL_LOG_DIR.glob('mangrove-custody-install-*.log')).read_text()
    assert 'synthetic socket check failed' in log
    print('terminal restored after failure')
    assert 'terminal restored after failure' in capfd.readouterr().out


def test_dirty_checkout_reports_actionable_error_without_diff(guide, monkeypatch, tmp_path, capsys):
    import subprocess
    repo = tmp_path / 'repo'
    repo.mkdir()
    def git(*args):
        return subprocess.run(['/usr/bin/git', '-C', str(repo), *args], check=True, capture_output=True, text=True)
    git('init')
    (repo / 'tracked.txt').write_text('original')
    git('add', '.')
    git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'fixture')
    (repo / 'tracked.txt').write_text('PRIVATE_SENTINEL')
    monkeypatch.setattr(guide, 'ROOT', repo)
    monkeypatch.setattr(guide, 'run', lambda *a, **kw: subprocess.run([str(x) for x in a], check=True, **kw))
    with pytest.raises(ValueError, match='uncommitted'):
        guide.clean_revision()
    assert 'PRIVATE_SENTINEL' not in ''.join(capsys.readouterr())


@pytest.mark.parametrize('answer', ['CONTINUE', 'CANCEL', ''])
def test_dirty_update_can_keep_verified_installation_only(guide, monkeypatch, answer, capsys):
    guide.run.side_effect = None
    guide.run.return_value = SimpleNamespace(stdout='b'*40)
    record = {'revision': 'a'*64}
    def dirty():
        raise guide.UncommittedSourceError('Source has uncommitted changes')
    monkeypatch.setattr(guide, 'clean_revision', dirty)
    monkeypatch.setattr('builtins.input', lambda _: answer)
    staged = Mock()
    monkeypatch.setattr(guide, 'stage_and_provision', staged)
    if answer == 'CONTINUE':
        assert guide.review_code_update(record) is record
    else:
        with pytest.raises(KeyboardInterrupt):
            guide.review_code_update(record)
    staged.assert_not_called()
    output = capsys.readouterr().out
    assert 'Wallet software is already installed on this Mac.' in output
    assert 'does not mean a newer release is available' in output
    assert 'scripts/wallet-local-update.py' in output


def test_dirty_update_cannot_skip_pending_recovery(guide, monkeypatch):
    guide.INSTALL.mkdir()
    (guide.INSTALL / '.code-upgrade').write_text('pending')
    guide.run.side_effect = None
    guide.run.return_value = SimpleNamespace(stdout='b'*40)
    def dirty():
        raise guide.UncommittedSourceError('Source has uncommitted changes')
    monkeypatch.setattr(guide, 'clean_revision', dirty)
    monkeypatch.setattr('builtins.input', Mock(side_effect=AssertionError('No bypass prompt')))
    with pytest.raises(ValueError, match='interrupted update'):
        guide.review_code_update({'revision': 'a'*64})


def test_existing_candidate_wait_accepts_retained_installed_revision(guide, managed_offer, monkeypatch):
    guide.protected_record.return_value = {'human_uid': 501, 'revision': 'a'*64}
    monkeypatch.setattr('builtins.input', lambda _: 'y')
    assert guide.offer() == 20
    guide.wait_for_installation.assert_called_once_with(('reviewed-revision', 'a'*64))


def test_retained_version_does_not_accept_unrelated_installation(guide, monkeypatch):
    monkeypatch.setattr(guide, 'protected_record', lambda: {'revision': 'unrelated'})
    with pytest.raises(ValueError, match='requested software revision'):
        guide.verify_installation(('checkout', 'previously-verified-candidate'))
    guide.run.assert_not_called()


def test_incomplete_release_refused_before_creating_accounts(guide, monkeypatch, tmp_path):
    from tests.unit.test_wallet_release import load_release
    monkeypatch.setattr(guide.sys, 'platform', 'darwin')
    monkeypatch.setattr(guide.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(guide.sys.stdin, 'isatty', lambda: True)
    monkeypatch.setenv('SUDO_USER', 'human')
    monkeypatch.setattr(guide, 'account', lambda name: SimpleNamespace(pw_uid=501, pw_name='human'))
    monkeypatch.setattr(guide, 'owned', lambda *a, **kw: None)
    monkeypatch.setattr(guide, 'extract_source', lambda *a: None)
    monkeypatch.setattr(guide, 'module', lambda *a: load_release())
    snapshot = tmp_path / 'approved-source'
    snapshot.write_bytes(b'synthetic incomplete source')
    with pytest.raises(ValueError, match='bundle'):
        guide.provision(snapshot, 'a'*40, {}, hashlib.sha256(snapshot.read_bytes()).hexdigest())
    guide.run.assert_not_called()
    assert not guide.INSTALL.exists()


@pytest.mark.parametrize('flags,expected', [([], False), (['--protect-python-framework'], True)])
def test_provision_cli_requires_explicit_runtime_protection(guide, monkeypatch, flags, expected):
    provision = Mock()
    monkeypatch.setattr(guide, 'provision', provision)
    monkeypatch.setattr(guide.sys, 'argv', ['custody_bootstrap.py', 'provision',
        '--snapshot', '/synthetic/source.tar', '--revision', 'revision',
        '--snapshot-sha256', 'a' * 64, '--routing', '{}', *flags])
    guide.main()
    assert provision.call_args.kwargs == {'protect_python_framework': expected}


def test_runtime_protection_flag_is_not_accepted_for_other_actions(guide, monkeypatch):
    offer = Mock()
    monkeypatch.setattr(guide, 'offer', offer)
    monkeypatch.setattr(guide.sys, 'argv', ['custody_bootstrap.py', 'offer', '--protect-python-framework'])
    with pytest.raises(SystemExit) as error:
        guide.main()
    assert error.value.code == 2
    offer.assert_not_called()

@pytest.mark.parametrize('environment,answer,allowed', [
    ('local', 'BUILD LOCAL', True), ('dev', 'BUILD LOCAL', True),
    ('local', '', False), ('local', 'INSTALL', False), ('prod', 'BUILD LOCAL', False),
])
def test_fresh_dirty_source_requires_explicit_developer_build(guide, monkeypatch, environment, answer, allowed):
    def dirty():
        raise guide.UncommittedSourceError('uncommitted')
    monkeypatch.setattr(guide, 'clean_revision', dirty)
    prompt = Mock(return_value=answer)
    monkeypatch.setattr('builtins.input', prompt)
    if allowed:
        assert guide.review_fresh_source({'X402_MANGROVE_ENVIRONMENT': environment}) is None
    else:
        with pytest.raises((KeyboardInterrupt, guide.UncommittedSourceError)):
            guide.review_fresh_source({'X402_MANGROVE_ENVIRONMENT': environment})
    if environment == 'prod':
        prompt.assert_not_called()
    guide.run.assert_not_called()


def test_fresh_clean_release_needs_no_developer_prompt(guide, monkeypatch):
    monkeypatch.setattr(guide, 'clean_revision', lambda: 'a'*40)
    monkeypatch.setattr('builtins.input', Mock(side_effect=AssertionError('No developer prompt')))
    assert guide.review_fresh_source({'X402_MANGROVE_ENVIRONMENT': 'prod'}) == 'a'*40


@pytest.mark.parametrize('remaining', ['none', 'install', 'home', 'agent', 'custody', 'prod'])
def test_stale_connector_only_ignored_after_complete_local_removal(guide, monkeypatch, tmp_path, remaining):
    home = tmp_path / 'agent-home'
    monkeypatch.setattr(guide, 'AGENT_HOME', home)
    monkeypatch.setattr(guide, 'account', lambda name: SimpleNamespace(pw_name='wrong') if (
        remaining == 'agent' and name == guide.AGENT or remaining == 'custody' and name == '_mangrove_custody') else None)
    if remaining == 'install':
        guide.INSTALL.mkdir()
    if remaining == 'home':
        home.mkdir()
    assert guide.fresh_local_install({'X402_MANGROVE_ENVIRONMENT': 'prod' if remaining == 'prod' else 'local'}) is (remaining == 'none')


@pytest.mark.parametrize('record', [
    {'revision': 'a'*40, 'source_sha256': 'a'*40, 'routing': {'X402_MANGROVE_ENVIRONMENT': 'local'}},
    {'revision': 'b'*64, 'source_sha256': 'a'*64, 'routing': {'X402_MANGROVE_ENVIRONMENT': 'local'}},
    {'revision': 'a'*64, 'source_sha256': 'a'*64, 'routing': {'X402_MANGROVE_ENVIRONMENT': 'prod'}},
])
def test_local_wait_rejects_wrong_protected_candidate(guide, monkeypatch, record):
    monkeypatch.setattr(guide, 'protected_record', lambda: record)
    with pytest.raises(ValueError, match='reviewed local source'):
        guide.verify_installation(guide.LOCAL_SOURCE_REVISION)
    guide.run.assert_not_called()

@pytest.mark.parametrize('approve', [True, False])
def test_fresh_local_build_stages_exact_archive_only_after_install_approval(guide, monkeypatch, approve):
    import hashlib
    monkeypatch.setattr(guide.sys, 'platform', 'darwin')
    monkeypatch.setattr(guide.os, 'geteuid', lambda: 501)
    monkeypatch.setattr(guide.sys.stdin, 'isatty', lambda: True)
    config = {'X402_MANGROVE_ENVIRONMENT': 'local', 'X402_NETWORK': 'eip155:8453',
              'X402_MANGROVE_BASE_URL': 'http://127.0.0.1:5013/api/v1'}
    build = Mock(side_effect=lambda root, revision, snapshot, **kw: snapshot.write_bytes(b'local reviewed archive'))
    monkeypatch.setattr(guide, 'module', lambda name, path: SimpleNamespace(read_config=lambda _: config)
                        if name == 'bootstrap_setup' else SimpleNamespace(build_archive=build))
    monkeypatch.setattr(guide, 'review_fresh_source', lambda _: None)
    def receipt(public):
        public.update(X402_PAY_TO='0x'+'1'*40, X402_BATCH_WITHDRAW_DELAY=86400)
        return 'a'*64
    monkeypatch.setattr(guide, 'receipt_public_key', receipt)
    monkeypatch.setattr(guide, 'prepare_runtime', lambda _: None)
    monkeypatch.setattr(guide, 'approve_installation', lambda details: approve)
    staged = Mock()
    monkeypatch.setattr(guide, 'stage_and_provision', staged)
    monkeypatch.setattr(guide, 'protected_record', lambda: {'revision': 'new'})
    launch = Mock()
    monkeypatch.setattr(guide, 'launch_human_approval', launch)
    monkeypatch.setattr(guide, 'resume_agent', Mock())
    guide.run.side_effect = None
    if approve:
        guide.human()
    else:
        with pytest.raises(KeyboardInterrupt):
            guide.human()
    assert build.call_args.kwargs == {'install_tools': True, 'local_source': True}
    if approve:
        digest = hashlib.sha256(b'local reviewed archive').hexdigest()
        assert staged.call_args.args[1] == staged.call_args.args[3] == digest
        launch.assert_called_once()
    else:
        staged.assert_not_called()
        launch.assert_not_called()


def test_account_only_local_retry_keeps_existing_accounts(guide, monkeypatch, tmp_path):
    home = tmp_path / 'agent-home'
    monkeypatch.setattr(guide, 'AGENT_HOME', home)
    agent = SimpleNamespace(pw_name=guide.AGENT, pw_uid=502, pw_dir=str(home), pw_shell='/bin/zsh')
    custody = SimpleNamespace(pw_name='_mangrove_custody', pw_uid=503, pw_gid=20,
                              pw_dir='/var/empty', pw_shell='/usr/bin/false')
    monkeypatch.setattr(guide.os, 'getuid', lambda: 501)
    monkeypatch.setattr(guide, 'account', lambda name: agent if name == guide.AGENT else custody)
    assert guide.fresh_local_install({'X402_MANGROVE_ENVIRONMENT': 'local'})
    custody.pw_uid = 502
    assert not guide.fresh_local_install({'X402_MANGROVE_ENVIRONMENT': 'local'})
    guide.run.assert_not_called()


@pytest.mark.parametrize('answer', ['UPDATE', ''])
def test_local_update_builds_then_requires_separate_install_consent(guide, monkeypatch, answer):
    import hashlib
    record = {'revision': 'a'*64, 'routing': {'X402_MANGROVE_ENVIRONMENT': 'local'}}
    def dirty():
        raise guide.UncommittedSourceError('uncommitted')
    monkeypatch.setattr(guide, 'clean_revision', dirty)
    guide.run.side_effect = None
    guide.run.return_value = SimpleNamespace(stdout='b'*40)
    build = Mock(side_effect=lambda root, revision, archive, **kw: archive.write_bytes(b'local update'))
    monkeypatch.setattr(guide, 'module', lambda *args: SimpleNamespace(build_archive=build))
    monkeypatch.setattr('builtins.input', Mock(side_effect=['BUILD LOCAL', answer]))
    stage = Mock()
    monkeypatch.setattr(guide, 'stage_and_provision', stage)
    updated = {'revision': hashlib.sha256(b'local update').hexdigest()}
    monkeypatch.setattr(guide, 'protected_record', lambda: updated)
    result = guide.review_code_update(record)
    assert build.call_args.kwargs == {'install_tools': True, 'local_source': True}
    if answer == 'UPDATE':
        assert result == updated
        assert stage.call_args.args[1] == stage.call_args.args[3] == updated['revision']
        assert stage.call_args.kwargs == {'operation': 'upgrade'}
        assert stage.call_args.args[4] == record['routing']
    else:
        assert result is record
        stage.assert_not_called()


def test_local_update_wait_accepts_reviewed_candidate_or_retained_version(guide, managed_offer, monkeypatch):
    cfg, _, _ = managed_offer
    cfg['X402_MANGROVE_ENVIRONMENT'] = 'local'
    guide.protected_record.return_value = {'human_uid': 501, 'revision': 'a'*64}
    def dirty():
        raise guide.UncommittedSourceError('uncommitted')
    monkeypatch.setattr(guide, 'clean_revision', dirty)
    monkeypatch.setattr('builtins.input', lambda _: 'y')
    assert guide.offer() == 20
    guide.wait_for_installation.assert_called_once_with((guide.LOCAL_SOURCE_REVISION, 'a'*64))


@pytest.mark.parametrize('result', ['success', 'failed', 'cancelled'])
def test_attempt_socket_delivers_public_terminal_outcome(guide, monkeypatch, result):
    guide.run.side_effect = None  # Do not open Terminal.
    monkeypatch.setattr(guide, 'owned', lambda *a, **kw: None)
    with guide.SetupAttempt() as attempt:
        address = attempt.directory / 'outcome'
        assert len(os.fsencode(address)) < 104
        assert attempt.directory.stat().st_mode & 0o777 == 0o700
        assert address.stat().st_mode & 0o777 == 0o600
        launcher = (attempt.directory / 'Setup.command').read_text()
        assert str(guide.ROOT / 'scripts/custody-setup.command') in launcher
        try:
            with guide.human_attempt(address, attempt.token):
                assert attempt.outcome() is None
                assert attempt.started
                if result == 'failed':
                    raise ValueError('synthetic failure')
                if result == 'cancelled':
                    raise KeyboardInterrupt
        except (ValueError, KeyboardInterrupt):
            pass
        assert attempt.outcome() == result
    assert not address.parent.exists()


@pytest.mark.parametrize('fault', ['closed', 'wrong_token', 'wrong_root', 'malformed', 'oversized', 'success_before_start'])
def test_attempt_rejects_closed_stale_or_invalid_channel(guide, fault):
    guide.run.side_effect = None
    with guide.SetupAttempt() as attempt:
        client = guide.socket.socket(guide.socket.AF_UNIX, guide.socket.SOCK_STREAM)
        try:
            client.connect(str(attempt.directory / 'outcome'))
            message = {'token': attempt.token, 'root': str(guide.ROOT), 'status': 'started'}
            if fault == 'closed':
                client.close()
            else:
                if fault == 'wrong_token':
                    message['token'] = 'old-attempt'
                elif fault == 'wrong_root':
                    message['root'] = '/other-checkout'
                elif fault == 'success_before_start':
                    message['status'] = 'success'
                payload = json.dumps(message).encode() + b'\n'
                if fault == 'malformed':
                    payload = b'not-json\n'
                elif fault == 'oversized':
                    payload = b'x' * 2049
                client.sendall(payload)
            with pytest.raises(ValueError):
                attempt.outcome()
        finally:
            client.close()


def test_parent_disconnect_does_not_cancel_child_or_mask_success(guide, monkeypatch):
    guide.run.side_effect = None
    monkeypatch.setattr(guide, 'owned', lambda *a, **kw: None)
    completed = []
    attempt = guide.SetupAttempt().__enter__()
    with guide.human_attempt(attempt.directory / 'outcome', attempt.token):
        attempt.outcome()
        attempt.__exit__(None, None, None)
        completed.append(True)
    assert completed == [True]


def test_missing_parent_channel_preserves_independent_child(guide, tmp_path):
    completed = []
    with guide.human_attempt(tmp_path / 'missing/outcome', 'token'):
        completed.append(True)
    assert completed == [True]


@pytest.mark.parametrize('port', [9082, 9083, 9097])
def test_ready_summary_uses_successfully_started_workspace_port(guide, monkeypatch, tmp_path, capsys, port):
    from contextlib import nullcontext
    workspace = tmp_path / 'workspace'
    config = workspace / 'server/src/config/local-config.json'
    config.parent.mkdir(parents=True)
    endpoint = f'http://127.0.0.1:{port}'
    config.write_text(json.dumps({'LOCAL_AGENT_URL': endpoint, 'API_KEYS': 'must-not-display'}))
    launcher = SimpleNamespace(prepare_installed=lambda *a, **kw: workspace, start=lambda *a, **kw: 0)
    lifecycle = SimpleNamespace(coordinate=lambda *a: nullcontext())
    monkeypatch.setattr(guide, 'protected_record', lambda: {})
    monkeypatch.setattr(guide, 'module', lambda name, path: lifecycle if name == 'agent_lifecycle' else launcher)
    guide.resume()
    output = capsys.readouterr().out
    assert 'Local agent: ' + endpoint in output
    assert 'must-not-display' not in output


def test_concurrent_human_setup_guard_blocks_second_installer(guide, monkeypatch):
    monkeypatch.setattr(guide.sys, 'platform', 'darwin')
    monkeypatch.setattr(guide.sys.stdin, 'isatty', lambda: True)
    guide.ROOT.mkdir()
    monkeypatch.setattr(guide, 'owned', lambda *a, **kw: None)
    with guide.human_setup_lock():
        with pytest.raises(ValueError, match='Another administrator'):
            with guide.human_setup_lock():
                pytest.fail('second installer started')
    with guide.human_setup_lock():
        pass  # Retry reuses the persistent owned guard inode.


def test_success_waits_briefly_for_protected_app_to_start(guide, monkeypatch):
    fake_attempt(guide, monkeypatch, ['success', 'success'])
    verify = Mock(side_effect=[ValueError('starting'), None])
    monkeypatch.setattr(guide, 'verify_installation', verify)
    monkeypatch.setattr(guide.time, 'sleep', Mock())
    guide.wait_for_installation('revision')
    assert verify.call_count == 2


@pytest.mark.parametrize('platform_name,euid,interactive', [
    ('linux', 501, True),
    ('darwin', 0, True),
    ('darwin', 501, False),
], ids=['unsupported-platform', 'root', 'noninteractive'])
def test_human_guard_refuses_before_body_or_state(guide, monkeypatch, capsys, platform_name, euid, interactive):
    monkeypatch.setattr(guide.sys, 'platform', platform_name)
    monkeypatch.setattr(guide.os, 'geteuid', lambda: euid)
    monkeypatch.setattr(guide.sys.stdin, 'isatty', lambda: interactive)
    monkeypatch.setattr(guide.sys, 'argv', ['custody_bootstrap.py', 'human'])
    monkeypatch.setattr(guide, 'human', Mock())
    assert guide.main() == 1
    assert 'independent human macOS Terminal, without sudo' in capsys.readouterr().err
    guide.human.assert_not_called()
    guide.run.assert_not_called()
    assert not guide.ROOT.exists()
