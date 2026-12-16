"""Guided client provisioning: real Git copies, safe reruns, no wallet mutations."""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def launcher():
    spec = importlib.util.spec_from_file_location('payment_wallet_setup', ROOT / 'scripts/setup-payment-wallet.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def source(tmp_path):
    repo = tmp_path / 'source'
    repo.mkdir()
    (repo / 'scripts').mkdir()
    (repo / 'scripts/setup-payment-wallet.py').write_bytes((ROOT / 'scripts/setup-payment-wallet.py').read_bytes())
    (repo / 'server/src/config').mkdir(parents=True)
    (repo / 'server/src/config/local-example-config.json').write_bytes(
        (ROOT / 'server/src/config/local-example-config.json').read_bytes())
    (repo / '.gitignore').write_text('agent-data/\nserver/src/config/local-config.json\n')
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(repo), '-c', 'user.name=Acceptance', '-c', 'user.email=acceptance@example.invalid',
                    'commit', '-qm', 'Fixture source'], check=True)
    # Synthetic private state must never cross into the new user installation.
    (repo / 'agent-data').mkdir()
    (repo / 'agent-data/wallet-setup.json').write_text('private-checkpoint-sentinel')
    (repo / 'server/src/config/local-config.json').write_text('private-config-sentinel')
    return repo


def test_real_git_provision_excludes_private_state_and_resumes(launcher, source, tmp_path):
    target = tmp_path / 'installed'
    revision = launcher.source_revision(source)
    launcher.provision(source, target, revision, repository=str(source))
    assert launcher.git(target, 'rev-parse', 'HEAD') == revision
    assert not (target / launcher.CONFIG).exists()
    assert not (target / 'agent-data').exists()
    assert target.stat().st_mode & 0o777 == 0o700
    launcher.configure(target, 'mainnet')
    before = (target / launcher.CONFIG).read_bytes()
    launcher.provision(source, target, revision, repository=str(source))
    launcher.configure(target, None)
    assert (target / launcher.CONFIG).read_bytes() == before


def test_wrong_identity_refuses_before_any_work(launcher, tmp_path, monkeypatch):
    target = tmp_path / 'must-not-exist'
    monkeypatch.setattr(launcher.custody, 'inspect_policy', Mock(side_effect=ValueError('wrong UID')))
    probe = Mock()
    monkeypatch.setattr(launcher.custody, 'verify_socket', probe)
    with pytest.raises(launcher.SetupError, match='Protected policy and restricted-account verification failed'):
        launcher.prepare(Path('/policy'), target, 'mainnet')
    assert not target.exists()
    probe.assert_not_called()


def test_service_refusal_precedes_clone_or_config(launcher, tmp_path, monkeypatch):
    target = tmp_path / 'must-not-exist'
    monkeypatch.setattr(launcher.custody, 'inspect_policy', lambda _: {})
    monkeypatch.setattr(launcher.custody, 'verify_socket', Mock(side_effect=ValueError('service refused')))
    with pytest.raises(launcher.SetupError, match='Custody socket connection and peer verification failed'):
        launcher.prepare(Path('/policy'), target, None)
    assert not target.exists()


def test_unknown_destination_and_symlink_are_preserved(launcher, tmp_path):
    home = tmp_path.resolve()
    original = home / 'existing'
    original.mkdir(mode=0o700)
    sentinel = original / 'important'
    sentinel.write_text('preserved')
    with pytest.raises(OSError):
        launcher.destination(home, original)
    alias = home / 'alias'
    alias.symlink_to(original)
    with pytest.raises(ValueError):
        launcher.destination(home, alias)
    assert sentinel.read_text() == 'preserved'


def test_unpublished_revision_never_activates_destination(launcher, source, tmp_path):
    target = tmp_path / 'installed'
    with pytest.raises(subprocess.CalledProcessError):
        launcher.provision(source, target, '0' * 40, repository=str(source))
    assert not target.exists()
    assert not list(tmp_path.glob('.mangrove-setup-*'))


@pytest.mark.parametrize('selection, expected', [(None, 'eip155:8453'), ('mainnet', 'eip155:8453')])
def test_fresh_network_auth_and_port_are_safe(launcher, source, selection, expected):
    (source / launcher.CONFIG).unlink()
    cfg = launcher.configure(source, selection)
    assert cfg['X402_NETWORK'] == expected
    assert cfg['X402_PAYER_WALLET'] == ''
    assert cfg['AUTH_ENABLED'] is True and len(cfg['API_KEYS']) >= 32
    assert cfg['MANGROVE_API_KEY'] == ''
    assert cfg['LOCAL_AGENT_URL'].startswith('http://127.0.0.1:')
    assert int(cfg['LOCAL_AGENT_URL'].rsplit(':', 1)[1]) >= 9082
    assert (source / launcher.CONFIG).stat().st_mode & 0o777 == 0o600


def test_rerun_preserves_network_credentials_payer_and_budget(launcher, source):
    path = source / launcher.CONFIG
    path.unlink()
    cfg = launcher.configure(source, 'testnet', public_routing={'X402_MANGROVE_ENVIRONMENT': 'local'})
    cfg.update(X402_PAYER_WALLET='public-sentinel', X402_SPEND_CAP_USD=0.01)
    launcher.atomic_config(cfg, path)
    before = path.read_bytes()
    assert launcher.configure(source, None) == cfg
    assert path.read_bytes() == before
    with pytest.raises(launcher.SetupError, match='network differs'):
        launcher.configure(source, 'mainnet')
    assert path.read_bytes() == before


def test_existing_config_symlink_is_refused(launcher, source, tmp_path):
    path = source / launcher.CONFIG
    path.unlink()
    other = tmp_path / 'other.json'
    other.write_text('preserve')
    path.symlink_to(other)
    with pytest.raises(ValueError):
        launcher.configure(source, None)
    assert other.read_text() == 'preserve'


def test_busy_default_port_selects_another(launcher):
    with launcher.socket.socket() as listener:
        try:
            listener.bind(('127.0.0.1', 9082))
        except OSError:
            pass  # An existing listener provides the same refusal evidence.
        assert launcher.free_port() != 9082


def test_prepare_wires_only_verified_custody(launcher, source, tmp_path, monkeypatch):
    settings = {'agent_uid': os.geteuid(), 'custody_uid': 991, 'socket_path': '/protected/custody.sock'}
    monkeypatch.setattr(launcher.custody, 'inspect_policy', lambda _: settings)
    monkeypatch.setattr(launcher.custody, 'verify_socket', Mock())
    monkeypatch.setattr(launcher, 'installed_routing', lambda: None)
    real_provision = launcher.provision
    monkeypatch.setattr(launcher, 'provision', lambda src, dst, rev: real_provision(src, dst, rev, repository=str(source)))
    home = tmp_path.resolve()
    target = home / 'installed'
    launcher.prepare(Path('/policy'), target, None, source=source, home=home)
    cfg = json.loads((target / launcher.CONFIG).read_text())
    assert cfg['CUSTODY_SOCKET'] == settings['socket_path']
    assert cfg['CUSTODY_UID'] == 991


def _prepare_with_installed_routing(launcher, source, tmp_path, monkeypatch, routing, selection=None):
    settings = {'agent_uid': os.geteuid(), 'custody_uid': 991, 'socket_path': '/protected/custody.sock'}
    monkeypatch.setattr(launcher.custody, 'inspect_policy', lambda _: settings)
    monkeypatch.setattr(launcher.custody, 'verify_socket', Mock())
    connect = Mock()
    monkeypatch.setattr(launcher.custody, 'connect', connect)
    monkeypatch.setattr(launcher, 'installed_routing', lambda: routing)
    real_provision = launcher.provision
    monkeypatch.setattr(launcher, 'provision', lambda src, dst, rev: real_provision(src, dst, rev, repository=str(source)))
    home = tmp_path.resolve()
    target = home / 'installed'
    launcher.prepare(Path('/policy'), target, selection, source=source, home=home)
    return json.loads((target / launcher.CONFIG).read_text()), connect


def test_prepare_follows_installed_local_custody_network(launcher, source, tmp_path, monkeypatch):
    routing = {'X402_MANGROVE_ENVIRONMENT': 'local', 'X402_NETWORK': 'eip155:84532'}
    cfg, connect = _prepare_with_installed_routing(launcher, source, tmp_path, monkeypatch, routing)
    assert cfg['X402_NETWORK'] == 'eip155:84532'
    assert cfg['X402_MANGROVE_ENVIRONMENT'] == 'local'
    connect.assert_called_once()


def test_prepare_refuses_saved_network_that_differs_from_installed_custody(launcher, source, tmp_path, monkeypatch):
    saved, _ = _prepare_with_installed_routing(launcher, source, tmp_path, monkeypatch, None, selection='mainnet')
    assert saved['X402_NETWORK'] == 'eip155:8453'
    target = tmp_path.resolve() / 'installed'
    before = (target / launcher.CONFIG).read_bytes()
    monkeypatch.setattr(launcher, 'installed_routing',
                        lambda: {'X402_MANGROVE_ENVIRONMENT': 'local', 'X402_NETWORK': 'eip155:84532'})
    monkeypatch.setattr(launcher, 'destination', lambda *_: None)  # Existing installation is resumed.
    monkeypatch.setattr(launcher, 'provision', lambda *_: None)
    with pytest.raises(launcher.SetupError, match='networks differ'):
        launcher.prepare(Path('/policy'), target, None, source=source, home=tmp_path.resolve())
    assert (target / launcher.CONFIG).read_bytes() == before


@pytest.mark.parametrize('environment, expected', [('local', 'eip155:84532'), ('dev', 'eip155:8453'), ('prod', 'eip155:8453')])
def test_fresh_config_network_follows_service_environment_not_example(launcher, source, environment, expected):
    (source / launcher.CONFIG).unlink()
    cfg = launcher.configure(source, None, public_routing={'X402_MANGROVE_ENVIRONMENT': environment})
    assert cfg['X402_NETWORK'] == expected


def test_noninteractive_wallet_setup_refuses_before_mutation(tmp_path):
    result = subprocess.run(['/bin/bash', str(ROOT / 'scripts/setup.sh'), '--auth', 'x402', '--yes', '--wallet-setup'],
                            input='', capture_output=True, text=True, cwd=tmp_path)
    assert result.returncode != 0
    assert 'interactive terminal' in result.stderr


@pytest.mark.skipif(sys.platform != 'darwin', reason='Real macOS home ACL regression')
def test_native_default_home_acl_is_preserved_and_grants_are_refused(launcher, tmp_path):
    home = tmp_path / 'home'
    home.mkdir(mode=0o750)
    subprocess.run(['/bin/chmod', '+a', 'everyone deny delete', str(home)], check=True)
    before = subprocess.check_output(['/bin/ls', '-lde', str(home)])
    try:
        # The custody check continues to reject this ACL, as designed.
        with pytest.raises(ValueError, match='extended ACL'):
            launcher.custody.check_owned_path(home, owner=os.geteuid())
        launcher.check_home(home, owner=os.geteuid())
        assert subprocess.check_output(['/bin/ls', '-lde', str(home)]) == before
        subprocess.run(['/bin/chmod', '+a', 'everyone allow write,add_file', str(home)], check=True)
        with pytest.raises(launcher.SetupError, match='unsupported ACL'):
            launcher.check_home(home, owner=os.geteuid())
    finally:
        # Only the synthetic test directory; never alter an actual login home.
        subprocess.run(['/bin/chmod', '-N', str(home)], check=True)


def test_home_owner_mode_and_symlink_checks_remain_strict(launcher, tmp_path):
    home = tmp_path / 'home'
    home.mkdir(mode=0o700)
    with pytest.raises(launcher.SetupError, match='owned directory'):
        launcher.check_home(home, owner=os.geteuid() + 1)
    alias = tmp_path / 'alias'
    alias.symlink_to(home)
    with pytest.raises(launcher.SetupError, match='owned directory'):
        launcher.check_home(alias, owner=os.geteuid())
    home.chmod(0o770)
    with pytest.raises(launcher.SetupError, match='owned directory'):
        launcher.check_home(home, owner=os.geteuid())


def test_step_error_names_failure_without_printing_captured_output(launcher):
    failure = subprocess.CalledProcessError(128, ['git'], output='private-output-sentinel', stderr='private-error-sentinel')
    with pytest.raises(launcher.SetupError) as caught:
        launcher.checked_step('Reading the reviewed source checkout', Mock(side_effect=failure))
    assert 'Reading the reviewed source checkout failed (command exit 128)' in str(caught.value)
    assert 'sentinel' not in str(caught.value)


@pytest.fixture
def installed_source(launcher, tmp_path, monkeypatch):
    from types import SimpleNamespace
    home = tmp_path / 'home'
    home.mkdir(mode=0o700)
    template = tmp_path / 'protected-template'
    (template / 'scripts').mkdir(parents=True)
    (template / 'scripts/custody_upgrade.py').write_bytes((ROOT / 'scripts/custody_upgrade.py').read_bytes())
    (template / 'server/src/config').mkdir(parents=True)
    (template / 'server/src/config/local-example-config.json').write_bytes((ROOT / 'server/src/config/local-example-config.json').read_bytes())
    monkeypatch.setattr(launcher.pwd, 'getpwuid', lambda _: SimpleNamespace(pw_name='restricted', pw_dir=str(home)))
    monkeypatch.setattr(Path, 'home', lambda: home)
    monkeypatch.setattr(launcher.custody, 'inspect_policy', lambda _: {})
    monkeypatch.setattr(launcher.custody, 'verify_socket', lambda _: None)
    monkeypatch.setattr(launcher.custody, 'connect', Mock())
    record = {'agent_user': 'restricted', 'revision': 'a' * 40,
              'routing': {'X402_NETWORK': 'eip155:84532', 'X402_MANGROVE_ENVIRONMENT': 'local',
                          'X402_MANGROVE_BASE_URL': 'http://127.0.0.1:5013/api/v1'}}
    return home, template, record


def test_snapshot_uses_shared_configuration_preserves_rerun_and_private_state(launcher, installed_source):
    home, template, record = installed_source
    (template / 'agent-data').mkdir()
    (template / 'agent-data/secret').write_text('synthetic private sentinel')
    (template / 'server/src/config/local-config.json').write_text('synthetic private config')
    target = launcher.prepare_installed(Path('/policy'), template, record, owned=lambda *a, **k: None, history=template.parent / 'history')
    assert target == home / 'MangroveAgent'
    assert not (target / 'agent-data').exists()
    cfg = launcher.read_config(target / launcher.CONFIG)
    assert cfg['X402_MANGROVE_BASE_URL'] == record['routing']['X402_MANGROVE_BASE_URL']
    assert cfg['X402_NETWORK'] == 'eip155:84532'
    cfg.update(X402_PAYER_WALLET='public-payer', X402_SPEND_CAP_USD=10, LOCAL_AGENT_URL='http://127.0.0.1:9091')
    launcher.atomic_config(cfg, target / launcher.CONFIG)
    before = (target / launcher.CONFIG).read_bytes()
    (target / 'agent-data').mkdir()
    journal = target / 'agent-data/payment-journal'
    journal.write_text('synthetic pending operation')
    launcher.prepare_installed(Path('/policy'), template, record, owned=lambda *a, **k: None, history=template.parent / 'history')
    assert (target / launcher.CONFIG).read_bytes() == before
    assert journal.read_text() == 'synthetic pending operation'


def test_network_profile_gets_distinct_workspace_and_preserves_original(launcher, installed_source):
    home, template, record = installed_source
    original = launcher.prepare_installed(Path('/policy'), template, record, owned=lambda *a, **k: None,
                                          history=template.parent / 'history')
    original_config = (original / launcher.CONFIG).read_bytes()
    mainnet = {**record, 'workspace_name': 'MangroveAgent-mainnet',
               'routing': {**record['routing'], 'X402_NETWORK': 'eip155:8453',
                           'X402_USDC_CONTRACT': launcher.NETWORKS['mainnet'][1]}}
    target = launcher.prepare_installed(Path('/policy'), template, mainnet, owned=lambda *a, **k: None,
                                       history=template.parent / 'history')
    assert target == home / 'MangroveAgent-mainnet'
    assert launcher.read_config(target / launcher.CONFIG)['X402_NETWORK'] == 'eip155:8453'
    assert (original / launcher.CONFIG).read_bytes() == original_config
    with pytest.raises(launcher.SetupError, match='networks differ'):
        launcher.prepare_installed(Path('/policy'), template, {**mainnet, 'workspace_name': 'MangroveAgent'},
                                   owned=lambda *a, **k: None, history=template.parent / 'history')
    assert (original / launcher.CONFIG).read_bytes() == original_config


def test_snapshot_interruption_never_activates_partial_destination(launcher, installed_source, monkeypatch):
    home, template, record = installed_source
    monkeypatch.setattr(launcher.shutil, 'copytree', Mock(side_effect=OSError('interrupted')))
    with pytest.raises(OSError, match='interrupted'):
        launcher.prepare_installed(Path('/policy'), template, record, owned=lambda *a, **k: None, history=template.parent / 'history')
    assert not (home / 'MangroveAgent').exists()
    assert not list(home.glob('.mangrove-setup-*'))


def test_snapshot_unknown_directory_is_not_adopted(launcher, installed_source):
    home, template, record = installed_source
    target = home / 'MangroveAgent'
    target.mkdir()
    (target / 'important').write_text('preserve')
    with pytest.raises(FileNotFoundError):
        launcher.prepare_installed(Path('/policy'), template, record, owned=lambda *a, **k: None, history=template.parent / 'history')
    assert (target / 'important').read_text() == 'preserve'
    assert not (target / launcher.CONFIG).exists()


def test_shared_start_drops_human_credentials_and_never_requests_elevation(launcher, tmp_path, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(launcher.pwd, 'getpwuid', lambda _: SimpleNamespace(pw_name='restricted', pw_dir='/Users/restricted'))
    monkeypatch.setenv('SUDO_USER', 'human')
    monkeypatch.setenv('API_KEYS', 'private-sentinel')
    run = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(launcher.subprocess, 'run', run)
    assert launcher.start(tmp_path, interactive=True, python='/protected/bin/python') == 0
    args, kwargs = run.call_args
    assert args[0][0] == '/bin/bash'
    assert '--wallet-setup' in args[0] and '--yes' in args[0]
    assert 'SUDO_USER' not in kwargs['env'] and 'API_KEYS' not in kwargs['env']
    assert kwargs['env']['USER'] == 'restricted'
    assert kwargs['env']['PATH'].startswith('/protected/bin:')
