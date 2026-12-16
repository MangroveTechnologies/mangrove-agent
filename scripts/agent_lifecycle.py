"""Coordinate installed workspace startup; never inspect or modify wallet data."""
import fcntl
import ctypes
import errno
import os
import signal
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

WORKSPACES = {'MangroveAgent', 'MangroveAgent-mainnet', 'MangroveAgent-sepolia'}


def process_arguments(pid):
    """Read actual argv boundaries; ps command text is not shell-escaped."""
    if sys.platform == 'darwin':
        libc = ctypes.CDLL(None, use_errno=True)
        sysctl = libc.sysctl
        sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                          ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
        sysctl.restype = ctypes.c_int
        # CTL_KERN/KERN_PROCARGS2: argc, executable, NUL padding, argv, env.
        mib = (ctypes.c_int * 3)(1, 49, pid)
        size = ctypes.c_size_t(1024 * 1024)
        buffer = ctypes.create_string_buffer(size.value)
        if sysctl(mib, 3, buffer, ctypes.byref(size), None, 0) != 0:
            code = ctypes.get_errno()
            if code in {errno.ESRCH, errno.ENOENT}:
                raise ProcessLookupError(code, 'Process exited')
            raise ValueError('Cannot verify an agent process')
        data = buffer.raw[:size.value]
        count = ctypes.sizeof(ctypes.c_int)
        if len(data) < count:
            raise ValueError('Cannot verify an agent process')
        argc = int.from_bytes(data[:count], sys.byteorder, signed=True)
        end = data.find(b'\0', count)
        if not 1 <= argc <= 65536 or end < 0:
            raise ValueError('Cannot verify an agent process')
        start = end + 1
        while start < len(data) and data[start] == 0:
            start += 1
        values = data[start:].split(b'\0', argc)
        if len(values) <= argc:
            raise ValueError('Cannot verify an agent process')
        return tuple(os.fsdecode(value) for value in values[:argc])
    if sys.platform.startswith('linux'):
        try:
            with open(f'/proc/{pid}/cmdline', 'rb') as stream:
                data = stream.read(1024 * 1024 + 1)
        except FileNotFoundError:
            raise ProcessLookupError('Process exited') from None
        if len(data) > 1024 * 1024 or not data.endswith(b'\0'):
            raise ValueError('Cannot verify an agent process')
        return tuple(os.fsdecode(value) for value in data[:-1].split(b'\0'))
    raise ValueError('Process verification is unsupported on this platform')


def processes(uid, home, output=None, argv_reader=process_arguments):
    if output is None:
        output = subprocess.check_output(['/bin/ps', '-axo', 'pid=,uid=,lstart=,command='], text=True, timeout=10)
    found = {}
    for line in output.splitlines():
        fields = line.strip().split(None, 7)
        if len(fields) != 8 or not fields[0].isdigit() or not fields[1].isdigit():
            continue
        if int(fields[1]) != uid:
            continue
        # This is only a cheap candidate filter, never authority to send a
        # signal. Unrelated commands may contain quotes, spaces or apostrophes.
        if 'uvicorn' not in fields[7] or 'src.app:app' not in fields[7]:
            continue
        try:
            args = argv_reader(int(fields[0]))
        except ProcessLookupError:
            continue
        if 'uvicorn' not in args or 'src.app:app' not in args or args.count('--app-dir') != 1:
            continue
        i = args.index('--app-dir')
        if i + 1 >= len(args):
            continue
        directory = Path(args[i+1])
        if directory.parent.name not in WORKSPACES or directory != home / directory.parent.name / 'server':
            continue
        found[int(fields[0])] = (tuple(fields[2:7]), tuple(args), directory.parent)
    return found


def checked(path, uid, *, directory=False):
    meta = path.lstat()
    if (meta.st_uid != uid or meta.st_mode & 0o077 or path.is_symlink()
            or (not stat.S_ISDIR(meta.st_mode) if directory else not stat.S_ISREG(meta.st_mode))):
        raise ValueError('Untrusted installed agent workspace')


def stop_others(home, target, *, scan=None, terminate=None, sleep=time.sleep, monotonic=time.monotonic):
    uid = os.geteuid()
    scan = scan or (lambda: processes(uid, home))
    terminate = terminate or (lambda pid: os.kill(pid, signal.SIGTERM))
    keep = None
    pidfile = target / 'agent-data/bare.pid'
    if pidfile.exists() or pidfile.is_symlink():
        checked(target, uid, directory=True)
        checked(pidfile.parent, uid, directory=True)
        checked(pidfile, uid)
        text = pidfile.read_text().strip()
        if not text.isdecimal():
            raise ValueError('Invalid active agent PID file')
        keep = int(text)
    initial = scan()
    for pid, identity in initial.items():
        workspace = identity[2]
        if workspace == target and pid == keep:
            continue  # setup.sh verifies health/config fingerprint and restarts if needed.
        checked(workspace, uid, directory=True)
        checked(workspace / '.custody-workspace.json', uid)
        if scan().get(pid) != identity:
            continue  # Exited or PID reused: never signal a replacement process.
        try:
            terminate(pid)
        except ProcessLookupError:
            continue
        deadline = monotonic() + 20
        while scan().get(pid) == identity:
            if monotonic() >= deadline:
                raise ValueError('Previous agent has not exited; no new agent was started')
            sleep(0.1)


@contextmanager
def coordinate(home, target):
    if target.parent != home or target.name not in WORKSPACES:
        raise ValueError('Invalid active agent workspace')
    path = home / '.mangrove-agent-startup.lock'
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        meta = os.fstat(fd)
        if (meta.st_uid != os.geteuid() or meta.st_mode & 0o077 or meta.st_nlink != 1
                or not stat.S_ISREG(meta.st_mode)):
            raise ValueError('Unsafe installed startup lock')
        # A second launch waits for the first, then reuses its healthy process.
        deadline = time.monotonic() + 45
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ValueError('Another installed agent startup is still running') from None
                time.sleep(0.1)
        stop_others(home, target)
        yield
    finally:
        os.close(fd)
