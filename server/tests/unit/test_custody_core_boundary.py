"""Security and route boundaries for the independently usable approval core."""
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from src.custody import human_channel, receipt_transport
from src.custody.daemon import Broker
from src.custody.policy import canonical

from tests.unit.test_spending_approvals import approvals, propose  # noqa: F401


def test_wrong_key_ack_never_activates_spending(approvals, monkeypatch):  # noqa: F811 -- fixture injection
    a = approvals
    request = propose(a)
    body = dict(approval_id=request['approval_id'], revision=request['revision'],
                status='recorded', recorded_at='2026-12-02T00:00:00+00:00')
    body['signature'] = Ed25519PrivateKey.generate().sign(
        ('Mangrove approval acknowledgment v1\n' + canonical(body)).encode()).hex()
    monkeypatch.setattr(receipt_transport, 'post_json', lambda *args, **kwargs:
                        httpx.Response(200, json=body, request=httpx.Request('POST', 'https://service.example')))
    assert a.store.approve(request['approval_id'], request['revision'])['state'] == 'approved_pending_sync'
    assert a.store.status(a.wallet, 84532)['total_limit_micro_usd'] == 10_000_000


@pytest.mark.parametrize('operation', ['approve', 'reject', 'enrollment_approve', 'guided_approve',
                                       'authority_approve', 'approve_escrow_request', 'refresh_accounting', 'verification_sign',
                                       'verification_prepare', 'verification_status', 'verification_record',
                                       'verification_cancel', 'verification_recover'])
def test_agent_cannot_dispatch_deferred_or_human_operations(approvals, operation):  # noqa: F811 -- fixture injection
    broker = object.__new__(Broker)
    broker.settings = {}
    broker.policy = approvals.policy
    with pytest.raises(ValueError, match='not available'):
        broker.dispatch({'operation': operation, 'arguments': {}})


@pytest.mark.parametrize('operation', ['verification_submit', 'verification_settle', 'verification_delete'])
def test_human_core_does_not_register_future_operations(monkeypatch, operation):
    monkeypatch.setattr(human_channel, 'HumanApprovals', Mock())
    monkeypatch.setattr(human_channel, 'SpendingApprovals', Mock())
    from src.custody import verification
    monkeypatch.setattr(verification, 'FundingVerification', Mock())
    broker = human_channel.HumanBroker(SimpleNamespace(policy=Mock(), settings={}))
    with pytest.raises(ValueError, match='not available'):
        broker.dispatch({'operation': operation, 'arguments': {}})


@pytest.mark.parametrize('operation,method,arguments', [
    ('guided_setup_status', 'status', {'agent': True}),
    ('guided_setup_report', 'report', {}),
    ('guided_accounting_report', 'report_accounting', {}),
    ('propose_escrow_review', 'propose_escrow', {}),
    ('escrow_review_status', 'reconcile_status', {}),
])
def test_agent_guided_routes_preserve_implementation_guards(approvals, monkeypatch, operation, method, arguments):  # noqa: F811
    from src.custody import action_requests, guided_setup
    guarded = Mock()
    getattr(guarded, method).side_effect = ValueError('Exact request refused by guarded implementation')
    factory = Mock(return_value=guarded)
    target, name = ((action_requests, 'ActionRequests') if operation in {'propose_escrow_review', 'escrow_review_status'}
                    else (guided_setup, 'GuidedSetup'))
    monkeypatch.setattr(target, name, factory)
    broker = object.__new__(Broker)
    broker.settings = {}
    broker.policy = approvals.policy
    before = list(broker.policy.db.iterdump())
    with pytest.raises(ValueError, match='Exact request refused'):
        broker.dispatch({'operation': operation, 'arguments': {}})
    factory.assert_called_once_with(broker.policy)
    getattr(guarded, method).assert_called_once_with(**arguments)
    assert list(broker.policy.db.iterdump()) == before


@pytest.mark.parametrize('operation,method,arguments', [
    ('verification_prepare', 'prepare', {}),
    ('verification_status', 'status', {}),
    ('verification_sign', 'sign', {'expected_digest': 'original-revision'}),
    ('verification_record', 'record', {'expected_digest': 'original-revision', 'result': {'public': 'evidence'}}),
    ('verification_cancel', 'cancel_unsigned', {'expected_digest': 'original-revision'}),
    ('verification_recover', 'recover_expiry', {'expected_digest': 'original-revision'}),
])
def test_human_verification_routes_preserve_implementation_guards(monkeypatch, operation, method, arguments):
    from src.custody import verification
    monkeypatch.setattr(human_channel, 'HumanApprovals', Mock())
    monkeypatch.setattr(human_channel, 'SpendingApprovals', Mock())
    guarded = Mock()
    getattr(guarded, method).side_effect = ValueError('Exact diagnostic refused by guarded implementation')
    factory = Mock(return_value=guarded)
    monkeypatch.setattr(verification, 'FundingVerification', factory)
    core = SimpleNamespace(policy=Mock(), settings={})
    broker = human_channel.HumanBroker(core)
    with pytest.raises(ValueError, match='Exact diagnostic refused'):
        broker.dispatch({'operation': operation, 'arguments': arguments})
    factory.assert_called_once_with(core)
    getattr(guarded, method).assert_called_once_with(**arguments)
