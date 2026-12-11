"""Initialize an empty remote-custody client's recovery store before payments.

This key encrypts local operation journals, never custody signing keys. Missing
keys for an initialized or nonempty store require recovery, not replacement.
Payment preflight and decryption remain read-only and never generate keys.
"""
from __future__ import annotations

import os
import sqlite3
import stat
import tempfile
from contextlib import closing
from pathlib import Path

from cryptography.fernet import Fernet

from src.config import app_config
from src.shared.crypto import fernet
from src.shared.errors import SigningError

ERROR = ('Recovery encryption key is unavailable for existing local state. '
         'Restore the original key; no replacement was created.')


def _empty_store(conn, database, keyfile):
    if conn.execute('SELECT 1 FROM recovery_key_lifecycle LIMIT 1').fetchone():
        raise SigningError(ERROR)
    # Binary storage is not necessarily encryption: APScheduler serializes
    # ordinary job definitions in its documented job_state column. Preserve
    # those bytes untouched. All other populated BLOBs still block creation,
    # without loading or deserializing their contents.
    tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    for (name,) in tables:
        table = '"' + name.replace('"', '""') + '"'
        for column in conn.execute(f'PRAGMA table_info({table})'):
            if 'BLOB' not in column[2].upper() or (name, column[1]) == ('apscheduler_jobs', 'job_state'):
                continue
            field = '"' + column[1].replace('"', '""') + '"'
            if conn.execute(f'SELECT 1 FROM {table} WHERE {field} IS NOT NULL LIMIT 1').fetchone():
                raise SigningError(ERROR)
    # OAuth and exchange credentials can live outside the main database.
    # setup.sh writes these non-encrypted lifecycle artifacts before uvicorn.
    # Only these exact regular files and the pid-only lock directory are exempt;
    # credential files, unknown state and symlinks still require recovery.
    allowed = {database.name, database.name + '-wal', database.name + '-shm',
               'bare.log', 'bare.pid', 'bare.fingerprint'}
    for item in database.parent.iterdir():
        if item.is_symlink():
            raise SigningError(ERROR)
        if item.name == '.setup-recovery.guard':
            # Recovery keeps this inode to serialize concurrent setup attempts.
            # Only its exact empty, private, singly linked owned file is safe.
            info = item.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or info.st_size != 0 or info.st_nlink != 1):
                raise SigningError(ERROR)
        elif item.name == '.setup.lock' and item.is_dir():
            for child in item.iterdir():
                if child.name != 'pid' or child.is_symlink() or not child.is_file():
                    raise SigningError(ERROR)
        elif item.name not in allowed or not item.is_file():
            raise SigningError(ERROR)
    if keyfile.parent != database.parent:
        raise SigningError('New recovery keys must use the private database directory.')


def initialize():
    """Run at remote-client startup, after migrations and before worker startup."""
    raw_database = str(app_config.DB_PATH)
    raw_key = getattr(app_config, 'MASTER_KEY_PATH', None)
    if raw_database == ':memory:' or not raw_key:
        raise SigningError('Remote custody requires persistent local recovery storage.')
    database, keyfile = Path(raw_database).absolute(), Path(str(raw_key)).expanduser().absolute()
    if any(p.is_symlink() for path in (database, keyfile) for p in (path, *path.parents)):
        raise SigningError('Recovery storage must not use symlinks.')
    with closing(sqlite3.connect(database, timeout=30)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        # Validate the current persistent source, not an in-memory cached key.
        existing = fernet._read_keyfile() or fernet._read_keychain()
        if existing is not None:
            Fernet(existing[0])
        else:
            _empty_store(conn, database, keyfile)
            info = database.parent.stat()
            if os.name == 'posix' and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
                raise SigningError('Recovery storage directory must be private to this account.')
            fd, temporary = tempfile.mkstemp(prefix='.recovery-key-', dir=keyfile.parent)
            try:
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(Fernet.generate_key())
                    stream.flush()
                    os.fsync(stream.fileno())
                # Atomic publication without overwriting a concurrently created
                # key. A conflicting key is validated on the next startup.
                os.link(temporary, keyfile)
                directory_fd = os.open(keyfile.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            finally:
                Path(temporary).unlink(missing_ok=True)
            fernet.require_existing_master_key()
        conn.execute('INSERT OR IGNORE INTO recovery_key_lifecycle(id) VALUES(1)')
