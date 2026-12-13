"""Shared allowance conservation, verified accounting and exact cancellation."""
import copy
import time
import uuid

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from eth_abi import encode
from x402.mechanisms.evm.batch_settlement.constants import BATCH_SETTLEMENT_ADDRESS

from src.custody.action_requests import ActionRequests
from src.custody.allocation import DOMAIN, Allocation
from src.custody.policy import Policy, canonical, digest
from tests.unit import test_batch_custody
from tests.unit.test_batch_custody import deposit, voucher
from tests.unit.test_custody import payment

channel = test_batch_custody.channel


@pytest.fixture
def allocation(channel, tmp_path, monkeypatch):  # noqa: F811
    account, config = channel
    key = Ed25519PrivateKey.generate()
    policy = Policy({'approval_receipt_public_key': key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex(),
        'x402': {'wallet_address': account.address, 'chain_id': 84532, 'payees': [config['receiver']],
                 'max_payment_micro_usd': 10_000_000, 'lifetime_micro_usd': 10_000_000, 'max_validity_seconds': 600},
        'x402_batch': {'wallet_address': account.address, 'chain_id': 84532, 'receiver': config['receiver'],
                      'receiver_authorizer': config['receiverAuthorizer'], 'withdraw_delay_seconds': 86400,
                      'max_payment_micro_usd': 10_000_000, 'max_channel_micro_usd': 10_000_000,
                      'lifetime_micro_usd': 10_000_000, 'max_deposit_micro_usd': 20_000_000,
                      'lifetime_deposit_micro_usd': 20_000_000}}, tmp_path)
    from src.custody import service_authority
    monkeypatch.setattr(service_authority, 'terms', lambda _: dict(pay_to=config['receiver'],
        receiver_authorizer=config['receiverAuthorizer'], withdraw_delay_seconds=86400))
    yield Allocation(policy), channel, key
    policy.db.close()


def prepare(a, channel, value=6_000_000):
    args = deposit(channel)
    args['message']['value'] = value
    record = ActionRequests(a.policy).propose_escrow(str(uuid.uuid4()), {'operation': 'sign_batch_payment', 'arguments': args})
    return args, record


def sign(a, args):
    with a.db:
        a.db.execute('INSERT OR REPLACE INTO approvals VALUES(?,?)',
                     (digest({'operation': 'sign_batch_payment', 'arguments': args}), int(time.time())))
    return a.policy.sign('sign_batch_payment', args, lambda: 'synthetic-signature')


def receipt(a, channel, key, charged=2_000_000):
    account, config = channel
    challenge = a.challenge()
    now = int(time.time())
    channel_id = voucher(channel)['message']['channelId']
    body = dict(version=1, service_origin='https://example.com', wallet_address=account.address.lower(),
                network='eip155:84532', receiver=config['receiver'].lower(), asset=config['token'].lower(),
                escrow=BATCH_SETTLEMENT_ADDRESS.lower(), challenge=challenge, issued_at=now, expires_at=now+60,
                channels=[dict(channelId=channel_id, channelConfig=config, escrow=BATCH_SETTLEMENT_ADDRESS,
                    state='ready', chargedCumulativeAmount=str(charged), reservedAmount='0',
                    balance='6000000', totalClaimed='0')])
    return {'body': body, 'signature': key.sign((DOMAIN+canonical(body)).encode('ascii')).hex()}


def accept(a, channel, value):
    with a.db:
        a.accept_accounting(value, channel[0].address, 84532, 'https://example.com')


def empty_receipt(a, channel, key):
    value = receipt(a, channel, key)
    value['body']['channels'] = []
    value['signature'] = key.sign((DOMAIN + canonical(value['body'])).encode('ascii')).hex()
    return value


@pytest.mark.parametrize('amounts,expected', [
    ([0], 'verified'),
    ([1_000_000], 'accounting_unavailable'),
    ([1_000_000, 0], 'accounting_unavailable'),
])
def test_empty_accounting_requires_only_positive_voucher_exposure(allocation, amounts, expected):
    a, channel, key = allocation
    for amount in amounts:
        a.policy.sign('sign_batch_payment', voucher(channel, amount), lambda: 'synthetic-voucher')
    history = a.db.execute('SELECT * FROM signatures ORDER BY digest').fetchall()
    slots = a.db.execute('SELECT * FROM slot_claims ORDER BY replay_key,scope').fetchall()
    accept(a, channel, empty_receipt(a, channel, key))
    result = a.snapshot(channel[0].address)
    exposure = max(amounts)
    assert result['state'] == expected
    assert result['actual_spent_micro_usd'] == (0 if exposure == 0 else None)
    assert result['escrow_allocation_micro_usd'] == (0 if exposure == 0 else None)
    assert result['committed_micro_usd'] == exposure
    assert result['unallocated_micro_usd'] == 10_000_000 - exposure
    assert a.db.execute('SELECT * FROM signatures ORDER BY digest').fetchall() == history
    assert a.db.execute('SELECT * FROM slot_claims ORDER BY replay_key,scope').fetchall() == slots


@pytest.mark.parametrize('confirmed', [False, True])
def test_zero_voucher_does_not_remove_deposit_hold_or_confirmed_channel_requirement(allocation, confirmed):
    a, channel, key = allocation
    args, record = prepare(a, channel)
    sign(a, args)
    a.policy.sign('sign_batch_payment', voucher(channel, 0), lambda: 'synthetic-zero-voucher')
    if confirmed:
        with a.db:
            a.confirmed(record['identifier'], 100)
    deposits = a.db.execute('SELECT * FROM allowance_deposits').fetchall()
    accept(a, channel, empty_receipt(a, channel, key))
    result = a.snapshot(channel[0].address)
    assert result['state'] == ('accounting_unavailable' if confirmed else 'verified')
    assert result['actual_spent_micro_usd'] == (None if confirmed else 0)
    assert result['pending_deposit_micro_usd'] == (0 if confirmed else 6_000_000)
    assert result['committed_micro_usd'] == 6_000_000
    assert result['unallocated_micro_usd'] == 4_000_000
    assert a.db.execute('SELECT * FROM allowance_deposits').fetchall() == deposits


def test_deposit_and_tool_charge_count_once_with_trusted_actuals(allocation):
    a, channel, key = allocation
    args, record = prepare(a, channel)
    assert a.snapshot()['pending_deposit_micro_usd'] == 6_000_000
    assert a.snapshot()['unallocated_micro_usd'] == 4_000_000
    assert a.snapshot()['actual_spent_micro_usd'] is None
    sign(a, args)
    with a.db:
        a.confirmed(record['identifier'], 100)
    a.policy.sign('sign_batch_payment', voucher(channel, 2_000_000), lambda: 'voucher')
    accept(a, channel, receipt(a, channel, key))
    result = a.snapshot()
    assert result['actual_spent_micro_usd'] == 2_000_000
    assert result['escrow_allocation_micro_usd'] == 4_000_000
    assert result['unallocated_micro_usd'] == 4_000_000
    assert result['committed_micro_usd'] == 6_000_000
    assert a._usage('x402_deposits') == 6_000_000
    assert a._usage('x402') == 2_000_000


@pytest.mark.parametrize('billed', [0, 100_000])
def test_first_tool_pending_funding_and_real_voucher_share_allocation_with_accounting_guard(allocation, billed, monkeypatch):
    a, channel, key = allocation
    # Activate the same fresh-accounting guard as guided enrollment.
    a.policy._base_settings['enrollment_revision'] = 'synthetic-enrollment'
    approved = {'wallet_address': channel[0].address.lower(), 'chain_id': 84532,
                'total_limit_micro_usd': 10_000_000}
    with a.db:
        a.db.execute('INSERT INTO spending_requests VALUES(?,?,?,?,?,?,?)',
                     ('first-tool-fixture', canonical(approved), digest(approved),
                      digest(a.policy.approval_base_settings), 'active', None, None))
        a.db.execute('INSERT INTO spending_active VALUES(?,?)',
                     (channel[0].address.lower() + ':84532', 'first-tool-fixture'))
    with pytest.raises(ValueError, match='Verified server accounting'):
        prepare(a, channel)
    accept(a, channel, empty_receipt(a, channel, key))
    args, record = prepare(a, channel)
    sign(a, args)
    signed_args = voucher(channel, 100_000)
    a.policy.sign('sign_batch_payment', signed_args,
                  lambda: test_batch_custody.signed(channel[0], signed_args))
    pending = a.snapshot()
    assert pending['pending_deposit_micro_usd'] == 6_000_000
    assert pending['committed_micro_usd'] == 6_000_000
    assert pending['unallocated_micro_usd'] == 4_000_000
    history = a.db.execute('SELECT * FROM signatures ORDER BY digest').fetchall()
    with a.db:
        a.confirmed(record['identifier'], 100)
    later = time.time() + 51
    monkeypatch.setattr(time, 'time', lambda: later)
    accept(a, channel, receipt(a, channel, key, charged=billed))
    result = a.snapshot()
    assert result['state'] == 'verified'
    assert result['actual_spent_micro_usd'] == billed
    assert result['escrow_allocation_micro_usd'] == 6_000_000 - billed
    assert result['unallocated_micro_usd'] == 4_000_000
    assert result['committed_micro_usd'] == 6_000_000
    # Failed execution's zero bill does not erase its signed claim authority.
    assert a._usage('x402') == 100_000
    assert a.db.execute('SELECT * FROM signatures ORDER BY digest').fetchall() == history


def test_direct_payments_cannot_spend_escrow_allocation(allocation):
    a, channel, _ = allocation
    prepare(a, channel)
    request = payment(channel[0], value=5_000_000)
    with pytest.raises(ValueError, match='unallocated'):
        a.policy.sign(request['operation'], request['arguments'], lambda: pytest.fail('Overspent shared allowance'))
    request = payment(channel[0], value=4_000_000)
    a.policy.sign(request['operation'], request['arguments'], lambda: 'direct')
    assert a.snapshot()['unallocated_micro_usd'] == 0
    assert a._usage('x402') == 4_000_000


def test_pending_lower_allowance_prevents_ack_race(allocation):
    a, channel, _ = allocation
    pending = {'total_limit_micro_usd': 5_000_000}
    with a.db:
        a.db.execute('INSERT INTO spending_requests VALUES(?,?,?,?,?,?,?)',
                     ('decrease', canonical(pending), 'rev', 'base', 'approved_pending_sync', None, None))
    request = payment(channel[0], value=6_000_000)
    with pytest.raises(ValueError, match='unallocated'):
        a.policy.sign(request['operation'], request['arguments'], lambda: pytest.fail('Raced lower allowance'))
    assert a.total() == 10_000_000  # Old acknowledged permission is still displayed.


def test_cancelled_nonce_cannot_be_signed_or_renewed(allocation):
    a, channel, _ = allocation
    args, record = prepare(a, channel)
    queue = ActionRequests(a.policy)
    queue.cancel(record['identifier'], record['revision'])
    assert a.snapshot()['unallocated_micro_usd'] == 10_000_000
    with pytest.raises(ValueError, match='cancelled'):
        sign(a, args)
    renewed = copy.deepcopy(args)
    renewed['message']['validBefore'] += 600
    with pytest.raises(ValueError, match='cancelled'):
        queue.propose_escrow(str(uuid.uuid4()), dict(operation='sign_batch_payment', arguments=renewed))


def test_approved_or_signed_request_cannot_cancel(allocation):
    a, channel, _ = allocation
    args, record = prepare(a, channel)
    queue = ActionRequests(a.policy)
    queue.mark_escrow(record['identifier'], record['revision'], 'approved')
    assert not queue.can_cancel(record['identifier'])
    sign(a, args)
    with pytest.raises(ValueError, match='cannot be cancelled'):
        queue.cancel(record['identifier'], record['revision'])


def test_failed_signature_keeps_original_unsigned_preparation_hold(allocation):
    a, channel, _ = allocation
    args, _ = prepare(a, channel)
    with a.db:
        a.db.execute('INSERT INTO approvals VALUES(?,?)', (digest(dict(operation='sign_batch_payment', arguments=args)), int(time.time())))
    with pytest.raises(RuntimeError):
        a.policy.sign('sign_batch_payment', args, lambda: (_ for _ in ()).throw(RuntimeError()))
    assert a._usage('x402_deposits') == 0
    assert a.snapshot()['pending_deposit_micro_usd'] == 6_000_000


def test_receipt_cannot_be_replayed_or_used_to_release_allocation(allocation):
    a, channel, key = allocation
    args, record = prepare(a, channel)
    sign(a, args)
    with a.db:
        a.confirmed(record['identifier'], 100)
    value = receipt(a, channel, key, 0)
    accept(a, channel, value)
    assert a.snapshot()['committed_micro_usd'] == 6_000_000
    with pytest.raises(ValueError, match='challenge'):
        accept(a, channel, value)
    assert a.snapshot()['unallocated_micro_usd'] == 4_000_000


def test_receipt_rejects_tampering_and_foreign_wallet(allocation):
    a, channel, key = allocation
    value = receipt(a, channel, key)
    value['body']['wallet_address'] = '0x'+'99'*20
    value['signature'] = key.sign((DOMAIN+canonical(value['body'])).encode('ascii')).hex()
    with pytest.raises(ValueError, match='protected wallet'):
        accept(a, channel, value)
    assert a.snapshot()['actual_spent_micro_usd'] is None


def test_return_releases_allocation_but_retains_old_voucher_exposure(allocation, monkeypatch):
    a, channel, _ = allocation
    args, record = prepare(a, channel)
    sign(a, args)
    with a.db:
        a.confirmed(record['identifier'], 100)
    a.policy.sign('sign_batch_payment', voucher(channel, 3_000_000), lambda: 'voucher')
    from src.custody import accounting_chain as guided_setup
    channel_id = voucher(channel)['message']['channelId'].lower()
    monkeypatch.setattr(guided_setup, 'chain_context', lambda *_: (84532, channel[1]['token'], channel_id))
    monkeypatch.setattr(guided_setup, 'read_balances', lambda *a, **k: dict(escrow_deposited_micro_usd=2_000_000, block_number=101))
    with a.db:
        a.reconcile_returns(channel[0].address)
    result = a.snapshot()
    assert result['committed_micro_usd'] == 3_000_000
    assert result['exposure_hold_micro_usd'] == 1_000_000
    assert result['unallocated_micro_usd'] == 7_000_000
    assert a._usage('x402_deposits') == 6_000_000  # Gross lifetime history remains.


def test_return_cannot_use_observation_before_confirmed_deposit(allocation, monkeypatch):
    a, channel, _ = allocation
    args, record = prepare(a, channel)
    sign(a, args)
    with a.db:
        a.confirmed(record['identifier'], 100)
    from src.custody import accounting_chain as guided_setup
    monkeypatch.setattr(guided_setup, 'chain_context', lambda *_: (84532, channel[1]['token'], voucher(channel)['message']['channelId'].lower()))
    monkeypatch.setattr(guided_setup, 'read_balances', lambda *a, **k: dict(escrow_deposited_micro_usd=0, block_number=99))
    with pytest.raises(ValueError, match='predates'):
        a.reconcile_returns(channel[0].address)
    assert a.snapshot()['committed_micro_usd'] == 6_000_000


def test_return_scan_uses_each_retained_channel_salt_without_releasing_its_peer(allocation, monkeypatch):
    a, old, _ = allocation
    new = (old[0], {**old[1], 'salt': '0x' + '77' * 32})
    keys = {}
    for item in (old, new):
        args, record = prepare(a, item, value=4_000_000)
        sign(a, args)
        with a.db:
            a.confirmed(record['identifier'], 100)
        keys[item[1]['salt']] = voucher(item)['message']['channelId'].lower()
    from src.custody import accounting_chain as guided_setup
    calls = []
    def read(wallet, service, finalized=False):
        assert wallet == old[0].address and finalized is True
        salt = service.get('channel_salt', '0x' + '00' * 32)
        calls.append(salt)
        return dict(escrow_deposited_micro_usd=4_000_000 if salt == old[1]['salt'] else 1_000_000,
                    block_number=101)
    monkeypatch.setattr(guided_setup, 'read_balances', read)
    with a.db:
        a.reconcile_returns(old[0].address)
    assert len(calls) == 1
    with a.db:
        a.reconcile_returns(old[0].address)
    assert len(calls) == 2 and set(calls) == set(keys)
    returned = dict(a.db.execute('SELECT channel_id,returned FROM allowance_channel_returns'))
    assert returned == {keys[old[1]['salt']]: '0', keys[new[1]['salt']]: '3000000'}
    assert a.snapshot()['committed_micro_usd'] == 5_000_000
    assert a._usage('x402_deposits') == 8_000_000
    assert a.db.execute("SELECT count(*) FROM allowance_deposits WHERE state='confirmed'").fetchone()[0] == 2


def test_return_scan_failure_advances_without_releasing_unknown_channel(allocation, monkeypatch):
    a, first, _ = allocation
    second = (first[0], {**first[1], 'salt': '0x' + '88' * 32})
    for item in (first, second):
        args, record = prepare(a, item, value=4_000_000)
        sign(a, args)
        with a.db:
            a.confirmed(record['identifier'], 100)
    from src.custody import accounting_chain as guided_setup
    calls = []
    def read(wallet, service, finalized=False):
        calls.append(service.get('channel_salt', '0x' + '00' * 32))
        if len(calls) == 1:
            raise ValueError('synthetic RPC unavailable')
        return dict(escrow_deposited_micro_usd=4_000_000, block_number=101)
    monkeypatch.setattr(guided_setup, 'read_balances', read)
    # GuidedSetup.balance catches a failed RPC and saves the unavailable state
    # in the same connection, so only the scan cursor advances, never funds.
    with a.db:
        with pytest.raises(ValueError, match='synthetic RPC'):
            a.reconcile_returns(first[0].address)
    assert a.snapshot()['committed_micro_usd'] == 8_000_000
    assert a.db.execute('SELECT count(*) FROM allowance_channel_returns').fetchone()[0] == 0
    with a.db:
        a.reconcile_returns(first[0].address)
    assert len(calls) == 2 and calls[0] != calls[1]
    assert a.snapshot()['committed_micro_usd'] == 8_000_000


@pytest.mark.parametrize('initial_voucher', [False, True])
def test_finalized_unused_expiry_releases_only_allocation(allocation, monkeypatch, initial_voucher):
    a, channel, key = allocation
    args, record = prepare(a, channel)
    sign(a, args)
    if initial_voucher:
        a.policy.sign('sign_batch_payment', voucher(channel, 0), lambda: 'synthetic-zero-voucher')
    from src.custody import accounting_chain as guided_setup
    def rpc(method, _params):
        return {'eth_chainId': hex(84532), 'eth_getBlockByNumber': {'timestamp': hex(args['message']['validBefore']+1), 'hash': '0x'+'aa'*32},
                'eth_call': '0x'+encode(['bool'], [False]).hex()}[method]
    monkeypatch.setattr(guided_setup, 'PublicChain', lambda _: rpc)
    with a.db:
        a.expire(record['identifier'])
    assert a.snapshot()['unallocated_micro_usd'] == 10_000_000
    assert a._usage('x402_deposits') == 6_000_000
    with pytest.raises(ValueError, match='cancelled'):
        sign(a, args)
    history = a.db.execute('SELECT * FROM signatures ORDER BY digest').fetchall()
    accept(a, channel, empty_receipt(a, channel, key))
    assert a.snapshot()['state'] == 'verified'
    assert a.snapshot()['actual_spent_micro_usd'] == 0
    assert a.snapshot()['escrow_allocation_micro_usd'] == 0
    assert a.db.execute('SELECT * FROM signatures ORDER BY digest').fetchall() == history


def test_zero_voucher_still_requires_fresh_verified_accounting(allocation, monkeypatch):
    a, channel, key = allocation
    a.policy.sign('sign_batch_payment', voucher(channel, 0), lambda: 'synthetic-zero-voucher')
    assert a.snapshot()['state'] == 'accounting_unavailable'
    value = empty_receipt(a, channel, key)
    accept(a, channel, value)
    assert a.snapshot()['state'] == 'verified'
    monkeypatch.setattr(time, 'time', lambda: value['body']['expires_at'])
    assert a.snapshot()['state'] == 'accounting_unavailable'
    assert a.snapshot()['actual_spent_micro_usd'] is None


def test_legacy_exact_review_and_signature_are_adopted_without_reset(allocation):
    a, channel, _ = allocation
    args, record = prepare(a, channel)
    sign(a, args)
    with a.db:
        a.db.execute('DELETE FROM allowance_deposits')  # Simulate pre-allocation schema.
    assert a.snapshot()['exposure_hold_micro_usd'] == 6_000_000
    a.adopt_existing()
    assert a.snapshot()['pending_deposit_micro_usd'] == 6_000_000
    assert a.snapshot()['exposure_hold_micro_usd'] == 0
    assert a._usage('x402_deposits') == 6_000_000


def test_external_escrow_hold_cannot_be_consumed_by_new_deposit(allocation):
    a, channel, key = allocation
    accept(a, channel, receipt(a, channel, key, 0))  # Existing unrelated 6-USDC escrow.
    assert a.snapshot()['exposure_hold_micro_usd'] == 6_000_000
    args, _record = prepare(a, channel, 4_000_000)
    assert a.snapshot()['committed_micro_usd'] == 10_000_000
    sign(a, args)
    assert a.snapshot()['committed_micro_usd'] == 10_000_000
    assert a.snapshot()['unallocated_micro_usd'] == 0
    request = payment(channel[0], value=1)
    with pytest.raises(ValueError, match='unallocated'):
        a.policy.sign(request['operation'], request['arguments'], lambda: pytest.fail('External allocation was reused'))


def test_unenrolled_wallet_snapshot_has_no_permission_or_foreign_commitments(allocation):
    a, channel, key = allocation
    args, record = prepare(a, channel)
    sign(a, args)
    with a.db:
        a.confirmed(record['identifier'], 100)
    accept(a, channel, receipt(a, channel, key, 0))
    assert a.snapshot('0x'+'99'*20)['actual_spent_micro_usd'] is None
    assert a.snapshot('0x'+'99'*20)['unallocated_micro_usd'] == 0
    assert a.snapshot('0x'+'99'*20)['committed_micro_usd'] == 0
    assert a.snapshot(channel[0].address)['committed_micro_usd'] == 6_000_000


def test_renewal_cannot_shorten_signed_authorization_deadline(allocation):
    a, channel, _ = allocation
    args, _ = prepare(a, channel)
    sign(a, args)
    shorter = copy.deepcopy(args)
    shorter['message']['validBefore'] -= 1
    with pytest.raises(ValueError, match='cannot shorten'):
        sign(a, shorter)


def test_expired_unused_restores_signing_capacity_once_preserving_history(allocation, monkeypatch):
    a, channel, _ = allocation
    a.policy._base_settings['x402_batch']['lifetime_deposit_micro_usd'] = 6_000_000
    args, record = prepare(a, channel)
    sign(a, args)
    assert a.policy._budget_usage('x402_deposits') == 6_000_000
    from src.custody import accounting_chain as guided_setup
    def rpc(method, params):
        return {'eth_chainId': hex(84532), 'eth_getBlockByNumber': {
            'timestamp': hex(args['message']['validBefore']+1), 'hash': '0x'+'aa'*32},
            'eth_call': '0x'+encode(['bool'], [False]).hex()}[method]
    monkeypatch.setattr(guided_setup, 'PublicChain', lambda _: rpc)
    with a.db:
        a.expire(record['identifier'])
        a.expire(record['identifier'])
    assert a.policy._budget_usage('x402_deposits') == 0
    assert a._usage('x402_deposits') == 6_000_000
    assert a.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 1
    with pytest.raises(ValueError, match='cancelled'):
        sign(a, args)
    from x402.mechanisms.evm.batch_settlement.encoding import build_erc3009_deposit_nonce
    fresh = copy.deepcopy(args)
    fresh['deposit_salt'] = '0x'+'55'*32
    fresh['message']['nonce'] = build_erc3009_deposit_nonce(voucher(channel)['message']['channelId'], fresh['deposit_salt'])
    ActionRequests(a.policy).propose_escrow(str(uuid.uuid4()), {'operation': 'sign_batch_payment', 'arguments': fresh})
    sign(a, fresh)
    assert a.policy._budget_usage('x402_deposits') == 6_000_000
    assert a._usage('x402_deposits') == 12_000_000
    with a.db:
        a.expire(record['identifier'])
    assert a.policy._budget_usage('x402_deposits') == 6_000_000


@pytest.mark.parametrize('used,offset', [(True, 1), (False, -1)])
def test_uncertain_or_consumed_expiry_never_restores_signing_capacity(allocation, monkeypatch, used, offset):
    a, channel, _ = allocation
    args, record = prepare(a, channel)
    sign(a, args)
    from src.custody import accounting_chain as guided_setup
    def rpc(method, params):
        return {'eth_chainId': hex(84532), 'eth_getBlockByNumber': {
            'timestamp': hex(args['message']['validBefore']+offset), 'hash': '0x'+'aa'*32},
            'eth_call': '0x'+encode(['bool'], [used]).hex()}[method]
    monkeypatch.setattr(guided_setup, 'PublicChain', lambda _: rpc)
    with pytest.raises(ValueError), a.db:
        a.expire(record['identifier'])
    assert a.policy._budget_usage('x402_deposits') == 6_000_000
    assert a.snapshot()['pending_deposit_micro_usd'] == 6_000_000


def test_completed_deposit_still_consumes_signing_ceiling(allocation):
    a, channel, _ = allocation
    args, record = prepare(a, channel)
    sign(a, args)
    with a.db:
        a.confirmed(record['identifier'], 100)
    assert a.policy._budget_usage('x402_deposits') == 6_000_000
    with pytest.raises(ValueError, match='budget exhausted'), a.db:
        a.policy._reserve('batch-deposit:another', [('x402_deposits', 1, 6_000_000)])


def test_inconsistent_expired_credit_fails_closed(allocation):
    a, channel, _ = allocation
    args, record = prepare(a, channel)
    sign(a, args)
    with a.db:
        a.db.execute("UPDATE allowance_deposits SET state='expired_unused',amount='1'")
    with pytest.raises(ValueError, match='conflicts'):
        a.policy._budget_usage('x402_deposits')


@pytest.mark.parametrize('state', ['included', 'confirmed', 'review'])
def test_provisional_accounting_does_not_confirm_signed_deposit(allocation, state):
    a, channel, key = allocation
    args, _ = prepare(a, channel)
    sign(a, args)
    value = receipt(a, channel, key)
    value['body']['channels'][0].update(fundingState=state, fundingTransaction='0x'+'aa'*32,
                                      fundingObservedAt=value['body']['issued_at'])
    value['signature'] = key.sign((DOMAIN+canonical(value['body'])).encode('ascii')).hex()
    accept(a, channel, value)
    assert a.db.execute('SELECT state FROM allowance_deposits').fetchone()[0] == 'signed'


@pytest.mark.parametrize('fields', [
    {'fundingState': 'included'},
    {'fundingState': 'unknown', 'fundingTransaction': '0x'+'aa'*32, 'fundingObservedAt': 0},
    {'fundingState': 'included', 'fundingTransaction': 'invalid', 'fundingObservedAt': 0},
    {'fundingState': 'included', 'fundingTransaction': '0x'+'aa'*32, 'fundingObservedAt': True},
    {'fundingState': 'included', 'fundingTransaction': '0x'+'aa'*32, 'fundingObservedAt': -1},
    {'fundingState': 'included', 'fundingTransaction': '0x'+'aa'*32, 'fundingObservedAt': 999999999999},
])
def test_accounting_rejects_malformed_inclusion_metadata(allocation, fields):
    a, channel, key = allocation
    value = receipt(a, channel, key)
    value['body']['channels'][0].update(fields)
    value['signature'] = key.sign((DOMAIN+canonical(value['body'])).encode('ascii')).hex()
    with pytest.raises(ValueError, match='funding evidence'):
        accept(a, channel, value)


def test_second_channel_cannot_take_six_plus_five_above_eight(allocation):
    a, original, _ = allocation
    for scope in ('x402', 'x402_batch'):
        a.policy._base_settings[scope]['lifetime_micro_usd'] = 8_000_000
    args, record = prepare(a, original, 6_000_000)
    sign(a, args)
    with a.db:
        a.confirmed(record['identifier'], 100)
    second = (original[0], {**original[1], 'salt': '0x'+'77'*32})
    before = a.components()
    signatures = a.db.execute('SELECT * FROM signatures').fetchall()
    with pytest.raises(ValueError, match='unallocated'):
        prepare(a, second, 5_000_000)
    assert a.components() == before
    assert a.components()['committed'] == 6_000_000
    assert a.db.execute('SELECT * FROM signatures').fetchall() == signatures
    assert a.total() == 8_000_000
