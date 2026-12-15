"""Bounded public startup diagnostics, never authorization or secret-bearing logs."""
import json
import os
import tempfile
import time
from pathlib import Path

STAGES = {'imports', 'runtime_permissions', 'state_permissions', 'application_config',
          'database', 'policy_recovery', 'listeners', 'ready'}
ERRORS = {'PermissionError', 'FileNotFoundError', 'ModuleNotFoundError', 'ImportError',
          'ValueError', 'KeyError', 'TypeError', 'OperationalError', 'SystemExit', 'other'}
_path = None
_stage = 'imports'


def begin(config_path):
    global _path
    _path = None
    from src.custody.transport import check_ancestors, check_owned_path
    try:
        path = Path(config_path)
        if not path.is_absolute():
            return
        check_owned_path(path, owner=0)
        check_ancestors(path.parent, allowed_owners={0})
        settings = json.loads(path.read_text())
        uid = settings['custody_uid']
        if type(uid) is not int or uid <= 0 or uid != os.geteuid():
            return
        directory = Path(settings['socket_path']).parent
        if not directory.is_absolute():
            return
        check_owned_path(directory, owner=uid)
        check_ancestors(directory.parent, allowed_owners={0})
        _path = directory / 'startup-status.json'
        mark('imports')
    except Exception:
        # Diagnostics must never change service authorization or readiness.
        _path = None


def mark(stage, error=None):
    global _stage
    if stage not in STAGES:
        return
    _stage = stage
    if _path is None:
        return
    code = None if error is None else type(error).__name__
    if code is not None and code not in ERRORS:
        code = 'other'
    temporary = None
    try:
        descriptor, temporary = tempfile.mkstemp(prefix='.startup-', dir=_path.parent)
        with os.fdopen(descriptor, 'w') as stream:
            json.dump({'version': 1, 'pid': os.getpid(), 'at_ns': time.time_ns(),
                       'stage': stage, 'error': code}, stream)
            os.fchmod(stream.fileno(), 0o644)
        os.replace(temporary, _path)
    except OSError:
        pass
    finally:
        if temporary:
            try:
                Path(temporary).unlink(missing_ok=True)
            except OSError:
                pass


def failed(error):
    mark(_stage, error)
