"""Synthetic crypto and durable policy tests; no native approvals or live funds."""
import uuid
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from eth_account import Account
from eth_account.messages import encode_defunct

from src.custody import receipt_transport
from src.custody.policy import Policy, canonical, digest
from src.custody.spending_approvals import DOMAIN, SpendingApprovals


@pytest.fixture
def approvals(tmp_path, monkeypatch):
    from src.config import app_config
    from src.services import wallet_manager
    account = Account.create()
    key = Ed25519PrivateKey.generate()
    metadata = {'version': 1, 'algorithm': 'Ed25519', 'public_key': key.public_key().public_bytes_raw().hex(),
                'service_origin': 'https://service.example', 'chain_id': 84532,
                'pay_to': '0x' + '22' * 20, 'receiver_authorizer': '0x' + '22' * 20,
                'withdraw_delay_seconds': 86400, 'challenge': 'a' * 64}
    metadata['signature'] = key.sign(('Mangrove custody enrollment v1\n' + canonical(metadata)).encode()).hex()
    monkeypatch.setattr(app_config, 'CUSTODY_SERVICE_METADATA', metadata, raising=False)
    rule = dict(wallet_address=account.address.lower(), chain_id=84532,
                lifetime_micro_usd=10_000_000, max_payment_micro_usd=1_000_000,
                payees=['0x' + '22' * 20])
    policy = Policy({'x402': rule, 'x402_batch': dict(rule),
                     'approval_receipt_public_key': key.public_key().public_bytes_raw().hex()}, tmp_path)
    policy._add_usage('x402', 7_000_000)
    policy.db.commit()
    store = SpendingApprovals(policy)
    monkeypatch.setattr(SpendingApprovals, '_destination', lambda _: ('https://service.example', 'https://service.example/api/v1/wallet-approvals/receipts'))
    monkeypatch.setattr(wallet_manager, 'require_backup_confirmed', lambda _: None)
    monkeypatch.setattr(wallet_manager, 'list_wallets', lambda: [SimpleNamespace(address=account.address, chain='evm', chain_id=84532)])
    monkeypatch.setattr(wallet_manager, '_load_secret', lambda _: account.key.hex())
    posted = []

    def post(url, json, timeout_seconds):
        if url.endswith('/head'):
            import time
            body = dict(version=1, **json, revision=None, checked_at=int(time.time()))
            body['signature'] = key.sign(('Mangrove approval head v1\n' + canonical(body)).encode()).hex()
            return httpx.Response(200, json=body, request=httpx.Request('POST', url))
        posted.append(json)
        recovered = Account.recover_message(encode_defunct(text=DOMAIN + canonical(json['approval'])), signature=json['signature'])
        assert recovered.lower() == account.address.lower()
        body = dict(approval_id=json['approval']['approval_id'], revision=digest(json['approval']),
                    status='recorded', recorded_at='2026-12-02T00:00:00+00:00')
        body['signature'] = key.sign(('Mangrove approval acknowledgment v1\n' + canonical(body)).encode()).hex()
        return httpx.Response(200, json=body, request=httpx.Request('POST', url))

    monkeypatch.setattr(receipt_transport, 'post_json', post)
    state = SimpleNamespace(store=store, policy=policy, wallet=account.address.lower(), posted=posted, accounting_key=key)

    def refresh_accounting(policy, wallet, chain):
        import time

        from x402.mechanisms.evm.batch_settlement.constants import BATCH_SETTLEMENT_ADDRESS

        from src.custody.allocation import DOMAIN as ACCOUNTING_DOMAIN
        from src.custody.allocation import Allocation
        from src.services.x402_inspection import TOKENS
        allocation = Allocation(policy)
        now = int(time.time())
        challenge = allocation.challenge(wallet, chain, 'https://service.example')
        body = dict(version=1, service_origin='https://service.example', wallet_address=wallet.lower(),
                    network=f'eip155:{chain}', receiver='0x'+'22'*20, asset=TOKENS[f'eip155:{chain}'],
                    escrow=BATCH_SETTLEMENT_ADDRESS, challenge=challenge, issued_at=now, expires_at=now+60, channels=getattr(state, 'accounting_channels', []))
        signed = {'body': body, 'signature': state.accounting_key.sign((ACCOUNTING_DOMAIN+canonical(body)).encode()).hex()}
        with policy.db:
            allocation.accept_accounting(signed, wallet, chain, 'https://service.example')
        return 'refreshed'

    state.refresh_accounting = refresh_accounting
    monkeypatch.setattr('src.custody.accounting_refresh.refresh_accounting', refresh_accounting)
    yield state
    policy.db.close()


def propose(a, cap=25_000_000):
    return a.store.propose(str(uuid.uuid4()), a.wallet, 84532, cap)


def test_approval_preserves_usage_and_all_other_guards(approvals):
    a = approvals
    request = propose(a)
    assert a.store.status(a.wallet, 84532)['total_limit_micro_usd'] == 10_000_000
    assert a.posted == []
    result = a.store.approve(request['approval_id'], request['revision'])
    assert result['state'] == 'active'
    status = a.store.status(a.wallet, 84532)
    assert status['usage_micro_usd'] == 7_000_000
    assert status['remaining_micro_usd'] == 18_000_000
    assert status['escrow_funded'] is False
    for name in ('x402', 'x402_batch'):
        expected = dict(a.policy._base_settings[name], lifetime_micro_usd=25_000_000)
        assert a.policy.settings[name] == expected
    assert a.policy.db.execute('SELECT count(*) FROM approvals').fetchone()[0] == 0
    assert a.store.sync(request['approval_id']) == result
    assert len(a.posted) == 1


def test_untrusted_ack_keeps_old_limit_and_exact_receipt_for_retry(approvals, monkeypatch):
    a = approvals
    original = receipt_transport.post_json
    monkeypatch.setattr(receipt_transport, 'post_json', lambda url, _envelope, **kw: httpx.Response(200, json={'status': 'recorded'}, request=httpx.Request('POST', url)))
    request = propose(a)
    assert a.store.approve(request['approval_id'], request['revision'])['state'] == 'approved_pending_sync'
    assert a.store.status(a.wallet, 84532)['total_limit_micro_usd'] == 10_000_000
    with pytest.raises(ValueError, match='Synchronize'):
        other = propose(a)
        a.store.approve(other['approval_id'], other['revision'])
    monkeypatch.setattr(receipt_transport, 'post_json', original)
    assert a.store.sync(request['approval_id'])['state'] == 'active'
    assert a.posted[0]['approval'] == request['request']


def test_review_binds_exact_terms_and_reject_is_final(approvals):
    request = propose(approvals)
    with pytest.raises(ValueError):
        approvals.store.approve(request['approval_id'], '0' * 64)
    assert approvals.store.reject(request['approval_id'], request['revision'])['state'] == 'rejected'
    with pytest.raises(ValueError):
        approvals.store.approve(request['approval_id'], request['revision'])
    assert approvals.posted == []


def test_idempotent_request_cannot_change_terms(approvals):
    a = approvals
    request = propose(a)
    assert a.store.propose(request['approval_id'], a.wallet, 84532, 25_000_000) == request
    with pytest.raises(ValueError, match='different terms'):
        a.store.propose(request['approval_id'], a.wallet, 84532, 50_000_000)


def test_changed_base_policy_fails_closed(approvals):
    a = approvals
    request = propose(a)
    a.store.approve(request['approval_id'], request['revision'])
    a.policy._base_settings['x402']['max_payment_micro_usd'] = 500_000
    assert a.policy.settings['x402']['lifetime_micro_usd'] == 0
    assert a.policy.settings['x402_batch']['lifetime_micro_usd'] == 0


def test_stale_pending_request_does_not_overwrite_new_policy(approvals):
    a = approvals
    first, second = propose(a), propose(a, 30_000_000)
    a.store.approve(first['approval_id'], first['revision'])
    with pytest.raises(ValueError, match='Policy changed'):
        a.store.approve(second['approval_id'], second['revision'])


def test_backup_is_required_and_agent_role_cannot_approve(approvals, monkeypatch):
    from src.custody import runtime
    from src.shared.errors import SigningError
    request = propose(approvals)
    monkeypatch.setattr(runtime, '_active', False)
    with pytest.raises(SigningError):
        approvals.store.approve(request['approval_id'], request['revision'])
    assert approvals.posted == []


def test_spending_since_proposal_is_rechecked_before_approval(approvals):
    a = approvals
    request = propose(a, 8_000_000)
    a.policy._add_usage('x402', 2_000_000)
    a.policy.db.commit()
    with pytest.raises(ValueError, match='Spending advanced'):
        a.store.approve(request['approval_id'], request['revision'])
    assert not a.posted


def test_unbacked_wallet_never_signs_approval(approvals, monkeypatch):
    from src.services import wallet_manager
    from src.shared.errors import SigningError
    request = propose(approvals)
    def refuse(_address):
        raise SigningError('Independent backup required')
    monkeypatch.setattr(wallet_manager, 'require_backup_confirmed', refuse)
    with pytest.raises(SigningError, match='backup required'):
        approvals.store.approve(request['approval_id'], request['revision'])
    assert approvals.store.review(request['approval_id'])['state'] == 'pending'
    assert not approvals.posted


def test_missing_server_pin_refuses_before_creating_proposal(approvals):
    approvals.policy._base_settings.pop('approval_receipt_public_key')
    with pytest.raises(ValueError, match='public key'):
        propose(approvals)
    assert approvals.store.list_requests() == []


def test_human_initial_enrollment_needs_no_policy_file_edit(approvals, monkeypatch):
    from src.config import app_config
    from src.custody.wallet_enrollment import Enrollment
    a = approvals
    a.policy._base_settings.pop('x402')
    a.policy._base_settings.pop('x402_batch')
    monkeypatch.setattr(app_config, 'X402_NETWORK', 'eip155:84532')
    monkeypatch.setattr(app_config, 'X402_PAY_TO', '0x' + '22' * 20)
    enrollment = Enrollment(a.policy)
    review = enrollment.review(a.wallet, 1_000_000, 25_000_000)
    assert 'x402' not in a.policy.settings
    result = enrollment.approve(review['review_digest'], a.wallet, 1_000_000, 25_000_000)
    assert result['state'] == 'active'
    assert a.store.status(a.wallet, 84532)['remaining_micro_usd'] == 18_000_000
    assert a.policy.settings['x402']['payees'] == ['0x' + '22' * 20]
    assert a.policy.settings['x402_batch']['lifetime_micro_usd'] == 25_000_000
    assert a.policy.settings['x402_batch']['max_deposit_micro_usd'] == 25_000_000
    assert a.policy.settings['identity_wallets'] == [a.wallet]
    assert 'x402' not in a.policy._base_settings
    assert enrollment.approve(review['review_digest'], a.wallet, 1_000_000, 25_000_000) == result


def test_initial_enrollment_never_grants_spending_without_server_ack(approvals, monkeypatch):
    from src.config import app_config
    from src.custody.wallet_enrollment import Enrollment
    a = approvals
    a.policy._base_settings.pop('x402')
    a.policy._base_settings.pop('x402_batch')
    monkeypatch.setattr(app_config, 'X402_NETWORK', 'eip155:84532')
    monkeypatch.setattr(app_config, 'X402_PAY_TO', '0x' + '22' * 20)
    original_post = receipt_transport.post_json
    def unavailable_receipt(url, envelope, **kwargs):
        if url.endswith('/head'):
            return original_post(url, envelope, **kwargs)
        return httpx.Response(503, json={}, request=httpx.Request('POST', url))
    monkeypatch.setattr(receipt_transport, 'post_json', unavailable_receipt)
    enrollment = Enrollment(a.policy)
    review = enrollment.review(a.wallet, 1_000_000, 25_000_000)
    result = enrollment.approve(review['review_digest'], a.wallet, 1_000_000, 25_000_000)
    assert result['state'] == 'approved_pending_sync'
    assert a.policy.settings['x402']['lifetime_micro_usd'] == 0
    assert a.policy.settings['x402_batch']['max_deposit_micro_usd'] == 0
    assert a.policy.settings['x402_batch']['lifetime_deposit_micro_usd'] == 0
    assert a.store._used() == 7_000_000


def test_initial_enrollment_rechecks_exact_review_and_preserves_admin_rules(approvals, monkeypatch):
    from src.config import app_config
    from src.custody.wallet_enrollment import Enrollment
    monkeypatch.setattr(app_config, 'X402_NETWORK', 'eip155:84532')
    monkeypatch.setattr(app_config, 'X402_PAY_TO', '0x' + '22' * 20)
    with pytest.raises(ValueError, match='administrator payment rules'):
        Enrollment(approvals.policy).review(approvals.wallet, 1_000_000, 25_000_000)


def test_spoofed_local_service_cannot_choose_enrollment_recipient(approvals, monkeypatch):
    from src.config import app_config
    from src.custody.wallet_enrollment import Enrollment
    a = approvals
    a.policy._base_settings.pop('x402')
    a.policy._base_settings.pop('x402_batch')
    monkeypatch.setattr(app_config, 'X402_NETWORK', 'eip155:84532')
    attacker = '0x' + '33' * 20
    monkeypatch.setattr(app_config, 'X402_PAY_TO', attacker)
    # A fake local HTTP service knows the public pin, but cannot sign altered
    # routing fields. Merely echoing that public key must not authorize payments.
    app_config.CUSTODY_SERVICE_METADATA.update(pay_to=attacker, receiver_authorizer=attacker)
    with pytest.raises(ValueError, match='signature'):
        Enrollment(a.policy).review(a.wallet, 1_000_000, 25_000_000)
    assert a.policy.db.execute('SELECT count(*) FROM wallet_enrollment').fetchone()[0] == 0


def test_automatic_delivery_stops_for_review_and_manual_retry_preserves_receipt(approvals, monkeypatch):
    a = approvals
    original = receipt_transport.post_json
    original_post = receipt_transport.post_json
    def unavailable_receipt(url, envelope, **kwargs):
        if url.endswith('/head'):
            return original_post(url, envelope, **kwargs)
        return httpx.Response(503, json={}, request=httpx.Request('POST', url))
    monkeypatch.setattr(receipt_transport, 'post_json', unavailable_receipt)
    request = propose(a)
    a.store.approve(request['approval_id'], request['revision'])
    for _ in range(4):
        a.policy.db.execute('UPDATE spending_delivery SET retry_at=0')
        a.policy.db.commit()
        a.store.sync_due(request['approval_id'])
    assert a.store.review(request['approval_id'])['delivery_status'] == 'needs_review'
    monkeypatch.setattr(receipt_transport, 'post_json', original)
    assert a.store.sync_due(request['approval_id'])['state'] == 'approved_pending_sync'
    assert not a.posted
    assert a.store.sync(request['approval_id'])['state'] == 'active'
    assert a.posted[0]['approval'] == request['request']


def test_only_signed_terminal_rejection_releases_pending_slot(approvals, monkeypatch):
    a = approvals
    key = Ed25519PrivateKey.generate()
    a.policy._base_settings['approval_receipt_public_key'] = key.public_key().public_bytes_raw().hex()
    request = propose(a)
    body = dict(approval_id=request['approval_id'], revision=request['revision'],
                status='expired', recorded_at='2026-12-02T00:00:00+00:00')
    url = 'https://service.example/api/v1/wallet-approvals/receipts'
    monkeypatch.setattr(receipt_transport, 'post_json', lambda *_args, **_kw: httpx.Response(410, json=body, request=httpx.Request('POST', url)))
    assert a.store.approve(request['approval_id'], request['revision'])['state'] == 'approved_pending_sync'
    body['signature'] = key.sign(('Mangrove approval acknowledgment v1\n' + canonical(body)).encode()).hex()
    assert a.store.sync(request['approval_id'])['state'] == 'expired'
    assert a.store.status(a.wallet, 84532)['total_limit_micro_usd'] == 10_000_000
    assert a.policy.db.execute("SELECT count(*) FROM spending_requests WHERE state='approved_pending_sync'").fetchone()[0] == 0


def test_agent_rpc_has_no_approval_or_rejection_capability(approvals):
    from src.custody.daemon import Broker
    broker = object.__new__(Broker)
    broker.settings = {}
    broker.policy = approvals.policy
    for operation in ('approve', 'approve_spending_limit', 'sync', 'reject', 'approval-screen'):
        with pytest.raises(ValueError, match='not available'):
            broker.dispatch({'operation': operation, 'arguments': {}})
    with pytest.raises(ValueError, match='independent human approval'):
        broker.dispatch({'operation': 'create_wallet', 'arguments': {'chain': 'evm', 'network': 'testnet'}})


def test_local_budget_sync_keeps_period_spend_and_ledger(tmp_path, monkeypatch):
    from src.config import app_config
    from src.services import spend_service
    from src.services import spending_approval_service as service
    from src.shared.db import sqlite
    monkeypatch.setattr(app_config, 'DB_PATH', str(tmp_path / 'agent.db'))
    monkeypatch.setattr(app_config, 'X402_SPEND_CAP_USD', 10)
    sqlite.reset_connection()
    sqlite.init_db()
    try:
        spend_service.reserve(value=7_000_000, wallet_address='synthetic-wallet')
        before = spend_service.get_status()
        ledger = spend_service.list_payments()
        monkeypatch.setattr(service, '_identity', lambda: {})
        response = {'active_approval_id': str(uuid.uuid4()), 'revision': 'a' * 64,
                    'remaining_micro_usd': 18_000_000, 'policy_valid': True}
        monkeypatch.setattr(service.client, 'call', lambda *_: response)
        service._read_and_apply_policy()
        after = spend_service.get_status()
        assert after['period_id'] == before['period_id']
        assert after['spent_usd'] == 7 and after['remaining_usd'] == 18 and after['cap_usd'] == 25
        assert spend_service.list_payments() == ledger
        service._read_and_apply_policy()
        assert spend_service.get_status() == after
        # A custody accounting upgrade must refresh the mirror even when the
        # signed approval revision is unchanged. No ledger or period is reset.
        response.update(accounting_version=2, remaining_micro_usd=20_000_000)
        service._read_and_apply_policy()
        assert spend_service.get_status()['remaining_usd'] == 20
        assert spend_service.get_status()['spent_usd'] == 7
        assert spend_service.get_status()['period_id'] == before['period_id']
        assert spend_service.list_payments() == ledger
        response['policy_valid'] = False
        from src.shared.errors import ValidationError
        with pytest.raises(ValidationError, match='reconciliation'):
            service._read_and_apply_policy()
    finally:
        sqlite.reset_connection()


@pytest.mark.parametrize('cap', [-1, True, 2_000_000_000_000, 6_000_000])
def test_invalid_or_already_spent_allowance_rejected(approvals, cap):
    with pytest.raises(ValueError):
        propose(approvals, cap)


def test_scoped_history_keeps_old_unresolved_requests_reachable(approvals):
    store = approvals.store
    import json
    original = str(uuid.uuid4())
    def insert(identifier, wallet, chain, state):
        terms = {'wallet_address': wallet, 'chain_id': chain, 'expires_at': 4102444800}
        store.db.execute('INSERT INTO spending_requests VALUES(?,?,?,?,?,NULL,NULL)',
                         (identifier, json.dumps(terms), 'd'*64, 'b'*64, state))
    insert(original, approvals.wallet, 84532, 'approved_pending_sync')
    for i in range(130):
        insert(str(uuid.uuid4()), approvals.wallet, 84532, 'rejected')
        insert(str(uuid.uuid4()), '0x'+'ff'*20, 84532, 'pending')
        insert(str(uuid.uuid4()), approvals.wallet, 8453, 'pending')
    store.db.commit()
    found, cursor = [], None
    while True:
        page = store.history_page(approvals.wallet, 84532, cursor)
        found.extend(page['records'])
        cursor = page['next']
        if cursor is None: break
    assert len(found) == 131
    assert len({r['approval_id'] for r in found}) == 131
    assert found[-1]['approval_id'] == original
    assert found[-1]['state'] == 'approved_pending_sync'
    assert all(r['request']['wallet_address'] == approvals.wallet and r['request']['chain_id'] == 84532 for r in found)
