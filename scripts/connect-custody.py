"""Connect an existing agent configuration to installed custody, without elevation.

Run as the restricted agent identity. Only public socket metadata is copied;
the service, policy, runtime, wallets, and spending permissions are never changed.
"""
from __future__ import annotations

import argparse
import grp
import json
import os
import pwd
import socket
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'server'))
sys.path.insert(0, str(ROOT / 'scripts'))

from setup_support import SetupError, atomic_config, read_config, require_auth  # noqa: E402
from src.custody.transport import check_ancestors, check_owned_path, peer_uid, receive, send  # noqa: E402


def inspect_policy(path: Path) -> dict:
    if not path.is_absolute() or not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError('Use an existing absolute protected policy path.')
    check_owned_path(path, owner=0)
    check_ancestors(path.parent, allowed_owners={0})
    settings = json.loads(path.read_text())
    if not isinstance(settings, dict):
        raise ValueError('Protected custody policy must be an object.')
    agent_uid, custody_uid = settings.get('agent_uid'), settings.get('custody_uid')
    if (type(agent_uid) is not int or type(custody_uid) is not int
            or min(agent_uid, custody_uid) <= 0 or agent_uid == custody_uid):
        raise ValueError('Protected custody identities are invalid.')
    if os.getuid() != agent_uid or os.geteuid() != agent_uid:
        raise ValueError(f'Run as the restricted agent UID {agent_uid}; this command never changes identity or requests administrator access.')
    account = pwd.getpwuid(agent_uid)
    groups = {grp.getgrgid(gid).gr_name for gid in os.getgrouplist(account.pw_name, account.pw_gid)}
    if groups & {'admin', 'wheel', 'sudo', 'docker', 'lxd', 'incus'}:
        raise ValueError('The agent identity has administrative or container group membership.')
    return settings


def verify_socket(settings: dict) -> None:
    path = Path(settings['socket_path'])
    custody_uid = settings['custody_uid']
    if not path.is_absolute():
        raise ValueError('Custody socket must be absolute.')
    check_ancestors(path.parent, allowed_owners={0, custody_uid})
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != custody_uid:
        raise ValueError('Custody socket identity does not match the protected policy.')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(10)
        connection.connect(str(path))
        if peer_uid(connection) != custody_uid:
            raise ValueError('Custody server peer identity does not match the protected policy.')
        send(connection, {'operation': 'list_wallets', 'arguments': {}})
        response = receive(connection)
    if response.get('ok') is not True or not isinstance(response.get('result'), list):
        raise ValueError('Custody did not accept this restricted client. No configuration was changed.')


def connect(policy: Path, config: Path, *, check_only=False) -> dict:
    settings = inspect_policy(policy)
    # Refuse before reading credentials or touching configuration under another
    # user. The standard setup helper creates this file with mode 0600.
    check_owned_path(config.parent, owner=os.geteuid())
    if not stat.S_ISREG(config.lstat().st_mode):
        raise ValueError('Agent config must be an existing regular file; run setup configure first.')
    check_owned_path(config, owner=os.geteuid(), private=True)
    cfg = read_config(config)
    require_auth(cfg)
    if cfg.get('MANGROVE_ACCESS_MODE') != 'x402':
        raise ValueError('Select x402 in standard setup first; existing access mode was preserved.')
    public = {'CUSTODY_SOCKET': settings['socket_path'], 'CUSTODY_UID': settings['custody_uid']}
    if any(cfg.get(key) not in (None, '', value) for key, value in public.items()):
        raise ValueError('Existing custody configuration differs; no automatic service switch is allowed.')
    verify_socket(settings)
    if not check_only and any(cfg.get(key) != value for key, value in public.items()):
        atomic_config({**cfg, **public}, config)
    return public


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--policy', type=Path, required=True)
    parser.add_argument('--config', type=Path, default=ROOT / 'server/src/config/local-config.json')
    parser.add_argument('--check', action='store_true', help='Verify the restricted identity and socket without writing configuration')
    args = parser.parse_args()
    try:
        public = connect(args.policy, args.config, check_only=args.check)
    except (OSError, ValueError, KeyError, TypeError, SetupError):
        # Do not echo parser/OS exception text: it may contain config or remote data.
        parser.exit(1, 'Custody connection refused. Run as the protected policy\'s restricted agent UID with '
                    'a private, owned x402 config and a running custody service. No configuration was changed.\n')
    print('Restricted custody connection verified.' if args.check else 'Restricted custody connection configured and verified.')
    print(json.dumps(public))
    print('No wallet mutation, signing, payment, administrator command, or spending-policy change was performed.')


if __name__ == '__main__':
    main()
