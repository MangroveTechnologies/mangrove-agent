"""Consume public golden receipts emitted by the actual MangroveAI v2 signer.

The fixture pins the backend wire fields/domain independently of custody's
test receipt builders. No sibling repository, live network, or keys required.
"""
import copy
import json
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidSignature
from eth_abi import encode
from x402.mechanisms.evm.batch_settlement.constants import VOUCHER_TYPES
from x402.mechanisms.evm.batch_settlement.utils import get_batch_settlement_eip712_domain

from src.custody import wallet_recovery
from src.custody.allocation import Allocation
from src.custody.policy import Policy
from src.custody.refusal_errors import PolicyRefused

FIXTURE = json.loads((Path(__file__).parents[1] / 'fixtures/wallet-recovery-v2.json').read_text())


@pytest.fixture
def recovered_policy(tmp_path, monkeypatch):
    body = FIXTURE['full']['body']
    cfg = body['channels'][0]['channelConfig']
    monkeypatch.setattr('src.custody.allocation.time.time', lambda: body['issued_at'])
    monkeypatch.setattr('src.custody.allocation.secrets.token_hex', lambda _: body['challenge'])
    monkeypatch.setattr('src.custody.spending_approvals.SpendingApprovals._destination',
                        lambda _: ('https://recovery.example', 'https://recovery.example/api/v1/wallet-approvals/receipts'))
    monkeypatch.setattr('src.custody.service_authority.terms', lambda _: dict(pay_to=cfg['receiver'],
        receiver_authorizer=cfg['receiverAuthorizer'], withdraw_delay_seconds=86400))
    policy = Policy(dict(approval_receipt_public_key=FIXTURE['public_key'],
        x402=dict(wallet_address=cfg['payer'], chain_id=8453, payees=[cfg['receiver']],
                  lifetime_micro_usd=10_000_000, max_payment_micro_usd=1_000_000),
        x402_batch=dict(wallet_address=cfg['payer'], chain_id=8453, receiver=cfg['receiver'],
                       receiver_authorizer=cfg['receiverAuthorizer'], withdraw_delay_seconds=86400,
                       lifetime_micro_usd=10_000_000, max_payment_micro_usd=1_000_000,
                       max_channel_micro_usd=10_000_000)), tmp_path)

    class RPC:
        def __call__(self, method, arguments):
            if method == 'eth_chainId':
                return hex(8453)
            if method == 'eth_getBlockByNumber':
                return {'number': '0x20', 'hash': '0x' + '12' * 32}
            assert method == 'eth_call'
            assert arguments[1] == {'blockHash': '0x' + '12' * 32, 'requireCanonical': True}
            return '0x' + encode(['uint128', 'uint128'], [6_000_000, 0]).hex()

        def close(self):
            pass
    monkeypatch.setattr('src.custody.accounting_chain.PublicChain', lambda _: RPC())
    yield policy, cfg
    policy.db.close()


def accept(policy, cfg, variant):
    allocation = Allocation(policy)
    with policy.db:
        allocation.challenge(wallet=cfg['payer'], chain=8453, origin='https://recovery.example')
        allocation.accept_accounting(copy.deepcopy(FIXTURE[variant]), cfg['payer'], 8453, 'https://recovery.example')
    wallet_recovery.reconcile(policy, cfg['payer'], 8453)
    return allocation


def payment(cfg, amount):
    return dict(domain=get_batch_settlement_eip712_domain(8453), types=VOUCHER_TYPES,
                primary_type='Voucher', message={'channelId': FIXTURE['full']['body']['channels'][0]['channelId'],
                                                 'maxClaimableAmount': amount},
                wallet_address=cfg['payer'], channel_config=cfg, deposit_salt=None)


@pytest.mark.parametrize('variant,committed', [('full', 6_000_000), ('partial', 8_000_000)])
def test_backend_wire_restores_charges_and_first_small_payment(recovered_policy, variant, committed):
    policy, cfg = recovered_policy
    allocation = accept(policy, cfg, variant)
    assert allocation.components(cfg['payer'], 8453)['committed'] == committed
    assert allocation.usage(cfg['payer'], 8453) == (2_000_000 if variant == 'full' else 4_000_000)
    if variant == 'full':
        assert allocation.snapshot(cfg['payer'], 8453)['funding_charges_micro_usd'] == 1000
        assert allocation.snapshot(cfg['payer'], 8453)['tool_spent_micro_usd'] == 1_999_000
    else:
        assert allocation.snapshot(cfg['payer'], 8453)['actual_spent_micro_usd'] is None
    assert policy.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 0
    assert policy.sign('sign_batch_payment', payment(cfg, 2_001_000), lambda: 'synthetic-signature') == 'synthetic-signature'
    assert allocation.components(cfg['payer'], 8453)['committed'] == committed
    assert policy.db.execute('SELECT count(*) FROM allowance_deposits').fetchone()[0] == 0
    assert policy.db.execute('SELECT count(*) FROM spending_requests').fetchone()[0] == 0
    with pytest.raises(PolicyRefused):
        policy.sign('sign_batch_payment', payment(cfg, 3_001_001), lambda: pytest.fail('Oversized request signed'))


def test_recovery_never_restores_old_permission(recovered_policy):
    policy, cfg = recovered_policy
    policy._base_settings.pop('x402')
    policy._base_settings.pop('x402_batch')
    allocation = accept(policy, cfg, 'full')
    assert allocation.total(cfg['payer'], 8453) == 0
    assert allocation.components(cfg['payer'], 8453)['committed'] == 6_000_000
    assert allocation.usage(cfg['payer'], 8453) == 2_000_000
    with pytest.raises(PolicyRefused):
        policy.sign('sign_batch_payment', payment(cfg, 2_001_000), lambda: pytest.fail('Import granted permission'))
    assert policy.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 0


def test_wire_tampering_cannot_reduce_old_charges(recovered_policy):
    policy, cfg = recovered_policy
    allocation = Allocation(policy)
    allocation.challenge()
    altered = copy.deepcopy(FIXTURE['full'])
    altered['body']['channels'][0]['chargedCumulativeAmount'] = '0'
    with pytest.raises(InvalidSignature):
        allocation.accept_accounting(altered, cfg['payer'], 8453, 'https://recovery.example')
    assert policy.db.execute('SELECT count(*) FROM allowance_charge_watermarks').fetchone()[0] == 0
