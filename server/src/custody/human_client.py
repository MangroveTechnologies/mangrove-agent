"""Trusted native desktop client; never opens custody state or activates signing."""
from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from src.custody.bootstrap import validate_human_channel, verify_immutable_runtime
from src.custody.transport import MAX_FRAME, _unique_object, check_ancestors, check_owned_path, peer_uid, receive, send


class HumanClient:
    def __init__(self, settings):
        self.settings = settings
        self.path = validate_human_channel(settings)
        if self.path is None:
            raise ValueError('A human desktop identity has not been enrolled')
        self.require_role()

    def require_role(self):
        if os.geteuid() != self.settings['human_uid']:
            raise ValueError('Open this application in the enrolled human desktop session')

    def call(self, operation, arguments):
        self.require_role()
        uid = self.settings['custody_uid']
        check_ancestors(self.path.parent, allowed_owners={0, uid})
        info = self.path.lstat()
        # The socket is writable for connection admission; kernel peer identity
        # authenticates each call. Its containing directory is not writable.
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != uid:
            raise ValueError('The protected human endpoint is unavailable')
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(25)
            connection.connect(str(self.path))
            if peer_uid(connection) != uid:
                raise ValueError('The custody service identity did not match')
            send(connection, {'operation': operation, 'arguments': arguments})
            response = receive(connection, timeout_seconds=25)
        if response.get('ok') is not True:
            if operation == 'wallet_launch_check':
                from src.custody.launch_eligibility import LaunchRefused
                raise LaunchRefused(response.get('launch_code'))
            if operation in {'guided_plan', 'guided_budget_plan'}:
                from src.custody.plan_errors import PlanRefused
                raise PlanRefused(response.get('plan_code'), response.get('amounts'))
            if operation.startswith('verification_') and response.get('verification_code'):
                from src.custody.verification import VerificationRefused
                raise VerificationRefused(response['verification_code'])
            raise ValueError('The protected custody service refused this human action')
        return response['result']


def initialize(config_path):
    if os.name != 'posix' or sys.platform not in {'darwin', 'linux'} or not sys.flags.isolated:
        raise ValueError('Use the installed isolated Python launcher on a supported desktop')
    path = Path(config_path)
    if not path.is_absolute():
        raise ValueError('An absolute protected configuration path is required')
    check_owned_path(path, owner=0)
    check_ancestors(path.parent, allowed_owners={0})
    verify_immutable_runtime()
    settings = json.loads(path.read_text(), object_pairs_hook=_unique_object)
    for field in ('agent_uid', 'custody_uid'):
        if type(settings.get(field)) is not int or settings[field] <= 0:
            raise ValueError('Invalid protected role identity')
    if settings['agent_uid'] == settings['custody_uid']:
        raise ValueError('Custody and agent identities must differ')
    # Critically, do not initialize the wallet DB, import secret configuration,
    # or set runtime._active in this desktop process.
    return RemoteApprovals(HumanClient(settings))


class RemoteSpending:
    def __init__(self, client):
        self.client = client

    def history_page(self, wallet_address, chain_id, before=None):
        return self.client.call('spending_history_page', dict(wallet_address=wallet_address, chain_id=chain_id, before=before))

    def list_requests(self):
        return self.client.call('list_requests', {})

    def review(self, identifier):
        return self.client.call('review', {'identifier': identifier})

    def approve(self, identifier, expected_digest):
        return self.client.call('approve', {'identifier': identifier, 'expected_digest': expected_digest})

    def reject(self, identifier, expected_digest):
        return self.client.call('reject', {'identifier': identifier, 'expected_digest': expected_digest})

    def sync(self, identifier):
        return self.client.call('sync', {'identifier': identifier})


class RemoteApprovals:
    desktop_remote = True
    def __init__(self, client):
        self.client = client
        self.spending = RemoteSpending(client)

    def require_role(self):
        self.client.require_role()

    def open_claude(self, token, wallet_address):
        self.require_role()
        if sys.platform != 'darwin':
            raise ValueError('The installed Claude Terminal handoff requires macOS')
        self.client.call('wallet_launch_check', {'token': token, 'wallet_address': wallet_address})
        launcher = Path('/Library/MangroveCustody/client-template/scripts/custody-claude.command')
        check_ancestors(launcher.parent, allowed_owners={0})
        check_owned_path(launcher, owner=0)
        subprocess.run(['/usr/bin/open', '-a', 'Terminal', str(launcher)],
                       check=True, timeout=10, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def refund_action(self, action, channel_id, expected_token, identifier=None, expected_digest=None):
        return self.client.call('refund_action', dict(action=action, channel_id=channel_id,
            expected_token=expected_token, identifier=identifier, expected_digest=expected_digest))

    def guided_status(self):
        return self.client.call('guided_status', {})

    def guided_select(self, wallet_address):
        return self.client.call('guided_select', {'wallet_address': wallet_address})

    def guided_select_checked(self, wallet_address, expected_token):
        return self.client.call('guided_select_checked', {'wallet_address': wallet_address, 'expected_token': expected_token})

    def guided_balance(self):
        return self.client.call('guided_balance', {})

    def guided_selection_retry(self, token):
        return self.client.call('guided_selection_retry', {'token': token})

    def guided_select_channel(self, identifier, channel_id, expected_token):
        return self.client.call('guided_select_channel', {'identifier': identifier,
            'channel_id': channel_id, 'expected_token': expected_token})

    def guided_new_channel(self, identifier, expected_wallet, expected_channel_salt, expected_service_origin):
        return self.client.call('guided_new_channel', {'identifier': identifier,
            'expected_wallet': expected_wallet, 'expected_channel_salt': expected_channel_salt,
            'expected_service_origin': expected_service_origin})

    def guided_plan(self, total_limit_micro_usd, funding_micro_usd):
        from src.custody.plan_errors import PlanRefused
        try:
            return self.client.call('guided_plan', {'total_limit_micro_usd': total_limit_micro_usd, 'funding_micro_usd': funding_micro_usd})
        except OSError:
            raise PlanRefused('PLAN_CONNECTION_UNAVAILABLE') from None

    def guided_budget_plan(self, remaining_budget_micro_usd, funding_micro_usd):
        from src.custody.plan_errors import PlanRefused
        try:
            return self.client.call('guided_budget_plan', {'remaining_budget_micro_usd': remaining_budget_micro_usd,
                                                          'funding_micro_usd': funding_micro_usd})
        except OSError:
            raise PlanRefused('PLAN_CONNECTION_UNAVAILABLE') from None

    def guided_approve(self, plan_id, review_digest):
        return self.client.call('guided_approve', {'plan_id': plan_id, 'review_digest': review_digest})

    def guided_retry(self, plan_id):
        return self.client.call('guided_retry', {'plan_id': plan_id})

    def guided_cancel(self, plan_id, review_digest):
        return self.client.call('guided_cancel', {'plan_id': plan_id, 'review_digest': review_digest})

    def list_wallets(self):
        return [SimpleNamespace(**item) for item in self.client.call('list_wallets', {})]

    def create_wallet(self, network_name):
        return self.client.call('create_wallet', {'network_name': network_name})

    def import_wallet(self, secret, network_name):
        return self.client.call('import_wallet', {'secret': secret, 'network_name': network_name})

    def backup_secret(self, address):
        return self.client.call('backup_secret', {'address': address})

    def confirm_backup(self, address):
        return self.client.call('confirm_backup', {'address': address})

    def enrollment_review(self, wallet_address, per_payment_micro_usd, total_limit_micro_usd):
        return self.client.call('enrollment_review', {'wallet_address': wallet_address,
                                'per_payment_micro_usd': per_payment_micro_usd,
                                'total_limit_micro_usd': total_limit_micro_usd})

    def enrollment_approve(self, review_digest, wallet_address, per_payment_micro_usd, total_limit_micro_usd):
        return self.client.call('enrollment_approve', {'review_digest': review_digest, 'wallet_address': wallet_address,
                                'per_payment_micro_usd': per_payment_micro_usd,
                                'total_limit_micro_usd': total_limit_micro_usd})

    def audit_poll(self):
        return self.client.call('audit_poll', {})

    def audit_retry(self):
        return self.client.call('audit_retry', {})

    def escrow_history_page(self, wallet_address, chain_id, before=None):
        return self.client.call('escrow_history_page', dict(wallet_address=wallet_address, chain_id=chain_id, before=before))

    def get_escrow_request(self, identifier):
        return self.client.call('get_escrow_request', {'identifier': identifier})

    def list_escrow_requests(self):
        return self.client.call('list_escrow_requests', {})

    def approve_escrow_request(self, identifier, expected_digest):
        return self.client.call('approve_escrow_request', {'identifier': identifier, 'expected_digest': expected_digest})

    def reject_escrow_request(self, identifier, expected_digest):
        return self.client.call('reject_escrow_request', {'identifier': identifier, 'expected_digest': expected_digest})

    def load_escrow(self, path):
        from src.custody.human_approvals import ReviewedEscrow
        self.require_role()
        with path.open('rb') as stream:
            raw = stream.read(MAX_FRAME + 1)
        if len(raw) > MAX_FRAME:
            raise ValueError('Escrow request exceeds size limit')
        reviewed = self.client.call('review_escrow', {'request_json': raw.decode('utf-8')})
        return ReviewedEscrow(**reviewed)

    def approve_escrow(self, reviewed):
        return self.client.call('approve_escrow', {'request_json': reviewed.request_json, 'revision': reviewed.revision})
