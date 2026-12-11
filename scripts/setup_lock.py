"""Recover only this checkout's abandoned setup lock or orphaned UI waiter.

Never signal by process name/group. Live configuration, installers, agent servers,
wallet processes and processes whose identity cannot be established are preserved.
"""
from __future__ import annotations

import fcntl
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path


class LockBusy(ValueError):
    pass


def process(pid):
    result = subprocess.run(['/bin/ps', '-p', str(pid), '-o', 'ppid=,uid=,lstart=,command='],
                            capture_output=True, text=True, check=False)
    if result.returncode == 1 and not result.stdout.strip():
        return None
    if result.returncode:
        raise LockBusy('Cannot verify the previous setup process; it was left running.')
    fields = result.stdout.strip().split(None, 7)
    if len(fields) != 8:
        raise LockBusy('Previous setup identity could not be verified.')
    return (int(fields[0]), int(fields[1]), ' '.join(fields[2:7]), tuple(shlex.split(fields[7])))


def matches(record, script, *, action=None, shell=False):
    if record is None or record[1] != os.getuid():
        return False
    argv = record[3]
    if shell:
        # Only an absolute script path is enough to identify a legacy shell.
        return (len(argv) >= 2 and Path(argv[0]).name == 'bash'
                and argv[1] == str(script))
    return (len(argv) == 4 and Path(argv[0]).name.lower().startswith('python')
            and argv[1:] == ('-I', str(script), action))


def find_pids(*args):
    result = subprocess.run(['/usr/bin/pgrep', *args], capture_output=True, text=True, check=False)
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
            raise LockBusy('Setup is still working. It was not interrupted.')
        child_pid = children[0]
        child = process(child_pid)
        if not matches(child, script, action='offer') or child[0] != pid:
            raise LockBusy('Setup is still working. It was not interrupted.')
        for candidate in find_pids('-f', re.escape(str(script))):
            if matches(process(candidate), script, action='human'):
                raise LockBusy('Setup is open in the administrator Terminal. Finish or cancel that window first.')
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
        recover(Path(__file__).resolve().parents[1])
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
