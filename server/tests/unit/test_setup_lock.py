"""Synthetic lock recovery checks; no host process is signaled."""
import importlib.util
import os
import signal
from pathlib import Path
from unittest.mock import Mock

import pytest


@pytest.fixture
def lock_case(tmp_path, monkeypatch):
    path = Path(__file__).resolve().parents[3] / 'scripts/setup_lock.py'
    spec = importlib.util.spec_from_file_location('setup_lock', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    lock = tmp_path / 'agent-data/.setup.lock'
    lock.mkdir(parents=True)
    (lock / 'pid').write_text('12345')
    monkeypatch.setattr(module.os, 'kill', Mock(side_effect=AssertionError('No host signals')))
    monkeypatch.setattr(module, 'alive', lambda _: False)
    return module, tmp_path, lock


def test_dead_owner_recovered_without_signals(lock_case):
    m, root, lock = lock_case
    m.recover(root)
    assert not lock.exists()
    m.os.kill.assert_not_called()


@pytest.mark.parametrize('value', ['', 'bad', '0', '1', '-12'])
def test_invalid_lock_preserved(lock_case, value):
    m, root, lock = lock_case
    (lock / 'pid').write_text(value)
    with pytest.raises(m.LockBusy):
        m.recover(root)
    assert lock.exists()
    m.os.kill.assert_not_called()


def test_unexpected_files_preserved(lock_case):
    m, root, lock = lock_case
    (lock / 'other').write_text('preserve')
    with pytest.raises(m.LockBusy):
        m.recover(root)
    assert (lock / 'other').read_text() == 'preserve'


def test_symlink_lock_preserved(lock_case):
    m, root, lock = lock_case
    target = root / 'original'
    lock.rename(target)
    lock.symlink_to(target, target_is_directory=True)
    with pytest.raises(m.LockBusy):
        m.recover(root)
    assert (target / 'pid').exists()


def active(m, root, monkeypatch, *, action='offer', human=False):
    uid = os.getuid()
    parent = (1, uid, 'start', ('/bin/bash', str(root / 'scripts/setup.sh'), '--local-backend'))
    child = (12345, uid, 'start', ('/usr/bin/python3', '-I', str(root / 'scripts/custody_bootstrap.py'), action))
    records = {12345: parent, 23456: child,
               34567: (1, uid, 'start', ('/usr/bin/python3', '-I', str(root / 'scripts/custody_bootstrap.py'), 'human'))}
    monkeypatch.setattr(m, 'alive', lambda _: True)
    monkeypatch.setattr(m, 'process', lambda pid: records.get(pid))
    monkeypatch.setattr(m, 'find_pids', lambda flag, _: [23456] if flag == '-P' else ([23456, 34567] if human else [23456]))
    return records


def test_only_verified_orphaned_waiter_signaled(lock_case, monkeypatch):
    m, root, lock = lock_case
    active(m, root, monkeypatch)
    def terminate(pid, sig):
        assert (pid, sig) == (23456, signal.SIGTERM)
        (lock / 'pid').unlink()
        lock.rmdir()
    m.os.kill.side_effect = terminate
    m.recover(root)
    m.os.kill.assert_called_once_with(23456, signal.SIGTERM)


@pytest.mark.parametrize('action', ['human', 'provision', 'resume', 'upgrade', 'claude-session'])
def test_active_operations_never_signaled(lock_case, monkeypatch, action):
    m, root, lock = lock_case
    active(m, root, monkeypatch, action=action)
    with pytest.raises(m.LockBusy):
        m.recover(root)
    m.os.kill.assert_not_called()
    assert lock.exists()


def test_live_administrator_window_preserved(lock_case, monkeypatch):
    m, root, lock = lock_case
    active(m, root, monkeypatch, human=True)
    with pytest.raises(m.LockBusy, match='administrator Terminal'):
        m.recover(root)
    m.os.kill.assert_not_called()


@pytest.mark.parametrize('change', ['different_checkout', 'different_uid', 'different_program', 'reused_pid'])
def test_unrelated_or_reused_process_never_signaled(lock_case, monkeypatch, change):
    m, root, lock = lock_case
    records = active(m, root, monkeypatch)
    parent = records[12345]
    if change == 'different_checkout':
        records[12345] = (*parent[:3], ('/bin/bash', '/other/scripts/setup.sh'))
    elif change == 'different_uid':
        records[12345] = (parent[0], parent[1]+1, parent[2], parent[3])
    elif change == 'different_program':
        records[12345] = (*parent[:3], ('/bin/bash', '/unrelated.sh'))
    else:
        reads = []
        def process(pid):
            reads.append(pid)
            result = records.get(pid)
            return (result[0], result[1], 'new start', result[3]) if pid == 12345 and reads.count(pid) > 1 else result
        monkeypatch.setattr(m, 'process', process)
    with pytest.raises(m.LockBusy):
        m.recover(root)
    m.os.kill.assert_not_called()


@pytest.mark.parametrize('variant', ['absolute', 'relative', 'alias'])
def test_real_synthetic_waiter_exits_and_unrelated_process_survives(tmp_path, variant):
    import shlex
    import subprocess
    import sys
    import time
    root = tmp_path / "synthetic user's checkout"
    scripts = root / 'scripts'
    scripts.mkdir(parents=True)
    lock = root / 'agent-data/.setup.lock'
    lock.mkdir(parents=True)
    (scripts / 'custody_bootstrap.py').write_text('import time\ntime.sleep(60)\n')
    shell = scripts / 'setup.sh'
    child_path = str(scripts / 'custody_bootstrap.py') if variant == 'absolute' else './scripts/custody_bootstrap.py'
    shell_path = str(shell) if variant == 'absolute' else ('scripts/setup.sh' if variant == 'relative' else './scripts/../scripts/setup.sh')
    shell.write_text('set -e\nprintf "%s" "$$" > ' + shlex.quote(str(lock / 'pid'))
                     + '\ntrap ' + shlex.quote('rm -f ' + shlex.quote(str(lock / 'pid')) + '; rmdir ' + shlex.quote(str(lock)))
                     + ' EXIT\n' + shlex.join([sys.executable, '-I', child_path, 'offer']) + '\nexit 0\n')
    unrelated = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
    previous = subprocess.Popen(['/bin/bash', shell_path], cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            found = subprocess.run(['/usr/bin/pgrep', '-P', str(previous.pid)], capture_output=True, text=True)
            if found.stdout.strip() and (lock / 'pid').exists():
                break
            time.sleep(0.05)
        path = Path(__file__).resolve().parents[3] / 'scripts/setup_lock.py'
        code = ('import importlib.util,sys; from pathlib import Path; '
                's=importlib.util.spec_from_file_location("test_recovery",sys.argv[1]); '
                'm=importlib.util.module_from_spec(s);s.loader.exec_module(m);m.recover(Path(sys.argv[2]))')
        result = subprocess.run([sys.executable, '-c', code, str(path), str(root)], capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stderr
        previous.wait(timeout=3)
        assert not lock.exists()
        assert unrelated.poll() is None
    finally:
        for child in (previous, unrelated):
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=3)


@pytest.mark.parametrize('variant', ['contents', 'permissions', 'directory', 'symlink', 'hardlink', 'owner'])
def test_unsafe_guard_preserves_lock_and_never_signals(lock_case, monkeypatch, variant):
    m, root, lock = lock_case
    guard = root / 'agent-data/.setup-recovery.guard'
    if variant == 'directory':
        guard.mkdir()
    elif variant == 'symlink':
        target = root / 'guard-target'
        target.touch(mode=0o600)
        guard.symlink_to(target)
    else:
        guard.touch(mode=0o600)
        if variant == 'contents':
            guard.write_bytes(b'preserve')
        elif variant == 'permissions':
            guard.chmod(0o644)
        elif variant == 'hardlink':
            os.link(guard, root / 'guard-link')
        elif variant == 'owner':
            uid = os.getuid()
            monkeypatch.setattr(m.os, 'getuid', lambda: uid + 1)
    with pytest.raises((m.LockBusy, OSError)):
        m.recover(root)
    assert (lock / 'pid').read_text() == '12345'
    assert guard.exists()
    m.os.kill.assert_not_called()


@pytest.mark.parametrize('relative', ['scripts/setup.sh', './scripts/setup.sh', 'scripts/../scripts/setup.sh'])
def test_relative_parent_uses_verified_process_cwd(lock_case, relative):
    m, root, _ = lock_case
    record = (1, os.getuid(), 'start', ('/bin/bash', relative), root)
    assert m.matches(record, root / 'scripts/setup.sh', shell=True)
    assert not m.matches((*record[:4], root / 'other'), root / 'scripts/setup.sh', shell=True)


def test_relative_human_blocks_recovery_even_with_attempt_arguments(lock_case, monkeypatch):
    m, root, _ = lock_case
    records = active(m, root, monkeypatch, human=True)
    records[34567] = (1, os.getuid(), 'start', ('python3', '-I', './scripts/custody_bootstrap.py', 'human',
                                            '--attempt', '/tmp/outcome', '--attempt-token', 'token'), root)
    with pytest.raises(m.LockBusy, match='administrator Terminal'):
        m.recover(root)
    m.os.kill.assert_not_called()


def test_unverifiable_relative_process_fails_closed(lock_case):
    m, root, _ = lock_case
    with pytest.raises(m.LockBusy, match='relative setup path'):
        m.matches((1, os.getuid(), 'start', ('bash', 'scripts/setup.sh')), root / 'scripts/setup.sh', shell=True)


def test_absolute_aliases_with_spaces_and_apostrophes_match(lock_case):
    m, root, _ = lock_case
    root = root / "user's checkout"
    script = root / 'scripts/setup.sh'
    record = (1, os.getuid(), 'start', ('/bin/bash', str(root / 'scripts/../scripts/setup.sh')))
    assert m.matches(record, script, shell=True)


def test_current_attempt_waiter_is_not_killed_during_terminal_launch(lock_case, monkeypatch):
    m, root, _ = lock_case
    records = active(m, root, monkeypatch)
    child = records[23456]
    records[23456] = (*child[:3], (*child[3], '--managed-wait'))
    with pytest.raises(m.LockBusy, match='still working'):
        m.recover(root)
    m.os.kill.assert_not_called()
