"""Reviewed guided-installation code updates; private state is never rolled back.

Loaded only from root-staged reviewed source for protected updates, or from the
root-owned installed template for the restricted workspace update. A dependency
environment upgrade requires a separate explicit human approval. No wallet
approval, key access, identity change or private-state rollback is performed.
"""
from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import json
import os
import plistlib
import pwd
import re
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

EXCLUDED = {'.git', '.venv', 'agent-data', '__pycache__', '.custody-workspace.json'}
PRIVATE_CONFIGS = {'local-config.json', 'custody-config.json', 'settings.local.json'}


@contextmanager
def installation_lock(root, owned):
    """Serialize protected software updates and network changes."""
    owned(root, 0)
    path = root / '.installation.lock'
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        owned(path, 0, private=True)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(descriptor)


def revision(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{40}(?:[0-9a-f]{24})?', value):
        raise ValueError('Invalid reviewed source revision')
    return value


def checksum(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_json(path, value, mode=0o600):
    descriptor, temporary = tempfile.mkstemp(prefix='.custody-update-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w') as stream:
            json.dump(value, stream, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def manifest(tree, *, verify=None):
    """Only regular reviewed files; mutable local state never enters a manifest."""
    tree = Path(tree)
    if verify:
        verify(tree, 0)
    result = {}
    for directory, directories, files in os.walk(tree, followlinks=False):
        directories[:] = [name for name in directories if name not in EXCLUDED]
        for name in [*directories, *files]:
            path = Path(directory) / name
            relative = path.relative_to(tree)
            if name in PRIVATE_CONFIGS or name.endswith('.pyc') or name in EXCLUDED:
                continue
            info = path.lstat()
            if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise ValueError('Reviewed code contains an unsupported link or special file')
            if verify:
                verify(path, 0)
            if stat.S_ISREG(info.st_mode):
                result[str(relative)] = checksum(path)
    return result


class ProtectedUpgrade:
    def __init__(self, root, source, owned, run, *, upgrade_dependencies=False):
        self.root, self.source = Path(root), Path(source)
        self.owned, self.run = owned, run
        self.upgrade_dependencies = upgrade_dependencies
        self.app = self.root / 'app'
        self.template = self.root / 'client-template'
        self.record_path = self.root / 'setup.json'
        self.policy_path = self.root / 'configuration/policy.json'
        self.work = self.root / '.code-upgrade'
        self.journal = self.work / 'journal.json'
        self.plist = Path('/Library/LaunchDaemons/io.mangrove.custody.plist')

    def _inspect(self):
        for path in (self.root, self.app, self.record_path, self.policy_path):
            self.owned(path, 0)
        if self.template.exists() or self.template.is_symlink() or not self.work.exists():
            self.owned(self.template, 0)
        self.record = json.loads(self.record_path.read_text())
        self.settings = json.loads(self.policy_path.read_text())
        revision(self.record['revision'])
        if self.record.get('version') != 1 or self.record.get('agent_user') != 'mangrove-agent':
            raise ValueError('This is not a compatible guided custody installation')
        if any(type(self.settings.get(field)) is not int or self.settings[field] <= 0
               for field in ('agent_uid', 'custody_uid', 'human_uid')):
            raise ValueError('Existing custody identities need independent administrator review')
        if len({self.settings[field] for field in ('agent_uid', 'custody_uid', 'human_uid')}) != 3:
            raise ValueError('Existing custody identities are not isolated')
        for field in ('state_dir', 'socket_path'):
            if not isinstance(self.settings.get(field), str) or not Path(self.settings[field]).is_absolute():
                raise ValueError('Existing custody routing is invalid')
        state = Path(self.settings['state_dir'])
        if state.is_relative_to(self.app) or state.is_relative_to(self.template):
            raise ValueError('Private custody state is inside the code tree; independent migration is required')
        if self.record.get('human_uid') != self.settings['human_uid']:
            raise ValueError('Existing human enrollment does not match installation record')

    def _loaded(self, target):
        try:
            return self.run('/bin/launchctl', 'print', target, capture_output=True, text=True).stdout
        except subprocess.CalledProcessError as error:
            if error.returncode == 113:
                return None
            raise ValueError('Cannot inspect the installed service') from None

    def stop(self):
        # Do not load a user-controlled LaunchAgent as root. The original human
        # process reopens its matching protected desktop entry after this action.
        human_target = f"gui/{self.settings['human_uid']}/io.mangrove.wallet-approvals"
        loaded = self._loaded(human_target)
        if loaded is not None:
            expected = str(self.app / 'scripts/custody-approval.py')
            if expected not in [line.strip() for line in loaded.splitlines()]:
                raise ValueError('Existing human service does not match this custody installation')
            self._bootout(human_target)
        target = 'system/io.mangrove.custody'
        loaded = self._loaded(target)
        if loaded is not None:
            expected = str(self.app / 'scripts/custody-service.py')
            if expected not in [line.strip() for line in loaded.splitlines()]:
                raise ValueError('Existing custody service does not match this installation')
            self._bootout(target)

    def _bootout(self, target):
        try:
            self.run('/bin/launchctl', 'bootout', target)
        except subprocess.CalledProcessError as error:
            # The job can disappear between print and bootout. Only accept
            # ESRCH after independently confirming that exact target is absent.
            if error.returncode != 3 or self._loaded(target) is not None:
                raise
        deadline = time.monotonic() + 10
        while self._loaded(target) is not None:
            if time.monotonic() >= deadline:
                raise ValueError('Waiting for macOS to unload the old custody service; rerun setup to recover')
            time.sleep(0.1)

    def start(self):
        self.started_at_ns = time.time_ns()
        self.owned(self.plist, 0)
        definition = plistlib.loads(self.plist.read_bytes())
        expected = [str(self.app / '.venv/bin/python'), '-I',
                    str(self.app / 'scripts/custody-service.py'), 'daemon', '--config', str(self.policy_path)]
        if (definition.get('Label') != 'io.mangrove.custody'
                or definition.get('ProgramArguments') != expected
                or definition.get('UserName') != pwd.getpwuid(self.settings['custody_uid']).pw_name
                or definition.get('EnvironmentVariables') != {'PATH': '/usr/bin:/bin'}):
            raise ValueError('Installed service definition differs; independent administrator review required')
        target = 'system/io.mangrove.custody'
        deadline = time.monotonic() + 10
        while True:
            try:
                self.run('/bin/launchctl', 'bootstrap', 'system', self.plist)
                return
            except subprocess.CalledProcessError as error:
                if error.returncode != 5:
                    raise
                loaded = self._loaded(target)
                if loaded is not None:
                    lines = [line.strip() for line in loaded.splitlines()]
                    block = re.search(r'^\s*arguments = \{\s*\n(.*?)^\s*\}', loaded, re.MULTILINE | re.DOTALL)
                    if ('path = ' + str(self.plist) not in lines
                            or 'program = ' + expected[0] not in lines
                            or block is None
                            or [line.strip() for line in block[1].splitlines() if line.strip()] != expected):
                        raise ValueError('A different service occupies the custody label') from None
                    # launchd accepted the job despite the uncertain result.
                    # The kernel-authenticated readiness probe still must pass.
                    return
                if time.monotonic() >= deadline:
                    raise ValueError('macOS could not restart custody; the code recovery journal was retained') from None
                time.sleep(0.25)

    def quiesce(self):
        path = Path(self.settings['state_dir']) / 'daemon.lock'
        self.owned(path.parent, self.settings['custody_uid'], private=True)
        self.owned(path, self.settings['custody_uid'], private=True)
        descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
        deadline = time.monotonic() + 20
        try:
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return descriptor
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise ValueError('Custody is still completing an operation; update was not applied') from None
                    time.sleep(0.1)
        except BaseException:
            os.close(descriptor)
            raise

    def probe(self):
        agent = pwd.getpwuid(self.settings['agent_uid']).pw_name
        program = '''import importlib.util,socket,sys,time
sys.path.insert(0,sys.argv[1])
# Older rollback targets predate this check; their existing readiness contract
# must remain usable when recovering a failed code update.
if importlib.util.find_spec('src.custody.runtime_check') is not None:
 from src.custody.runtime_check import check_identity_encoding
 check_identity_encoding()
from src.custody.transport import send,receive,peer_uid
last='socket_unavailable'
deadline=time.monotonic()+30
while True:
 try:
  with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as connection:
   connection.settimeout(2)
   connection.connect(sys.argv[2])
   if peer_uid(connection)!=int(sys.argv[3]):
    raise SystemExit('Custody public readiness failed: peer_mismatch')
   send(connection,{'operation':'list_wallets','arguments':{}})
   response=receive(connection)
   if not isinstance(response,dict) or response.get('ok') is not True:
    raise SystemExit('Custody public readiness failed: request_rejected')
  print('Custody public readiness passed')
  break
 except (OSError,AssertionError,ValueError) as error:
  last={FileNotFoundError:'socket_missing',ConnectionRefusedError:'socket_refused',
        PermissionError:'socket_permission',TimeoutError:'socket_timeout'}.get(type(error),'transport_failure')
  if time.monotonic()>=deadline: raise SystemExit('Custody public readiness failed: '+last)
  time.sleep(0.2)
'''
        try:
            self.run('/usr/bin/sudo', '-H', '-u', agent, self.app / '.venv/bin/python', '-I', '-B', '-c', program,
                     self.app / 'server', self.settings['socket_path'], str(self.settings['custody_uid']),
                     timeout=75)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            self._startup_diagnostic()
            if isinstance(error, subprocess.TimeoutExpired):
                raise ValueError('Custody public readiness timed out; startup diagnostics were reported') from None
            raise

    def _startup_diagnostic(self):
        """Print only fixed stage/error codes from this startup; never raw logs."""
        stages = {'imports', 'runtime_permissions', 'state_permissions', 'application_config',
                  'database', 'policy_recovery', 'listeners', 'ready'}
        errors = {'PermissionError', 'FileNotFoundError', 'ModuleNotFoundError', 'ImportError',
                  'ValueError', 'KeyError', 'TypeError', 'OperationalError', 'SystemExit', 'other', None}
        try:
            path = Path(self.settings['socket_path']).parent / 'startup-status.json'
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != self.settings['custody_uid']
                        or info.st_mode & 0o022 or info.st_size > 1024):
                    raise ValueError
                record = json.loads(stream.read(1025))
            if (record.get('version') != 1 or type(record.get('at_ns')) is not int
                    or record['at_ns'] < getattr(self, 'started_at_ns', time.time_ns())
                    or record.get('stage') not in stages or record.get('error') not in errors):
                raise ValueError
            print('Custody startup diagnostic: stage=' + record['stage'] +
                  ', error=' + (record['error'] or 'none'), flush=True)
        except (OSError, ValueError, TypeError, AttributeError):
            print('Custody startup diagnostic: unavailable (no valid current startup record)', flush=True)

    def _validate_tree(self, path):
        manifest(path, verify=self.owned)

    def verify_public_sources(self):
        """Check real restricted-user traversal before stopping any service."""
        agent = pwd.getpwuid(self.settings['agent_uid']).pw_name
        program = '''import os,pathlib,sys
def failed(error):
 raise error
for root in sys.argv[1:]:
 for directory,dirs,files in os.walk(root,followlinks=False,onerror=failed):
  for name in dirs+files:
   path=pathlib.Path(directory)/name
   if path.is_symlink(): raise SystemExit('Public setup source contains a link')
  for name in files:
   with open(pathlib.Path(directory)/name,'rb') as stream: stream.read(1)
print('Restricted workspace source access verified.')
'''
        self.run('/usr/bin/sudo', '-H', '-u', agent, self.app / '.venv/bin/python', '-I', '-c', program,
                 self.template, self.root / 'source-history', cwd='/', timeout=75)

    def _preserve_configs(self, server):
        current = self.app / 'server/src/config'
        destination = server / 'src/config'
        for path in current.glob('*-config.json'):
            self.owned(path, 0)
            destination.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, destination / path.name)

    def _prepare(self, new_revision, source_hash):
        spec = importlib.util.spec_from_file_location('wallet_release', Path(__file__).parent / 'wallet_release.py')
        release = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(release)
        release.validate_source(self.source)
        if self.work.exists() or self.work.is_symlink():
            raise ValueError('Interrupted code update must be recovered first')
        self._validate_tree(self.app / 'server')
        self._validate_tree(self.app / 'scripts')
        old_manifest = manifest(self.template, verify=self.owned)
        if (not self.upgrade_dependencies and
                (self.app / 'server/requirements-custody.lock').read_bytes() != (self.source / 'server/requirements-custody.lock').read_bytes()):
            raise ValueError('Custody dependency changes require a separately reviewed runtime upgrade')
        history = self.root / 'source-history'
        if not history.exists():
            history.mkdir(mode=0o755)
        self.owned(history, 0)
        # Root staging deliberately uses umask 077. mkdir(mode=0755) alone
        # therefore makes this public-code parent unreadable to the agent.
        # Repair this exact root-owned parent, never private state/backups.
        history.chmod(0o755)
        previous = history / self.record['revision']
        if previous.exists() or previous.is_symlink():
            if manifest(previous, verify=self.owned) != old_manifest:
                raise ValueError('Approved source history differs; no update was applied')
        else:
            shutil.copytree(self.template, previous)
        self.verify_public_sources()
        self.work.mkdir(mode=0o700)
        try:
            for name in ('server', 'scripts'):
                shutil.copytree(self.source / name, self.work / ('new-' + name),
                                ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*-config.json', 'agent-data*'))
            self._preserve_configs(self.work / 'new-server')
            shutil.copytree(self.source, self.work / 'new-template')
            # Template defaults retain the reviewed routing; never copy private
            # installed application configuration into a source template.
            example = self.work / 'new-template/server/src/config/local-example-config.json'
            config = json.loads(example.read_text())
            config.update(self.record.get('routing', {}))
            example.write_text(json.dumps(config, indent=2) + '\n')
            for tree in (self.work / 'new-server', self.work / 'new-scripts', self.work / 'new-template'):
                for path in [tree, *tree.rglob('*')]:
                    if path.is_symlink():
                        raise ValueError('Staged code must not contain symlinks')
                    path.chmod(0o755 if path.is_dir() or path.stat().st_mode & 0o111 else 0o644)
            self._preserve_configs(self.work / 'new-server')  # Retain original private config modes too.
            new_record = {**self.record, 'revision': new_revision, 'source_sha256': source_hash}
            # Exact old record bytes survive rollback, including consent fields.
            shutil.copy2(self.record_path, self.work / 'old-record.json')
            if self.upgrade_dependencies:
                self._prepare_runtime()
            atomic_json(self.journal, {'version': 1, 'phase': 'prepared', 'new_record': new_record,
                                      'runtime_upgrade': self.upgrade_dependencies})
        except BaseException:
            shutil.rmtree(self.work)
            raise

    def _prepare_runtime(self):
        """Build pinned wheels separately, before stopping the existing service."""
        print('Preparing the separately approved custody runtime; the existing service is still running.', flush=True)
        framework = Path('/Library/Frameworks/Python.framework/Versions/3.13/bin/python3')
        spec = importlib.util.spec_from_file_location('runtime_installer', self.source / 'scripts/setup-custody-macos.py')
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        installer.runtime_plan(framework)
        runtime = self.work / 'new-runtime'
        env = {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin', 'HOME': str(self.work),
               'PIP_CONFIG_FILE': '/dev/null', 'PYTHONDONTWRITEBYTECODE': '1'}
        self.run(framework, '-I', '-m', 'venv', '--copies', runtime, env=env, cwd='/', timeout=120)
        python = runtime / 'bin/python'
        self.run(python, '-I', '-m', 'pip', '--isolated', 'install', '--index-url', 'https://pypi.org/simple',
                 '--disable-pip-version-check', '--no-cache-dir', '--require-hashes', '--only-binary=:all:',
                 '-r', self.work / 'new-server/requirements-custody.lock', env=env, cwd='/', timeout=900)
        self.run(python, '-I', '-m', 'pip', '--isolated', 'check', env=env, cwd='/', timeout=60)
        # -I ignores PYTHONDONTWRITEBYTECODE. Use -B explicitly so this
        # root-owned check cannot create mode-0700 caches in the public code
        # after its permissions have been normalized for the custody UID.
        self.run(python, '-I', '-B', '-c',
                 'import sys; sys.path.insert(0,sys.argv[1]); '
                 'from src.custody.runtime_check import check_identity_encoding; check_identity_encoding()',
                 self.work / 'new-server', env=env, cwd='/', timeout=60)
        # venv entry-point shebangs and activation scripts embed the build path.
        # Only public runtime text is relocated; no installed state is read.
        for path in (runtime / 'bin').iterdir():
            if path.is_file() and not path.is_symlink():
                data = path.read_bytes()
                if b'\x00' not in data and str(runtime).encode() in data:
                    path.write_bytes(data.replace(str(runtime).encode(), str(self.app / '.venv').encode()))
        for path in [runtime, *runtime.rglob('*')]:
            if path.is_symlink() or not (path.is_file() or path.is_dir()):
                raise ValueError('New runtime contains an unsupported link or special file')
            path.chmod(0o755 if path.is_dir() or path.stat().st_mode & 0o111 else 0o644)
            self.owned(path, 0)
        print('Pinned runtime checks passed. Ready for the transactional software switch.', flush=True)

    def _components(self):
        result = [('server', self.app / 'server'), ('scripts', self.app / 'scripts'), ('template', self.template)]
        # Recovery follows the durable transaction, not the next caller's flags.
        transaction = json.loads(self.journal.read_text())
        if transaction.get('runtime_upgrade') is True:
            result.append(('runtime', self.app / '.venv'))
        return result

    def _swap(self):
        for name, destination in self._components():
            os.rename(destination, self.work / ('old-' + name))
            sync_directory(destination.parent)
            sync_directory(self.work)
            os.rename(self.work / ('new-' + name), destination)
            sync_directory(destination.parent)
            sync_directory(self.work)

    def _restore(self):
        for name, destination in self._components():
            saved = self.work / ('old-' + name)
            if saved.exists():
                if destination.exists():
                    shutil.rmtree(destination)
                os.rename(saved, destination)
                sync_directory(destination.parent)
                sync_directory(self.work)
        shutil.copy2(self.work / 'old-record.json', self.work / 'restored-record.json')
        os.replace(self.work / 'restored-record.json', self.record_path)
        sync_directory(self.root)

    def _finish(self):
        # Keep the replaced immutable code/configuration privately for review.
        # This is never a wallet-state snapshot and is never restored over data.
        backups = self.root / 'code-backups'
        if not backups.exists():
            backups.mkdir(mode=0o700)
        self.owned(backups, 0, private=True)
        destination = backups / str(uuid.uuid4())
        os.rename(self.work, destination)
        sync_directory(backups)
        sync_directory(self.root)

    def recover(self):
        self.owned(self.work, 0, private=True)
        if not self.journal.exists():
            allowed = {'new-server', 'new-scripts', 'new-template', 'new-runtime', 'old-record.json', '.cache'}
            if any(path.name not in allowed and not path.name.startswith('.custody-update-') for path in self.work.iterdir()):
                raise ValueError('Incomplete update needs administrator inspection')
            shutil.rmtree(self.work)  # Preparation only: no old code was moved.
            sync_directory(self.root)
            return
        self.owned(self.journal, 0, private=True)
        transaction = json.loads(self.journal.read_text())
        if transaction.get('version') != 1 or transaction.get('phase') not in {'prepared', 'swapping', 'committed'}:
            raise ValueError('Unknown interrupted code update; administrator inspection required')
        if transaction['phase'] == 'committed':
            self.probe()
            self._finish()
            return
        self.stop()
        descriptor = self.quiesce()
        try:
            self._restore()
        finally:
            os.close(descriptor)
        self.start()
        self.probe()
        shutil.rmtree(self.work)

    def apply(self, new_revision, source_hash):
        with installation_lock(self.root, self.owned):
            if (self.root / '.network-migration.json').exists():
                raise ValueError('Resume the approved network migration before updating software')
            return self._apply(new_revision, source_hash)

    def _apply(self, new_revision, source_hash):
        revision(new_revision)
        if not isinstance(source_hash, str) or not re.fullmatch(r'[0-9a-f]{64}', source_hash):
            raise ValueError('Invalid reviewed archive digest')
        self._inspect()
        if self.work.exists() or self.work.is_symlink():
            self.recover()
            self._inspect()
        if self.record['revision'] == new_revision:
            self.probe()
            return
        self._prepare(new_revision, source_hash)
        descriptor = None
        try:
            self.stop()
            descriptor = self.quiesce()
            transaction = json.loads(self.journal.read_text())
            transaction['phase'] = 'swapping'
            atomic_json(self.journal, transaction)
            self._swap()
            os.close(descriptor)
            descriptor = None
            self.start()
            self.probe()
            atomic_json(self.record_path, transaction['new_record'], mode=0o644)
            transaction['phase'] = 'committed'
            atomic_json(self.journal, transaction)
        except BaseException:
            if descriptor is not None:
                os.close(descriptor)
            # No wallet/configuration/state snapshot is restored: signatures and
            # approvals completed during readiness remain durably accounted for.
            self.recover()
            raise
        self._finish()


def _workspace_target(workspace, relative):
    target = workspace / relative
    if not target.is_relative_to(workspace) or '..' in Path(relative).parts:
        raise ValueError('Invalid reviewed workspace path')
    for parent in (workspace, *list(target.parents)[:len(target.relative_to(workspace).parts)-1]):
        if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
            raise ValueError('Workspace code parent must not be a symlink')
    if target.is_symlink():
        raise ValueError('Workspace code must not be a symlink')
    return target


def update_workspace(workspace, template, history, current_revision, marker, owned):
    """Restricted-user source update; refuses edited code and preserves local state."""
    revision(current_revision)
    previous = json.loads(marker.read_text())
    prior_revision = revision(previous.get('revision'))
    if previous == {'revision': current_revision}:
        return
    if set(previous) - {'revision', 'updating_to'} or previous.get('updating_to', current_revision) != current_revision:
        raise ValueError('Workspace has an incompatible interrupted update; local state was preserved')
    old_template = Path(history) / prior_revision
    old = manifest(old_template, verify=owned)
    new = manifest(template, verify=owned)
    resuming = previous.get('updating_to') == current_revision
    # Verify all tracked files before changing any code. Local configurations,
    # agent-data, venvs, credentials and unrelated files are never inspected.
    for name, expected in old.items():
        target = _workspace_target(workspace, name)
        if not target.exists():
            if resuming and name not in new:
                continue
            raise ValueError('Workspace tracked source is missing; update needs a manual merge')
        if not target.is_file() or checksum(target) not in {expected, *([new[name]] if resuming and name in new else [])}:
            raise ValueError('Workspace tracked source was edited; update needs a manual merge')
    for name in new.keys() - old.keys():
        target = _workspace_target(workspace, name)
        if target.exists() and not (resuming and target.is_file() and checksum(target) == new[name]):
            raise ValueError('Workspace contains a conflicting local file; update needs a manual merge')
    atomic_json(marker, {'revision': prior_revision, 'updating_to': current_revision})
    for name, expected in new.items():
        target = _workspace_target(workspace, name)
        if target.exists():
            if not target.is_file() or checksum(target) not in {old.get(name), expected}:
                raise ValueError('Workspace source changed while updating; existing edits were preserved')
            if checksum(target) == expected:
                continue
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix='.custody-code-', dir=target.parent)
        try:
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write((Path(template) / name).read_bytes())
                stream.flush()
                os.fsync(stream.fileno())
            source_mode = (Path(template) / name).stat().st_mode
            os.chmod(temporary, 0o755 if source_mode & 0o111 else 0o644)
            os.replace(temporary, target)
            sync_directory(target.parent)
        finally:
            Path(temporary).unlink(missing_ok=True)
    for name in old.keys() - new.keys():
        target = _workspace_target(workspace, name)
        if target.exists():
            if not target.is_file() or checksum(target) != old[name]:
                raise ValueError('Obsolete workspace source was edited; existing edits were preserved')
            target.unlink()
            sync_directory(target.parent)
    atomic_json(marker, {'revision': current_revision})
