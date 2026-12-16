"""Prepared escrow delivery preserves identity and cannot approve or sign."""
import copy
import time
import uuid
from unittest.mock import Mock

import pytest
from x402.mechanisms.evm.batch_settlement.constants import (
    ERC3009_DEPOSIT_COLLECTOR_ADDRESS,
    RECEIVE_AUTHORIZATION_TYPES,
)
from x402.mechanisms.evm.batch_settlement.encoding import build_erc3009_deposit_nonce
from x402.mechanisms.evm.batch_settlement.types import ChannelConfig
from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id

from src.custody import runtime
from src.custody.action_requests import ActionRequests
from src.custody.policy import Policy


@pytest.fixture
def review_queue(tmp_path, monkeypatch):
    clock = [int(time.time())]
    monkeypatch.setattr(time, 'time', lambda: clock[0])
    policy = Policy({}, tmp_path)
    queue = ActionRequests(policy)
    payer = '0x' + '11' * 20
    config = dict(payer=payer, payerAuthorizer=payer, receiver='0x' + '22' * 20,
                  receiverAuthorizer='0x' + '33' * 20, token='0x036CbD53842c5426634e7929541eC2318f3dCF7e',
                  withdrawDelay=86400, salt='0x' + '00' * 32)
    channel = compute_channel_id(ChannelConfig.from_dict(config), 84532)
    salt = '0x' + '44' * 32
    args = dict(wallet_address=payer, channel_config=config, deposit_salt=salt,
                domain={'name': 'USDC', 'version': '2', 'chainId': 84532, 'verifyingContract': config['token']},
                primary_type='ReceiveWithAuthorization', types=RECEIVE_AUTHORIZATION_TYPES,
                message={'from': payer, 'to': ERC3009_DEPOSIT_COLLECTOR_ADDRESS, 'value': 5_000_000,
                         'validAfter': 0, 'validBefore': clock[0] + 300,
                         'nonce': build_erc3009_deposit_nonce(channel, salt)})
    yield queue, str(uuid.uuid4()), {'operation': 'sign_batch_payment', 'arguments': args}, clock
    policy.db.close()


def test_proposal_and_same_uuid_replay_never_approve_or_sign(review_queue, monkeypatch):
    from src.services import wallet_manager
    queue, identifier, request, _clock = review_queue
    signer = Mock(side_effect=AssertionError('Queue must not sign'))
    creator = Mock(side_effect=AssertionError('Queue must not create a wallet'))
    monkeypatch.setattr(wallet_manager, 'sign_batch_payment', signer)
    monkeypatch.setattr(wallet_manager, 'create_wallet', creator)
    monkeypatch.setattr(runtime, '_active', False)
    record = queue.propose_escrow(identifier, request)
    assert record['state'] == 'pending'
    assert queue.propose_escrow(identifier, copy.deepcopy(request)) == record
    assert queue.db.execute('SELECT count(*) FROM escrow_review_requests').fetchone()[0] == 1
    assert queue.db.execute('SELECT count(*) FROM approvals').fetchone()[0] == 0
    assert queue.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 0
    assert queue.db.execute('SELECT count(*) FROM usage').fetchone()[0] == 0
    signer.assert_not_called()
    creator.assert_not_called()
    with pytest.raises(Exception, match='isolated custody service'):
        queue.mark_escrow(identifier, record['revision'], 'approved')


def test_same_uuid_cannot_change_live_amount_or_deadline(review_queue):
    queue, identifier, request, _clock = review_queue
    original = queue.propose_escrow(identifier, request)
    changed = copy.deepcopy(request)
    changed['arguments']['message']['value'] += 1
    with pytest.raises(ValueError, match='terms changed'):
        queue.propose_escrow(identifier, changed)
    changed = copy.deepcopy(request)
    changed['arguments']['message']['validBefore'] += 1
    with pytest.raises(ValueError, match='terms changed'):
        queue.propose_escrow(identifier, changed)
    assert queue.get_escrow(identifier) == original


def test_expired_request_can_renew_only_deadline_and_needs_new_review(review_queue):
    queue, identifier, request, clock = review_queue
    original = queue.propose_escrow(identifier, request)
    queue.mark_escrow(identifier, original['revision'], 'approved')
    clock[0] += 301
    assert queue.get_escrow(identifier)['state'] == 'expired'
    assert queue.propose_escrow(identifier, request)['state'] == 'expired'
    renewed = copy.deepcopy(request)
    renewed['arguments']['message']['validBefore'] = clock[0] + 300
    changed = copy.deepcopy(renewed)
    changed['arguments']['message']['value'] += 1
    with pytest.raises(ValueError, match='different terms'):
        queue.propose_escrow(identifier, changed)
    fresh = queue.propose_escrow(identifier, renewed)
    assert fresh['identifier'] == identifier and fresh['state'] == 'pending'
    assert fresh['revision'] != original['revision']
    assert fresh['request']['arguments']['message']['nonce'] == original['request']['arguments']['message']['nonce']
    with pytest.raises(ValueError, match='changed'):
        queue.mark_escrow(identifier, original['revision'], 'approved')
    assert queue.list_escrow() == [fresh]


@pytest.mark.parametrize('decision', ['approved', 'rejected'])
def test_human_decision_is_bound_and_pending_request_cannot_reopen(review_queue, decision):
    queue, identifier, request, _clock = review_queue
    record = queue.propose_escrow(identifier, request)
    with pytest.raises(ValueError, match='changed'):
        queue.mark_escrow(identifier, '0' * 64, decision)
    result = queue.mark_escrow(identifier, record['revision'], decision)
    assert result['state'] == decision
    assert queue.propose_escrow(identifier, request) == result
    with pytest.raises(ValueError, match='no longer pending'):
        queue.mark_escrow(identifier, record['revision'], decision)


@pytest.mark.parametrize('state', ['pending', 'approved', 'rejected'])
def test_prepare_delivery_preserves_original_deposit_id_and_exact_terms(monkeypatch, state):
    from src.custody import client
    from src.services import batch_payment_service as service
    identifier = str(uuid.uuid4())
    request = {'synthetic': 'same exact terms'}
    preparation = {'depositId': identifier, 'state': 'approval_required', 'approvalRequest': request}
    prepare = Mock(side_effect=lambda **_: dict(preparation))
    monkeypatch.setattr(service, '_prepare_deposit', prepare)
    monkeypatch.setattr(runtime, '_active', False)
    monkeypatch.setattr(client, 'configured', lambda: True)
    deliver = Mock(return_value={'state': state})
    monkeypatch.setattr(client, 'call', deliver)
    monkeypatch.setattr(service.wallet_manager, 'sign_batch_payment', Mock(side_effect=AssertionError('Delivery must not sign')))
    for _ in range(2):
        result = service.prepare_deposit(amount_usdc='5')
        assert result['depositId'] == identifier and result['approvalRequest'] == request
        assert result['state'] == 'approval_required' and result['approval_delivery'] == state
    assert deliver.call_count == 2
    for call in deliver.call_args_list:
        assert call.args == ('propose_escrow_review', {'identifier': identifier, 'request': request})


def test_delivery_outage_does_not_claim_preparation_failed_or_create_replacement(monkeypatch):
    from src.custody import client
    from src.services import batch_payment_service as service
    from src.shared.errors import SigningError
    identifier = str(uuid.uuid4())
    preparation = {'depositId': identifier, 'state': 'approval_required', 'approvalRequest': {'synthetic': True}}
    prepare = Mock(return_value=preparation)
    monkeypatch.setattr(service, '_prepare_deposit', prepare)
    monkeypatch.setattr(runtime, '_active', False)
    monkeypatch.setattr(client, 'configured', lambda: True)
    monkeypatch.setattr(client, 'call', Mock(side_effect=SigningError('synthetic unavailable')))
    result = service.prepare_deposit()
    assert result['depositId'] == identifier and result['state'] == 'approval_required'
    assert result['approval_delivery'] == 'pending_delivery'
    assert prepare.call_count == 1


def test_already_funded_channel_does_not_queue_deposit(monkeypatch):
    from src.custody import client
    from src.services import batch_payment_service as service
    monkeypatch.setattr(service, '_prepare_deposit', lambda **_: {'state': 'ready'})
    deliver = Mock(side_effect=AssertionError('No new deposit is needed'))
    monkeypatch.setattr(client, 'call', deliver)
    assert service.prepare_deposit() == {'state': 'ready'}
    deliver.assert_not_called()


def test_scoped_escrow_pages_and_direct_lookup_preserve_old_request(review_queue):
    import json
    queue, original, request, _ = review_queue
    record = queue.propose_escrow(original, request)
    for i in range(130):
        for wallet, chain in [(request['arguments']['wallet_address'], 84532), ('0x'+'ff'*20, 84532), (request['arguments']['wallet_address'], 8453)]:
            terms = copy.deepcopy(request)
            terms['arguments']['wallet_address'] = wallet
            terms['arguments']['domain']['chainId'] = chain
            queue.db.execute('INSERT INTO escrow_review_requests VALUES(?,?,?,?)',
                             (str(uuid.uuid4()), 'd'*64, json.dumps(terms), 'rejected'))
    queue.db.commit()
    found, cursor = [], None
    while True:
        page = queue.history_page(request['arguments']['wallet_address'], 84532, cursor)
        found.extend(page['records'])
        cursor = page['next']
        if cursor is None: break
    assert len(found) == 131
    assert len({r['identifier'] for r in found}) == 131
    assert found[-1] == record
    assert queue.get_escrow(original) == record


def test_expired_unsigned_status_tombstones_without_new_approval(review_queue, monkeypatch):
    queue, identifier, request, clock = review_queue
    original = queue.propose_escrow(identifier, request)
    monkeypatch.setattr(runtime, '_active', True)
    clock[0] += 301
    retired = queue.reconcile_status(identifier)
    assert retired['state'] == 'cancelled'
    assert retired['revision'] == original['revision']
    assert retired['request'] == request
    assert queue.reconcile_status(identifier) == retired
    assert queue.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 0
    renewed = copy.deepcopy(request)
    renewed['arguments']['message']['validBefore'] = clock[0] + 300
    with pytest.raises(ValueError, match='cancelled'):
        queue.propose_escrow(identifier, renewed)


@pytest.mark.parametrize('approved', [False, True])
def test_live_or_approved_request_is_never_auto_cancelled(review_queue, monkeypatch, approved):
    queue, identifier, request, clock = review_queue
    original = queue.propose_escrow(identifier, request)
    monkeypatch.setattr(runtime, '_active', True)
    if approved:
        queue.mark_escrow(identifier, original['revision'], 'approved')
        clock[0] += 301
    assert queue.reconcile_status(identifier)['state'] == ('expired' if approved else 'pending')
    assert queue.db.execute('SELECT state FROM escrow_review_requests').fetchone()[0] == ('approved' if approved else 'pending')
