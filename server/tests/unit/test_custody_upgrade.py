"""Reviewed code upgrades with synthetic source/state; no native services or sudo."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

OLD = '1' * 40
NEW = '2' * 40
DIGEST = 'a' * 64


@pytest.fixture
def upgrade_module():
    path = Path(__file__).resolve().parents[3] / 'scripts/custody_upgrade.py'
    spec = importlib.util.spec_from_file_location('synthetic_custody_upgrade', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write(tree, name, text):
    path = tree / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.fixture
def installation(upgrade_module, tmp_path):
    old = tmp_path / 'old-source'
    write(old, 'server/requirements-custody.lock', 'unchanged pinned dependencies')
    write(old, 'server/src/version.py', 'old code')
    write(old, 'server/src/config/local-example-config.json', '{"public_default":true}')
    write(old, 'scripts/old.py', 'old script')
    from tests.unit.test_wallet_release import complete_source
    complete_source(old)
    root = tmp_path / 'installed'
    app = root / 'app'
    shutil.copytree(old, app)
    write(app, '.venv/bin/python', 'existing immutable runtime')
    config = write(app, 'server/src/config/custody-config.json', '{"private":"synthetic-config-marker"}')
    config.chmod(0o600)
    shutil.copytree(old, root / 'client-template')
    source = tmp_path / 'reviewed-source'
    shutil.copytree(old, source)
    write(source, 'server/src/version.py', 'new code')
    (source / 'scripts/old.py').unlink()
    write(source, 'scripts/new.py', 'new script')
    state = root / 'state'
    for name in ('wallets.db', 'policy.db', 'master.key', 'daemon.lock'):
        write(state, name, 'synthetic ' + name)
    settings = {'agent_uid': 503, 'custody_uid': 502, 'human_uid': 501,
                'state_dir': str(state), 'socket_path': str(root / 'run/agent.sock'),
                'policy': {'spending': 'preserve'}, 'installation_consent': {'id': 'keep-original'}}
    policy = write(root, 'configuration/policy.json', json.dumps(settings))
    record = {'version': 1, 'revision': OLD, 'agent_user': 'mangrove-agent', 'human_uid': 501,
              'routing': {'X402_MANGROVE_ENVIRONMENT': 'local'}, 'installation_consent': 'preserve-original'}
    record_path = write(root, 'setup.json', json.dumps(record, indent=2)+'\n')
    def owned(path, *_args, **_kwargs):
        assert Path(path).exists() and not Path(path).is_symlink()
    operations = []
    def make():
        updater = upgrade_module.ProtectedUpgrade(root, source, owned, Mock(side_effect=AssertionError('No native commands')))
        updater.verify_public_sources = Mock()
        updater.stop = lambda: operations.append('stop')
        updater.start = lambda: operations.append('start')
        updater.probe = lambda: operations.append('probe:'+(app / 'server/src/version.py').read_text())
        return updater
    return SimpleNamespace(root=root, app=app, source=source, old=old, state=state, policy=policy,
                           config=config, record=record_path, owned=owned, make=make, operations=operations)


def private_snapshot(i):
    return {str(path.relative_to(i.root)): (path.read_bytes(), path.stat().st_mode & 0o777)
            for path in [i.policy, i.config, i.app / '.venv/bin/python', *i.state.iterdir()]}


def test_code_update_preserves_private_state_config_runtime_and_consent(installation):
    i = installation
    before = private_snapshot(i)
    i.make().apply(NEW, DIGEST)
    assert private_snapshot(i) == before
    assert (i.app / 'server/src/version.py').read_text() == 'new code'
    assert (i.app / 'scripts/new.py').exists() and not (i.app / 'scripts/old.py').exists()
    record = json.loads(i.record.read_text())
    assert record['revision'] == NEW and record['source_sha256'] == DIGEST
    assert record['installation_consent'] == 'preserve-original'
    assert (i.root / 'source-history' / OLD / 'server/src/version.py').read_text() == 'old code'
    assert i.operations == ['stop', 'start', 'probe:new code']
    assert not (i.root / '.code-upgrade').exists()
    assert len(list((i.root / 'code-backups').iterdir())) == 1


def test_dependency_change_refuses_before_service_or_code_mutation(installation):
    i = installation
    write(i.source, 'server/requirements-custody.lock', 'changed dependency')
    before = private_snapshot(i)
    with pytest.raises(ValueError, match='dependency changes'):
        i.make().apply(NEW, DIGEST)
    assert private_snapshot(i) == before and i.operations == []
    assert (i.app / 'server/src/version.py').read_text() == 'old code'
    assert not (i.root / '.code-upgrade').exists()


@pytest.mark.parametrize('failure', [None, 'build', 'readiness', 'interrupted_runtime_move'])
def test_explicit_runtime_upgrade_keeps_state_and_recovers_code_and_runtime_together(installation, failure):
    i = installation
    write(i.source, 'server/requirements-custody.lock', 'new pinned dependencies')
    updater = i.make()
    updater.upgrade_dependencies = True
    before = private_snapshot(i)
    def build():
        write(updater.work, 'new-runtime/bin/python', 'new pinned runtime')
        if failure == 'build':
            raise ValueError('synthetic build failure')
    updater._prepare_runtime = build
    old_probe = updater.probe
    def probe():
        if (i.app / 'server/src/version.py').read_text() == 'new code':
            assert (i.app / '.venv/bin/python').read_text() == 'new pinned runtime'
            if failure == 'readiness':
                (i.state / 'policy.db').write_text('durable new event')
                raise ValueError('synthetic readiness failure')
        else:
            assert (i.app / '.venv/bin/python').read_text() == 'existing immutable runtime'
        old_probe()
    updater.probe = probe
    if failure == 'interrupted_runtime_move':
        def interrupt():
            for name, destination in updater._components():
                os.rename(destination, updater.work / ('old-' + name))
                if name == 'runtime':
                    # Simulate a process interruption after moving the old venv.
                    raise ValueError('synthetic interrupted runtime move')
                os.rename(updater.work / ('new-' + name), destination)
        updater._swap = interrupt
    if failure:
        with pytest.raises(ValueError, match='synthetic'):
            updater.apply(NEW, DIGEST)
        assert (i.app / 'server/src/version.py').read_text() == 'old code'
        assert (i.app / '.venv/bin/python').read_bytes() == before['app/.venv/bin/python'][0]
        assert json.loads(i.record.read_text())['revision'] == OLD
        if failure == 'build':
            assert i.operations == []
    else:
        updater.apply(NEW, DIGEST)
        assert (i.app / '.venv/bin/python').read_text() == 'new pinned runtime'
        backups = list((i.root / 'code-backups').iterdir())
        assert (backups[0] / 'old-runtime/bin/python').read_bytes() == before['app/.venv/bin/python'][0]
    after = private_snapshot(i)
    for name, value in before.items():
        if name == 'app/.venv/bin/python' or (failure == 'readiness' and name == 'state/policy.db'):
            continue
        assert after[name] == value
    if failure == 'readiness':
        assert (i.state / 'policy.db').read_text() == 'durable new event'
    assert not updater.work.exists()


def test_code_only_recovery_restores_interrupted_runtime_transaction(installation):
    i = installation
    updater = i.make()
    updater.upgrade_dependencies = True
    updater._prepare_runtime = lambda: write(updater.work, 'new-runtime/bin/python', 'new runtime')
    updater._inspect()
    updater._prepare(NEW, DIGEST)
    updater._swap()
    recovery = i.make()  # Default code-only caller must still restore the venv.
    recovery._inspect()
    recovery.recover()
    assert (i.app / '.venv/bin/python').read_text() == 'existing immutable runtime'
    assert (i.app / 'server/src/version.py').read_text() == 'old code'


def test_runtime_preflight_creates_no_private_bytecode_in_public_application(installation):
    """Exercise the real isolated interpreter under the root stager's umask."""
    i = installation
    updater = i.make()
    updater.work.mkdir(mode=0o700)
    write(i.source, 'scripts/setup-custody-macos.py', 'def runtime_plan(path): pass\n')
    write(updater.work, 'new-server/src/custody/runtime_check.py',
          'def check_identity_encoding(): pass\n')
    write(updater.work, 'new-server/src/__init__.py', '')
    write(updater.work, 'new-server/src/custody/__init__.py', '')
    calls = []
    def runner(*args, **kwargs):
        calls.append(args)
        if 'venv' in args:
            write(updater.work, 'new-runtime/bin/python', 'synthetic-runtime')
        elif '-c' in args:
            # Use the test interpreter for the exact preflight flags and
            # synthetic public module, without installing or opening custody.
            subprocess.run([sys.executable, *map(str, args[1:])], check=True, **kwargs)
    updater.run = runner
    previous_umask = os.umask(0o077)
    try:
        updater._prepare_runtime()
    finally:
        os.umask(previous_umask)
    assert any('-c' in call for call in calls)
    assert not list((updater.work / 'new-server').rglob('__pycache__'))


@pytest.mark.parametrize('kind', ['valid', 'stale', 'private_text', 'symlink'])
def test_startup_diagnostic_is_current_bounded_and_allowlisted(installation, capsys, kind):
    i = installation
    updater = i.make()
    updater._inspect()
    updater.settings['custody_uid'] = os.geteuid()
    updater.started_at_ns = 100
    record = {'version': 1, 'at_ns': 101, 'stage': 'database', 'error': 'OperationalError',
              'extra': 'synthetic-private-value'}
    if kind == 'stale':
        record['at_ns'] = 99
    elif kind == 'private_text':
        record['error'] = 'synthetic-private-value'
    path = write(i.root, 'run/startup-status.json', json.dumps(record))
    path.chmod(0o644)
    if kind == 'symlink':
        destination = path.with_name('other.json')
        path.rename(destination)
        path.symlink_to(destination)
    updater._startup_diagnostic()
    output = capsys.readouterr().out
    assert 'synthetic-private-value' not in output
    if kind == 'valid':
        assert 'stage=database, error=OperationalError' in output
    else:
        assert 'unavailable' in output


def test_failed_new_code_readiness_rolls_back_code_not_new_durable_data(installation):
    i = installation
    before_record = i.record.read_bytes()
    updater = i.make()
    def probe():
        if (i.app / 'server/src/version.py').read_text() == 'new code':
            (i.state / 'policy.db').write_bytes(b'synthetic durable approval completed during startup')
            raise ValueError('synthetic readiness failure')
        i.operations.append('old readiness restored')
    updater.probe = probe
    with pytest.raises(ValueError, match='readiness failure'):
        updater.apply(NEW, DIGEST)
    assert (i.app / 'server/src/version.py').read_text() == 'old code'
    assert i.record.read_bytes() == before_record
    assert (i.state / 'policy.db').read_bytes() == b'synthetic durable approval completed during startup'
    assert i.config.read_text() == '{"private":"synthetic-config-marker"}'
    assert 'old readiness restored' in i.operations
    assert not (i.root / '.code-upgrade').exists()


def test_interrupted_multi_directory_swap_recovers_then_applies_reviewed_update(installation, upgrade_module):
    i = installation
    updater = i.make()
    updater._inspect()
    updater._prepare(NEW, DIGEST)
    transaction = json.loads(updater.journal.read_text())
    transaction['phase'] = 'swapping'
    upgrade_module.atomic_json(updater.journal, transaction)
    for name in ('server', 'scripts'):
        os.rename(i.app / name, updater.work / ('old-'+name))
        os.rename(updater.work / ('new-'+name), i.app / name)
    os.rename(updater.template, updater.work / 'old-template')
    before = private_snapshot(i)
    i.make().apply(NEW, DIGEST)
    assert private_snapshot(i) == before
    assert i.operations == ['stop', 'start', 'probe:old code', 'stop', 'start', 'probe:new code']
    assert json.loads(i.record.read_text())['revision'] == NEW


def test_unfinished_preparation_is_discarded_without_restarting_old_service(installation):
    i = installation
    work = i.root / '.code-upgrade'
    (work / 'new-server').mkdir(parents=True)
    (work / 'new-server/partial').write_text('unfinished copied source')
    i.make().apply(NEW, DIGEST)
    assert i.operations == ['stop', 'start', 'probe:new code']


def test_private_state_inside_replaced_code_tree_refuses_upgrade(installation):
    i = installation
    settings = json.loads(i.policy.read_text())
    settings['state_dir'] = str(i.app / 'server/legacy-private-state')
    i.policy.write_text(json.dumps(settings))
    with pytest.raises(ValueError, match='Private custody state'):
        i.make().apply(NEW, DIGEST)
    assert i.operations == []


def workspace(i, tmp_path):
    target = tmp_path / 'agent-workspace'
    shutil.copytree(i.old, target)
    marker = write(target, '.custody-workspace.json', json.dumps({'revision': OLD}))
    write(target, 'server/src/config/local-config.json', '{"wallet":"synthetic-existing-wallet"}')
    write(target, 'agent-data/agent.db', 'synthetic signed ledger and pending requests')
    write(target, '.venv/bin/python', 'agent virtualenv')
    write(target, 'notes.txt', 'user notes')
    return target, marker


def test_workspace_update_preserves_local_state_and_untracked_files(installation, upgrade_module, tmp_path):
    i = installation
    target, marker = workspace(i, tmp_path)
    i.make().apply(NEW, DIGEST)
    preserved = {name: (target / name).read_bytes() for name in ('server/src/config/local-config.json', 'agent-data/agent.db', '.venv/bin/python', 'notes.txt')}
    upgrade_module.update_workspace(target, i.root / 'client-template', i.root / 'source-history', NEW, marker, i.owned)
    assert {name: (target / name).read_bytes() for name in preserved} == preserved
    assert (target / 'server/src/version.py').read_text() == 'new code'
    assert (target / 'scripts/new.py').exists() and not (target / 'scripts/old.py').exists()
    assert json.loads(marker.read_text()) == {'revision': NEW}


def test_workspace_edited_code_refuses_before_overwrite(installation, upgrade_module, tmp_path):
    i = installation
    target, marker = workspace(i, tmp_path)
    (target / 'server/src/version.py').write_text('user-edited source')
    before = marker.read_bytes()
    i.make().apply(NEW, DIGEST)
    with pytest.raises(ValueError, match='edited'):
        upgrade_module.update_workspace(target, i.root / 'client-template', i.root / 'source-history', NEW, marker, i.owned)
    assert (target / 'server/src/version.py').read_text() == 'user-edited source'
    assert marker.read_bytes() == before and not (target / 'scripts/new.py').exists()


def test_workspace_partial_update_resumes_without_restarting_period(installation, upgrade_module, tmp_path):
    i = installation
    target, marker = workspace(i, tmp_path)
    i.make().apply(NEW, DIGEST)
    marker.write_text(json.dumps({'revision': OLD, 'updating_to': NEW}))
    (target / 'server/src/version.py').write_text('new code')
    upgrade_module.update_workspace(target, i.root / 'client-template', i.root / 'source-history', NEW, marker, i.owned)
    assert json.loads(marker.read_text()) == {'revision': NEW}
    assert (target / 'agent-data/agent.db').read_text() == 'synthetic signed ledger and pending requests'


def test_workspace_symlink_and_untracked_collision_are_not_overwritten(installation, upgrade_module, tmp_path):
    i = installation
    target, marker = workspace(i, tmp_path)
    i.make().apply(NEW, DIGEST)
    outside = write(tmp_path, 'outside.py', 'keep me')
    (target / 'scripts/new.py').symlink_to(outside)
    with pytest.raises(ValueError, match='symlink'):
        upgrade_module.update_workspace(target, i.root / 'client-template', i.root / 'source-history', NEW, marker, i.owned)
    assert outside.read_text() == 'keep me'
    (target / 'scripts/new.py').unlink()
    (target / 'scripts/new.py').write_text('local untracked work')
    with pytest.raises(ValueError, match='conflicting'):
        upgrade_module.update_workspace(target, i.root / 'client-template', i.root / 'source-history', NEW, marker, i.owned)
    assert (target / 'scripts/new.py').read_text() == 'local untracked work'


def test_service_restart_requires_exact_protected_definition(installation, upgrade_module, monkeypatch, tmp_path):
    import plistlib
    i = installation
    updater = upgrade_module.ProtectedUpgrade(i.root, i.source, i.owned, Mock())
    updater._inspect()
    updater.plist = tmp_path / 'service.plist'
    monkeypatch.setattr(upgrade_module.pwd, 'getpwuid', lambda _: SimpleNamespace(pw_name='custody'))
    definition = {'Label': 'io.mangrove.custody', 'UserName': 'custody',
                  'ProgramArguments': [str(i.app / '.venv/bin/python'), '-I',
                                       str(i.app / 'scripts/custody-service.py'), 'daemon', '--config', str(i.policy)],
                  'EnvironmentVariables': {'PATH': '/usr/bin:/bin'}}
    updater.plist.write_bytes(plistlib.dumps(definition))
    updater.start()
    updater.run.assert_called_once()
    updater.run.reset_mock()
    definition['ProgramArguments'].append('--unexpected')
    updater.plist.write_bytes(plistlib.dumps(definition))
    with pytest.raises(ValueError, match='service definition differs'):
        updater.start()
    updater.run.assert_not_called()


def test_bootout_accepts_disappeared_job_only_after_absence_check(installation, upgrade_module, monkeypatch):
    import subprocess
    updater = upgrade_module.ProtectedUpgrade(installation.root, installation.source, installation.owned,
        Mock(side_effect=subprocess.CalledProcessError(3, 'bootout')))
    target = 'system/io.mangrove.custody'
    monkeypatch.setattr(updater, '_loaded', Mock(return_value=None))
    updater._bootout(target)
    updater._loaded.assert_called_with(target)
    monkeypatch.setattr(updater, '_loaded', Mock(return_value='still registered'))
    with pytest.raises(subprocess.CalledProcessError):
        updater._bootout(target)


def test_bootout_waits_until_job_registration_disappears(installation, upgrade_module, monkeypatch):
    updater = upgrade_module.ProtectedUpgrade(installation.root, installation.source, installation.owned, Mock())
    monkeypatch.setattr(updater, '_loaded', Mock(side_effect=['exiting', 'exiting', None]))
    sleep = Mock()
    monkeypatch.setattr(upgrade_module.time, 'sleep', sleep)
    updater._bootout('system/io.mangrove.custody')
    assert sleep.call_count == 2


@pytest.mark.parametrize('failure', ['transient', 'persistent', 'other_service'])
def test_bootstrap_io_error_has_bounded_verified_recovery(installation, upgrade_module, monkeypatch, tmp_path, failure):
    import plistlib
    import subprocess
    i = installation
    runner = Mock(side_effect=[subprocess.CalledProcessError(5, 'bootstrap'), None] if failure == 'transient'
                  else subprocess.CalledProcessError(5, 'bootstrap'))
    updater = upgrade_module.ProtectedUpgrade(i.root, i.source, i.owned, runner)
    updater._inspect()
    updater.plist = tmp_path / 'service.plist'
    monkeypatch.setattr(upgrade_module.pwd, 'getpwuid', lambda _: SimpleNamespace(pw_name='custody'))
    updater.plist.write_bytes(plistlib.dumps({'Label': 'io.mangrove.custody', 'UserName': 'custody',
        'ProgramArguments': [str(i.app / '.venv/bin/python'), '-I', str(i.app / 'scripts/custody-service.py'),
                             'daemon', '--config', str(i.policy)], 'EnvironmentVariables': {'PATH': '/usr/bin:/bin'}}))
    monkeypatch.setattr(updater, '_loaded', lambda _: 'different service' if failure == 'other_service' else None)
    monkeypatch.setattr(upgrade_module.time, 'sleep', Mock())
    monkeypatch.setattr(upgrade_module.time, 'monotonic', Mock(side_effect=[0, 11] if failure == 'persistent' else [0, 1]))
    if failure == 'transient':
        updater.start()
        assert runner.call_count == 2
    else:
        with pytest.raises(ValueError, match='retained|different service'):
            updater.start()


@pytest.mark.parametrize('existing', [False, True])
def test_private_installer_umask_does_not_hide_public_source_history(installation, existing):
    i = installation
    history = i.root / 'source-history'
    if existing:
        history.mkdir(mode=0o700)
        shutil.copytree(i.old, history / OLD)
    before = private_snapshot(i)
    mask = os.umask(0o077)
    try:
        i.make().apply(NEW, DIGEST)
    finally:
        os.umask(mask)
    assert history.stat().st_mode & 0o777 == 0o755
    assert (history / OLD).stat().st_mode & 0o555 == 0o555
    assert (i.root / 'code-backups').stat().st_mode & 0o777 == 0o700
    assert private_snapshot(i) == before


def test_unreadable_source_preflight_leaves_running_services_untouched(installation):
    i = installation
    updater = i.make()
    updater.verify_public_sources.side_effect = PermissionError('synthetic source access failure')
    with pytest.raises(PermissionError):
        updater.apply(NEW, DIGEST)
    assert i.operations == []
    assert (i.app / 'server/src/version.py').read_text() == 'old code'
    assert not (i.root / '.code-upgrade').exists()


def test_local_candidate_app_and_backend_swap_and_roll_back_together(installation):
    i = installation
    relative = 'scripts/desktop/Mangrove Wallet.app/Contents/MacOS/mangrove-custody-desktop'
    import hashlib
    binary = i.source / relative
    binary.write_bytes(binary.read_bytes() + b'new desktop')
    receipt = i.source / 'scripts/desktop/mangrove-release.json'
    receipt.write_text(json.dumps({'version': 1, 'mode': 'protected-release',
                                   'binary_sha256': hashlib.sha256(binary.read_bytes()).hexdigest()}))
    old_binary = (i.app / relative).read_bytes()
    original = private_snapshot(i)
    updater = i.make()
    def fail_new():
        if (i.app / relative).read_bytes() != old_binary:
            raise ValueError('synthetic candidate health failure')
    updater.probe = fail_new
    with pytest.raises(ValueError, match='candidate health failure'):
        updater.apply('c'*64, DIGEST)
    assert (i.app / relative).read_bytes() == old_binary
    assert private_snapshot(i) == original
    i.make().apply('c'*64, DIGEST)
    assert (i.app / relative).read_bytes() == binary.read_bytes()
    assert (i.app / relative).stat().st_mode & 0o111
    assert private_snapshot(i) == original
    assert json.loads(i.record.read_text())['revision'] == 'c'*64


def test_missing_desktop_refused_before_stopping_or_replacing_services(installation):
    i = installation
    (i.source / 'scripts/desktop/Mangrove Wallet.app/Contents/MacOS/mangrove-custody-desktop').unlink()
    before = private_snapshot(i)
    with pytest.raises(ValueError, match='executable'):
        i.make().apply(NEW, DIGEST)
    assert not i.operations
    assert not (i.root / '.code-upgrade').exists()
    assert private_snapshot(i) == before
    assert (i.app / 'server/src/version.py').read_text() == 'old code'
