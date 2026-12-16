"""Narrow validation for official x402 escrow deposits and cumulative vouchers.

This module never signs or trusts a server-selected contract. Policy lives under
the independent custody administrator, not in the agent's writable settings.
"""
from __future__ import annotations

import re
import time

from eth_abi import encode
from eth_utils import keccak, to_checksum_address
from x402.mechanisms.evm.batch_settlement.constants import (
    BATCH_SETTLEMENT_ADDRESS,
    ERC3009_DEPOSIT_COLLECTOR_ADDRESS,
    MAX_WITHDRAW_DELAY,
    MIN_WITHDRAW_DELAY,
    RECEIVE_AUTHORIZATION_TYPES,
    VOUCHER_TYPES,
)
from x402.mechanisms.evm.batch_settlement.encoding import build_erc3009_deposit_nonce
from x402.mechanisms.evm.batch_settlement.types import ChannelConfig
from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id, get_batch_settlement_eip712_domain


def address(value):
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{40}", value) or int(value, 16) == 0:
        raise ValueError("Invalid batch payment address")
    return to_checksum_address(value)


def bytes32(value):
    if isinstance(value, bytes):
        value = "0x" + value.hex()
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", value):
        raise ValueError("Invalid batch payment bytes32")
    return value.lower()


def quantity(value, *, maximum=2**128 - 1):
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError("Invalid batch payment quantity")
    return value


def validate(*, domain, types, primary_type, message, wallet_address, channel_config, deposit_salt=None):
    """Validate exactly what will be signed and return normalized immutable terms."""
    from src.custody.usdc import canonical_usdc_addresses

    wallet = address(wallet_address)
    chain = domain.get("chainId")
    if type(chain) is not int or chain not in canonical_usdc_addresses():
        raise ValueError("Unsupported batch payment chain")
    fields = {"payer", "payerAuthorizer", "receiver", "receiverAuthorizer", "token", "withdrawDelay", "salt"}
    if not isinstance(channel_config, dict) or set(channel_config) != fields:
        raise ValueError("Invalid batch channel config")
    normalized = {key: address(channel_config[key]) for key in fields - {"withdrawDelay", "salt"}}
    delay = quantity(channel_config["withdrawDelay"])
    if not MIN_WITHDRAW_DELAY <= delay <= MAX_WITHDRAW_DELAY:
        raise ValueError("Invalid batch withdrawal delay")
    normalized.update(withdrawDelay=delay, salt=bytes32(channel_config["salt"]))
    if (normalized["payer"] != wallet or normalized["payerAuthorizer"] != wallet
            or normalized["token"].lower() != canonical_usdc_addresses()[chain].lower()):
        raise ValueError("Batch channel wallet, authorizer or token mismatch")
    channel_id = compute_channel_id(ChannelConfig.from_dict(normalized), chain).lower()
    if primary_type == "Voucher":
        if (types != VOUCHER_TYPES or domain != get_batch_settlement_eip712_domain(chain)
                or set(message) != {"channelId", "maxClaimableAmount"} or deposit_salt is not None
                or bytes32(message["channelId"]) != channel_id):
            raise ValueError("Invalid batch voucher typed data")
        amount = quantity(message["maxClaimableAmount"])
    elif primary_type == "ReceiveWithAuthorization":
        expected_domain = {"name": "USD Coin" if chain == 8453 else "USDC", "version": "2",
                           "chainId": chain, "verifyingContract": normalized["token"]}
        if (domain != expected_domain or types != RECEIVE_AUTHORIZATION_TYPES
                or set(message) != {"from", "to", "value", "validAfter", "validBefore", "nonce"}
                or address(message["from"]) != wallet
                or address(message["to"]) != ERC3009_DEPOSIT_COLLECTOR_ADDRESS
                or bytes32(message["nonce"]) != bytes32(build_erc3009_deposit_nonce(channel_id, bytes32(deposit_salt)))):
            raise ValueError("Invalid channel-bound escrow deposit")
        now = int(time.time())
        if quantity(message["validAfter"]) > now or not now < quantity(message["validBefore"]) <= now + 600:
            raise ValueError("Escrow deposit authorization must expire within ten minutes")
        amount = quantity(message["value"])
        if amount == 0:
            raise ValueError("Escrow deposit must be positive")
    else:
        raise ValueError("Only batch vouchers and channel-bound USDC deposits are supported")
    return channel_id, normalized, amount, chain


def withdrawal_data(config, action, amount=0):
    """Canonical calldata for the two official unilateral escape operations."""
    tuple_type = '(address,address,address,address,address,uint40,bytes32)'
    values = tuple(config[k] for k in ('payer', 'payerAuthorizer', 'receiver', 'receiverAuthorizer', 'token', 'withdrawDelay'))
    values += (bytes.fromhex(bytes32(config['salt'])[2:]),)
    if action == 'initiate':
        if quantity(amount) == 0:
            raise ValueError('Withdrawal amount must be positive')
        signature, types, arguments = f'initiateWithdraw({tuple_type},uint128)', [tuple_type, 'uint128'], [values, amount]
    elif action == 'finalize' and amount == 0:
        signature, types, arguments = f'finalizeWithdraw({tuple_type})', [tuple_type], [values]
    else:
        raise ValueError('Unsupported escrow withdrawal action')
    return '0x' + keccak(text=signature)[:4].hex() + encode(types, arguments).hex()


def validate_withdrawal(*, unsigned_tx, wallet_address, channel_config, action, amount=0):
    """Only zero-value, explicit-gas transactions to the reviewed escrow contract."""
    chain = unsigned_tx.get('chainId')
    if type(chain) is not int:
        raise ValueError('Withdrawal chain must be explicit')
    channel_id = compute_channel_id(ChannelConfig.from_dict(channel_config), chain)
    _key, config, _value, _chain = validate(domain=get_batch_settlement_eip712_domain(chain), types=VOUCHER_TYPES,
        primary_type='Voucher', message={'channelId': channel_id, 'maxClaimableAmount': 0}, wallet_address=wallet_address,
        channel_config=channel_config)
    fields = {'chainId', 'nonce', 'gas', 'gasPrice', 'to', 'value', 'data'}
    if (set(unsigned_tx) != fields or address(unsigned_tx['to']) != BATCH_SETTLEMENT_ADDRESS
            or unsigned_tx['data'].lower() != withdrawal_data(config, action, amount)
            or quantity(unsigned_tx['value']) != 0):
        raise ValueError('Withdrawal transaction differs from the exact approved escrow action')
    for field in ('nonce', 'gas', 'gasPrice'):
        quantity(unsigned_tx[field], maximum=2**256 - 1)
    if not unsigned_tx['gas'] or not unsigned_tx['gasPrice']:
        raise ValueError('Withdrawal gas and fee must be positive')
    return config, chain


def validate_escrow_request(request):
    """Validate exact deposit intent and optional, separately disclosed funding price."""
    if (not isinstance(request, dict) or set(request) not in ({'operation', 'arguments'}, {'operation', 'arguments', 'funding_charge'})
            or request.get('operation') != 'sign_batch_payment' or not isinstance(request.get('arguments'), dict)
            or request['arguments'].get('primary_type') != 'ReceiveWithAuthorization'):
        raise ValueError('Expected an exact escrow deposit request')
    result = validate(**request['arguments'])
    if 'funding_charge' in request:
        fee = request['funding_charge']
        if (not isinstance(fee, dict) or set(fee) != {'amount_micro_usdc', 'cumulative_micro_usdc', 'kind'}
                or fee['kind'] != 'escrow_funding' or type(fee['amount_micro_usdc']) is not int
                or fee['amount_micro_usdc'] != 1 or quantity(fee['cumulative_micro_usdc']) < 1):
            raise ValueError('Invalid exact funding charge')
    return result


def validate_funding_charge(policy, request):
    """Bind the disclosed fee to verified cumulative billing and existing limits."""
    if 'funding_charge' not in request:
        return
    import json

    from src.custody.allocation import Allocation
    channel, config, _amount, chain = validate_escrow_request(request)
    Allocation(policy).require_accounting_baseline(config['payer'], chain, fresh=True)
    row = policy.db.execute('SELECT body FROM allowance_accounting WHERE id=1').fetchone()
    body = json.loads(row[0]) if row and row[0] else None
    if body is not None and (body['expires_at'] <= int(time.time()) or body['wallet_address'] != config['payer'].lower()
                             or body['network'] != f'eip155:{chain}'):
        raise ValueError('Fresh exact-wallet billing is required for funding charge approval')
    entry = next((c for c in body['channels'] if c['channelId'].lower() == channel), None) if body else None
    base = int(entry['chargedCumulativeAmount']) if entry else 0
    watermark = policy.db.execute('SELECT charged FROM allowance_charge_watermarks WHERE channel_id=?', (channel,)).fetchone()
    if (watermark and int(watermark[0]) > base) or (entry and int(entry['reservedAmount'])):
        raise ValueError('Recover existing channel billing before approving funding')
    fee = request['funding_charge']
    if fee['cumulative_micro_usdc'] != base + 1:
        raise ValueError('Funding voucher must authorize exactly the current billed amount plus the disclosed fee')
    rule = policy.settings.get('x402_batch', {})
    if rule.get('max_payment_micro_usd', 0) < 1:
        raise ValueError('Funding charge exceeds per-payment policy')
    args = dict(domain=get_batch_settlement_eip712_domain(chain), types=VOUCHER_TYPES, primary_type='Voucher',
                message={'channelId': channel, 'maxClaimableAmount': base + 1}, wallet_address=config['payer'], channel_config=config)
    policy._batch(args, replay=True)
