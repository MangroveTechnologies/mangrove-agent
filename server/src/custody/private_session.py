"""One private dialog per human across desktop restarts; stores no wallet data."""
import os
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def private_dialog_lock():
    import fcntl

    path = Path(tempfile.gettempdir()) / f'mangrove-private-wallet-{os.geteuid()}.lock'
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise ValueError('Unsafe private dialog lock')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('A private wallet dialog is already open') from None
        yield
    finally:
        # Keep the empty lock file: unlinking creates a race with another opener.
        os.close(fd)
