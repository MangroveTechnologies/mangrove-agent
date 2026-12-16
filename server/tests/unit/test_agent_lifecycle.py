"""Synthetic process tables and locks: no installed services or wallet data."""
import importlib.util
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location('agent_lifecycle_test', ROOT / 'scripts/agent_lifecycle.py')
lifecycle = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lifecycle)


def workspace(home, name):
    root = home / name
    root.mkdir(mode=0o700)
    (root / '.custody-workspace.json').write_text('{}')
    (root / '.custody-workspace.json').chmod(0o600)
    return root


def test_reuse_correct_and_stop_only_verified_old_preserves_data(tmp_path):
    old = workspace(tmp_path, 'MangroveAgent')
    target = workspace(tmp_path, 'MangroveAgent-mainnet')
    data = target / 'agent-data'
    data.mkdir(mode=0o700)
    (data / 'bare.pid').write_text('22')
    (data / 'bare.pid').chmod(0o600)
    sentinel = old / 'wallet-data'
    sentinel.write_bytes(b'unchanged synthetic wallet data')
    table = {11: ('old', (), old), 22: ('current', (), target)}
    stopped = []
    def terminate(pid):
        stopped.append(pid)
        del table[pid]
    lifecycle.stop_others(tmp_path, target, scan=lambda: table.copy(), terminate=terminate)
    assert stopped == [11]
    assert 22 in table
    assert sentinel.read_bytes() == b'unchanged synthetic wallet data'


def test_pid_reuse_never_signals_replacement(tmp_path):
    old = workspace(tmp_path, 'MangroveAgent')
    tables = iter([{11: ('old', (), old)}, {11: ('replacement', (), old)}])
    lifecycle.stop_others(tmp_path, tmp_path / 'MangroveAgent-mainnet', scan=lambda: next(tables),
                          terminate=lambda pid: pytest.fail('must not signal reused PID'))


def test_shutdown_timeout_does_not_force_kill_or_continue(tmp_path):
    old = workspace(tmp_path, 'MangroveAgent')
    table = {11: ('old', (), old)}
    times = iter([0, 21])
    stopped = []
    with pytest.raises(ValueError, match='has not exited'):
        lifecycle.stop_others(tmp_path, tmp_path / 'MangroveAgent-mainnet', scan=lambda: table,
                              terminate=stopped.append, monotonic=lambda: next(times))
    assert stopped == [11]


def test_process_inventory_ignores_other_users_and_unrelated_apps(tmp_path):
    uid = os.geteuid()
    command = f'python -m uvicorn src.app:app --app-dir {tmp_path}/MangroveAgent/server --host 127.0.0.1'
    lines = [f'11 {uid} Sun Dec 13 12:00:00 2026 {command}',
             f'12 {uid+1} Sun Dec 13 12:00:00 2026 {command}',
             f'13 {uid} Sun Dec 13 12:00:00 2026 python other.py']
    assert set(lifecycle.processes(uid, tmp_path, '\n'.join(lines),
                                   argv_reader=lambda _: command.split())) == {11}


def test_unrelated_apostrophe_does_not_block_startup(tmp_path):
    uid = os.geteuid()
    row = f"11 {uid} Sun Dec 13 12:00:00 2026 python worker.py don't"
    assert lifecycle.processes(uid, tmp_path, row,
        argv_reader=lambda _: pytest.fail('unrelated process must not be inspected')) == {}


def test_candidate_uses_real_argv_not_ambiguous_ps_text(tmp_path):
    home = tmp_path / "agent's home"
    uid = os.geteuid()
    args = ['python', '-m', 'uvicorn', 'src.app:app', '--app-dir', str(home / 'MangroveAgent/server')]
    row = f"11 {uid} Sun Dec 13 12:00:00 2026 {' '.join(args)}"
    found = lifecycle.processes(uid, home, row, argv_reader=lambda _: args)
    assert found[11][1] == tuple(args)
    assert found[11][2] == home / 'MangroveAgent'
    # A command merely containing the app's text is never an agent.
    assert lifecycle.processes(uid, home, row, argv_reader=lambda _: ['python', '-c', ' '.join(args)]) == {}


def test_candidate_exit_is_ignored_but_unverifiable_candidate_refused(tmp_path):
    row = f'11 {os.geteuid()} Sun Dec 13 12:00:00 2026 python -m uvicorn src.app:app'
    def gone(_):
        raise ProcessLookupError()
    assert lifecycle.processes(os.geteuid(), tmp_path, row, argv_reader=gone) == {}
    def refused(_):
        raise ValueError('Cannot verify an agent process')
    with pytest.raises(ValueError, match='Cannot verify'):
        lifecycle.processes(os.geteuid(), tmp_path, row, argv_reader=refused)


def test_instance_lock_excludes_second_worker_and_releases(tmp_path):
    from src.custody.agent_instance import file_lock
    path = tmp_path / 'instance.lock'
    with file_lock(path):
        with pytest.raises(BlockingIOError):
            with file_lock(path):
                pytest.fail('second worker admitted')
    with file_lock(path):
        pass
    assert path.exists()


def test_symlink_lock_rejected(tmp_path):
    from src.custody.agent_instance import file_lock
    path = tmp_path / 'instance.lock'
    destination = tmp_path / 'wallet-data'
    destination.write_text('preserved')
    path.symlink_to(destination)
    with pytest.raises(OSError):
        with file_lock(path):
            pytest.fail('unsafe lock admitted')
    assert destination.read_text() == 'preserved'


@pytest.mark.parametrize('change', [None, 'revision', 'workspace', 'network'])
def test_stale_scope_rejected_before_dispatch(change):
    from src.custody.agent_scope import validate_request
    expected = {'revision': 'a'*64, 'workspace': 'MangroveAgent-mainnet', 'network': 'eip155:8453'}
    request = {'operation': 'guided_setup_error', 'arguments': {}}
    if change:
        request['agent_scope'] = {**expected, change: 'stale'}
    with pytest.raises(ValueError):
        validate_request(request, expected)
    request['agent_scope'] = expected
    assert validate_request(request, expected) == {'operation': 'guided_setup_error', 'arguments': {}}


def test_legacy_probe_is_read_only():
    from src.custody.agent_scope import validate_request
    request = {'operation': 'list_wallets', 'arguments': {}}
    assert validate_request(request, {'revision': 'current'}) == request


def test_broker_rejects_stale_process_before_policy_access():
    from src.custody.daemon import Broker
    broker = object.__new__(Broker)
    broker.settings = {'_agent_scope': {'revision': 'current'}}
    # No policy exists: refusal must happen before any operation touches it.
    with pytest.raises(ValueError, match='inactive agent'):
        broker.dispatch({'operation': 'wallet_selection_ack', 'arguments': {}})


def test_installed_broker_follows_published_revision(monkeypatch):
    from src.custody import agent_scope
    from src.custody.daemon import Broker
    from src.config import app_config
    record = {'revision': 'a'*64, 'workspace_name': 'MangroveAgent-mainnet',
              'routing': {'X402_NETWORK': 'eip155:8453'}}
    monkeypatch.setattr(agent_scope, 'installed_record', lambda: record)
    monkeypatch.setattr(app_config, 'X402_NETWORK', 'eip155:8453')
    broker = object.__new__(Broker)
    broker.settings = {'_installed_agent_scope': True}
    request = {'operation': 'wallet_selection_ack', 'arguments': {}, 'agent_scope': agent_scope.scope(record)}
    assert broker.agent_request(request)['operation'] == 'wallet_selection_ack'
    record['revision'] = 'b'*64
    with pytest.raises(ValueError):
        broker.agent_request(request)
    request['agent_scope'] = agent_scope.scope(record)
    assert broker.agent_request(request)['arguments'] == {}
    monkeypatch.setattr(app_config, 'X402_NETWORK', 'eip155:84532')
    with pytest.raises(ValueError, match='network publication'):
        broker.agent_request(request)


def test_startup_lock_remains_same_inode_and_is_reusable(tmp_path, monkeypatch):
    monkeypatch.setattr(lifecycle, 'stop_others', lambda *args: None)
    target = tmp_path / 'MangroveAgent-mainnet'
    with lifecycle.coordinate(tmp_path, target):
        inode = (tmp_path / '.mangrove-agent-startup.lock').stat().st_ino
    with lifecycle.coordinate(tmp_path, target):
        assert (tmp_path / '.mangrove-agent-startup.lock').stat().st_ino == inode
