"""Protected human operations shared by desktop and legacy presentations.

Authority remains in custody runtime checks and the authenticated human channel.
This module does not import or launch a UI.
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from src.custody import runtime
from src.custody.policy import canonical, digest
from src.custody.transport import MAX_FRAME, _unique_object

NETWORKS = {'Base Sepolia (test funds)': ('testnet', 84532), 'Base Mainnet (real funds)': ('mainnet', 8453)}


@dataclass(frozen=True)
class ReviewedEscrow:
    """Keep precisely the bytes reviewed; never reread a mutable source file."""
    request_json: str
    revision: str


class HumanApprovals:
    def __init__(self, policy, spending, wallets=None, max_wallets=16):
        runtime.require()
        if wallets is None:
            from src.services import wallet_manager
            wallets = wallet_manager
        self.policy, self.spending, self.wallets = policy, spending, wallets
        if type(max_wallets) is not int or max_wallets < 1:
            raise ValueError('Invalid protected wallet count limit')
        self.max_wallets = max_wallets
        self.policy.db.execute('''CREATE TABLE IF NOT EXISTS human_action_events (
            id TEXT PRIMARY KEY, action_id TEXT NOT NULL, at INTEGER NOT NULL,
            action TEXT NOT NULL, outcome TEXT NOT NULL, public_details TEXT NOT NULL)''')
        self.policy.db.commit()

    def require_role(self):
        runtime.require()

    def enrollment_review(self, wallet_address, per_payment_micro_usd, total_limit_micro_usd):
        runtime.require()
        from src.custody.wallet_enrollment import Enrollment
        return Enrollment(self.policy).review(wallet_address, per_payment_micro_usd, total_limit_micro_usd)

    def enrollment_approve(self, review_digest, wallet_address, per_payment_micro_usd, total_limit_micro_usd):
        runtime.require()
        from src.custody.wallet_enrollment import Enrollment
        return Enrollment(self.policy).approve(review_digest, wallet_address, per_payment_micro_usd, total_limit_micro_usd)

    def _event(self, action_id, action, outcome, details):
        runtime.require()
        self.policy.db.execute('INSERT INTO human_action_events VALUES(?,?,?,?,?,?)',
                               (str(uuid.uuid4()), action_id, int(time.time()), action, outcome, canonical(details)))
        self.policy.db.commit()

    def list_wallets(self):
        runtime.require()
        return self.wallets.list_wallets()

    def create_wallet(self, network_name):
        runtime.require()
        if len(self.list_wallets()) >= self.max_wallets:
            raise ValueError('Custody wallet creation limit reached')
        network, chain_id = NETWORKS[network_name]
        from src.config import app_config
        from src.custody.network_policy import resolve
        resolve(app_config.X402_MANGROVE_ENVIRONMENT, f'eip155:{chain_id}')
        action_id = str(uuid.uuid4())
        details = {'chain': 'evm', 'network': network, 'chain_id': chain_id}
        self._event(action_id, 'wallet_create', 'approved', details)
        result = self.wallets.create_wallet(**details)
        self._event(action_id, 'wallet_create', 'completed', {**details, 'address': result.address})
        return result.address

    def import_wallet(self, secret, network_name):
        runtime.require()
        if len(self.list_wallets()) >= self.max_wallets:
            raise ValueError('Custody wallet creation limit reached')
        network, chain_id = NETWORKS[network_name]
        from src.config import app_config
        from src.custody.network_policy import resolve
        resolve(app_config.X402_MANGROVE_ENVIRONMENT, f'eip155:{chain_id}')
        action_id = str(uuid.uuid4())
        details = {'chain': 'evm', 'network': network, 'chain_id': chain_id}
        self._event(action_id, 'wallet_import', 'approved', details)
        # A one-use token exists only within this custody process. Neither it
        # nor the secret is put into an event, widget diagnostic or API reply.
        token = self.wallets.stash_external_secret(secret)
        result = self.wallets.import_wallet(token, **details)
        self._event(action_id, 'wallet_import', 'completed', {**details, 'address': result.address})
        return result.address

    def backup_secret(self, address):
        runtime.require()
        action_id = str(uuid.uuid4())
        self._event(action_id, 'wallet_backup', 'display_approved', {'address': address})
        return self.wallets.reveal_wallet_secret(address).secret

    def confirm_backup(self, address):
        runtime.require()
        result = self.wallets.confirm_backup(address)
        self._event(str(uuid.uuid4()), 'wallet_backup', 'confirmed', {'address': result.address})
        return True

    def load_escrow(self, path: Path) -> ReviewedEscrow:
        runtime.require()
        with path.open('rb') as stream:
            data = stream.read(MAX_FRAME + 1)
        if len(data) > MAX_FRAME:
            raise ValueError('Escrow request exceeds the size limit')
        request = json.loads(data, object_pairs_hook=_unique_object)
        self._validate_escrow(request)
        return ReviewedEscrow(canonical(request), digest(request))

    @staticmethod
    def _validate_escrow(request):
        from src.custody.batch import validate_escrow_request
        validate_escrow_request(request)

    def approve_escrow(self, reviewed: ReviewedEscrow):
        runtime.require()
        request = json.loads(reviewed.request_json)
        if digest(request) != reviewed.revision:
            raise ValueError('Escrow terms changed')
        self._validate_escrow(request)
        from src.custody.batch import validate_funding_charge
        validate_funding_charge(self.policy, request)
        # Existing signer still checks independent policy, nonce, exact terms,
        # backup, limits and approval age before releasing a deposit signature.
        with self.policy.db:
            self.policy.db.execute('INSERT OR REPLACE INTO approvals VALUES(?,?)',
                                   (digest({'operation': request['operation'], 'arguments': request['arguments']}), int(time.time())))
            self.policy.db.execute('INSERT INTO human_action_events VALUES(?,?,?,?,?,?)',
                                   (str(uuid.uuid4()), str(uuid.uuid5(uuid.NAMESPACE_URL, 'mangrove-escrow:' + reviewed.revision)), int(time.time()), 'escrow_deposit',
                                    'approved', canonical({'request_digest': reviewed.revision, **({'funding_charge': request['funding_charge']} if 'funding_charge' in request else {})})))
        return reviewed.revision
