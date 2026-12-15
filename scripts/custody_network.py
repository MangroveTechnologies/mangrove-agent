"""Administrator-reviewed, crash-resumable switching of isolated network profiles.

Profiles retain their own complete private state. Never copy wallet ciphertext,
reset a ledger, relabel a wallet, or grant a spending permission during a switch.
"""
from __future__ import annotations

import json
import hashlib
import os
import secrets
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from custody_upgrade import ProtectedUpgrade, atomic_json, sync_directory

NETWORKS = {
    'sepolia': ('eip155:84532', '0x036CbD53842c5426634e7929541eC2318f3dCF7e'),
    'mainnet': ('eip155:8453', '0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913'),
}
ROUTING = ('X402_NETWORK', 'X402_USDC_CONTRACT', 'X402_MANGROVE_BASE_URL',
           'X402_MANGROVE_ENVIRONMENT', 'X402_PAY_TO', 'X402_BATCH_RECEIVER_AUTHORIZER',
           'X402_BATCH_WITHDRAW_DELAY', 'CUSTODY_SERVICE_METADATA')


def verify_metadata(value, *, pin, origin, network, challenge):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    import re

    fields = {'version', 'algorithm', 'public_key', 'service_origin', 'chain_id', 'pay_to',
              'receiver_authorizer', 'withdraw_delay_seconds', 'challenge', 'signature'}
    if (not isinstance(value, dict) or set(value) != fields or type(value['version']) is not int
            or value['version'] != 1 or value['algorithm'] != 'Ed25519'
            or value['public_key'] != pin or value['service_origin'] != origin
            or type(value['chain_id']) is not int or value['chain_id'] != int(network.split(':')[1])
            or value['challenge'] != challenge
            or type(value['withdraw_delay_seconds']) is not int
            or not 900 <= value['withdraw_delay_seconds'] <= 2592000):
        raise ValueError('Backend network, identity or service terms do not match the requested switch')
    for field in ('pay_to', 'receiver_authorizer'):
        if not isinstance(value[field], str) or not re.fullmatch('0x[0-9a-f]{40}', value[field]) or int(value[field], 16) == 0:
            raise ValueError('Invalid signed payment receiver')
    body = {k: v for k, v in value.items() if k != 'signature'}
    message = 'Mangrove custody enrollment v1\n' + json.dumps(body, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    Ed25519PublicKey.from_public_bytes(bytes.fromhex(pin)).verify(bytes.fromhex(value['signature']), message.encode('ascii'))
    return value


def fetch_metadata(application, pin, network):
    base = application['X402_MANGROVE_BASE_URL'].rstrip('/')
    url = urlsplit(base)
    if (url.username or url.password or url.query or url.fragment or url.path != '/api/v1'
            or not url.hostname or (url.scheme != 'https' and not
                (url.scheme == 'http' and url.hostname in {'localhost', '127.0.0.1'}))):
        raise ValueError('Invalid protected backend destination')
    challenge = secrets.token_hex(32)

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_args, **_kwargs):
            raise ValueError('Approval metadata redirects are not supported')

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(base + '/wallet-approvals/public-key?challenge=' + challenge, timeout=10) as response:
        raw = response.read(4097)
        if response.status != 200 or len(raw) > 4096:
            raise ValueError('Approval metadata response is unavailable or too large')
    return verify_metadata(json.loads(raw), pin=pin, origin=f'{url.scheme}://{url.netloc}',
                           network=network, challenge=challenge)


class NetworkMigration(ProtectedUpgrade):
    def __init__(self, root, owned, run):
        super().__init__(root, root / 'app', owned, run)
        self.application_path = self.root / 'configuration/config/custody-config.json'
        self.profiles_path = self.root / 'network-profiles.json'
        self.pending = self.root / '.network-migration.json'
        self.publication = self.root / '.network-publication.json'

    def read(self, path):
        self.owned(path, 0)
        return json.loads(path.read_text())

    def inspect(self):
        self._inspect()
        if self.work.exists():
            raise ValueError('Recover the pending code upgrade before switching networks')
        self.application = self.read(self.application_path)
        self.network = self.application['X402_NETWORK']
        if self.network not in {v[0] for v in NETWORKS.values()}:
            raise ValueError('Unsupported installed network')
        if self.record['routing'].get('X402_NETWORK') != self.network:
            raise ValueError('Installed routing disagrees; recover migration before continuing')
        token = next(token for chain, token in NETWORKS.values() if chain == self.network)
        if self.application.get('X402_USDC_CONTRACT', '').lower() != token.lower():
            raise ValueError('Protected token differs from its network')

    def idle(self):
        # Parent holds daemon.lock throughout inspection and config publication.
        # This subprocess owns its normal private ledger; no keys or signatures
        # are read or returned to the administrator process.
        import pwd
        program = '''import sys
sys.path.insert(0,sys.argv[1])
from src.custody.bootstrap import initialize
from src.custody.policy import Policy
from src.custody.network_transition import require_idle, NetworkTransitionBlocked
from pathlib import Path
try:
 settings=initialize(sys.argv[2])
 policy=Policy(settings['policy'],Path(settings['state_dir']))
 require_idle(policy)
except NetworkTransitionBlocked as error:
 raise SystemExit('Network switch refused: '+error.code+'. Resolve this work on the active network before switching.') from None
except Exception:
 raise SystemExit('Network inspection failed: INSPECTION_UNAVAILABLE. No conclusion about outstanding work was reached.') from None
'''
        self.run('/usr/bin/sudo', '-H', '-u', pwd.getpwuid(self.settings['custody_uid']).pw_name,
                 self.app / '.venv/bin/python', '-I', '-c', program, self.app / 'server', self.policy_path, timeout=60)

    def prepare(self, name, metadata):
        network, token = NETWORKS[name]
        profiles = self.read(self.profiles_path) if self.profiles_path.exists() else {'version': 1, 'profiles': {}}
        if profiles.get('version') != 1 or not isinstance(profiles.get('profiles'), dict):
            raise ValueError('Unsupported network profile registry')
        profiles['profiles'][self.network] = {'application': self.application, 'settings': self.settings}
        target = profiles['profiles'].get(network)
        if target is None:
            state = self.root / ('state-' + name)
            if state.exists() or state.is_symlink():
                raise ValueError('Unregistered network state exists; administrator review required')
            # Never inherit spending/trading permissions into another network.
            base = self.settings['policy']
            if any(base.get(k) for k in ('x402', 'x402_batch', 'swap_rules', 'identity_chains', 'identity_wallets', 'siwx_origins')):
                raise ValueError('Custom administrator permissions require a separate migration review')
            application = {**self.application, 'DB_PATH': str(state / 'wallets.db'),
                           'MASTER_KEY_PATH': str(state / 'master.key')}
            settings = {**self.settings, 'state_dir': str(state)}
            fresh = True
        else:
            application, settings = target['application'], target['settings']
            if (application.get('X402_NETWORK') != network
                    or application.get('X402_USDC_CONTRACT', '').lower() != NETWORKS[name][1].lower()):
                raise ValueError('Saved profile network differs; refusing to relabel wallet state')
            for field in ('agent_uid', 'custody_uid', 'human_uid', 'socket_path', 'human_socket_path'):
                if settings.get(field) != self.settings.get(field):
                    raise ValueError('Network profile identities differ')
            # A funded profile cannot silently change payee/authority or receipt pin.
            old = application['CUSTODY_SERVICE_METADATA']
            if any(old[k] != metadata[k] for k in old if k not in {'challenge', 'signature'}):
                raise ValueError('Saved network service terms changed; independent recovery required')
            self.owned(Path(settings['state_dir']), settings['custody_uid'], private=True)
            fresh = False
        # Pausing a testnet is safe only when neither profile can reference the
        # other's keys or ledger. Validate the retained target as well as new
        # profiles, including aliases and nested directories, before approval.
        source_state = Path(self.settings['state_dir']).resolve()
        target_state = Path(settings['state_dir']).resolve()
        if not Path(settings['state_dir']).is_absolute():
            raise ValueError('Network profile state directory must be absolute')
        if (source_state == target_state or source_state.is_relative_to(target_state)
                or target_state.is_relative_to(source_state)):
            raise ValueError('Network profiles must have separate state directories')
        for config, state in ((self.application, source_state), (application, target_state)):
            if (not Path(config['DB_PATH']).is_absolute() or not Path(config['MASTER_KEY_PATH']).is_absolute()
                    or Path(config['DB_PATH']).resolve() != state / 'wallets.db'
                    or Path(config['MASTER_KEY_PATH']).resolve() != state / 'master.key'):
                raise ValueError('Network profile database or key path does not match its state directory')
        for parent in target_state.parents:
            self.owned(parent, 0)
        pause_testnet = self.network == 'eip155:84532' and network == 'eip155:8453'
        application = {**application, 'X402_NETWORK': network, 'X402_USDC_CONTRACT': token,
                       'CUSTODY_SERVICE_METADATA': metadata, 'X402_PAY_TO': metadata['pay_to'],
                       'X402_BATCH_RECEIVER_AUTHORIZER': metadata['receiver_authorizer'],
                       'X402_BATCH_WITHDRAW_DELAY': metadata['withdraw_delay_seconds']}
        profiles['profiles'][network] = {'application': application, 'settings': settings, 'status': 'active'}
        profiles['profiles'][self.network]['status'] = 'paused'
        profiles['profiles'][self.network]['reconciliation_required_on_resume'] = True
        profiles['active_network'] = network
        profiles.setdefault('history', []).append({'from': self.network, 'to': network,
                                                   'human_uid': self.settings['human_uid'],
                                                   'approved_at': int(time.time()),
                                                   'source_disposition': 'paused_testnet' if pause_testnet else 'idle'})
        record = {**self.record, 'routing': {**self.record['routing'], **{k: application[k] for k in ROUTING}}}
        # The first profile keeps the existing workspace; new profiles get an
        # independent client journal/auth configuration, never copied secrets.
        workspaces = dict(self.record.get('network_workspaces', {}))
        workspaces.setdefault(self.network, self.record.get('workspace_name', 'MangroveAgent'))
        workspaces.setdefault(network, 'MangroveAgent-' + name)
        record.update(network_workspaces=workspaces, workspace_name=workspaces[network])
        return {'version': 1, 'phase': 'prepared', 'network': network, 'fresh': fresh,
                'pause_testnet': pause_testnet, 'application': application,
                'settings': settings, 'record': record, 'profiles': profiles}

    def publish(self, transaction):
        state = Path(transaction['settings']['state_dir'])
        uid = transaction['settings']['custody_uid']
        if transaction['fresh'] and not state.exists():
            state.mkdir(mode=0o700)
        if transaction['fresh'] and state.lstat().st_uid == 0:
            # Resume a crash between mkdir and chown, only for this exact empty
            # directory in the already-approved journal.
            self.owned(state, 0, private=True)
            if any(state.iterdir()):
                raise ValueError('Unexpected files in a new network state directory')
            os.chown(state, uid, -1)
            sync_directory(state.parent)
        self.owned(state, uid, private=True)
        # setup.json is last; all readers refuse while the journal exists.
        atomic_json(self.profiles_path, transaction['profiles'])
        atomic_json(self.application_path, transaction['application'], mode=0o644)
        atomic_json(self.policy_path, transaction['settings'], mode=0o644)
        atomic_json(self.record_path, transaction['record'], mode=0o644)
        self.settings = transaction['settings']
        transaction['phase'] = 'published'
        fingerprint = lambda value: hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        # The custody UID cannot read the root-private recovery journal. This
        # public receipt contains hashes only and permits startup of exactly the
        # completed pair of protected configuration files.
        atomic_json(self.publication, {'version': 1, 'application_digest': fingerprint(transaction['application']),
                                      'settings_digest': fingerprint(transaction['settings'])}, mode=0o644)
        atomic_json(self.pending, transaction)

    def apply_network(self, name, *, confirm, fetch=fetch_metadata):
        from custody_upgrade import installation_lock
        with installation_lock(self.root, self.owned):
            if self.pending.exists() or self.pending.is_symlink():
                transaction = self.read(self.pending)
                if transaction.get('version') != 1 or transaction.get('network') != NETWORKS[name][0]:
                    raise ValueError('Resume the originally approved network migration first')
                # Recovery completes the already approved publication, never
                # restores a private ledger over signatures made since a crash.
                self.settings = self.read(self.policy_path)
                self.stop()
                active_state = Path(self.settings['state_dir'])
                # A crash can precede the new daemon's first lock creation.
                # No daemon may run while this journal is pending; stop above
                # removes any prior service before recovering publication.
                descriptor = self.quiesce() if (active_state / 'daemon.lock').exists() else None
                try:
                    self.publish(transaction)
                finally:
                    if descriptor is not None:
                        os.close(descriptor)
                self.start()
                self.probe()
                self.pending.unlink()
                self.publication.unlink(missing_ok=True)
                sync_directory(self.root)
                return
            self.inspect()
            network = NETWORKS[name][0]
            from src.custody.network_policy import resolve
            resolve(self.application.get('X402_MANGROVE_ENVIRONMENT'), network)
            metadata = fetch(self.application, self.settings['policy']['approval_receipt_public_key'], network)
            if network == self.network:
                current = self.application['CUSTODY_SERVICE_METADATA']
                if any(current[k] != metadata[k] for k in current if k not in {'challenge', 'signature'}):
                    raise ValueError('Installed service terms changed; independent recovery required')
                self.probe()
                return
            transaction = self.prepare(name, metadata)
            confirm(self.network, network, self.application['X402_MANGROVE_BASE_URL'], transaction['fresh'])
            self.stop()
            descriptor = None
            try:
                descriptor = self.quiesce()
                if not transaction['pause_testnet']:
                    self.idle()
                # A Sepolia profile may retain durable pending work and escrow.
                # The daemon is stopped and its state lock is held here. No old
                # ledger is opened, copied, settled, reset or reclassified; the
                # approved target has independently validated state paths.
                self.publication.unlink(missing_ok=True)
                sync_directory(self.root)
                atomic_json(self.pending, transaction)
                self.publish(transaction)
            except BaseException:
                # Before journal publication the old profile remains complete.
                # After it, leave services stopped and require explicit resume.
                if descriptor is not None:
                    os.close(descriptor)
                    descriptor = None
                if not self.pending.exists():
                    self.start()
                raise
            finally:
                if descriptor is not None:
                    os.close(descriptor)
            self.start()
            self.probe()
            self.pending.unlink()
            self.publication.unlink(missing_ok=True)
            sync_directory(self.root)
