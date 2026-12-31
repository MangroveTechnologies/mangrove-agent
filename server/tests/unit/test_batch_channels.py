"""Channel persistence and restart/concurrency safety using real SQLite + encryption."""
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from src.services import payment_operations, spend_service
from src.services.batch_channels import ChannelUnavailable, ClientChannelStorage
from src.shared.db import sqlite
from x402.mechanisms.evm.batch_settlement.types import ChannelConfig
from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id


@pytest.fixture
def storage(tmp_path, monkeypatch):
    from src.config import app_config
    monkeypatch.setattr(app_config, 'DB_PATH', str(tmp_path / 'channels.db'))
    # Exercise ciphertext persistence without accessing any real installation key.
    fernet = Fernet(Fernet.generate_key())
    monkeypatch.setattr(payment_operations, 'seal', lambda data: fernet.encrypt(json.dumps(data).encode()))
    monkeypatch.setattr(payment_operations, 'unseal', lambda data: json.loads(fernet.decrypt(data)))
    sqlite.reset_connection()
    sqlite.init_db()
    yield ClientChannelStorage()
    sqlite.reset_connection()


@pytest.fixture
def terms():
    config = dict(payer='0x' + '11' * 20, payerAuthorizer='0x' + '11' * 20,
                  receiver='0x' + '22' * 20, receiverAuthorizer='0x' + '33' * 20,
                  token='0x036CbD53842c5426634e7929541eC2318f3dCF7e',
                  withdrawDelay=86400, salt='0x' + '00' * 32)
    network = 'eip155:84532'
    key = compute_channel_id(ChannelConfig.from_dict(config), network).lower()
    snapshot = dict(network=network, channelId=key, state='ready', balance='5000000',
                    totalClaimed='0', chargedCumulativeAmount='330000', reservedAmount='0')
    return network, config, snapshot


@pytest.mark.parametrize('outcome', ['verified', 'missing', 'refused', 'wrong_wallet'])
@pytest.mark.parametrize('recovery_version', [None, 2])
def test_payment_status_verifies_signed_accounting_before_admission(storage, terms, monkeypatch, outcome, recovery_version):
    from unittest.mock import Mock
    from src.custody import client
    from src.services import batch_payment_service as service
    from x402.mechanisms.evm.batch_settlement.constants import BATCH_SETTLEMENT_ADDRESS
    network, config, _ = terms
    monkeypatch.setattr(service, 'enabled', lambda: True)
    monkeypatch.setattr(service, '_identity', lambda: (config['payer'], network))
    monkeypatch.setattr(client, 'configured', lambda: True)
    receipt = {'body': {'synthetic': True}, 'signature': 'checked-only-by-custody'}
    body = {'network': network, 'escrow': BATCH_SETTLEMENT_ADDRESS, 'channels': []}
    if outcome != 'missing':
        body['recovery_receipt' if recovery_version == 2 else 'accounting_receipt'] = receipt
    request = Mock(return_value=(200, body))
    monkeypatch.setattr(service, 'request', request)
    def custody(operation, arguments):
        if operation == 'guided_setup_status':
            return {'selected_wallet': '0x' + 'ee' * 20 if outcome == 'wrong_wallet' else config['payer'],
                    'chain_id': 84532, 'accounting_challenge': 'aa' * 32,
                    'recovery_receipt_version': recovery_version}
        assert operation == 'guided_accounting_report'
        assert arguments == {'receipt': receipt}
        if outcome == 'refused':
            raise client.CustodyRefused('Invalid signed accounting')
    call = Mock(side_effect=custody)
    monkeypatch.setattr(client, 'call', call)
    if outcome == 'verified':
        assert service.status(accounting=True)['enabled']
        call.assert_any_call('guided_accounting_report', {'receipt': receipt})
    else:
        with pytest.raises((ChannelUnavailable, client.CustodyRefused)):
            service.status(accounting=True)
    if outcome == 'wrong_wallet':
        request.assert_not_called()
    else:
        params = {'challenge': 'aa' * 32}
        if recovery_version == 2:
            params['recovery'] = '1'
        request.assert_called_once_with('GET', 'channel-status', params=params)


def test_existing_balance_survives_restart_and_is_reused(storage, terms):
    key = storage.reconcile(*terms)
    sqlite.reset_connection()
    restored = ClientChannelStorage()
    context = restored.acquire(key, 'op1', '250000')
    assert context.balance == '5000000'
    assert context.charged_cumulative_amount == '330000'
    assert restored.finish(key, 'op1')


def test_reimport_restores_issued_ceiling_without_inventing_signature(storage, terms):
    terms[2].update(recoveredSignedMaxClaimable='600000', reservedAmount='70000')
    key = storage.reconcile(*terms)
    sqlite.reset_connection()
    restored = ClientChannelStorage().get(key)
    assert restored.signed_max_claimable == '600000'
    assert restored.signature is None
    assert restored.charged_cumulative_amount == '330000'
    assert restored.extra['reservedAmount'] == '70000'
    with spend_service._budget_transaction() as conn:
        row = conn.execute('SELECT signed_high_water,pending_operation FROM x402_batch_channels WHERE channel_id=?', (key,)).fetchone()
        assert tuple(row) == ('600000', None)
        assert conn.execute('SELECT count(*) FROM x402_batch_deposits').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM x402_batch_authorizations').fetchone()[0] == 0


def test_payment_recovery_seeds_only_custody_accepted_ceiling(storage, terms, monkeypatch):
    from src.custody import client
    from src.services import batch_payment_service as service
    from x402.mechanisms.evm.batch_settlement.constants import BATCH_SETTLEMENT_ADDRESS
    network, config, snapshot = terms
    item = {**snapshot, 'channelConfig': config, 'signedMaxClaimable': '999999'}
    verified = {**item, 'signedMaxClaimable': '600000'}
    receipt = {'body': {'version': 2, 'channels': [verified]}, 'signature': 'synthetic'}
    monkeypatch.setattr(service, 'enabled', lambda: True)
    monkeypatch.setattr(service, '_identity', lambda: (config['payer'], network))
    monkeypatch.setattr(client, 'configured', lambda: True)
    calls = []
    def custody(operation, arguments):
        calls.append(operation)
        if operation == 'guided_setup_status':
            return {'selected_wallet': config['payer'], 'chain_id': 84532,
                    'accounting_challenge': 'aa' * 32, 'recovery_receipt_version': 2}
        assert operation == 'guided_accounting_report'
        assert arguments == {'receipt': receipt}
        assert storage.get(snapshot['channelId']) is None
    monkeypatch.setattr(client, 'call', custody)
    monkeypatch.setattr(service, 'request', lambda *args, **kwargs: (200, {
        'network': network, 'escrow': BATCH_SETTLEMENT_ADDRESS,
        'receiver': config['receiver'], 'asset': config['token'],
        'channels': [item], 'recovery_receipt': receipt}))
    service.status(accounting=True)
    assert calls == ['guided_setup_status', 'guided_accounting_report']
    assert storage.get(snapshot['channelId']).signed_max_claimable == '600000'


def test_recovery_cannot_replace_retained_signature_or_pending_identity(storage, terms):
    key = storage.reconcile(*terms)
    original = storage.get(key)
    original.signed_max_claimable = '800000'
    original.signature = 'retained-original-signature'
    storage.set(key, original)
    storage.acquire(key, 'original-pending', '1000')
    terms[2]['recoveredSignedMaxClaimable'] = '600000'
    storage.reconcile(*terms)
    restored = storage.get(key)
    assert restored.signed_max_claimable == '800000'
    assert restored.signature == 'retained-original-signature'
    with pytest.raises(ChannelUnavailable, match='outstanding'):
        storage.acquire(key, 'replacement', '1000')


def test_recovered_ceiling_cannot_be_below_charges_and_reservations(storage, terms):
    terms[2].update(recoveredSignedMaxClaimable='330000', reservedAmount='1')
    with pytest.raises(ChannelUnavailable, match='commitments'):
        storage.reconcile(*terms)
    assert storage.get(terms[2]['channelId']) is None


def test_cancel_schema_upgrade_preserves_every_original_deposit(tmp_path):
    migrations = Path(__file__).resolve().parents[2] / 'src/shared/db/migrations'
    conn = sqlite3.connect(tmp_path / 'upgrade.db')
    conn.executescript((migrations / '023_x402_batch_channels.sql').read_text())
    for index, state in enumerate(('approval_required', 'signed', 'submitted', 'confirmed', 'review', 'expired')):
        conn.execute('INSERT INTO x402_batch_deposits VALUES(?,?,?,?,?,?,?)',
                     (str(index), 'channel-' + str(index), b'original-encrypted-request',
                      None if state == 'approval_required' else b'original-encrypted-proof', state, 'created', 'updated'))
    conn.commit()
    original = conn.execute('SELECT * FROM x402_batch_deposits ORDER BY id').fetchall()
    migration = (migrations / '025_cancelled_deposits.sql').read_text()
    conn.executescript(migration)
    conn.executescript(migration)  # Crash after schema commit, before migration marker.
    assert conn.execute('SELECT * FROM x402_batch_deposits ORDER BY id').fetchall() == original
    conn.execute("UPDATE x402_batch_deposits SET state='cancelled' WHERE id='0'")
    conn.execute("INSERT INTO x402_batch_deposits VALUES('new','channel-0',?,NULL,'approval_required','now','now')", (b'new-review',))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO x402_batch_deposits VALUES('duplicate','channel-0',?,NULL,'approval_required','now','now')", (b'new-review',))
    conn.close()


def test_competing_operations_cannot_use_same_channel(storage, terms):
    key = storage.reconcile(*terms)
    def acquire(operation):
        try:
            storage.acquire(key, operation, '250000')
            return True
        except ChannelUnavailable:
            return False
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(acquire, ['op1', 'op2']))
    assert sum(results) == 1
    sqlite.reset_connection()
    with pytest.raises(ChannelUnavailable, match='outstanding'):
        ClientChannelStorage().acquire(key, 'op3', '250000')


def test_pending_reservations_reduce_available_funds(storage, terms):
    terms[2]['reservedAmount'] = '4600000'
    key = storage.reconcile(*terms)
    with pytest.raises(ChannelUnavailable, match='Insufficient'):
        storage.acquire(key, 'op1', '250000')


def test_unknown_and_withdrawing_channels_never_mean_deposit_permission(storage, terms):
    key = terms[2]['channelId']
    with pytest.raises(ChannelUnavailable):
        storage.acquire(key, 'op1', '1')
    terms[2]['state'] = 'withdrawing'
    storage.reconcile(*terms)
    with pytest.raises(ChannelUnavailable):
        storage.acquire(key, 'op1', '1')
    terms[2]['state'] = 'review'
    with pytest.raises(ChannelUnavailable):
        storage.reconcile(*terms)


def test_reconciliation_cannot_erase_signed_exposure(storage, terms):
    key = storage.reconcile(*terms)
    context = storage.get(key)
    context.signed_max_claimable = '580000'
    context.signature = 'synthetic-signature'
    storage.set(key, context)
    storage.reconcile(*terms)
    context = storage.get(key)
    assert context.signed_max_claimable == '580000'
    assert context.signature == 'synthetic-signature'
    context.signed_max_claimable = '1'
    context.signature = None
    storage.set(key, context)
    assert storage.get(key).signed_max_claimable == '580000'
    assert storage.get(key).signature == 'synthetic-signature'
    with pytest.raises(ChannelUnavailable):
        storage.delete(key)


def test_mismatched_snapshot_is_not_applied(storage, terms):
    terms[2]['channelId'] = '0x' + 'ff' * 32
    with pytest.raises(ChannelUnavailable):
        storage.reconcile(*terms)
    with spend_service._budget_transaction() as conn:
        assert conn.execute('SELECT count(*) FROM x402_batch_channels').fetchone()[0] == 0


def test_prepare_reuses_existing_funds_instead_of_depositing(storage, terms, monkeypatch):
    from src.config import app_config
    from src.services import batch_payment_service as service
    monkeypatch.setattr(app_config, 'X402_BATCH_ENABLED', True)
    monkeypatch.setattr(service, '_identity', lambda: (terms[1]['payer'], terms[0]))
    entry = {**terms[2], 'channelConfig': terms[1], 'availableAmount': '4670000', 'canAuthorize': True}
    monkeypatch.setattr(service, 'status', lambda: {'channels': [entry]})
    monkeypatch.setattr(service, '_deposit_terms', lambda *_, **kwargs: ({}, terms[1], terms[2]['channelId']))
    monkeypatch.setattr(service, 'channel_chain_state', lambda *_: {'balance': '5000000', 'totalClaimed': '0', 'withdrawRequestedAt': 0})
    assert service.prepare_deposit(funding_mode=None) == {'state': 'ready', 'channelId': terms[2]['channelId'], 'availableAmount': '4670000'}
    with spend_service._budget_transaction() as conn:
        assert conn.execute('SELECT count(*) FROM x402_batch_deposits').fetchone()[0] == 0


def test_lost_server_state_with_existing_chain_money_does_not_deposit(storage, terms, monkeypatch):
    from src.services import batch_payment_service as service
    monkeypatch.setattr(service, '_identity', lambda: (terms[1]['payer'], terms[0]))
    monkeypatch.setattr(service, 'status', lambda: {'channels': []})
    monkeypatch.setattr(service, '_deposit_terms', lambda *_, **kwargs: ({}, terms[1], terms[2]['channelId']))
    monkeypatch.setattr(service, 'channel_chain_state', lambda *_: {'balance': '5000000', 'totalClaimed': '0', 'withdrawRequestedAt': 0})
    with pytest.raises(ChannelUnavailable, match='Existing on-chain escrow'):
        service.prepare_deposit(funding_mode=None)


def test_failed_status_lookup_never_becomes_deposit_permission(storage, monkeypatch):
    from src.services import batch_payment_service as service
    monkeypatch.setattr(service, '_identity', lambda: ('wallet', 'eip155:84532'))
    def fail():
        raise ChannelUnavailable('Cannot verify existing funds')
    monkeypatch.setattr(service, 'status', fail)
    monkeypatch.setattr(service, '_deposit_terms', lambda *_, **kwargs: pytest.fail('Deposit terms requested after failed status'))
    with pytest.raises(ChannelUnavailable):
        service.prepare_deposit(funding_mode=None)


@pytest.mark.parametrize('custody_state,exact,expected', [
    ('cancelled', True, 'cancelled'), ('cancelled', False, 'approval_required'),
    ('pending', True, 'approval_required'), ('approved', True, 'approval_required'),
])
def test_cancellation_requires_exact_custody_tombstone(storage, terms, monkeypatch, custody_state, exact, expected):
    from src.custody import client, runtime
    from src.custody.policy import digest
    from src.services import batch_payment_service as service
    monkeypatch.setattr(service, '_identity', lambda: (terms[1]['payer'], terms[0]))
    monkeypatch.setattr(service, 'status', lambda: {'channels': []})
    monkeypatch.setattr(service, '_deposit_terms', lambda *_, **kwargs: ({'amount': '0'}, terms[1], terms[2]['channelId']))
    monkeypatch.setattr(service, 'channel_chain_state', lambda *_: {'balance': '0', 'totalClaimed': '0', 'withdrawRequestedAt': 0})
    prepared = service.prepare_deposit(funding_mode=None, amount_usdc='10')
    monkeypatch.setattr(runtime, '_active', False)
    monkeypatch.setattr(client, 'configured', lambda: True)
    monkeypatch.setattr(client, 'call', lambda *_: {'state': custody_state,
        'revision': digest(prepared['approvalRequest']) if exact else 'other-terms'})
    service.reconcile_cancelled_deposits()
    sqlite.reset_connection()
    row = sqlite.get_connection().execute('SELECT state,request FROM x402_batch_deposits WHERE id=?', (prepared['depositId'],)).fetchone()
    assert row['state'] == expected
    assert payment_operations.unseal(row['request'])['approval'] == prepared['approvalRequest']
    if expected == 'cancelled':
        # A late submission cannot sign or revive the canceled operation.
        monkeypatch.setattr(service.wallet_manager, 'sign_batch_payment', lambda **_: pytest.fail('must not sign'))
        assert service.submit_deposit(prepared['depositId'])['state'] == 'cancelled'
        replacement = service.prepare_deposit(funding_mode=None, amount_usdc='6')
        assert replacement['depositId'] != prepared['depositId']
        assert replacement['approvalRequest']['arguments']['message']['value'] == 6_000_000


@pytest.mark.parametrize('chosen,expected', [(None, 5_000_000), ('5', 5_000_000), ('20', 20_000_000), ('5.123456', 5_123_456)])
def test_deposit_preparation_survives_restart_without_new_nonce(storage, terms, monkeypatch, chosen, expected):
    from src.services import batch_payment_service as service
    monkeypatch.setattr(service, '_identity', lambda: (terms[1]['payer'], terms[0]))
    monkeypatch.setattr(service, 'status', lambda: {'channels': []})
    monkeypatch.setattr(service, '_deposit_terms', lambda *_, **kwargs: ({'amount': '0'}, terms[1], terms[2]['channelId']))
    monkeypatch.setattr(service, 'channel_chain_state', lambda *_: {'balance': '0', 'totalClaimed': '0', 'withdrawRequestedAt': 0})
    first = service.prepare_deposit(funding_mode=None, amount_usdc=chosen)
    sqlite.reset_connection()
    second = service.prepare_deposit(funding_mode=None)
    assert first == second
    assert first['approvalRequest']['arguments']['message']['value'] == expected
    with pytest.raises(ChannelUnavailable, match='original amount'):
        service.prepare_deposit(funding_mode=None, amount_usdc='21')
    with pytest.raises(ChannelUnavailable, match='pending escrow deposit'):
        storage.acquire(terms[2]['channelId'], 'operation', '0')


@pytest.mark.parametrize('value', ['4.999999', '0', '-5', 'NaN', 'Infinity', '1e1', '5.0000001', '', 5, 5.5, True,
                                  '340282366920938463463374607431769'])
def test_invalid_deposit_amount_is_rejected_before_any_lookup(monkeypatch, value):
    from src.services import batch_payment_service as service
    monkeypatch.setattr(service, '_identity', lambda: pytest.fail('Invalid amount reached wallet lookup'))
    with pytest.raises(ChannelUnavailable):
        service.prepare_deposit(funding_mode=None, amount_usdc=value)


def test_deposit_respects_server_minimum(storage, terms, monkeypatch):
    from src.services import batch_payment_service as service
    monkeypatch.setattr(service, '_identity', lambda: (terms[1]['payer'], terms[0]))
    monkeypatch.setattr(service, 'status', lambda: {'channels': []})
    monkeypatch.setattr(service, '_deposit_terms', lambda *_, **kwargs: (
        {'extra': {'minDeposit': '10000000'}}, terms[1], terms[2]['channelId']))
    monkeypatch.setattr(service, 'channel_chain_state', lambda *_: {'balance': '0', 'totalClaimed': '0', 'withdrawRequestedAt': 0})
    with pytest.raises(ChannelUnavailable, match='server minimum'):
        service.prepare_deposit(funding_mode=None, amount_usdc='5')
    result = service.prepare_deposit(funding_mode=None, amount_usdc='10')
    assert result['approvalRequest']['arguments']['message']['value'] == 10000000


def test_explicit_funding_price_requires_official_terms(monkeypatch, terms):
    from src.services import batch_payment_service as service
    body = {'x402Version': 2, 'accepts': [{'scheme': 'batch-settlement', 'network': terms[0], 'amount': '1',
        'asset': terms[1]['token'], 'payTo': terms[1]['receiver'], 'maxTimeoutSeconds': 600,
        'extra': {'receiverAuthorizer': terms[1]['receiverAuthorizer'], 'withdrawDelay': 86400, 'minDeposit': '5000000', 'fundingMode': 'standalone_funding', 'fundingCharge': '1'}}]}
    monkeypatch.setattr(service, 'request', lambda *_: (402, body))
    _req, config, key = service._deposit_terms(terms[1]['payer'], terms[0])
    assert key == terms[2]['channelId']
    assert config == terms[1]
    body['accepts'][0]['amount'] = '1000'
    with pytest.raises(ChannelUnavailable, match='explicit'):
        service._deposit_terms(terms[1]['payer'], terms[0])


@pytest.fixture
def protected_channel_selection(monkeypatch, terms):
    from src.custody import client
    from src.services import batch_payment_service as service
    snapshot = {'selected_wallet': terms[1]['payer'], 'chain_id': 84532,
                'service_origin': 'https://example.com', 'channel_salt': '0x' + 'a1' * 32}
    monkeypatch.setattr(client, 'configured', lambda: True)
    monkeypatch.setattr(client, 'call', lambda operation, arguments: dict(snapshot))
    monkeypatch.setattr(service, '_endpoint', lambda _: 'https://example.com/api/v1/x402/channel-status')
    return snapshot


def test_selected_channel_is_protected_metadata_and_legacy_default(monkeypatch, terms, protected_channel_selection):
    from src.services import batch_payment_service as service
    snapshot = protected_channel_selection
    assert service.selected_channel_salt(terms[1]['payer'], terms[0]) == snapshot['channel_salt']
    with pytest.raises(ChannelUnavailable, match='selection changed'):
        service.selected_channel_salt(terms[1]['payer'], terms[0], expected=service.LEGACY_CHANNEL_SALT)
    snapshot.pop('channel_salt')
    assert service.selected_channel_salt(terms[1]['payer'], terms[0]) == service.LEGACY_CHANNEL_SALT


@pytest.mark.parametrize('field,value', [
    ('channel_salt', '0x1234'), ('channel_salt', None),
    ('selected_wallet', '0x' + '99' * 20), ('chain_id', 8453),
    ('service_origin', 'https://untrusted.example'),
])
def test_selected_channel_rejects_changed_identity(terms, protected_channel_selection, field, value):
    from src.services import batch_payment_service as service
    protected_channel_selection[field] = value
    with pytest.raises(ChannelUnavailable):
        service.selected_channel_salt(terms[1]['payer'], terms[0])


def test_new_deposit_uses_selected_channel_without_repricing_or_extra_fee(monkeypatch, terms, protected_channel_selection):
    from src.services import batch_payment_service as service
    body = {'x402Version': 2, 'accepts': [{'scheme': 'batch-settlement', 'network': terms[0], 'amount': '1',
        'asset': terms[1]['token'], 'payTo': terms[1]['receiver'], 'maxTimeoutSeconds': 600,
        'extra': {'receiverAuthorizer': terms[1]['receiverAuthorizer'], 'withdrawDelay': 86400,
                  'fundingMode': 'standalone_funding', 'fundingCharge': '1'}}]}
    monkeypatch.setattr(service, 'request', lambda *_: (402, body))
    req, config, key = service._deposit_terms(terms[1]['payer'], terms[0],
        channel_salt=protected_channel_selection['channel_salt'])
    assert req['amount'] == '1'
    assert config == {**terms[1], 'salt': protected_channel_selection['channel_salt']}
    assert key != terms[2]['channelId']
    assert key == compute_channel_id(ChannelConfig.from_dict(config), terms[0]).lower()
    body['accepts'][0]['amount'] = '0'
    old_req, old_config, old_key = service._deposit_terms(terms[1]['payer'], terms[0], 'channel-refund')
    assert old_key == terms[2]['channelId']  # Old channel stays refundable after selection changes.
    assert old_config == terms[1]


def test_paid_sdk_selects_new_channel_without_touching_old_pending_operation(monkeypatch, terms, protected_channel_selection):
    from types import SimpleNamespace
    from x402.schemas import PaymentRequirements
    from src.services import batch_payer
    selected = []
    def recover(key):
        selected.append(key)
        raise ChannelUnavailable('Synthetic stop before inventory or signing')
    monkeypatch.setattr(batch_payer, 'recover_channel_operation', recover)
    parent = SimpleNamespace(address=terms[1]['payer'], _resource='https://example.com/api/v1/market')
    scheme = batch_payer.GuardedBatchScheme(parent)
    req = PaymentRequirements(scheme='batch-settlement', network=terms[0], amount='100000',
        asset=terms[1]['token'], pay_to=terms[1]['receiver'], max_timeout_seconds=300,
        extra={'receiverAuthorizer': terms[1]['receiverAuthorizer'], 'withdrawDelay': 86400})
    with pytest.raises(ChannelUnavailable, match='Synthetic stop'):
        scheme.create_payment_payload(req)
    expected = {**terms[1], 'salt': protected_channel_selection['channel_salt']}
    assert selected == [compute_channel_id(ChannelConfig.from_dict(expected), terms[0]).lower()]
    assert terms[2]['channelId'] not in selected


@pytest.mark.parametrize('failure', ['none', 'budget', 'custody_lost', 'custody_refused', 'exact_only', 'zero_charge', 'replay', 'mcp_replay', 'separate_channel', 'included', 'retire_missing', 'retire_outage', 'retire_race', 'retire_bad_receipt'])
def test_real_sdk_voucher_and_receipt_do_not_require_a_per_call_transaction(storage, terms, monkeypatch, tmp_path, failure):
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    from src.config import app_config
    from src.custody.client import CustodyRefused
    from src.custody.policy import Policy
    from src.services import batch_payer, batch_payment_service, wallet_manager, x402_payer
    from src.shared.errors import X402SpendCapExceeded
    from x402.mechanisms.evm.batch_settlement.constants import VOUCHER_TYPES
    from x402.mechanisms.evm.batch_settlement.utils import get_batch_settlement_eip712_domain
    from x402.schemas import PaymentRequired, PaymentRequirements
    monkeypatch.setattr(app_config, 'X402_BATCH_ENABLED', True)
    monkeypatch.setattr(app_config, 'X402_NETWORK', terms[0])
    if failure == 'budget':
        monkeypatch.setattr(app_config, 'X402_SPEND_CAP_USD', 0)
    account = Account.create()
    terms[1].update(payer=account.address, payerAuthorizer=account.address)
    old_row = None
    if failure == 'separate_channel':
        old_key = compute_channel_id(ChannelConfig.from_dict(terms[1]), terms[0]).lower()
        storage.reconcile(terms[0], dict(terms[1]), {**terms[2], 'channelId': old_key})
        old_operation, _ = payment_operations.begin('preserved-old-request')
        with spend_service._budget_transaction() as conn:
            conn.execute('UPDATE x402_batch_channels SET pending_operation=? WHERE channel_id=?',
                         (old_operation['id'], old_key))
            old_row = dict(conn.execute('SELECT * FROM x402_batch_channels WHERE channel_id=?', (old_key,)).fetchone())
        terms[1]['salt'] = '0x' + 'a1' * 32
        monkeypatch.setattr(batch_payment_service, 'selected_channel_salt', lambda *_: terms[1]['salt'])
    key = compute_channel_id(ChannelConfig.from_dict(terms[1]), terms[0]).lower()
    terms[2]['channelId'] = key
    terms[2]['chargedCumulativeAmount'] = '0'
    storage.reconcile(*terms)
    entry = {**terms[2], 'channelConfig': terms[1], 'availableAmount': '5000000', 'canAuthorize': True}
    if failure == 'included':
        import time
        identifier, tx = '00000000-0000-4000-8000-000000000001', '0x' + 'ab' * 32
        entry.update(fundingState='included', fundingTransaction=tx, fundingObservedAt=int(time.time()))
        storage.reconcile(terms[0], terms[1], entry)
        with spend_service._budget_transaction() as conn:
            conn.execute('INSERT INTO x402_batch_deposits(id,channel_id,request,state,created_at,updated_at) '
                         "VALUES(?,?,?,'submitted',?,?)", (identifier, key, payment_operations.seal({}), spend_service._now(), spend_service._now()))
            conn.execute('INSERT INTO x402_batch_included_funding(deposit_id,transaction_hash,verified_at) VALUES(?,?,?)',
                         (identifier, tx, int(time.time())))
    def admission_status(*, accounting=False):
        assert accounting is True
        return {'channels': [entry]}
    monkeypatch.setattr(batch_payment_service, 'status', admission_status)
    monkeypatch.setattr(batch_payment_service, '_endpoint', lambda _: 'https://mangrove.example/api/v1/x402/channel-status')
    custody = Policy({'x402_batch': {'wallet_address': account.address, 'chain_id': 84532,
        'receiver': terms[1]['receiver'], 'receiver_authorizer': terms[1]['receiverAuthorizer'],
        'withdraw_delay_seconds': 86400, 'max_payment_micro_usd': 10000, 'max_channel_micro_usd': 5000000,
        'lifetime_micro_usd': 5000000}}, tmp_path)
    calls = []
    def sign(**args):
        calls.append(args)
        if failure == 'custody_refused':
            raise CustodyRefused('Synthetic explicit refusal')
        args['message'] = {k: '0x' + v.hex() if isinstance(v, bytes) else v for k, v in args['message'].items()}
        result = custody.sign('sign_batch_payment', args, lambda: '0x' + account.sign_typed_data(
            domain_data=args['domain'], message_types=args['types'], message_data=args['message']).signature.hex())
        if failure == 'custody_lost' and len(calls) == 1:
            raise TimeoutError('Synthetic lost custody response after signing')
        return bytes.fromhex(result[2:])
    monkeypatch.setattr(wallet_manager, 'sign_batch_payment', sign)
    operation, _ = payment_operations.begin('synthetic-request')
    token = payment_operations.current_operation.set(operation['id'])
    try:
        parent = x402_payer.CustodialSigner(account.address, resource='https://mangrove.example/mcp')
        if failure == 'mcp_replay':
            parent._transport_kind = 'mcp'
        client = x402_payer.build_sync_payment_client(account.address, signer=parent)
        batch = PaymentRequirements(scheme='batch-settlement', network=terms[0], amount='1000',
            asset=terms[1]['token'], pay_to=terms[1]['receiver'], max_timeout_seconds=600,
            extra={'receiverAuthorizer': terms[1]['receiverAuthorizer'], 'withdrawDelay': 86400})
        exact = batch.model_copy(update={'scheme': 'exact'})
        challenge = PaymentRequired(x402_version=2, accepts=[exact, batch])
        if failure == 'exact_only':
            from x402.client_base import NoMatchingRequirementsError
            with pytest.raises(NoMatchingRequirementsError):
                client.create_payment_payload(PaymentRequired(x402_version=2, accepts=[exact]))
            assert not calls
            return
        if failure in {'budget', 'custody_refused'}:
            with pytest.raises(X402SpendCapExceeded if failure == 'budget' else CustodyRefused):
                client.create_payment_payload(challenge)
            with spend_service._budget_transaction() as conn:
                assert conn.execute('SELECT pending_operation FROM x402_batch_channels WHERE channel_id=?', (key,)).fetchone()[0] is None
                assert conn.execute("SELECT count(*) FROM x402_payments WHERE state='authorized'").fetchone()[0] == 0
            return
        if failure == 'custody_lost':
            with pytest.raises(TimeoutError):
                client.create_payment_payload(challenge)
            batch_payer.restore_prepared_proof(operation['id'])
            import base64
            with spend_service._budget_transaction() as conn:
                saved = conn.execute('SELECT payment_headers FROM x402_operations WHERE id=?', (operation['id'],)).fetchone()[0]
            proof = payment_operations.unseal(saved)['headers']['PAYMENT-SIGNATURE']
            payload = json.loads(base64.b64decode(proof))['payload']
            assert len(calls) == 2
            assert len(parent.reservations) == 1
        else:
            created = client.create_payment_payload(challenge)
            assert created.accepted.scheme == 'batch-settlement'  # exact was listed first
            payload = created.payload
        assert payload['type'] == 'voucher'
        encoded = encode_typed_data(domain_data=get_batch_settlement_eip712_domain(84532), message_types=VOUCHER_TYPES,
            message_data={'channelId': key, 'maxClaimableAmount': 1000})
        assert Account.recover_message(encoded, signature=payload['voucher']['signature']) == account.address
        if failure.startswith('retire_'):
            import base64
            proof = {'x402Version': 2, 'accepted': batch.model_dump(by_alias=True, mode='json'), 'payload': payload}
            payment_operations.save_headers(operation['id'], {'headers': {
                'PAYMENT-SIGNATURE': base64.b64encode(json.dumps(proof).encode()).decode()}})
            identity = payment_operations.identity_headers(operation['id'])
            before = storage.get(key).to_dict()
            receipt = {'success': True, 'transaction': '', 'payer': account.address, 'network': terms[0], 'extra': {
                'operationId': operation['id'], 'state': 'complete', 'chargedAmount': '0',
                'channelState': {'channelId': key, 'chargedCumulativeAmount': '0'}}}
            if failure == 'retire_bad_receipt':
                receipt['extra']['operationId'] = 'wrong-operation'
            requests = []
            def recover_request(method, endpoint, **kwargs):
                requests.append((method, endpoint))
                if method == 'GET':
                    return 404, {'state':'not_found'}
                assert endpoint == 'operation-retire'
                assert kwargs['headers']['X-Payment-Recovery-Token'] == identity['X-Payment-Recovery-Token']
                assert kwargs['json_body'] == {'operation_id':operation['id'], 'payment':proof, 'base_cumulative_amount':0}
                if failure == 'retire_outage':
                    return 503, {'error':'unavailable'}
                if failure == 'retire_race':
                    return 200, {'state':'running'}
                return 200, {'state':'complete', 'receipt':receipt,
                             'response':{'isError':True, 'content':[{'type':'text','text':'Original request retired without execution.'}]}}
            monkeypatch.setattr(batch_payment_service, 'request', recover_request)
            next_token = payment_operations.current_operation.set('next-operation')
            try:
                if failure == 'retire_missing':
                    batch_payer.recover_channel_operation(key)
                else:
                    with pytest.raises(ChannelUnavailable):
                        batch_payer.recover_channel_operation(key)
            finally:
                payment_operations.current_operation.reset(next_token)
            assert requests == [('GET','operation-status'), ('POST','operation-retire')]
            assert storage.get(key).signed_max_claimable == before['signedMaxClaimable']
            assert len(calls) == 1
            with spend_service._budget_transaction() as conn:
                pending = conn.execute('SELECT pending_operation FROM x402_batch_channels WHERE channel_id=?', (key,)).fetchone()[0]
                assert pending == (None if failure == 'retire_missing' else operation['id'])
                assert conn.execute('SELECT state FROM x402_payments WHERE id=?', (parent.reservations[0],)).fetchone()[0] != 'released'
                state = conn.execute('SELECT state FROM x402_operations WHERE id=?', (operation['id'],)).fetchone()[0]
                assert state == ('complete' if failure == 'retire_missing' else 'pending')
            if failure == 'retire_missing':
                storage.acquire(key, 'next-operation', '1000')
            return
        if failure in {'replay', 'mcp_replay'}:
            # A pre-admission 503 leaves a real signed voucher. Recovery must
            # reuse it, never manufacture another operation or free its hold.
            import asyncio
            import base64
            import httpx
            # A later human channel selection must not rewrite this proof.
            monkeypatch.setattr(batch_payment_service, 'selected_channel_salt', lambda *_: '0x' + 'a1' * 32)
            batch_payer.restore_prepared_proof(operation['id'])
            signing_calls_before_replay = len(calls)
            monkeypatch.setattr(x402_payer, 'resolve_payer_wallet', lambda _: account.address)
            url = 'https://mangrove.example/tool'
            content = json.dumps({'name': 'get_market_data', 'arguments': {'symbol': 'BTC'}}, sort_keys=True, separators=(',', ':')).encode()
            digest = payment_operations.fingerprint(account.address, terms[0],
                'MCP:get_market_data' if failure == 'mcp_replay' else 'POST', url,
                content if failure == 'mcp_replay' else b'{}')
            with spend_service._budget_transaction() as conn:
                conn.execute('UPDATE x402_operations SET fingerprint=? WHERE id=?', (digest, operation['id']))
                original_headers = conn.execute('SELECT payment_headers FROM x402_operations WHERE id=?', (operation['id'],)).fetchone()[0]
            posts = []
            class Client:
                def __init__(self, **kwargs): pass
                async def __aenter__(self): return self
                async def __aexit__(self, *args): pass
                async def request(self, method, resource, **kwargs):
                    posts.append((method, resource, kwargs))
                    return httpx.Response(202, headers={'X-Payment-Operation-State': 'pending'}, json={})
            monkeypatch.setattr(httpx, 'AsyncClient', Client)
            @payment_operations.tracked_payment
            async def request(url, method='POST', content=b'{}', headers=None, timeout=30, operation_id=None):
                pytest.fail('Recovery must not create a new signature')
            class Session:
                async def initialize(self): pass
                async def call_tool(self, **kwargs):
                    from mcp.types import CallToolResult
                    posts.append(kwargs)
                    result = CallToolResult(content=[])
                    result.meta = {'mangrove/payment': {'state': 'pending'}}
                    return result
            if failure == 'mcp_replay':
                @payment_operations.tracked_payment
                async def request(resource, name='get_market_data', arguments=None, session=None, operation_id=None):
                    pytest.fail('Recovery must not create a new signature')
            for code, body, count in [(503, {'error': 'batch_admission_paused', 'reason': 'SYNTHETIC_SECRET'}, 0), (401, {}, 0), (404, {}, 0),
                                      (200, {'state': 'pending'}, 0),
                                      (404, {'state': 'not_found'}, 1)]:
                monkeypatch.setattr(batch_payment_service, 'request', lambda *a, **k: (code, body))
                kwargs = {'arguments': {'symbol': 'BTC'}, 'session': Session()} if failure == 'mcp_replay' else {}
                result = asyncio.run(request(url, operation_id=operation['id'], **kwargs))
                assert result.payment_state == 'pending'
                assert len(posts) == count
                if code == 503:
                    sqlite.reset_connection()
                    diagnostic = next(row for row in payment_operations.pending_status() if row['id'] == operation['id'])
                    assert diagnostic['diagnostics']['upstream_status'] == 503
                    assert diagnostic['diagnostics']['upstream_error'] == 'batch_admission_paused'
                    assert diagnostic['diagnostics']['upstream_reason_status'] == 'redacted'
                    assert diagnostic['channel_id'] == key
                    assert diagnostic['channel_blocked'] is True
                    assert diagnostic['charged_micro_usd'] == 0
                    assert diagnostic['uncertain_reserved_micro_usd'] == 1000
                    assert 'SYNTHETIC_SECRET' not in str(diagnostic)
                with spend_service._budget_transaction() as conn:
                    assert conn.execute('SELECT pending_operation FROM x402_batch_channels WHERE channel_id=?', (key,)).fetchone()[0] == operation['id']
                    assert conn.execute('SELECT payment_headers FROM x402_operations WHERE id=?', (operation['id'],)).fetchone()[0] == original_headers
                    assert conn.execute('SELECT count(*) FROM x402_batch_authorizations').fetchone()[0] == 1
                    assert conn.execute('SELECT state FROM x402_payments WHERE id=?', (parent.reservations[0],)).fetchone()[0] != 'released'
            assert len(calls) == signing_calls_before_replay
            if failure == 'mcp_replay':
                assert posts[0]['meta']['mangrove/payment']['operation_id'] == operation['id']
                assert posts[0]['arguments'] == {'symbol': 'BTC'}
                proof = posts[0]['meta']['x402/payment']
            else:
                assert posts[0][2]['headers']['X-Payment-Operation-Id'] == operation['id']
                proof = json.loads(base64.b64decode(posts[0][2]['headers']['PAYMENT-SIGNATURE']))
            assert proof['payload'] == payload
            with pytest.raises(ChannelUnavailable):
                storage.acquire(key, 'different-operation', '1000')
        receipt = {'success': True, 'transaction': '', 'payer': account.address, 'network': terms[0], 'extra': {
            'operationId': operation['id'], 'state': 'complete', 'chargedAmount': '1000',
            'channelState': {'channelId': key, 'chargedCumulativeAmount': '1000'}}}
        if failure == 'zero_charge':
            receipt['extra']['chargedAmount'] = '0'
            receipt['extra']['channelState']['chargedCumulativeAmount'] = '0'
        accepted = batch_payer.accept_receipt(receipt, reservation_ids=parent.reservations)
        assert accepted['scheme'] == 'batch-settlement'
        assert accepted['transaction'] is None
        spend_service.reconcile(parent.reservations, status_code=200, settlement=accepted)
        with spend_service._budget_transaction() as conn:
            payment = conn.execute('SELECT * FROM x402_payments WHERE id=?', (parent.reservations[0],)).fetchone()
            assert payment['amount_micro_usd'] == 1000
            assert payment['state'] == 'authorized'  # exposure retained, not falsely called on-chain settled
        assert storage.get(key).charged_cumulative_amount == ('0' if failure == 'zero_charge' else '1000')
        assert x402_payer.settlement_payment_state(accepted) == ('not_charged' if failure == 'zero_charge' else 'charged')
        status = spend_service.get_status()
        assert status['batch']['charged_usd'] == (0 if failure == 'zero_charge' else .001)
        assert status['reserved_usd'] == status['batch']['signed_exposure_usd'] == .001
        assert status['uncertain_reserved_usd'] == 0
        pending = next(row for row in payment_operations.pending_status() if row['id'] == operation['id'])
        assert pending['charged_micro_usd'] == (0 if failure == 'zero_charge' else 1000)
        assert pending['uncertain_reserved_micro_usd'] == 0
        if failure in {'none', 'zero_charge'}:
            from concurrent.futures import ThreadPoolExecutor
            response = {'content': [{'type': 'text', 'text': 'saved result'}]}
            monkeypatch.setattr(batch_payment_service, 'request', lambda *a, **k: (
                200, {'state': 'complete', 'receipt': receipt, 'response': response}))
            batch_payer.recover_channel_operation(key, operation_id=operation['id'])
            signing_count = len(calls)
            sqlite.reset_connection()
            with ThreadPoolExecutor(max_workers=4) as pool:
                recovered = list(pool.map(lambda _: payment_operations.begin('synthetic-request', operation['id']), range(8)))
            assert all(row['id'] == operation['id'] and not fresh for row, fresh in recovered)
            assert len(calls) == signing_count
            status = spend_service.get_status()
            assert status['payment_count'] == 1
            assert status['batch']['charged_usd'] == (0 if failure == 'zero_charge' else .001)
            assert status['uncertain_reserved_usd'] == 0
        if failure in {'replay', 'mcp_replay'}:
            response = {'content': [{'type': 'text', 'text': 'saved BTC result'}]} if failure == 'mcp_replay' else {
                'status': 200, 'content_type': 'application/json', 'body': base64.b64encode(b'{}').decode()}
            monkeypatch.setattr(batch_payment_service, 'request', lambda *a, **k: (
                200, {'state': 'complete', 'receipt': receipt, 'response': response}))
            recovered, fresh = payment_operations.begin(digest, operation['id'])
            assert not fresh and recovered['response'] is not None
            assert recovered['id'] == operation['id']
            assert len(posts) == 1  # Completion polling never re-executes the tool.
            from concurrent.futures import ThreadPoolExecutor
            sqlite.reset_connection()
            with ThreadPoolExecutor(max_workers=4) as pool:
                recovered = list(pool.map(lambda _: payment_operations.begin(digest, operation['id']), range(8)))
            assert all(row['id'] == operation['id'] and not fresh for row, fresh in recovered)
            assert len(posts) == 1
            assert len(calls) == signing_calls_before_replay
            assert spend_service.get_status()['batch']['charged_usd'] == .001
        receipt['extra']['chargedAmount'] = '1001'
        assert batch_payer.accept_receipt(receipt, reservation_ids=parent.reservations) is None
        receipt['extra']['chargedAmount'] = '1000'
        assert batch_payer.accept_receipt(receipt, operation_id='other-operation') is None
        if failure == 'zero_charge':
            # A new independent request can reserve existing channel authority
            # while adding zero incremental signing exposure.
            next_operation, _ = payment_operations.begin('independent-after-zero-charge')
            next_token = payment_operations.current_operation.set(next_operation['id'])
            try:
                next_signer = x402_payer.CustodialSigner(account.address, resource='https://mangrove.example/mcp')
                next_client = x402_payer.build_sync_payment_client(account.address, signer=next_signer)
                next_client.create_payment_payload(challenge)
            finally:
                payment_operations.current_operation.reset(next_token)
            status = spend_service.get_status()
            assert status['batch']['signed_exposure_usd'] == status['reserved_usd'] == .001
            assert status['batch']['charged_usd'] == 0
            assert status['uncertain_reserved_usd'] == .001
            next_pending = next(row for row in payment_operations.pending_status() if row['id'] == next_operation['id'])
            assert next_pending['pending_micro_usd'] == 0
            assert next_pending['uncertain_reserved_micro_usd'] == 1000
        if old_row is not None:
            with spend_service._budget_transaction() as conn:
                assert dict(conn.execute('SELECT * FROM x402_batch_channels WHERE channel_id=?', (old_key,)).fetchone()) == old_row
                assert conn.execute('SELECT state FROM x402_operations WHERE id=?', (old_operation['id'],)).fetchone()[0] == 'pending'
    finally:
        payment_operations.current_operation.reset(token)


def test_exhausted_ready_channel_can_be_topped_up(storage, terms, monkeypatch):
    from src.services import batch_payment_service as service
    terms[2].update(balance='5000000', totalClaimed='5000000', chargedCumulativeAmount='5000000')
    storage.reconcile(*terms)
    entry = {**terms[2], 'channelConfig': terms[1], 'availableAmount': '0', 'canAuthorize': False}
    monkeypatch.setattr(service, '_identity', lambda: (terms[1]['payer'], terms[0]))
    monkeypatch.setattr(service, 'status', lambda: {'channels': [entry]})
    monkeypatch.setattr(service, '_deposit_terms', lambda *_, **kwargs: ({'amount': '0'}, terms[1], terms[2]['channelId']))
    monkeypatch.setattr(service, 'channel_chain_state', lambda *_: {'balance': '5000000', 'totalClaimed': '5000000', 'withdrawRequestedAt': 0})
    prepared = service.prepare_deposit(funding_mode=None, top_up=True)
    assert prepared['state'] == 'approval_required'
    assert prepared['approvalRequest']['arguments']['message']['value'] == 5000000


def test_emergency_withdrawal_is_read_only_and_works_with_batch_disabled(storage, terms, monkeypatch):
    from src.config import app_config
    from src.custody.batch import validate_withdrawal
    from src.services import batch_payment_service as service
    storage.reconcile(*terms)
    monkeypatch.setattr(app_config, 'X402_BATCH_ENABLED', False)
    monkeypatch.setattr(service, 'get_payer_wallet', lambda: terms[1]['payer'])
    monkeypatch.setattr(service, 'get_network', lambda: terms[0])
    monkeypatch.setattr(service, 'request', lambda *_: pytest.fail('Emergency withdrawal must not need MangroveAI'))
    chain = {'balance': '5000000', 'totalClaimed': '300000', 'withdrawRequestedAt': 0, 'observedTimestamp': 1000000}
    monkeypatch.setattr(service, 'channel_chain_state', lambda *_: chain)
    monkeypatch.setattr(service, 'configured_urls', lambda: {terms[0]: 'http://localhost'})
    calls = []
    class RPC:
        def __init__(self, _url): pass
        def __call__(self, method, args):
            calls.append(method)
            return {'eth_chainId': hex(84532), 'eth_estimateGas': hex(100000),
                    'eth_getTransactionCount': '0x7', 'eth_gasPrice': '0x3e8'}[method]
        def close(self): pass
    monkeypatch.setattr(service, 'ReadOnlyRPC', RPC)
    prepared = service.prepare_withdrawal(terms[2]['channelId'], 'initiate')
    args = prepared['approvalRequest']['arguments']
    assert args['amount'] == 4700000
    validate_withdrawal(**args)
    assert not any('send' in method.lower() for method in calls)
    with pytest.raises(ChannelUnavailable, match='delay'):
        service.prepare_withdrawal(terms[2]['channelId'], 'finalize')
    chain['withdrawRequestedAt'] = 900000
    finalized = service.prepare_withdrawal(terms[2]['channelId'], 'finalize')
    validate_withdrawal(**finalized['approvalRequest']['arguments'])


def test_refund_retries_identical_operation_until_finalized(storage, terms, monkeypatch):
    from src.services import batch_payment_service as service
    storage.reconcile(*terms)
    monkeypatch.setattr(service, '_identity', lambda: (terms[1]['payer'], terms[0]))
    entry = {**terms[2], 'channelConfig': terms[1], 'availableAmount': '4670000', 'canAuthorize': True}
    monkeypatch.setattr(service, 'status', lambda: {'channels': [entry]})
    monkeypatch.setattr(service, '_deposit_terms', lambda *_, **kwargs: ({'amount': '0'}, terms[1], terms[2]['channelId']))
    prepared = service.prepare_refund(terms[2]['channelId'])
    with pytest.raises(ChannelUnavailable, match='refund'):
        storage.acquire(terms[2]['channelId'], 'another', '0')
    monkeypatch.setattr(service.wallet_manager, 'sign_batch_payment', lambda **_: b'\x44' * 65)
    sent = []
    def request(method, path, headers):
        assert method == 'POST' and path == 'channel-refund'
        sent.append(headers)
        if len(sent) == 1:
            return 202, {'state': 'awaiting_collection'}
        if len(sent) == 2:
            return 202, {'state': 'confirming'}
        return 200, {'state': 'complete', 'transaction': '0x' + 'ab' * 32}
    monkeypatch.setattr(service, 'request', request)
    monkeypatch.setattr(service, 'confirm_refund_transaction', lambda transaction, *_: transaction)
    assert service.submit_refund(prepared['refundId'])['state'] == 'pending'
    sqlite.reset_connection()
    assert service.prepare_refund(terms[2]['channelId'])['refundId'] == prepared['refundId']
    assert service.submit_refund(prepared['refundId'])['state'] == 'pending'
    assert service.submit_refund(prepared['refundId'])['state'] == 'confirmed'
    assert sent[0] == sent[1] == sent[2]
    assert storage.get(terms[2]['channelId']) is not None


@pytest.mark.parametrize('fault', ['none', 'recipient', 'token', 'amount', 'not_final', 'reorg'])
def test_refund_requires_exact_finalized_transfer(storage, terms, monkeypatch, fault):
    from eth_abi import encode
    from eth_utils import keccak
    from src.services import batch_payment_service as service
    from x402.mechanisms.evm.batch_settlement.constants import BATCH_SETTLEMENT_ADDRESS
    tx, block_hash = '0x' + 'ab' * 32, '0x' + 'cd' * 32
    def topic(address): return '0x' + address[2:].lower().rjust(64, '0')
    refund = {'address': BATCH_SETTLEMENT_ADDRESS, 'transactionHash': tx,
              'topics': ['0x' + keccak(text='Refunded(bytes32,address,uint128)').hex(), terms[2]['channelId'], topic(terms[1]['receiver'])],
              'data': '0x' + encode(['uint128'], [12345]).hex()}
    transfer = {'address': terms[1]['token'], 'transactionHash': tx,
                'topics': ['0x' + keccak(text='Transfer(address,address,uint256)').hex(), topic(BATCH_SETTLEMENT_ADDRESS), topic(terms[1]['payer'])],
                'data': '0x' + encode(['uint256'], [12345]).hex()}
    if fault == 'recipient':
        transfer['topics'][2] = topic(terms[1]['receiver'])
    if fault == 'token':
        transfer['address'] = terms[1]['receiver']
    if fault == 'amount':
        transfer['data'] = '0x' + encode(['uint256'], [12344]).hex()
    receipt = {'transactionHash': tx, 'status': '0x1', 'blockHash': block_hash, 'blockNumber': '0x10', 'logs': [refund, transfer]}
    class RPC:
        def __init__(self, _url): pass
        def __call__(self, method, args):
            if method == 'eth_chainId':
                return hex(84532)
            if method == 'eth_getTransactionReceipt':
                return receipt
            return {'number': '0xf' if fault == 'not_final' else '0x10',
                    'hash': '0x' + 'ee' * 32 if fault == 'reorg' else block_hash}
        def close(self): pass
    monkeypatch.setattr(service, 'ReadOnlyRPC', RPC)
    monkeypatch.setattr(service, 'configured_urls', lambda: {terms[0]: 'http://localhost'})
    record = {'arguments': {'channel_config': terms[1]}, 'amount': '12345'}
    if fault == 'none':
        assert service.confirm_refund_transaction(tx, record, terms[2]['channelId'], terms[0]) == tx
    else:
        with pytest.raises(ChannelUnavailable):
            service.confirm_refund_transaction(tx, record, terms[2]['channelId'], terms[0])


def test_expire_deposit_requires_finalized_expiry_and_unused_nonce(storage, terms, monkeypatch):
    import time

    from eth_abi import encode
    from src.services import batch_payment_service as service
    monkeypatch.setattr(service, '_identity', lambda: (terms[1]['payer'], terms[0]))
    monkeypatch.setattr(service, 'get_payer_wallet', lambda: terms[1]['payer'])
    monkeypatch.setattr(service, 'get_network', lambda: terms[0])
    monkeypatch.setattr(service, 'status', lambda: {'channels': []})
    monkeypatch.setattr(service, '_deposit_terms', lambda *_, **kwargs: ({'amount': '0'}, terms[1], terms[2]['channelId']))
    monkeypatch.setattr(service, 'channel_chain_state', lambda *_: {'balance': '0', 'totalClaimed': '0', 'withdrawRequestedAt': 0})
    prepared = service.prepare_deposit(funding_mode=None)
    proof = {'timestamp': int(time.time()), 'consumed': False}
    class RPC:
        def __init__(self, _url): pass
        def __call__(self, method, args):
            if method == 'eth_chainId':
                return hex(84532)
            if method == 'eth_getBlockByNumber':
                return {'timestamp': hex(proof['timestamp']), 'hash': '0x' + 'ab' * 32}
            assert method == 'eth_call' and args[1]['requireCanonical'] is True
            return '0x' + encode(['bool'], [proof['consumed']]).hex()
        def close(self): pass
    monkeypatch.setattr(service, 'ReadOnlyRPC', RPC)
    monkeypatch.setattr(service, 'configured_urls', lambda: {terms[0]: 'http://localhost'})
    with pytest.raises(ChannelUnavailable, match='not expired'):
        service.expire_deposit(prepared['depositId'])
    proof.update(timestamp=int(time.time()) + 1000, consumed=True)
    with pytest.raises(ChannelUnavailable, match='consumed'):
        service.expire_deposit(prepared['depositId'])
    proof['consumed'] = False
    assert service.expire_deposit(prepared['depositId'])['state'] == 'expired'
    assert service.submit_deposit(prepared['depositId'])['state'] == 'expired'
    storage.acquire(terms[2]['channelId'], 'another', '0')


def test_reservation_callback_crash_rolls_back_channel_and_budget(storage, terms):
    storage.reconcile(*terms)
    operation, _ = payment_operations.begin('atomic-crash')
    def crash(conn, _reservation):
        storage.acquire_in_transaction(conn, terms[2]['channelId'], operation['id'], '1000')
        raise RuntimeError('Synthetic crash before signing-request persistence')
    with pytest.raises(RuntimeError, match='Synthetic crash'):
        spend_service.reserve(value=1000, wallet_address=terms[1]['payer'], operation_id=operation['id'], on_reserved=crash)
    with spend_service._budget_transaction() as conn:
        assert conn.execute('SELECT count(*) FROM x402_payments').fetchone()[0] == 0
        assert conn.execute('SELECT pending_operation FROM x402_batch_channels').fetchone()[0] is None


@pytest.mark.parametrize('fault', ['none', 'nonce', 'amount', 'not_final'])
def test_deposit_receipt_must_prove_exact_nonce_and_deposit(storage, terms, monkeypatch, fault):
    from eth_abi import encode
    from eth_utils import keccak
    from src.services import batch_payment_service as service
    from x402.mechanisms.evm.batch_settlement.constants import BATCH_SETTLEMENT_ADDRESS
    tx, block_hash, nonce = '0x' + 'ab' * 32, '0x' + 'cd' * 32, '0x' + 'ef' * 32
    authorizer = '0x' + terms[1]['payer'][2:].lower().rjust(64, '0')
    authorization = {'address': terms[1]['token'], 'transactionHash': tx,
                     'topics': ['0x' + keccak(text='AuthorizationUsed(address,bytes32)').hex(), authorizer,
                                nonce if fault != 'nonce' else '0x' + '00' * 32], 'data': '0x'}
    deposit = {'address': BATCH_SETTLEMENT_ADDRESS, 'transactionHash': tx,
               'topics': ['0x' + keccak(text='Deposited(bytes32,address,uint128,uint128)').hex(), terms[2]['channelId'], authorizer],
               'data': '0x' + encode(['uint128', 'uint128'], [5000000 if fault != 'amount' else 1, 5000000]).hex()}
    receipt = {'transactionHash': tx, 'status': '0x1', 'blockHash': block_hash, 'blockNumber': '0x10', 'logs': [authorization, deposit]}
    class RPC:
        def __init__(self, _url): pass
        def __call__(self, method, args):
            if method == 'eth_chainId':
                return hex(84532)
            if method == 'eth_getTransactionReceipt':
                return receipt
            return {'number': '0xf' if fault == 'not_final' else '0x10', 'hash': block_hash}
        def close(self): pass
    monkeypatch.setattr(service, 'ReadOnlyRPC', RPC)
    monkeypatch.setattr(service, 'configured_urls', lambda: {terms[0]: 'http://localhost'})
    args = {'domain': {'chainId': 84532, 'verifyingContract': terms[1]['token']},
            'wallet_address': terms[1]['payer'], 'message': {'nonce': nonce, 'value': 5000000}}
    if fault == 'none':
        assert service.confirm_deposit_transaction(tx, args, terms[2]['channelId'], terms[0]) == tx
    else:
        with pytest.raises(ChannelUnavailable):
            service.confirm_deposit_transaction(tx, args, terms[2]['channelId'], terms[0])


@pytest.mark.parametrize('value', ['4.99', 'NaN', '5.1234567', 20, 20.5, True])
def test_deposit_api_rejects_invalid_amount(value):
    from pydantic import ValidationError
    from src.api.routes.x402_channels import PrepareDeposit
    with pytest.raises(ValidationError):
        PrepareDeposit(amount_usdc=value)


@pytest.mark.parametrize('mismatch', [False, True])
def test_deposit_review_status_binds_exact_persisted_request(storage, terms, monkeypatch, mismatch):
    from src.custody import client
    from src.custody.policy import digest
    from src.services import batch_payment_service as service
    monkeypatch.setattr(service, '_identity', lambda: (terms[1]['payer'], terms[0]))
    monkeypatch.setattr(service, 'status', lambda: {'channels': []})
    monkeypatch.setattr(service, '_deposit_terms', lambda *_, **kwargs: ({'amount': '0'}, terms[1], terms[2]['channelId']))
    monkeypatch.setattr(service, 'channel_chain_state', lambda *_: {'balance': '0', 'totalClaimed': '0', 'withdrawRequestedAt': 0})
    prepared = service.prepare_deposit(funding_mode=None, amount_usdc='5')
    sqlite.reset_connection()
    def review(method, arguments):
        assert method == 'escrow_review_status'
        assert arguments == {'identifier': prepared['depositId']}
        return {'revision': 'changed' if mismatch else digest(prepared['approvalRequest']), 'state': 'approved'}
    monkeypatch.setattr(client, 'call', review)
    if mismatch:
        with pytest.raises(ChannelUnavailable, match='exact prepared request'):
            service.deposit_approval_status(prepared['depositId'])
    else:
        assert service.deposit_approval_status(prepared['depositId']) == {'depositId': prepared['depositId'], 'state': 'approved', 'signing_started': None}
    with pytest.raises(ChannelUnavailable, match='not found'):
        service.deposit_approval_status('missing')


@pytest.mark.parametrize('available', [True, False])
def test_confirmed_deposit_recovers_original_receipt_without_resubmission(storage, terms, monkeypatch, available):
    from src.services import batch_payment_service as service
    monkeypatch.setattr(service, '_identity', lambda: (terms[1]['payer'], terms[0]))
    monkeypatch.setattr(service, 'status', lambda: {'channels': []})
    monkeypatch.setattr(service, '_deposit_terms', lambda *_, **kwargs: ({'amount': '0'}, terms[1], terms[2]['channelId']))
    monkeypatch.setattr(service, 'channel_chain_state', lambda *_: {'balance': '0', 'totalClaimed': '0', 'withdrawRequestedAt': 0})
    prepared = service.prepare_deposit(funding_mode=None)
    identifier = prepared['depositId']
    with spend_service._budget_transaction() as conn:
        conn.execute("UPDATE x402_batch_deposits SET state='confirmed' WHERE id=?", (identifier,))
    transaction = '0x' + 'ab' * 32
    calls = []
    def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        assert method == 'GET' and path == 'operation-status'
        assert kwargs['params'] == {'operation_id': identifier}
        return (200, {'state': 'complete', 'receipt': {'transaction': transaction}}) if available else (503, {})
    monkeypatch.setattr(service, 'request', request)
    verified = []
    def confirm(tx, *_):
        verified.append(tx)
        return tx
    monkeypatch.setattr(service, 'confirm_deposit_transaction', confirm)
    monkeypatch.setattr(service.wallet_manager, 'sign_batch_payment', lambda **_: pytest.fail('Confirmed operation must never sign again'))
    if available:
        result = service.submit_deposit(identifier)
        assert result == {'depositId': identifier, 'state': 'confirmed', 'transaction': transaction}
        assert verified == [transaction]
    else:
        with pytest.raises(ChannelUnavailable, match='original operation'):
            service.submit_deposit(identifier)
        assert not verified
    assert len(calls) == 1
    with spend_service._budget_transaction() as conn:
        assert conn.execute('SELECT state FROM x402_batch_deposits WHERE id=?', (identifier,)).fetchone()[0] == 'confirmed'


@pytest.mark.parametrize('prepare_first', [False, True])
def test_native_refund_cancel_fences_late_prepare_preserving_original_rows(storage, terms, monkeypatch, prepare_first):
    import uuid
    from src.services import batch_payment_service as service
    storage.reconcile(*terms)
    monkeypatch.setattr(service, '_identity', lambda: (terms[1]['payer'], terms[0]))
    entry = {**terms[2], 'channelConfig': terms[1], 'availableAmount': '4670000', 'canAuthorize': True}
    monkeypatch.setattr(service, 'status', lambda: {'channels': [entry]})
    monkeypatch.setattr(service, '_deposit_terms', lambda *_, **kwargs: ({'amount': '0'}, terms[1], terms[2]['channelId']))
    identifier = str(uuid.uuid4())
    if prepare_first:
        assert service.prepare_refund(terms[2]['channelId'], requested_refund_id=identifier)['refundId'] == identifier
    assert service.cancel_native_refund(identifier, terms[2]['channelId'])['state'] == 'cancelled'
    assert service.cancel_native_refund(identifier, terms[2]['channelId'])['state'] == 'cancelled'
    with pytest.raises(ChannelUnavailable, match='cancelled'):
        service.prepare_refund(terms[2]['channelId'], requested_refund_id=identifier)
    if prepare_first:
        with spend_service._budget_transaction() as conn:
            row = conn.execute('SELECT state,payload,request FROM x402_batch_refunds WHERE id=?', (identifier,)).fetchone()
            assert row['state'] == 'cancelled' and row['payload'] is None and row['request']
        with pytest.raises(ChannelUnavailable, match='cancelled'):
            service.submit_refund(identifier)
    replacement = str(uuid.uuid4())
    assert service.prepare_refund(terms[2]['channelId'], requested_refund_id=replacement)['refundId'] == replacement


def test_native_refund_cannot_cancel_after_local_signing_admission(storage, terms, monkeypatch):
    import uuid
    from src.services import batch_payment_service as service
    storage.reconcile(*terms)
    monkeypatch.setattr(service, '_identity', lambda: (terms[1]['payer'], terms[0]))
    entry = {**terms[2], 'channelConfig': terms[1], 'availableAmount': '4670000', 'canAuthorize': True}
    monkeypatch.setattr(service, 'status', lambda: {'channels': [entry]})
    monkeypatch.setattr(service, '_deposit_terms', lambda *_, **kwargs: ({'amount': '0'}, terms[1], terms[2]['channelId']))
    identifier = str(uuid.uuid4())
    service.prepare_refund(terms[2]['channelId'], requested_refund_id=identifier)
    def sign(**_):
        assert service.cancel_native_refund(identifier, terms[2]['channelId'])['state'] == 'review'
        raise ValueError('Synthetic interrupted signature')
    monkeypatch.setattr(service.wallet_manager, 'sign_batch_payment', sign)
    with pytest.raises(ValueError, match='interrupted'):
        service.submit_refund(identifier)
    assert service.cancel_native_refund(identifier, terms[2]['channelId'])['state'] == 'review'


def test_native_cancellation_between_read_and_insert_fences_late_worker(storage, terms, monkeypatch):
    import uuid
    from src.services import batch_payment_service as service
    storage.reconcile(*terms)
    monkeypatch.setattr(service, '_identity', lambda: (terms[1]['payer'], terms[0]))
    entry = {**terms[2], 'channelConfig': terms[1], 'availableAmount': '4670000', 'canAuthorize': True}
    monkeypatch.setattr(service, 'status', lambda: {'channels': [entry]})
    identifier = str(uuid.uuid4())
    def quote(*_, **kwargs):
        service.cancel_native_refund(identifier, terms[2]['channelId'])
        return {'amount': '0'}, terms[1], terms[2]['channelId']
    monkeypatch.setattr(service, '_deposit_terms', quote)
    with pytest.raises(ChannelUnavailable, match='cancelled'):
        service.prepare_refund(terms[2]['channelId'], requested_refund_id=identifier)
    with spend_service._budget_transaction() as conn:
        assert conn.execute('SELECT 1 FROM x402_batch_refunds WHERE id=?', (identifier,)).fetchone() is None
        assert conn.execute('SELECT 1 FROM x402_native_refund_cancellations WHERE id=?', (identifier,)).fetchone()


@pytest.mark.parametrize('path', ['recover', 'replay', 'retire'])
@pytest.mark.parametrize('status', [200, 503])
@pytest.mark.parametrize('failure', ['html', 'nonobject', 'oversized', 'deadline'])
@pytest.mark.parametrize('prior_diagnostic', [False, True])
def test_recovery_transport_unreadable_response_retains_status_and_holds(
        storage, terms, monkeypatch, path, status, failure, prior_diagnostic):
    import base64
    import httpx
    from types import SimpleNamespace
    from src.services import batch_payer, batch_payment_service, wallet_manager
    from src.shared.errors import X402PaymentUncertain

    key = storage.reconcile(*terms)
    operation, _ = payment_operations.begin('unreadable-recovery')
    oid = operation['id']
    storage.acquire(key, oid, '5000')
    rid = spend_service.reserve(value=5000, wallet_address=terms[1]['payer'], operation_id=oid)
    prepared = payment_operations.seal({'funding': False})
    with spend_service._budget_transaction() as conn:
        conn.execute('INSERT INTO x402_batch_authorizations(operation_id,channel_id,reservation_id,base_cumulative,'
                     'requested_amount,signed_ceiling,prepared,state,updated_at) VALUES(?,?,?,?,?,?,?,?,?)',
                     (oid, key, rid, '330000', '5000', '335000', prepared, 'pending', spend_service._now()))
    proof = {'payload': {'type': 'voucher', 'voucher': {'channelId': key}}}
    payment_operations.save_headers(oid, {'headers': {'PAYMENT-SIGNATURE': base64.b64encode(json.dumps(proof).encode()).decode()}})
    if prior_diagnostic:
        payment_operations.record_uncertainty(X402PaymentUncertain(operation_id=oid, upstream_status=500,
            upstream_error='batch_admission_paused'))
    with spend_service._budget_transaction() as conn:
        original = dict(conn.execute('SELECT * FROM x402_operations WHERE id=?', (oid,)).fetchone())
        channel = dict(conn.execute('SELECT * FROM x402_batch_channels WHERE channel_id=?', (key,)).fetchone())

    calls = []
    def handler(request):
        calls.append(request)
        if path == 'retire':
            assert request.method == 'POST' and request.url.path.endswith('/operation-retire')
            assert json.loads(request.content)['operation_id'] == oid
        else:
            assert request.method == 'GET' and request.url.path.endswith('/operation-status')
            assert request.url.params['operation_id'] == oid
        assert request.headers['X-Payment-Recovery-Token']
        content = {'html': b'<html>SYNTHETIC_SECRET</html>', 'nonobject': b'["SYNTHETIC_SECRET"]',
                   'oversized': b'x' * 1_048_577, 'deadline': b'{}'}[failure]
        return httpx.Response(status, content=content)
    original_client = httpx.Client
    monkeypatch.setattr(httpx, 'Client', lambda **kwargs: original_client(transport=httpx.MockTransport(handler), **kwargs))
    monkeypatch.setattr(batch_payment_service, '_endpoint', lambda name: 'https://payments.test/' + name)
    monkeypatch.setattr(batch_payment_service, 'build_siwx_header', lambda _: 'synthetic-identity')
    monkeypatch.setattr(wallet_manager, 'sign_batch_payment', lambda **kwargs: pytest.fail('Recovery signed again'))
    for _ in range(2):
        if failure == 'deadline':
            times = iter([0, 16])
            monkeypatch.setattr(batch_payment_service, 'time', SimpleNamespace(monotonic=lambda: next(times)))
        with pytest.raises(ChannelUnavailable) as caught:
            if path == 'recover':
                batch_payer.recover_channel_operation(key, operation_id=oid)
            elif path == 'retire':
                batch_payer.retire_missing_channel_operation(key, oid, payment_operations.identity_headers(oid))
            else:
                batch_payer.funded_replay_ready(oid)
        assert 'SYNTHETIC_SECRET' not in str(caught.value.to_dict())
        sqlite.reset_connection()
        row = payment_operations.pending_status()[0]
        assert row['id'] == oid
        assert row['diagnostics']['upstream_status'] == status
        assert row['diagnostics']['upstream_error_status'] == 'unreadable'
        assert row['diagnostics']['upstream_reason_status'] == 'unreadable'
        assert row['diagnostics']['upstream_error'] is None
        assert row['diagnostics']['upstream_reason'] is None
        assert row['channel_blocked'] is True
        assert row['charged_micro_usd'] == 0
        assert row['uncertain_reserved_micro_usd'] == 5000
        with spend_service._budget_transaction() as conn:
            assert dict(conn.execute('SELECT * FROM x402_operations WHERE id=?', (oid,)).fetchone()) == original
            assert dict(conn.execute('SELECT * FROM x402_batch_channels WHERE channel_id=?', (key,)).fetchone()) == channel
            assert conn.execute('SELECT state FROM x402_payments WHERE id=?', (rid,)).fetchone()[0] == 'authorized'
            assert conn.execute('SELECT count(*) FROM x402_batch_authorizations').fetchone()[0] == 1
            assert conn.execute('SELECT count(*) FROM x402_batch_deposits').fetchone()[0] == 0
            assert 'SYNTHETIC_SECRET' not in conn.execute('SELECT metadata FROM x402_operation_diagnostics').fetchone()[0]
    assert len(calls) == 2
