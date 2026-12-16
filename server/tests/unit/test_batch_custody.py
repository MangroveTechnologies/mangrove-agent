"""Real EIP-712 crypto and durable custody accounting; synthetic unfunded keys."""
import copy
import time

import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data
from src.custody.batch import validate
from src.custody.policy import Policy, digest
from x402.mechanisms.evm.batch_settlement.constants import (
    ERC3009_DEPOSIT_COLLECTOR_ADDRESS,
    RECEIVE_AUTHORIZATION_TYPES,
    VOUCHER_TYPES,
)
from x402.mechanisms.evm.batch_settlement.encoding import build_erc3009_deposit_nonce
from x402.mechanisms.evm.batch_settlement.types import ChannelConfig
from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id, get_batch_settlement_eip712_domain


@pytest.fixture
def channel():
    account = Account.create()
    config = dict(payer=account.address, payerAuthorizer=account.address,
                  receiver='0x' + '22' * 20, receiverAuthorizer='0x' + '33' * 20,
                  token='0x036CbD53842c5426634e7929541eC2318f3dCF7e',
                  withdrawDelay=86400, salt='0x' + '00' * 32)
    return account, config


def voucher(channel, amount=1000):
    account, config = channel
    return dict(domain=get_batch_settlement_eip712_domain(84532), types=VOUCHER_TYPES,
                primary_type='Voucher', message={
                    'channelId': compute_channel_id(ChannelConfig.from_dict(config), 84532),
                    'maxClaimableAmount': amount}, wallet_address=account.address,
                channel_config=config, deposit_salt=None)


def deposit(channel):
    account, config = channel
    result = voucher(channel)
    salt = '0x' + '44' * 32
    nonce = build_erc3009_deposit_nonce(result['message']['channelId'], salt)
    result.update(primary_type='ReceiveWithAuthorization', types=RECEIVE_AUTHORIZATION_TYPES,
                  domain={'name': 'USDC', 'version': '2', 'chainId': 84532, 'verifyingContract': config['token']},
                  deposit_salt=salt, message={'from': account.address, 'to': ERC3009_DEPOSIT_COLLECTOR_ADDRESS,
                  'value': 5_000_000, 'validAfter': 0, 'validBefore': int(time.time()) + 300, 'nonce': nonce})
    return result


def policy(channel, path):
    account, config = channel
    return Policy({'x402_batch': {
        'wallet_address': account.address, 'chain_id': 84532, 'receiver': config['receiver'],
        'receiver_authorizer': config['receiverAuthorizer'], 'withdraw_delay_seconds': 86400,
        'max_payment_micro_usd': 1000, 'max_channel_micro_usd': 5000, 'lifetime_micro_usd': 3000,
        'max_deposit_micro_usd': 5_000_000, 'lifetime_deposit_micro_usd': 10_000_000,
    }}, path)


def signed(account, args):
    value = account.sign_typed_data(domain_data=args['domain'], message_types=args['types'], message_data=args['message'])
    return '0x' + value.signature.hex()


def test_official_voucher_recovers_expected_signer(channel):
    args = voucher(channel)
    validate(**args)
    result = signed(channel[0], args)
    encoded = encode_typed_data(domain_data=args['domain'], message_types=args['types'], message_data=args['message'])
    assert Account.recover_message(encoded, signature=result) == channel[0].address


@pytest.mark.parametrize('field,value', [
    ('receiver', '0x' + '55' * 20), ('payerAuthorizer', '0x' + '66' * 20),
    ('token', '0x' + '77' * 20), ('withdrawDelay', True), ('salt', 'invalid'),
])
def test_channel_tampering_is_rejected(channel, field, value):
    args = voucher(channel)
    args['channel_config'] = {**args['channel_config'], field: value}
    with pytest.raises(ValueError):
        validate(**args)


@pytest.mark.parametrize('mutation', ['domain', 'types', 'amount', 'chain', 'extra'])
def test_voucher_typed_data_is_exact(channel, mutation):
    args = copy.deepcopy(voucher(channel))
    if mutation == 'domain':
        args['domain']['verifyingContract'] = '0x' + '88' * 20
    elif mutation == 'types':
        args['types']['Voucher'][1]['type'] = 'uint256'
    elif mutation == 'amount':
        args['message']['maxClaimableAmount'] = True
    elif mutation == 'chain':
        args['domain']['chainId'] = 1
    else:
        args['message']['extra'] = 'tampered'
    with pytest.raises(ValueError):
        validate(**args)


def test_cumulative_vouchers_count_only_high_water_across_restart(channel, tmp_path):
    p = policy(channel, tmp_path)
    for amount in (1000, 2000):
        args = voucher(channel, amount)
        result = p.sign('sign_batch_payment', args, lambda: signed(channel[0], args))
        assert p.sign('sign_batch_payment', args, lambda: pytest.fail('Exact retry signed twice')) == result
    assert p.db.execute("SELECT amount FROM usage WHERE scope='x402'").fetchone()[0] == '2000'
    p.db.close()
    p = policy(channel, tmp_path)
    args = voucher(channel, 3000)
    p.sign('sign_batch_payment', args, lambda: signed(channel[0], args))
    with pytest.raises(ValueError, match='budget exhausted'):
        args = voucher(channel, 4000)
        p.sign('sign_batch_payment', args, lambda: pytest.fail('Exceeded budget'))


def test_voucher_jump_and_unknown_receiver_refused(channel, tmp_path):
    p = policy(channel, tmp_path)
    with pytest.raises(ValueError):
        p.sign('sign_batch_payment', voucher(channel, 2000), lambda: pytest.fail('Signed excessive increment'))
    account, config = channel
    config = {**config, 'receiver': '0x' + '99' * 20}
    with pytest.raises(ValueError, match='independently authorized'):
        p.sign('sign_batch_payment', voucher((account, config)), lambda: pytest.fail('Signed wrong receiver'))


def test_deposit_needs_human_approval_and_does_not_count_as_tool_spend(channel, tmp_path):
    p = policy(channel, tmp_path)
    # Funding now allocates inside the total allowance, independently of exact approval.
    p._base_settings['x402_batch']['lifetime_micro_usd'] = 10_000_000
    args = deposit(channel)
    validate(**args)
    with pytest.raises(ValueError, match='human approval'):
        p.sign('sign_batch_payment', args, lambda: pytest.fail('Unapproved deposit'))
    request = {'operation': 'sign_batch_payment', 'arguments': args}
    p.db.execute('INSERT INTO approvals VALUES (?,?)', (digest(request), int(time.time())))
    p.db.commit()
    result = p.sign('sign_batch_payment', args, lambda: signed(channel[0], args))
    assert p.sign('sign_batch_payment', args, lambda: pytest.fail('Deposit signed twice')) == result
    assert p.db.execute("SELECT amount FROM usage WHERE scope='x402_deposits'").fetchone()[0] == '5000000'
    assert p.db.execute("SELECT amount FROM usage WHERE scope='x402'").fetchone() is None
    assert p.db.execute('SELECT count(*) FROM approvals').fetchone()[0] == 0


def test_deposit_must_be_bound_to_the_channel_and_collector(channel):
    for field, value in [('to', '0x' + '88' * 20), ('nonce', '0x' + 'ff' * 32),
                         ('validBefore', int(time.time()) + 3600)]:
        args = deposit(channel)
        args['message'][field] = value
        with pytest.raises(ValueError):
            validate(**args)


def test_lower_ceiling_after_failed_tool_does_not_erase_prior_authority(channel, tmp_path):
    p = policy(channel, tmp_path)
    for amount in (1000, 500):
        args = voucher(channel, amount)
        p.sign('sign_batch_payment', args, lambda: signed(channel[0], args))
    assert p.db.execute("SELECT amount FROM usage WHERE scope='x402'").fetchone()[0] == '1000'


def test_withdrawal_requires_exact_human_approval_and_fixed_recipient(channel, tmp_path):
    from src.custody.batch import validate_withdrawal, withdrawal_data
    from x402.mechanisms.evm.batch_settlement.constants import BATCH_SETTLEMENT_ADDRESS
    account, config = channel
    tx = {'chainId': 84532, 'nonce': 1, 'gas': 100000, 'gasPrice': 1000, 'to': BATCH_SETTLEMENT_ADDRESS,
          'value': 0, 'data': withdrawal_data(config, 'initiate', 5000000)}
    args = dict(unsigned_tx=tx, wallet_address=account.address, channel_config=config, action='initiate', amount=5000000)
    p = policy(channel, tmp_path)
    p.settings['x402_batch'].update(max_withdraw_gas=200000, max_withdraw_gas_price=2000,
                                  max_withdraw_fee_wei=200000000, lifetime_withdraw_fee_wei=400000000)
    with pytest.raises(ValueError, match='exact, recent human approval'):
        p.sign('sign_batch_withdrawal', args, lambda: pytest.fail('Signed without human approval'))
    p.db.execute('INSERT INTO approvals(digest,created_at) VALUES(?,?)',
                 (digest({'operation': 'sign_batch_withdrawal', 'arguments': args}), int(time.time())))
    p.db.commit()
    result = p.sign('sign_batch_withdrawal', args, lambda: '0x' + account.sign_transaction(tx).raw_transaction.hex())
    assert Account.recover_transaction(result) == account.address
    assert p.db.execute('SELECT count(*) FROM approvals').fetchone()[0] == 0
    changed = copy.deepcopy(args)
    changed['unsigned_tx']['to'] = config['receiver']
    with pytest.raises(ValueError, match='differs'):
        validate_withdrawal(**changed)
    changed = copy.deepcopy(args)
    changed['unsigned_tx']['value'] = 1
    with pytest.raises(ValueError, match='differs'):
        validate_withdrawal(**changed)
    changed = copy.deepcopy(args)
    changed['unsigned_tx']['gasPrice'] = 3000
    with pytest.raises(ValueError, match='gas limits'):
        p.sign('sign_batch_withdrawal', changed, lambda: pytest.fail('Signed excessive gas'))
    final = {**args, 'action': 'finalize', 'amount': 0,
             'unsigned_tx': {**tx, 'data': withdrawal_data(config, 'finalize')}}
    validate_withdrawal(**final)
    with pytest.raises(ValueError, match='Unsupported'):
        withdrawal_data(config, 'arbitrary', 0)


def test_human_return_blocks_new_channel_spend_but_preserves_refund_and_other_channels(channel, tmp_path):
    from src.custody.refund_requests import RefundRequests
    p = policy(channel, tmp_path)
    args = voucher(channel, 1000)
    old = p.sign('sign_batch_payment', args, lambda: signed(channel[0], args))
    earlier = voucher(channel, 1500)
    previous_signature = p.sign('sign_batch_payment', earlier, lambda: signed(channel[0], earlier))
    queue = RefundRequests(p)
    record = dict(id='approved-return', wallet=channel[0].address.lower(), chainId=84532,
                  channel=args['message']['channelId'].lower(), state='approved', charged='1000')
    queue._save(record)
    assert p.sign('sign_batch_payment', args, lambda: pytest.fail('Refund ceiling replay signed again')) == old
    assert p.sign('sign_batch_payment', earlier, lambda: pytest.fail('Previously signed request was re-signed')) == previous_signature
    increased = voucher(channel, 1600)
    with pytest.raises(ValueError, match='original return'):
        p.sign('sign_batch_payment', increased, lambda: pytest.fail('Increased authority signed during return'))
    with pytest.raises(ValueError, match='original return'):
        p.sign('sign_batch_payment', deposit(channel), lambda: pytest.fail('Deposit signed during return'))
    other = (channel[0], {**channel[1], 'salt': '0x'+'77'*32})
    different = voucher(other, 1000)
    assert p.sign('sign_batch_payment', different, lambda: signed(other[0], different))
    assert p.db.execute("SELECT amount FROM usage WHERE scope='x402'").fetchone()[0] == '2500'
