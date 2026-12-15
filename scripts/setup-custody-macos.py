"""Human-admin macOS custody installation and public socket acceptance.

This is a fresh-install entry point, not a repair/upgrade or wallet migration
tool. No wallet secrets or spending approvals are read or changed here.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import pwd
import re
import stat
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOME = Path('/Library/MangroveCustody')
PLIST = Path('/Library/LaunchDaemons/io.mangrove.custody.plist')
FRAMEWORK = Path('/Library/Frameworks/Python.framework/Versions')


def run(*args):
    subprocess.run([str(arg) for arg in args], check=True)


def account(name):
    try:
        return pwd.getpwnam(name)
    except KeyError:
        return None


def installer_module():
    spec = importlib.util.spec_from_file_location('custody_installer', ROOT / 'scripts/install-custody.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def runtime_plan(python, *, protect=False):
    """Only explicitly protect a version of the standard Python.org framework.

    Reject external links and ACLs before any ownership changes. Never
    turn an arbitrary user-supplied directory into a root-owned runtime.
    """
    sys.path.insert(0, str(ROOT / 'server'))
    from src.custody.transport import check_no_extended_acl

    python = Path(python)
    if not python.is_absolute() or not python.is_file():
        raise ValueError('Provide an existing absolute --python executable path.')
    resolved = python.resolve(strict=True)
    if (resolved.parent.name != 'bin' or resolved.parent.parent.parent != FRAMEWORK
            or not re.fullmatch(r'3\.(?:1[1-9]|[2-9][0-9])', resolved.parent.parent.name)):
        raise ValueError('Use a Python.org framework Python 3.11+ under /Library/Frameworks/Python.framework/Versions.')
    runtime = resolved.parent.parent
    # Framework ancestors other than Versions are never modified by this tool.
    for parent in [FRAMEWORK, *FRAMEWORK.parents]:
        info = parent.lstat()
        if stat.S_ISLNK(info.st_mode) or info.st_uid != 0 or (parent != FRAMEWORK and info.st_mode & 0o022):
            raise ValueError('Unsafe Python framework ancestor: ' + str(parent))
        check_no_extended_acl(parent)
    needs_protection = bool(FRAMEWORK.stat().st_mode & 0o022) | inspect_runtime_tree(runtime)
    if needs_protection and not protect:
        raise ValueError('Python is writable or not entirely root-owned. A host administrator must protect it; '
                         'use --protect-python-framework to explicitly authorize protecting this version and its Versions parent.')
    return resolved, runtime, needs_protection


def inspect_runtime_tree(runtime):
    sys.path.insert(0, str(ROOT / 'server'))
    from src.custody.transport import check_no_extended_acl

    needs_protection = False
    for entry in [runtime, *runtime.rglob('*')]:
        info = entry.lstat()
        check_no_extended_acl(entry)
        if stat.S_ISLNK(info.st_mode):
            # Python.org's Tk framework has internal links to optional absent
            # development headers. They cannot grant access outside this tree;
            # hardening never follows links, and its ancestors become immutable.
            if not entry.resolve(strict=False).is_relative_to(runtime):
                raise ValueError('Python runtime link escapes its version directory: ' + str(entry))
            continue
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise ValueError('Unexpected special file in Python runtime: ' + str(entry))
        needs_protection |= info.st_uid != 0 or bool(info.st_mode & 0o022)
    return needs_protection


def validate_custody_account(custody, agent, name):
    """Validate isolation properties, not macOS's requested UID hint."""
    if (custody is None or custody.pw_name != name or custody.pw_uid <= 0
            or custody.pw_uid == agent.pw_uid or custody.pw_gid != 20
            or custody.pw_dir != '/var/empty'
            or custody.pw_shell not in {'/usr/bin/false', '/sbin/nologin'}):
        raise ValueError('Custody must be a distinct non-root, non-login account with home /var/empty and group staff.')
    if any(item.pw_uid == custody.pw_uid and item.pw_name != name for item in pwd.getpwall()):
        raise ValueError('Custody UID is shared with another account. Stop for inspection.')
    import grp
    forbidden = {'admin', 'wheel', 'sudo', 'docker', 'lxd', 'incus'}
    groups = {grp.getgrgid(gid).gr_name for gid in os.getgrouplist(name, custody.pw_gid)}
    if groups & forbidden:
        raise ValueError('Custody account must lack administrative/container group membership.')


def preflight(args):
    if sys.platform != 'darwin':
        raise ValueError('This entry point requires macOS. Use docs/custody.md for Linux.')
    if args.agent_user == args.custody_user:
        raise ValueError('Agent and custody accounts must differ.')
    agent = account(args.agent_user)
    if agent is None or agent.pw_uid <= 0:
        raise ValueError('Create the restricted standard macOS agent account first; see docs/custody.md.')
    if any(path.exists() or path.is_symlink() for path in (HOME, PLIST)):
        raise ValueError('Custody installation or service definition already exists. Stop for inspection; '
                         'this fresh installer never overwrites private state or performs an upgrade.')
    sys.path.insert(0, str(ROOT / 'server'))
    from src.custody.transport import check_ancestors
    for parent in (HOME.parent, PLIST.parent):
        check_ancestors(parent, allowed_owners={0})
    custody = account(args.custody_user)
    if custody:
        validate_custody_account(custody, agent, args.custody_user)
    elif not re.fullmatch(r'_[a-z][a-z0-9_]{0,29}', args.custody_user):
        raise ValueError('A new macOS role-account name must start with an underscore and contain lowercase letters/digits/underscores.')
    import grp
    forbidden = {'admin', 'wheel', 'sudo', 'docker', 'lxd', 'incus'}
    for item in (agent, custody):
        if item and ({grp.getgrgid(item.pw_gid).gr_name}
                     | {group.gr_name for group in grp.getgrall() if item.pw_name in group.gr_mem}) & forbidden:
            raise ValueError('Custody and agent accounts must lack administrative/container group membership.')
    used = {item.pw_uid for item in pwd.getpwall()}
    role_uid = next((uid for uid in range(450, 500) if uid not in used), None)
    if custody is None and role_uid is None:
        raise ValueError('No free macOS role-account UID; a host administrator must provision custody.')
    python, runtime, protect = runtime_plan(args.python, protect=args.protect_python_framework)
    return agent, custody, role_uid, python, runtime, protect


def socket_probe(python, username, allowed):
    # Never initialize custody or load keys in this client. Only list public
    # metadata through the real authenticated daemon, under the requested UID.
    script = '''import json,socket,sys
sys.path.insert(0,"/Library/MangroveCustody/app/server")
from src.custody.transport import send,receive,peer_uid
settings=json.load(open("/Library/MangroveCustody/configuration/policy.json"))
with socket.socket(socket.AF_UNIX) as connection:
 connection.settimeout(30)
 connection.connect(settings["socket_path"])
 assert peer_uid(connection)==settings["custody_uid"], "Wrong custody server UID"
 send(connection,{"operation":"list_wallets","arguments":{}})
 response=receive(connection)
 assert response.get("ok") is (sys.argv[1]=="allowed"), "Unexpected peer authorization"
print("Socket peer check passed:",sys.argv[1])
'''
    run('/usr/bin/sudo', '-H', '-u', username, python, '-I', '-c', script, 'allowed' if allowed else 'denied')


def install(args):
    if os.geteuid() != 0:
        raise ValueError('Administrator authentication required. Run install with sudo in the human terminal.')
    _agent, custody, role_uid, python, runtime, protect = preflight(args)
    operator = os.environ.get('SUDO_USER')
    operator_account = account(operator) if operator else None
    if (operator_account is None or operator in {args.agent_user, args.custody_user}
            or operator_account.pw_uid <= 0):
        raise ValueError('Run from a separate human administrator account using sudo.')
    # The existing installer checks sudo authority too. Do this before creating
    # accounts or changing runtime ownership, rather than discovering it later.
    low_level = installer_module()
    for username in (args.agent_user, *([args.custody_user] if custody else [])):
        low_level.require_no_sudo_authority(username)
    if getattr(args, 'human_user', None):
        spec = importlib.util.spec_from_file_location('wallet_release', ROOT / 'scripts/wallet_release.py')
        release = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(release)
        release.validate_source(ROOT)
    if protect:
        print('Protecting Python framework version:', runtime, flush=True)
        run('/usr/sbin/chown', '-hRP', 'root:wheel', runtime)
        run('/bin/chmod', '-R', '-P', 'go-w', runtime)
        run('/bin/chmod', 'go-w', FRAMEWORK)
        runtime_plan(python)  # Recheck the actual protected result.
    if custody is None:
        run('/usr/sbin/sysadminctl', '-addUser', args.custody_user, '-fullName', 'Mangrove Custody',
            '-UID', str(role_uid), '-GID', '20', '-home', '/var/empty', '-shell', '/usr/bin/false', '-roleAccount')
        custody = account(args.custody_user)
        validate_custody_account(custody, _agent, args.custody_user)
        # sysadminctl can allocate a different unique UID despite -UID. Only
        # validated actual identity is passed to policy and filesystem ownership.
        low_level.require_no_sudo_authority(args.custody_user)
        if custody.pw_uid != role_uid:
            print('macOS assigned custody UID', custody.pw_uid, '(requested', str(role_uid) + '). Isolation checks passed.')
    options = low_level.argument_parser('darwin').parse_args([
        '--custody-user', args.custody_user, '--agent-user', args.agent_user, '--python', str(python),
        '--human-user', operator,
        '--approval-receipt-public-key', getattr(args, 'approval_receipt_public_key', ''),
        '--source-revision', getattr(args, 'source_revision', '')])
    low_level.install(options)
    run('/usr/bin/install', '-o', 'root', '-g', 'wheel', '-m', '0644',
        HOME / 'configuration/io.mangrove.custody.plist', PLIST)
    run('/bin/launchctl', 'bootstrap', 'system', PLIST)
    deadline = time.monotonic() + 120
    while not (HOME / 'run/agent.sock').is_socket():
        if time.monotonic() >= deadline:
            raise ValueError('Custody did not expose its socket. Installation is preserved for diagnosis; do not rerun install.')
        time.sleep(1)
    isolated_python = HOME / 'app/.venv/bin/python'
    socket_probe(isolated_python, args.agent_user, True)
    socket_probe(isolated_python, operator, False)
    print('CUSTODY INSTALLATION CHECK PASSED: launchd service and both socket peer checks.')
    print('No wallet operation or payment was performed. Signing policy still denies spending.')
    print('Run the coding client and payment agent under the restricted account before wallet acceptance.')
    print(json.dumps({'CUSTODY_SOCKET': str(HOME / 'run/agent.sock'), 'CUSTODY_UID': custody.pw_uid}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['check', 'install'])
    parser.add_argument('--python', required=True, help='Absolute Python.org framework Python 3.11+ executable')
    parser.add_argument('--agent-user', default='mangrove-agent')
    parser.add_argument('--custody-user', default='_mangrove_custody')
    parser.add_argument('--approval-receipt-public-key', default='', help='Independently verified server approval public key')
    parser.add_argument('--source-revision', default='', help='Reviewed source revision for installation audit')
    parser.add_argument('--protect-python-framework', action='store_true',
                        help='Explicitly authorize root ownership and removal of group/other write access for this Python version and its Versions parent')
    args = parser.parse_args()
    try:
        if args.action == 'check':
            plan = preflight(args)
            print('Read-only prerequisites passed. No installation, account or wallet was changed.')
            print('Python framework protection needed:', plan[-1])
        else:
            install(args)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        parser.exit(1, 'Custody setup stopped: ' + str(error) + '\n')


if __name__ == '__main__':
    main()
