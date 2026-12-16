"""Public installation scope, pinned for a client process lifetime.

This is not a spending credential. Peer UID and all custody payment policy checks
remain mandatory. Legacy/stale processes cannot mutate the active installation.
"""
import json
import os
import re
from functools import lru_cache
from pathlib import Path

INSTALL = Path('/Library/MangroveCustody')
WORKSPACES = {'MangroveAgent', 'MangroveAgent-mainnet', 'MangroveAgent-sepolia'}
READ_ONLY = {'list_wallets', 'readiness'}


def scope(record):
    revision = record.get('revision')
    workspace = record.get('workspace_name', 'MangroveAgent')
    network = (record.get('routing') or {}).get('X402_NETWORK')
    if (not isinstance(revision, str) or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', revision)
            or workspace not in WORKSPACES or network not in {'eip155:8453', 'eip155:84532'}):
        raise ValueError('Invalid protected agent scope')
    return {'revision': revision, 'workspace': workspace, 'network': network}


def installed_record():
    from src.custody.transport import check_ancestors, check_owned_path
    path = INSTALL / 'setup.json'
    check_owned_path(path, owner=0)
    check_ancestors(path.parent, allowed_owners={0})
    value = json.loads(path.read_text())
    scope(value)
    return value


@lru_cache(maxsize=1)
def client_scope():
    # Never reread a marker after a running process's source is upgraded.
    root = Path(__file__).resolve().parents[3]
    marker = root / '.custody-workspace.json'
    if not marker.exists():
        return None
    if marker.is_symlink() or marker.stat().st_uid != os.geteuid() or marker.stat().st_mode & 0o077:
        raise ValueError('Unsafe agent revision marker')
    from src.config import app_config
    value = json.loads(marker.read_text())
    if set(value) != {'revision'}:
        raise ValueError('Agent workspace update is incomplete')
    return scope({'revision': value['revision'], 'workspace_name': root.name,
                  'routing': {'X402_NETWORK': app_config.X402_NETWORK}})


def validate_request(request, expected):
    if expected is None:
        return request
    if not isinstance(request, dict):
        raise ValueError('Invalid scoped request')
    supplied = request.get('agent_scope')
    if supplied is None and request.get('operation') in READ_ONLY:
        return request  # Existing connection probes expose public metadata only.
    if supplied != expected or set(request) != {'operation', 'arguments', 'agent_scope'}:
        raise ValueError('Outdated or inactive agent scope')
    return {key: request[key] for key in ('operation', 'arguments')}
