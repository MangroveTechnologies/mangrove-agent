"""Fresh custody restores evidence, never historical consent or zeroed exposure."""
import copy
import json
import time

import pytest
from eth_abi import encode
from x402.mechanisms.evm.batch_settlement.types import ChannelConfig
from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id

from src.custody import wallet_recovery
from src.custody.allocation import RECOVERY_DOMAIN
from src.custody.financial_summary import summarize
from src.custody.policy import canonical
from tests.unit.test_custody_allocation import allocation, channel, receipt, accept  # noqa: F401

BLOCK = '0x' + '12' * 32


def recovered(a, ch, key, *, second=False):
    signed = receipt(a, ch, key)
    body = signed['body']
    body['version'] = 2
    item = body['channels'][0]
    item.update(signedMaxClaimable='2000000', canAuthorize=True, withdrawRequestedAt=0,
                fundingChargedCumulativeAmount='0', toolChargedCumulativeAmount='2000000')
    if second:
        other = copy.deepcopy(item)
        other['channelConfig']['salt'] = '0x' + '34' * 32
        other['channelId'] = compute_channel_id(ChannelConfig.from_dict(other['channelConfig']), 84532)
        other.update(state='unavailable', canAuthorize=False)
        for field in ('balance', 'totalClaimed', 'withdrawRequestedAt', 'fundingChargedCumulativeAmount', 'toolChargedCumulativeAmount'):
            other.pop(field, None)
        body['channels'].append(other)
    signed['signature'] = key.sign((RECOVERY_DOMAIN + canonical(body)).encode('ascii')).hex()
    return signed


def chain_rpc(monkeypatch, *, balance=6_000_000, claimed=0, fail=False):
    class RPC:
        def __call__(self, method, args):
            if method == 'eth_chainId':
                return hex(84532)
            if method == 'eth_getBlockByNumber':
                return dict(number='0x20', hash=BLOCK)
            assert method == 'eth_call'
            assert args[1] == {'blockHash': BLOCK, 'requireCanonical': True}
            if fail:
                raise ValueError('RPC unavailable')
            return '0x' + encode(['uint128', 'uint128'], [balance, claimed]).hex()

        def close(self):
            pass
    monkeypatch.setattr('src.custody.accounting_chain.PublicChain', lambda _: RPC())


def test_reimport_recovers_existing_escrow_without_original_deposit_or_new_consent(allocation, monkeypatch):  # noqa: F811
    a, ch, key = allocation
    signed = recovered(a, ch, key)
    accept(a, ch, signed)
    before = a.components()
    settings = copy.deepcopy(a.policy.settings)
    chain_rpc(monkeypatch)
    wallet_recovery.reconcile(a.policy, ch[0].address, 84532)
    assert a.components() == before
    assert a.policy.settings == settings
    assert a.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 0
    assert a.db.execute('SELECT count(*) FROM allowance_deposits').fetchone()[0] == 0
    assert a.db.execute('SELECT count(*) FROM spending_requests').fetchone()[0] == 0
    snapshot = a.snapshot()
    assert snapshot['actual_spent_micro_usd'] == 2_000_000
    assert snapshot['escrow_allocation_micro_usd'] == 4_000_000
    assert snapshot['exposure_hold_micro_usd'] == 0
    assert snapshot['committed_micro_usd'] == 6_000_000
    # Restart/retry cannot duplicate funds or authority.
    wallet_recovery.reconcile(a.policy, ch[0].address, 84532)
    assert a.snapshot() == snapshot


@pytest.mark.parametrize('failure', ['balance', 'claimed', 'rpc'])
def test_failed_chain_recovery_preserves_full_hold(allocation, monkeypatch, failure):  # noqa: F811
    a, ch, key = allocation
    accept(a, ch, recovered(a, ch, key))
    chain_rpc(monkeypatch, balance=5_000_000 if failure == 'balance' else 6_000_000,
              claimed=1 if failure == 'claimed' else 0, fail=failure == 'rpc')
    wallet_recovery.reconcile(a.policy, ch[0].address, 84532)
    assert a.snapshot()['exposure_hold_micro_usd'] == 6_000_000
    assert a.snapshot()['actual_spent_micro_usd'] is None


def test_malformed_channel_proof_keeps_hold_and_does_not_skip_healthy_channel(allocation, monkeypatch):  # noqa: F811
    a, ch, key = allocation
    signed = recovered(a, ch, key)
    first = signed['body']['channels'][0]
    other = copy.deepcopy(first)
    other['channelConfig']['salt'] = '0x' + '34' * 32
    other['channelId'] = compute_channel_id(ChannelConfig.from_dict(other['channelConfig']), 84532)
    signed['body']['channels'].append(other)
    signed['signature'] = key.sign((RECOVERY_DOMAIN + canonical(signed['body'])).encode('ascii')).hex()
    accept(a, ch, signed)
    observed = []
    class RPC:
        def __call__(self, method, args):
            if method == 'eth_chainId':
                return hex(84532)
            if method == 'eth_getBlockByNumber':
                return dict(number='0x20', hash=BLOCK)
            assert method == 'eth_call'
            observed.append(args[0]['data'][-64:])
            return '0x' if len(observed) == 1 else '0x' + encode(['uint128', 'uint128'], [6_000_000, 0]).hex()
        def close(self):
            pass
    monkeypatch.setattr('src.custody.accounting_chain.PublicChain', lambda _: RPC())
    wallet_recovery.reconcile(a.policy, ch[0].address, 84532)
    assert observed == [first['channelId'][2:].lower(), other['channelId'][2:].lower()]
    assert a.components()['committed'] == 12_000_000
    rows = a.db.execute('SELECT channel_id,amount FROM allowance_external_provenance').fetchall()
    assert rows == [(other['channelId'].lower(), '6000000')]


def test_partial_receipt_keeps_healthy_channel_usable_and_unknown_totals_unknown(allocation, monkeypatch):  # noqa: F811
    a, ch, key = allocation
    signed = recovered(a, ch, key, second=True)
    accept(a, ch, signed)
    chain_rpc(monkeypatch)
    wallet_recovery.reconcile(a.policy, ch[0].address, 84532)
    cid = signed['body']['channels'][0]['channelId'].lower()
    view = dict(selected_wallet=ch[0].address.lower(), chain_id=84532, service_origin='https://example.com',
                allocation=a.snapshot(), balance={}, channel_id=cid,
                channel_inventory={'channels': [{'channel_id': cid, 'can_select': True}]},
                limits={'total_micro_usd':10_000_000,'remaining_micro_usd':8_000_000}, wallet_selection={'state':'ready'})
    summary = summarize(a.policy, view)
    assert summary['selected_channel_credit_micro_usd'] == 4_000_000
    assert summary['blocking_reasons'] == []
    assert summary['available_escrow_micro_usd'] is None
    assert summary['restricted_escrow_micro_usd'] is None
    assert a.snapshot()['actual_spent_micro_usd'] is None
    report = wallet_recovery.describe(a.policy, view)
    assert report['state'] == 'partial'
    assert report['channels'][1]['available_micro_usd'] is None
    assert report['channels'][1]['verified'] is False
    # Unknown channel obligations survive recovery; no zero-valued placeholder.
    assert a.components()['committed'] == 8_000_000


def test_v2_cannot_replay_v1_signature_or_understate_signing_ceiling(allocation):  # noqa: F811
    a, ch, key = allocation
    signed = receipt(a, ch, key)
    signed['body']['version'] = 2
    with pytest.raises(Exception):
        accept(a, ch, signed)
    signed = recovered(a, ch, key)
    signed['body']['channels'][0]['signedMaxClaimable'] = '1'
    signed['signature'] = key.sign((RECOVERY_DOMAIN + canonical(signed['body'])).encode('ascii')).hex()
    with pytest.raises(ValueError, match='ceiling'):
        accept(a, ch, signed)
    assert a.db.execute('SELECT count(*) FROM allowance_observed_channels').fetchone()[0] == 0


def test_expired_recovery_does_not_present_cached_funds_as_verified(allocation):  # noqa: F811
    a, ch, key = allocation
    accept(a, ch, recovered(a, ch, key))
    a.db.execute("UPDATE allowance_accounting SET body=json_set(body,'$.expires_at',0)")
    result = wallet_recovery.describe(a.policy, dict(selected_wallet=ch[0].address.lower(), chain_id=84532,
        service_origin='https://example.com', limits={'total_micro_usd':0}))
    assert result['state'] == 'not_checked'
    assert result['spending_permission_required'] is True
    assert result['channels'][0]['available_micro_usd'] is None
    assert result['channels'][0]['verified'] is False


def test_fresh_install_has_zero_permission_after_recovered_escrow(allocation, monkeypatch):  # noqa: F811
    a, ch, key = allocation
    a.policy._base_settings.pop('x402')
    a.policy._base_settings.pop('x402_batch')
    accept(a, ch, recovered(a, ch, key))
    chain_rpc(monkeypatch)
    wallet_recovery.reconcile(a.policy, ch[0].address, 84532)
    snapshot = a.snapshot(ch[0].address, 84532)
    assert snapshot['total_micro_usd'] == 0
    assert snapshot['actual_spent_micro_usd'] == 2_000_000
    assert snapshot['escrow_allocation_micro_usd'] == 4_000_000
    assert snapshot['committed_micro_usd'] == 6_000_000
    assert a.usage(ch[0].address, 84532) == 2_000_000
    assert 'x402' not in a.policy.settings and 'x402_batch' not in a.policy.settings
    assert a.db.execute('SELECT count(*) FROM spending_requests').fetchone()[0] == 0


def test_known_review_channel_recovery_keeps_full_allocation(allocation, monkeypatch):  # noqa: F811
    a, ch, key = allocation
    signed = recovered(a, ch, key)
    signed['body']['channels'][0].update(state='review', canAuthorize=False)
    signed['signature'] = key.sign((RECOVERY_DOMAIN + canonical(signed['body'])).encode('ascii')).hex()
    accept(a, ch, signed)
    chain_rpc(monkeypatch)
    wallet_recovery.reconcile(a.policy, ch[0].address, 84532)
    snapshot = a.snapshot()
    assert snapshot['exposure_hold_micro_usd'] == 0
    assert snapshot['escrow_allocation_micro_usd'] == 4_000_000
    assert snapshot['committed_micro_usd'] == 6_000_000
    assert snapshot['verified_channel_subtotals']['restricted_escrow_micro_usd'] == 4_000_000


def test_recovered_billing_floor_is_not_added_twice_after_new_voucher(allocation):  # noqa: F811
    from tests.unit.test_batch_custody import voucher
    a, ch, key = allocation
    accept(a, ch, recovered(a, ch, key))
    assert a.usage() == 2_000_000
    a.policy.sign('sign_batch_payment', voucher(ch, 2_100_000), lambda: 'synthetic-voucher')
    assert a.usage() == 2_100_000
    assert a.db.execute("SELECT amount FROM usage WHERE scope='x402'").fetchone()[0] == '2100000'


def test_legacy_snapshot_cannot_masquerade_as_completed_fresh_recovery(allocation):
    a, ch, key = allocation
    accept(a, ch, receipt(a, ch, key))
    report = wallet_recovery.describe(a.policy, dict(selected_wallet=ch[0].address.lower(), chain_id=84532,
        service_origin='https://example.com', limits={'total_micro_usd': 0}, allocation=a.snapshot()))
    assert report['state'] == 'unavailable'
    assert report['error_code'] == 'ACCOUNTING_RECOVERY_UNSUPPORTED'
    assert report['spending_permission_required']


def test_fresh_reimport_can_review_budget_from_verified_escrow_without_new_deposit(allocation, monkeypatch):
    from src.custody.guided_setup import GuidedSetup
    a, ch, key = allocation
    for name in ('x402', 'x402_batch'):
        a.policy._base_settings[name]['lifetime_micro_usd'] = 0
    accept(a, ch, recovered(a, ch, key))
    before = a.components(ch[0].address, 84532)
    chain_rpc(monkeypatch)
    wallet_recovery.reconcile(a.policy, ch[0].address, 84532)
    assert a.total(ch[0].address, 84532) == 0
    assert a.snapshot(ch[0].address, 84532)['state'] == 'overallocated'
    g = GuidedSetup(a.policy)
    monkeypatch.setattr(g, '_context', lambda: (84532, 'https://example.com'))
    monkeypatch.setattr(g, '_balances', lambda wallet: {'state': 'verified', 'wallet_micro_usd': 1_000_000})
    monkeypatch.setattr(g, '_limits', lambda wallet: {'used_micro_usd': a.usage(wallet, 84532)})
    monkeypatch.setattr(g, 'status', lambda: dict(selected_wallet=ch[0].address,
        financial_summary={'accounting_state': 'current'}, wallet_selection={'state': 'setup_required'},
        channel_id='unused', channel_inventory={'channels': []}))
    terms = g._budget_terms(ch[0].address, 4_000_000)
    assert terms['minimum_budget_micro_usd'] == 4_000_000
    assert terms['actual_spent_micro_usd'] == 2_000_000
    assert terms['escrow_micro_usd'] == 4_000_000
    assert a.components(ch[0].address, 84532) == before
    assert a.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 0
    assert a.db.execute('SELECT count(*) FROM allowance_deposits').fetchone()[0] == 0
    assert a.total(ch[0].address, 84532) == 0


def test_reimport_after_collection_accepts_unchanged_finalized_funding(allocation, monkeypatch):
    """Recent collection is not a new deposit or a release of commitments."""
    from src.custody.guided_setup import GuidedSetup
    a, ch, key = allocation
    for name in ('x402', 'x402_batch'):
        a.policy._base_settings[name]['lifetime_micro_usd'] = 0
    signed = recovered(a, ch, key)
    item = signed['body']['channels'][0]
    item.update(balance='5000000', totalClaimed='240001', chargedCumulativeAmount='240001',
                signedMaxClaimable='240001', fundingChargedCumulativeAmount='1', toolChargedCumulativeAmount='240000')
    signed['signature'] = key.sign((RECOVERY_DOMAIN + canonical(signed['body'])).encode('ascii')).hex()
    accept(a, ch, signed)
    before = a.components()
    chain_rpc(monkeypatch, balance=5_000_000, claimed=170_001)
    wallet_recovery.reconcile(a.policy, ch[0].address, 84532)
    snapshot = a.snapshot()
    assert snapshot['actual_spent_micro_usd'] == 240_001
    assert snapshot['escrow_allocation_micro_usd'] == 4_759_999
    assert snapshot['exposure_hold_micro_usd'] == 0
    assert snapshot['committed_micro_usd'] == 5_000_000
    assert a.components() == before
    g = GuidedSetup(a.policy)
    monkeypatch.setattr(g, '_context', lambda: (84532, 'https://example.com'))
    monkeypatch.setattr(g, '_balances', lambda wallet: {'state': 'verified', 'wallet_micro_usd': 1_157_482})
    monkeypatch.setattr(g, '_limits', lambda wallet: {'used_micro_usd': a.usage(wallet, 84532)})
    monkeypatch.setattr(g, 'status', lambda: dict(selected_wallet=ch[0].address,
        financial_summary={'accounting_state': 'current'}, wallet_selection={'state': 'setup_required'},
        channel_id='unused', channel_inventory={'channels': []}))
    assert g._budget_terms(ch[0].address, 4_759_999)['minimum_budget_micro_usd'] == 4_759_999
    assert a.total(ch[0].address, 84532) == 0
    assert a.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 0
    assert a.db.execute('SELECT count(*) FROM allowance_deposits').fetchone()[0] == 0
    assert a.db.execute('SELECT count(*) FROM spending_requests').fetchone()[0] == 0
    wallet_recovery.reconcile(a.policy, ch[0].address, 84532)
    assert a.snapshot() == snapshot
