"""Imported escrow must be discovered before activating payment permission."""
import time
import uuid

import httpx
import pytest
from x402.mechanisms.evm.batch_settlement.constants import BATCH_SETTLEMENT_ADDRESS
from x402.mechanisms.evm.batch_settlement.types import ChannelConfig
from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id

from src.custody.allocation import Allocation
from src.custody.wallet_enrollment import Enrollment
from src.services.x402_inspection import TOKENS
from tests.unit.test_spending_approvals import approvals  # noqa: F401


def imported(a):
    a.policy.db.execute('DELETE FROM usage')
    a.policy.db.commit()
    channels = []
    for amount, salt in [(6_000_000, '00'), (5_000_000, '11')]:
        config = dict(payer=a.wallet, payerAuthorizer=a.wallet, receiver='0x'+'22'*20,
                      receiverAuthorizer='0x'+'22'*20, token=TOKENS['eip155:84532'],
                      withdrawDelay=86400, salt='0x'+salt*32)
        channels.append(dict(channelId=compute_channel_id(ChannelConfig.from_dict(config), 84532),
            channelConfig=config, escrow=BATCH_SETTLEMENT_ADDRESS, state='review' if salt=='00' else 'ready',
            balance=str(amount), chargedCumulativeAmount='0', reservedAmount='0', totalClaimed='0'))
    a.accounting_channels = channels


def enrollment(a, monkeypatch):
    from src.config import app_config
    a.policy._base_settings.pop('x402')
    a.policy._base_settings.pop('x402_batch')
    monkeypatch.setattr(app_config, 'X402_NETWORK', 'eip155:84532')
    monkeypatch.setattr(app_config, 'X402_PAY_TO', '0x'+'22'*20)
    return Enrollment(a.policy)


def test_imported_eleven_cannot_receive_eight_before_discovery(approvals, monkeypatch):  # noqa: F811
    a = approvals
    imported(a)
    e = enrollment(a, monkeypatch)
    review = e.review(a.wallet, 1_000_000, 8_000_000)
    with pytest.raises(ValueError, match='erase'):
        e.approve(review['review_digest'], a.wallet, 1_000_000, 8_000_000)
    assert Allocation(a.policy).components()['committed'] == 11_000_000
    assert a.policy.settings['x402']['lifetime_micro_usd'] == 0
    assert a.posted == []
    assert a.store.list_requests() == []


def test_failed_initial_discovery_leaves_zero_payment_permission(approvals, monkeypatch):  # noqa: F811
    a = approvals
    e = enrollment(a, monkeypatch)
    review = e.review(a.wallet, 1_000_000, 8_000_000)
    def unavailable(*args):
        raise ValueError('Accounting unavailable')
    monkeypatch.setattr('src.custody.accounting_refresh.refresh_accounting', unavailable)
    with pytest.raises(ValueError, match='unavailable'):
        e.approve(review['review_digest'], a.wallet, 1_000_000, 8_000_000)
    assert a.policy.settings['x402']['lifetime_micro_usd'] == 0
    assert a.posted == []


@pytest.mark.parametrize('stage', ['proposal', 'approval', 'activation'])
def test_lower_limit_rechecks_discovered_commitments(approvals, stage, monkeypatch):  # noqa: F811
    from src.config import app_config
    monkeypatch.setattr(app_config, "X402_PAY_TO", "0x"+"22"*20)
    a = approvals
    imported(a)
    request = None
    if stage in {'approval', 'activation'}:
        request = a.store.propose(str(uuid.uuid4()), a.wallet, 84532, 8_000_000)
    if stage == 'activation':
        from src.custody import receipt_transport
        with monkeypatch.context() as patch:
            patch.setattr(receipt_transport, 'post_json', lambda *args, **kwargs: httpx.Response(503, json={}))
            assert a.store.approve(request['approval_id'], request['revision'])['state'] == 'approved_pending_sync'
    a.refresh_accounting(a.policy, a.wallet, 84532)
    with pytest.raises(ValueError, match='erase|advanced'):
        if stage == 'activation':
            a.store.sync(request['approval_id'])
        elif request:
            a.store.approve(request['approval_id'], request['revision'])
        else:
            a.store.propose(str(uuid.uuid4()), a.wallet, 84532, 8_000_000)
    assert a.policy.settings['x402']['lifetime_micro_usd'] == 10_000_000
    assert Allocation(a.policy).components()['committed'] == 11_000_000
    assert len(a.posted) == (1 if stage == 'activation' else 0)


@pytest.mark.parametrize('stage', ['proposal', 'approval', 'activation'])
def test_enrolled_limit_change_refuses_stale_accounting(approvals, monkeypatch, stage):  # noqa: F811
    a = approvals
    e = enrollment(a, monkeypatch)
    review = e.review(a.wallet, 1_000_000, 25_000_000)
    assert e.approve(review['review_digest'], a.wallet, 1_000_000, 25_000_000)['state'] == 'active'
    request = None
    if stage in {'approval', 'activation'}:
        request = a.store.propose(str(uuid.uuid4()), a.wallet, 84532, 24_000_000)
    if stage == 'activation':
        from src.custody import receipt_transport
        with monkeypatch.context() as patch:
            patch.setattr(receipt_transport, 'post_json', lambda *args, **kwargs: httpx.Response(503, json={}))
            assert a.store.approve(request['approval_id'], request['revision'])['state'] == 'approved_pending_sync'
    later = int(time.time())+61
    monkeypatch.setattr(time, 'time', lambda: later)
    with pytest.raises(ValueError, match='accounting'):
        if stage == 'proposal':
            a.store.propose(str(uuid.uuid4()), a.wallet, 84532, 24_000_000)
        elif stage == 'approval':
            a.store.approve(request['approval_id'], request['revision'])
        else:
            a.store.sync(request['approval_id'])
    assert a.policy.settings['x402']['lifetime_micro_usd'] == 25_000_000
