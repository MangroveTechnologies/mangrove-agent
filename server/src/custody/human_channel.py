"""Human-only local administration, authenticated by a separately enrolled OS UID.

This broker is never dispatched on the agent socket. No bearer token, chat flag,
network origin, or request field can substitute for the kernel peer identity.
"""
from __future__ import annotations

import json

from src.custody.human_approvals import HumanApprovals, ReviewedEscrow
from src.custody.policy import canonical, digest
from src.custody.spending_approvals import SpendingApprovals
from src.custody.transport import _unique_object


class HumanBroker:
    def __init__(self, broker):
        self.broker = broker
        self.spending = SpendingApprovals(broker.policy)
        self.controller = HumanApprovals(broker.policy, self.spending,
                                         max_wallets=broker.settings.get('max_wallets', 16))

    def dispatch(self, request):
        if set(request) != {'operation', 'arguments'} or not isinstance(request['arguments'], dict):
            raise ValueError('Invalid human request')
        # Fixed methods and signatures. Unknown fields fail Python argument
        # binding; there is no eval, arbitrary getattr, path read or signer.
        methods = {
            'list_wallets': self.list_wallets,
            'create_wallet': self.controller.create_wallet,
            'import_wallet': self.controller.import_wallet,
            'backup_secret': self.controller.backup_secret,
            'confirm_backup': self.controller.confirm_backup,
            'list_requests': self.spending.list_requests,
            'spending_history_page': self.spending.history_page,
            'review': self.spending.review,
            'approve': self.spending.approve,
            'reject': self.spending.reject,
            'sync': self.spending.sync,
            'review_escrow': self.review_escrow,
            'approve_escrow': self.approve_escrow,
            'enrollment_review': self.enrollment_review,
            'enrollment_approve': self.enrollment_approve,
            'refresh_accounting': self.refresh_accounting,
            'audit_poll': self.audit_poll,
            'audit_retry': self.audit_retry,
        }
        if request['operation'] == 'wallet_launch_check':
            from src.custody.wallet_selection import require_ready
            return require_ready(self.broker.policy, **request['arguments'])
        method = methods.get(request['operation']) if isinstance(request['operation'], str) else None
        if method is None:
            raise ValueError('Operation is not available to the human channel')
        result = method(**request['arguments'])
        if request['operation'] in {'create_wallet', 'import_wallet', 'backup_secret', 'confirm_backup',
                                     'approve_escrow', 'enrollment_approve'}:
            try:
                self._audit().capture_events()
            except Exception:
                # The committed local event is retained for the next poll.
                # Never misreport a completed wallet action as failed or retry it.
                pass
        if request['operation'] in {'approve', 'sync', 'enrollment_approve', 'confirm_backup'}:
            self.broker.notify_selection()
        return result


    def enrollment_review(self, wallet_address, per_payment_micro_usd, total_limit_micro_usd):
        from src.custody.wallet_enrollment import Enrollment
        return Enrollment(self.broker.policy).review(wallet_address, per_payment_micro_usd, total_limit_micro_usd)

    def enrollment_approve(self, review_digest, wallet_address, per_payment_micro_usd, total_limit_micro_usd):
        from src.custody.wallet_enrollment import Enrollment
        return Enrollment(self.broker.policy).approve(review_digest, wallet_address, per_payment_micro_usd, total_limit_micro_usd)

    def _audit(self):
        from pathlib import Path

        from src.custody.audit_sync import AuditSync
        return AuditSync(self.broker.policy, Path(self.broker.settings['state_dir']))

    def audit_poll(self):
        audit = self._audit()
        consent = self.broker.settings.get('installation_consent')
        if consent is not None:
            audit.capture_installation(consent)
        return audit.status()

    def audit_retry(self):
        return self._audit().retry()


    def list_wallets(self):
        return [item.model_dump(mode='json') for item in self.controller.list_wallets()]

    def review_escrow(self, request_json):
        request = json.loads(request_json, object_pairs_hook=_unique_object)
        self.controller._validate_escrow(request)
        return {'request_json': canonical(request), 'revision': digest(request)}

    def approve_escrow(self, request_json, revision):
        return self.controller.approve_escrow(ReviewedEscrow(request_json, revision))

    def refresh_accounting(self, wallet_address, chain_id):
        from src.custody.accounting_refresh import refresh_accounting
        return refresh_accounting(self.broker.policy, wallet_address, chain_id)
