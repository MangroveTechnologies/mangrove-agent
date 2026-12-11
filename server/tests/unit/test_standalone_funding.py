"""Dedicated funding is an approved fee, not a tool or a zero-price voucher.

All HTTP, signing and chain calls use synthetic fixtures; no funds are moved.
"""
import base64
import json

import pytest
from src.services import batch_payment_service as service, payment_operations, spend_service
from src.services.batch_channels import ChannelUnavailable
from src.shared.db import sqlite
from tests.unit.test_batch_channels import storage, terms  # noqa: F401


@pytest.fixture
def funding(storage, terms, monkeypatch):
    network, config, snapshot = terms
    wire = {'scheme': 'batch-settlement', 'network': network, 'amount': '1',
            'asset': config['token'], 'payTo': config['receiver'], 'maxTimeoutSeconds': 600,
            'extra': {'fundingCharge': '1', 'fundingMode': 'standalone_funding',
                      'receiverAuthorizer': config['receiverAuthorizer'], 'withdrawDelay': 86400}}
    monkeypatch.setattr(service, '_identity', lambda: (config['payer'], network))
    monkeypatch.setattr(service, 'status', lambda: {'channels': []})
    monkeypatch.setattr(service, '_deposit_terms', lambda *_, **kwargs: (wire, config, snapshot['channelId']))
    monkeypatch.setattr(service, 'channel_chain_state', lambda *_: {'balance': '0', 'totalClaimed': '0', 'withdrawRequestedAt': 0})
    monkeypatch.setattr(service, 'deposit_approval_status', lambda _: {'state': 'approved'})
    signs = []
    def sign(**args):
        signs.append(args)
        return bytes.fromhex('12' * 65)
    monkeypatch.setattr(service.wallet_manager, 'sign_batch_payment', sign)
    prepared = service.prepare_deposit(amount_usdc='6')
    identifier = prepared['depositId']
    receipt = {'success': True, 'network': network, 'payer': config['payer'], 'transaction': '0x' + '34' * 32,
               'extra': {'operationId': identifier, 'state': 'complete', 'depositState': 'confirmed',
                         'chargeKind': 'funding', 'chargedAmount': '1', 'fundingChargedAmount': '1',
                         'toolChargedAmount': '0', 'channelState': {'channelId': snapshot['channelId'], 'chargedCumulativeAmount': '1'}}}
    return prepared, receipt, signs


def saved(identifier):
    with spend_service._budget_transaction() as conn:
        row = conn.execute('SELECT * FROM x402_batch_deposits WHERE id=?', (identifier,)).fetchone()
        return dict(row)


def test_exact_disclosure_and_default_prepare_preserve_original(funding):
    prepared, _, signs = funding
    assert prepared['approvalRequest']['funding_charge'] == {'kind': 'escrow_funding', 'amount_micro_usdc': 1, 'cumulative_micro_usdc': 1}
    assert prepared['approvalRequest']['arguments']['message']['value'] == 6000000
    assert not signs
    original = saved(prepared['depositId'])
    sqlite.reset_connection()
    repeated = service.prepare_deposit(amount_usdc='6')
    assert repeated['depositId'] == prepared['depositId']
    assert saved(prepared['depositId']) == original
    with pytest.raises(ChannelUnavailable, match='original funding mode'):
        service.prepare_deposit(amount_usdc='6', funding_mode='first_paid_tool')
    assert saved(prepared['depositId']) == original


@pytest.mark.parametrize('failure', ['none', 'unapproved', 'signer', 'timeout', 'rejected', 'wrong_fee', 'wrong_operation', 'chain_unconfirmed'])
def test_funding_failure_retains_identity_and_signed_exposure(funding, monkeypatch, failure):
    prepared, receipt, signs = funding
    identifier = prepared['depositId']
    calls = []
    if failure == 'unapproved':
        monkeypatch.setattr(service, 'deposit_approval_status', lambda _: {'state': 'pending'})
    if failure == 'signer':
        monkeypatch.setattr(service.wallet_manager, 'sign_batch_payment', lambda **_: (_ for _ in ()).throw(ChannelUnavailable('signer unavailable')))
    if failure == 'wrong_fee':
        receipt['extra']['fundingChargedAmount'] = '2'
    if failure == 'wrong_operation':
        receipt['extra']['operationId'] = 'other'
    def confirm(tx, *_):
        if failure == 'chain_unconfirmed':
            raise ChannelUnavailable('chain not finalized')
        return tx
    monkeypatch.setattr(service, 'confirm_deposit_transaction', confirm)
    def request(method, endpoint, **kwargs):
        calls.append((method, endpoint, kwargs))
        assert method == 'POST' and endpoint == 'channel-deposit'
        assert kwargs['headers']['X-Payment-Operation-Id'] == identifier
        payload = json.loads(base64.b64decode(kwargs['headers']['PAYMENT-SIGNATURE']))
        assert payload['payload']['voucher']['maxClaimableAmount'] == '1'
        assert payload['payload']['deposit']['amount'] == '6000000'
        if failure == 'timeout':
            raise TimeoutError('synthetic transport timeout')
        return (402, {'state': 'review'}) if failure == 'rejected' else (200, {'state': 'complete', 'receipt': receipt})
    monkeypatch.setattr(service, 'request', request)
    if failure == 'none':
        result = service.submit_deposit(identifier)
        assert result['state'] == 'confirmed' and result['fundingChargedAmount'] == '1' and result['toolChargedAmount'] == '0'
    else:
        with pytest.raises((ChannelUnavailable, TimeoutError)):
            service.submit_deposit(identifier)
    row = saved(identifier)
    assert payment_operations.unseal(row['request'])['approval'] == prepared['approvalRequest']
    assert row['state'] == ('confirmed' if failure == 'none' else 'approval_required' if failure in {'unapproved', 'signer'} else 'submitted')
    if failure in {'unapproved', 'signer'}:
        assert not calls and row['payload'] is None
    else:
        assert len(signs) == 2 and row['payload'] is not None


@pytest.mark.parametrize('remote', ['pending', 'unknown', 'complete', 'not_found'])
def test_restart_recovery_uses_same_proof_and_operation(funding, monkeypatch, remote):
    prepared, receipt, signs = funding
    identifier = prepared['depositId']
    monkeypatch.setattr(service, 'request', lambda *_args, **_kwargs: (202, {'state': 'submitted'}))
    assert service.submit_deposit(identifier)['state'] == 'submitted'
    original = saved(identifier)
    sqlite.reset_connection()
    calls = []
    monkeypatch.setattr(service, 'confirm_deposit_transaction', lambda tx, *_: tx)
    monkeypatch.setattr(service.wallet_manager, 'sign_batch_payment', lambda **_: pytest.fail('must reuse original proof'))
    def request(method, endpoint, **kwargs):
        calls.append((method, endpoint))
        if method == 'POST':
            assert remote == 'not_found'
            proof = json.loads(base64.b64decode(kwargs['headers']['PAYMENT-SIGNATURE']))
            assert proof == payment_operations.unseal(original['payload'])
            return 202, {'state': 'submitted'}
        return {'pending': (200, {'state': 'pending'}), 'unknown': (503, {}),
                'complete': (200, {'state': 'complete', 'receipt': receipt}),
                'not_found': (404, {'state': 'not_found'})}[remote]
    monkeypatch.setattr(service, 'request', request)
    if remote == 'unknown':
        with pytest.raises(ChannelUnavailable, match='unavailable'):
            service.submit_deposit(identifier)
    else:
        assert service.submit_deposit(identifier)['state'] == ('confirmed' if remote == 'complete' else 'submitted')
    assert calls == [('GET', 'operation-status')] + ([('POST', 'channel-deposit')] if remote == 'not_found' else [])
    assert payment_operations.unseal(saved(identifier)['request']) == payment_operations.unseal(original['request'])
    assert len(signs) == 2


def test_expired_unsigned_request_is_not_silently_renewed(funding, monkeypatch):
    prepared, _, signs = funding
    identifier = prepared['depositId']
    before = saved(identifier)
    monkeypatch.setattr(service.time, 'time', lambda: prepared['approvalRequest']['arguments']['message']['validBefore'] + 1)
    with pytest.raises(ChannelUnavailable, match='expired'):
        service.prepare_deposit(amount_usdc='6')
    with pytest.raises(ChannelUnavailable, match='expired'):
        service.submit_deposit(identifier)
    assert saved(identifier) == before and not signs


def test_read_only_observation_never_resubmits_when_not_found(funding, monkeypatch):
    prepared, _, _ = funding
    identifier = prepared['depositId']
    monkeypatch.setattr(service, 'request', lambda *_args, **_kwargs: (202, {'state': 'submitted'}))
    service.submit_deposit(identifier)
    before = saved(identifier)
    def get_only(method, endpoint, **kwargs):
        assert method == 'GET' and endpoint == 'operation-status'
        return 404, {'state': 'not_found'}
    monkeypatch.setattr(service, 'request', get_only)
    monkeypatch.setattr(service.wallet_manager, 'sign_batch_payment', lambda **_: pytest.fail('observation must not sign'))
    assert service.observe_deposit(identifier)['state'] == 'submitted'
    assert saved(identifier) == before


def test_topup_fee_advances_existing_cumulative_history_by_only_one(storage, terms, monkeypatch):
    network, config, snapshot = terms
    storage.reconcile(*terms)
    monkeypatch.setattr(service, '_identity', lambda: (config['payer'], network))
    monkeypatch.setattr(service, 'status', lambda: {'channels': [{**snapshot, 'availableAmount': '4670000'}]})
    monkeypatch.setattr(service, '_deposit_terms', lambda *_, **kwargs: (
        {'amount': '1', 'extra': {'fundingCharge': '1', 'fundingMode': 'standalone_funding'}}, config, snapshot['channelId']))
    monkeypatch.setattr(service, 'channel_chain_state', lambda *_: {'balance': '5000000', 'totalClaimed': '0', 'withdrawRequestedAt': 0})
    result = service.prepare_deposit(amount_usdc='6', top_up=True)
    assert result['approvalRequest']['funding_charge']['cumulative_micro_usdc'] == 330001
    assert result['approvalRequest']['funding_charge']['amount_micro_usdc'] == 1
    assert storage.get(snapshot['channelId']).charged_cumulative_amount == '330000'
