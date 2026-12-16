"""First-funding correction uses synthetic keys, metadata and chain evidence."""
import json
import time
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.custody import guided_setup, receipt_transport, service_authority
from src.custody.policy import canonical, digest
from src.custody.wallet_enrollment import Enrollment
from tests.unit.test_spending_approvals import approvals  # noqa: F401


@pytest.mark.parametrize('operation', ['authority_begin', 'authority_review', 'authority_approve'])
def test_agent_channel_cannot_request_authority_correction(operation):
    from src.custody.daemon import Broker
    broker = Broker.__new__(Broker)
    broker.settings = {}
    with pytest.raises(ValueError, match='not available to the agent'):
        broker.dispatch({'operation': operation, 'arguments': {}})


@pytest.fixture
def correction(approvals, monkeypatch):  # noqa: F811
    from src.config import app_config
    from src.services import wallet_manager
    a = approvals
    key = Ed25519PrivateKey.generate()
    a.accounting_key = key
    a.policy._base_settings.pop('x402')
    a.policy._base_settings.pop('x402_batch')
    a.policy._base_settings['approval_receipt_public_key'] = key.public_key().public_bytes_raw().hex()
    metadata = {**app_config.CUSTODY_SERVICE_METADATA, 'public_key': key.public_key().public_bytes_raw().hex()}
    def signed(item):
        body = {k: v for k, v in item.items() if k != 'signature'}
        return {**body, 'signature': key.sign(('Mangrove custody enrollment v1\n' + canonical(body)).encode()).hex()}
    monkeypatch.setattr(app_config, 'CUSTODY_SERVICE_METADATA', signed(metadata))
    for k, v in dict(X402_NETWORK='eip155:84532', X402_PAY_TO='0x'+'22'*20,
                    X402_BATCH_RECEIVER_AUTHORIZER='0x'+'22'*20, X402_BATCH_WITHDRAW_DELAY=86400).items():
        monkeypatch.setattr(app_config, k, v)
    def post(url, envelope, timeout_seconds):
        if url.endswith('/head'):
            body = dict(version=1, **envelope, revision=None, checked_at=int(time.time()))
            body['signature'] = key.sign(('Mangrove approval head v1\n' + canonical(body)).encode()).hex()
            return httpx.Response(200, json=body, request=httpx.Request('POST', url))
        a.posted.append(envelope)
        body = dict(approval_id=envelope['approval']['approval_id'], revision=digest(envelope['approval']),
                    status='recorded', recorded_at='2026-12-02T00:00:00+00:00')
        body['signature'] = key.sign(('Mangrove approval acknowledgment v1\n' + canonical(body)).encode()).hex()
        return httpx.Response(200, json=body, request=httpx.Request('POST', url))
    monkeypatch.setattr(receipt_transport, 'post_json', post)
    monkeypatch.setattr(wallet_manager, 'list_wallets', lambda: [SimpleNamespace(address=a.wallet, chain='evm', chain_id=84532, backup_confirmed_at=1)])
    def balance(*args, **kwargs):
        return dict(state='verified', wallet_micro_usd=20_000_000, escrow_onchain_micro_usd=0,
                    escrow_deposited_micro_usd=0, escrow_claimed_micro_usd=0, withdraw_requested_at=0,
                    checked_at=int(time.time()))
    monkeypatch.setattr(guided_setup, 'read_balances', balance)
    enrollment = Enrollment(a.policy)
    review = enrollment.review(a.wallet, 1_000_000, 10_000_000)
    enrollment.approve(review['review_digest'], a.wallet, 1_000_000, 10_000_000)
    guide = guided_setup.GuidedSetup(a.policy)
    guide.select(a.wallet)
    # Simulate a persisted pre-allocation plan: old code allowed a 10-USDC
    # funding intent despite 7-USDC historical use. New preparation must not.
    plan = guide.plan(10_000_000, 0)['plan']
    plan['summary']['funding_micro_usd'] = 10_000_000
    plan['review_digest'] = digest({'summary': plan['summary'], 'base': a.policy.approval_base_settings, 'enrollment': None})
    plan.update(state='needs_review', error_code='PREPARATION_UNAVAILABLE')
    state = guide._load()
    state['plan'] = plan
    guide._save(state)
    c = service_authority.AuthorityCorrection(a.policy)
    c.begin()
    candidate = signed({**metadata, 'receiver_authorizer': '0x'+'33'*20, 'challenge': c._load()['challenge']})
    return SimpleNamespace(a=a, c=c, candidate=candidate, guide=guide, signed=signed, balance=balance)


def test_correction_preserves_plan_usage_caps_and_old_receipts(correction):
    f = correction
    old = f.guide.status()['plan']
    old_rows = f.a.policy.db.execute('SELECT id,request,signature,receipt FROM spending_requests').fetchall()
    review = f.c.review(f.candidate)
    assert f.a.policy.settings['x402_batch']['receiver_authorizer'] == '0x'+'22'*20
    result = f.c.approve(review['review_digest'])
    assert result['state'] == 'active'
    assert f.guide.status()['plan']['id'] == old['id']
    assert f.guide.status()['plan']['summary']['funding_micro_usd'] == 10_000_000
    assert f.guide.status()['plan']['state'] == 'funding_requested'
    policy = f.a.policy.settings
    assert policy['x402_batch']['receiver_authorizer'] == '0x'+'33'*20
    assert policy['x402']['max_payment_micro_usd'] == 1_000_000
    assert policy['x402']['lifetime_micro_usd'] == 10_000_000
    assert f.a.store._used() == 7_000_000
    for row in old_rows:
        assert tuple(f.a.policy.db.execute('SELECT id,request,signature,receipt FROM spending_requests WHERE id=?', (row[0],)).fetchone()) == tuple(row)
    assert service_authority.AuthorityCorrection(f.a.policy).begin()['review_digest'] == review['review_digest']
    assert f.c.approve(review['review_digest']) == result
    assert len(f.a.posted) == 2


@pytest.mark.parametrize('field,value', [('service_origin', 'https://evil.example'), ('pay_to', '0x'+'44'*20),
    ('chain_id', 8453), ('withdraw_delay_seconds', 900), ('challenge', '0'*64), ('signature', '00'*64)])
def test_correction_rejects_changed_scope_or_signature(correction, field, value):
    candidate = {**correction.candidate, field: value}
    if field != 'signature':
        candidate = correction.signed(candidate)
    with pytest.raises(ValueError):
        correction.c.review(candidate)


@pytest.mark.parametrize('outcome', ['signed', 'reserved', 'replayed', 'replacement_reserved'])
def test_correction_refuses_any_signed_or_uncertain_batch_history(correction, outcome):
    correction.a.policy._record('sign_batch_payment', '0'*64, outcome)
    correction.a.policy.db.commit()
    with pytest.raises(ValueError, match='channel recovery'):
        correction.c.review(correction.candidate)


def test_policy_change_after_review_requires_fresh_review(correction):
    review = correction.c.review(correction.candidate)
    correction.a.policy._add_usage('x402', 1)
    correction.a.policy.db.commit()
    with pytest.raises(ValueError, match='changed'):
        correction.c.approve(review['review_digest'])


@pytest.mark.parametrize('field', ['escrow_deposited_micro_usd', 'escrow_claimed_micro_usd', 'withdraw_requested_at'])
def test_existing_funds_claims_or_withdrawals_refuse_correction(correction, monkeypatch, field):
    monkeypatch.setattr(guided_setup, 'read_balances', lambda *a, **k: {**correction.balance(), field: 1})
    with pytest.raises(ValueError, match='Existing escrow'):
        correction.c.review(correction.candidate)


def test_crash_after_durable_correction_resumes_same_receipt(correction, monkeypatch):
    f = correction
    review = f.c.review(f.candidate)
    original = f.c._resume
    monkeypatch.setattr(f.c, '_resume', lambda _: (_ for _ in ()).throw(OSError('crash')))
    with pytest.raises(OSError):
        f.c.approve(review['review_digest'])
    assert f.a.policy.settings['x402']['lifetime_micro_usd'] == 0
    monkeypatch.setattr(f.c, '_resume', original)
    assert f.c.approve(f.c.begin()['review_digest'])['state'] == 'active'
    assert len(f.a.posted) == 2


def test_unsigned_exact_deposit_identity_is_preserved(correction):
    f = correction
    request = {'arguments': {'channel_config': {'receiverAuthorizer': '0x'+'33'*20},
                            'wallet_address': f.a.wallet, 'message': {'value': 10_000_000}}}
    from src.custody.action_requests import ActionRequests
    ActionRequests(f.a.policy)
    f.a.policy.db.execute('INSERT INTO escrow_review_requests VALUES(?,?,?,?)',
                         ('original-id', 'original-revision', json.dumps(request), 'pending'))
    f.a.policy.db.commit()
    review = f.c.review(f.candidate)
    f.c.approve(review['review_digest'])
    assert tuple(f.a.policy.db.execute('SELECT identifier,revision,state FROM escrow_review_requests').fetchone()) == ('original-id', 'original-revision', 'pending')


def test_approved_crash_replay_refuses_changed_enrollment(correction, monkeypatch):
    f = correction
    review = f.c.review(f.candidate)
    original = f.c._resume
    monkeypatch.setattr(f.c, '_resume', lambda _: (_ for _ in ()).throw(OSError('crash')))
    with pytest.raises(OSError):
        f.c.approve(review['review_digest'])
    enrollment = json.loads(f.a.policy.db.execute('SELECT review FROM wallet_enrollment').fetchone()[0])
    enrollment['per_payment_micro_usd'] = 2_000_000
    with f.a.policy.db:
        f.a.policy.db.execute('UPDATE wallet_enrollment SET review=?', (json.dumps(enrollment),))
    monkeypatch.setattr(f.c, '_resume', original)
    with pytest.raises(ValueError, match='no longer matches'):
        f.c.approve(review['review_digest'])
    assert len(f.a.posted) == 1


def test_audit_failure_rolls_back_correction_and_enrollment(correction, monkeypatch):
    from src.custody import audit_sync
    f = correction
    review = f.c.review(f.candidate)
    before_enrollment = f.a.policy.db.execute('SELECT review FROM wallet_enrollment').fetchone()[0]
    before_plan = f.guide._load()
    monkeypatch.setattr(audit_sync, 'record_local_event', lambda *a, **kw: (_ for _ in ()).throw(OSError('disk full')))
    with pytest.raises(OSError):
        f.c.approve(review['review_digest'])
    assert f.a.policy.db.execute('SELECT review FROM wallet_enrollment').fetchone()[0] == before_enrollment
    assert f.guide._load() == before_plan
    assert f.c._load()['state'] == 'review'
