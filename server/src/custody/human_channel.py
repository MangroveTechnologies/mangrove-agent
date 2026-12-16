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
            'escrow_history_page': self.escrow_history_page,
            'get_escrow_request': self.get_escrow_request,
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
            'list_escrow_requests': self.list_escrow_requests,
            'approve_escrow_request': self.approve_escrow_request,
            'reject_escrow_request': self.reject_escrow_request,
        }
        if isinstance(request['operation'], str) and request['operation'].startswith('verification_'):
            from src.custody.verification import FundingVerification
            verification = FundingVerification(self.broker)
            methods.update(verification_prepare=verification.prepare, verification_status=verification.status,
                           verification_sign=verification.sign, verification_record=verification.record,
                           verification_cancel=verification.cancel_unsigned, verification_recover=verification.recover_expiry)
        if isinstance(request['operation'], str) and request['operation'].startswith('authority_'):
            from src.custody.service_authority import AuthorityCorrection
            correction = AuthorityCorrection(self.broker.policy)
            methods.update(authority_begin=correction.begin, authority_review=correction.review,
                           authority_approve=correction.approve)
        if isinstance(request['operation'], str) and request['operation'].startswith('guided_'):
            guide = self._guide()
            methods.update(guided_status=guide.status, guided_select=guide.select, guided_select_checked=guide.select_checked,
                           guided_reconcile_funding=guide.reconcile_funding,
                           guided_selection_retry=guide.retry_selection,
                           guided_new_channel=guide.new_channel, guided_select_channel=guide.select_channel,
                           guided_balance=guide.balance, guided_plan=guide.plan, guided_budget_plan=guide.budget_plan,
                           guided_approve=guide.approve, guided_retry=guide.retry, guided_cancel=guide.cancel)
        if request['operation'] == 'refund_action':
            from src.custody.refund_requests import RefundRequests
            result = RefundRequests(self.broker.policy).human(**request['arguments'])
            self.broker.notify_selection()
            return result
        if request['operation'] == 'wallet_launch_check':
            from src.custody.wallet_selection import require_launch_context
            return require_launch_context(self.broker.policy, **request['arguments'])
        method = methods.get(request['operation']) if isinstance(request['operation'], str) else None
        if method is None:
            raise ValueError('Operation is not available to the human channel')
        from src.custody.plan_errors import PlanRefused
        try:
            result = method(**request['arguments'])
        except PlanRefused:
            raise
        except Exception:
            if request['operation'] in {'guided_plan', 'guided_budget_plan'}:
                raise PlanRefused('PLAN_VALIDATION_REFUSED') from None
            raise
        if request['operation'] in {'create_wallet', 'import_wallet', 'backup_secret', 'confirm_backup',
                                     'approve_escrow', 'approve_escrow_request', 'enrollment_approve', 'guided_approve', 'guided_retry', 'guided_cancel', 'authority_approve'}:
            try:
                self._audit().capture_events()
            except Exception:
                # The committed local event is retained for the next poll.
                # Never misreport a completed wallet action as failed or retry it.
                pass
        if request['operation'] in {'guided_balance', 'guided_select', 'guided_select_checked', 'guided_selection_retry', 'guided_new_channel', 'guided_select_channel', 'guided_approve', 'approve',
                                    'sync', 'enrollment_approve', 'confirm_backup', 'authority_approve'}:
            self.broker.notify_selection()
        return result

    def _guide(self):
        from src.custody.guided_setup import GuidedSetup
        return GuidedSetup(self.broker.policy)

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

    def _escrow(self):
        from src.custody.action_requests import ActionRequests
        return ActionRequests(self.broker.policy)

    def escrow_history_page(self, wallet_address, chain_id, before=None):
        return self._escrow().history_page(wallet_address, chain_id, before)

    def get_escrow_request(self, identifier):
        return self._escrow().get_escrow(identifier)

    def list_escrow_requests(self):
        return self._escrow().list_escrow()

    def approve_escrow_request(self, identifier, expected_digest):
        record = self._escrow().get_escrow(identifier)
        if record['state'] != 'pending' or record['revision'] != expected_digest:
            raise ValueError('Escrow request changed or is no longer pending')
        self._guide().check_funding_approval(identifier, expected_digest)
        self.controller.approve_escrow(ReviewedEscrow(canonical(record['request']), record['revision']))
        return self._escrow().mark_escrow(identifier, expected_digest, 'approved')

    def reject_escrow_request(self, identifier, expected_digest):
        return self._escrow().mark_escrow(identifier, expected_digest, 'rejected')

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
