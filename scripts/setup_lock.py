"""Recover only this checkout's abandoned setup lock or orphaned UI waiter.

Never signal by process name/group. Live configuration, installers, agent servers,
wallet processes and processes whose identity cannot be established are preserved.
"""
from __future__ import annotations

import fcntl
import importlib.util
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path


class LockBusy(ValueError):
    pass


_spec = importlib.util.spec_from_file_location('setup_agent_lifecycle', Path(__file__).with_name('agent_lifecycle.py'))
_lifecycle = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_lifecycle)


def process_cwd(pid):
    if sys.platform.startswith('linux'):
        return Path(os.readlink(f'/proc/{pid}/cwd')).resolve()
    if sys.platform == 'darwin':
        result = subprocess.run(['/usr/sbin/lsof', '-a', '-p', str(pid), '-d', 'cwd', '-F0n'],
                                capture_output=True, check=False, timeout=5)
        names = [field[1:] for field in result.stdout.split(b'\0') if field.startswith(b'n')]
        if result.returncode == 0 and len(names) == 1:
            return Path(os.fsdecode(names[0])).resolve()
    raise LockBusy('Cannot verify the setup working directory; nothing was stopped.')


def process(pid):
    result = subprocess.run(['/bin/ps', '-p', str(pid), '-o', 'ppid=,uid=,lstart='],
                            capture_output=True, text=True, check=False, timeout=5)
    if result.returncode == 1 and not result.stdout.strip():
        return None
    fields = result.stdout.strip().split()
    if result.returncode or len(fields) != 7:
        raise LockBusy('Previous setup identity could not be verified.')
    if int(fields[1]) != os.getuid():
        return (int(fields[0]), int(fields[1]), ' '.join(fields[2:7]), (), None)
    try:
        argv = _lifecycle.process_arguments(pid)
        script_index = 2 if len(argv) > 2 and argv[1] == '-I' else 1
        cwd = process_cwd(pid) if len(argv) > script_index and not Path(argv[script_index]).is_absolute() else None
    except ProcessLookupError:
        return None
    except (OSError, ValueError) as error:
        raise LockBusy('Cannot verify the previous setup process; it was left running.') from error
    return (int(fields[0]), int(fields[1]), ' '.join(fields[2:7]), argv, cwd)


def matches(record, script, *, action=None, shell=False):
    if record is None or record[1] != os.getuid():
        return False
    argv = record[3]
    if shell:
        if len(argv) < 2 or Path(argv[0]).name != 'bash':
            return False
        candidate = argv[1]
    else:
        if (len(argv) < 4 or not Path(argv[0]).name.lower().startswith('python')
                or argv[1] != '-I' or argv[3] != action):
            return False
        # Current waiters own bounded attempt channels. Only legacy orphaned
        # waiters are eligible for recovery; never race a new Terminal launch.
        if len(argv) != 4 and not (action == 'human' and len(argv) == 8
                                  and argv[4] == '--attempt' and argv[6] == '--attempt-token'):
            return False
        candidate = argv[2]
    path = Path(candidate)
    if not path.is_absolute():
        cwd = record[4] if len(record) > 4 else None
        if cwd is None:
            raise LockBusy('Cannot verify a relative setup path; finish or cancel its Terminal window first.')
        path = cwd / path
    return path.resolve() == Path(script).resolve()


def ensure_no_human(root):
    script = Path(root).resolve() / 'scripts/custody_bootstrap.py'
    # Candidate search is broad enough for legacy relative invocations. Actual
    # argv, UID and canonical checkout identity are the authority, never ps text.
    for candidate in find_pids('-f', 'custody_bootstrap[.]py'):
        if matches(process(candidate), script, action='human'):
            raise LockBusy('Setup is open in the administrator Terminal. Finish or cancel that window first; '
                           'Ctrl-C in the waiting window only stops waiting.')


def find_pids(*args):
    result = subprocess.run(['/usr/bin/pgrep', *args], capture_output=True, text=True, check=False, timeout=5)
    if result.returncode not in (0, 1):
        raise LockBusy('Cannot verify other setup processes; nothing was stopped.')
    try:
        return [int(value) for value in result.stdout.split()]
    except ValueError:
        raise LockBusy('Invalid setup process identity.') from None


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def reclaim(lock, pid, identity):
    # Recheck ownership/content/inode after observing process exit. Never follow
    # links, remove unexpected contents or recursively delete setup state.
    if alive(pid):
        raise LockBusy('The previous setup is still active. No lock was removed.')
    info = lock.lstat()
    if (info.st_dev, info.st_ino) != identity:
        raise LockBusy('Setup ownership changed; retry setup.')
    file = lock / 'pid'
    if file.is_symlink() or file.read_text().strip() != str(pid) or set(p.name for p in lock.iterdir()) != {'pid'}:
        raise LockBusy('Setup lock changed or contains unexpected files; nothing was removed.')
    file.unlink()
    lock.rmdir()


def recover(root):
    root = Path(root).resolve()
    data = root / 'agent-data'
    lock = data / '.setup.lock'
    if data.is_symlink() or data.stat().st_uid != os.getuid():
        raise LockBusy('Setup data must belong to this user and must not be a link.')
    # Persistent inode: do not unlink the guard, which would split concurrent locks.
    descriptor = os.open(data / '.setup-recovery.guard', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size != 0 or info.st_nlink != 1):
            raise LockBusy('Unsafe setup recovery guard.')
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        if not lock.exists() and not lock.is_symlink():
            return
        info = lock.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise LockBusy('Setup lock must be an owned directory, not a link.')
        identity = (info.st_dev, info.st_ino)
        file = lock / 'pid'
        if file.is_symlink() or not file.is_file() or file.stat().st_uid != os.getuid():
            raise LockBusy('Setup is starting or its lock cannot be verified; retry shortly.')
        value = file.read_text().strip()
        if not value.isascii() or not value.isdecimal() or int(value) <= 1:
            raise LockBusy('Invalid setup lock owner; nothing was stopped.')
        pid = int(value)
        if not alive(pid):
            reclaim(lock, pid, identity)
            print('Recovered an interrupted setup. Starting again.')
            return
        parent = process(pid)
        script = root / 'scripts/custody_bootstrap.py'
        if not matches(parent, root / 'scripts/setup.sh', shell=True):
            raise LockBusy('A live setup or another process owns this lock; nothing was stopped.')
        children = find_pids('-P', str(pid))
        if len(children) != 1:
            raise LockBusy('Setup is still working. Use its waiting Terminal, or press Ctrl-C there to stop waiting. '
                           'Finish or cancel any administrator setup window separately.')
        child_pid = children[0]
        child = process(child_pid)
        if not matches(child, script, action='offer') or child[0] != pid:
            raise LockBusy('Setup is still working. Use its waiting Terminal, or press Ctrl-C there to stop waiting. '
                           'Finish or cancel any administrator setup window separately.')
        ensure_no_human(root)
        # Verify both full command identities and start times immediately before
        # signaling only the orphaned, unprivileged handoff helper.
        if process(pid) != parent or process(child_pid) != child:
            raise LockBusy('Setup process changed; nothing was stopped.')
        os.kill(child_pid, signal.SIGTERM)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if not lock.exists():
                print('Closed the previous setup waiter. Starting again.')
                return
            if not alive(pid):
                reclaim(lock, pid, identity)
                print('Recovered the previous setup waiter. Starting again.')
                return
            time.sleep(0.1)
        raise LockBusy('Previous setup has not exited yet. Retry shortly; no other process was stopped.')
    finally:
        os.close(descriptor)


if __name__ == '__main__':
    try:
        if sys.argv[1:] == ['--check-human']:
            ensure_no_human(Path(__file__).resolve().parents[1])
        else:
            recover(Path(__file__).resolve().parents[1])
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
