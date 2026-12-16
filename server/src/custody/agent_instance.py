"""One installed agent worker per restricted OS account. No ledger access."""
import fcntl
import os
import pwd
import stat
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def file_lock(path, *, blocking=False):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        meta = os.fstat(fd)
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.geteuid()
                or meta.st_mode & 0o077 or meta.st_nlink != 1):
            raise ValueError('Unsafe installed agent lock')
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield
    finally:
        os.close(fd)  # Never unlink a flock inode while another process may wait.


@contextmanager
def exclusive():
    from src.custody import client, runtime
    if not client.configured() or runtime.active():
        yield
        return
    from src.custody.agent_scope import client_scope, installed_record, scope
    identity = client_scope()
    if identity is None:
        yield  # Noninstalled clients cannot mutate protected macOS custody.
        return
    record = installed_record()
    account = pwd.getpwuid(os.geteuid())
    root = Path(__file__).resolve().parents[3]
    if (account.pw_name != record.get('agent_user') or identity != scope(record)
            or root != Path(account.pw_dir) / identity['workspace']):
        raise ValueError('This agent is not the active installed workspace')
    with file_lock(Path(account.pw_dir) / '.mangrove-agent-instance.lock'):
        yield
