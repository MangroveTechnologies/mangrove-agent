"""Existing escrow recovery with synthetic signed accounting and real SQLite."""
import copy
import time
import uuid
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from x402.mechanisms.evm.batch_settlement.constants import BATCH_SETTLEMENT_ADDRESS
from x402.mechanisms.evm.batch_settlement.types import ChannelConfig
from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id

from src.custody import runtime, wallet_selection
from src.custody.allocation import Allocation, DOMAIN
from src.custody.guided_setup import GuidedSetup
from src.custody.policy import canonical
from tests.unit.test_guided_custody import guide, start, approvals  # noqa: F401


@pytest.fixture
def funded(guide, monkeypatch):
    g, a = guide
    a.policy._base_settings['x402_batch']['max_channel_micro_usd']=25000000
    start(g)
    key = Ed25519PrivateKey.generate()
    monkeypatch.setattr(type(g.spending), '_receipt_key', lambda _: key.public_key())
    now = int(time.time())
    channels = []
    for salt, state, balance in [('00', 'review', 6000000), ('aa', 'ready', 5000000)]:
        config = dict(payer=a.wallet, payerAuthorizer=a.wallet, receiver='0x'+'22'*20,
                      receiverAuthorizer='0x'+'22'*20, token='0x036CbD53842c5426634e7929541eC2318f3dCF7e',
                      withdrawDelay=86400, salt='0x'+salt*32)
        channels.append(dict(channelId=compute_channel_id(ChannelConfig.from_dict(config),84532).lower(),
            channelConfig=config, escrow=BATCH_SETTLEMENT_ADDRESS, state=state, balance=str(balance),
            totalClaimed='0', chargedCumulativeAmount='1', fundingChargedCumulativeAmount='1',
            toolChargedCumulativeAmount='0', reservedAmount='0', availableAmount=str(balance-1),
            canAuthorize=state=='ready', withdrawRequestedAt=0, observedBlock=1))
    body = dict(version=1, service_origin=g._context()[1], wallet_address=a.wallet, network='eip155:84532',
                receiver='0x'+'22'*20, asset=channels[0]['channelConfig']['token'], escrow=BATCH_SETTLEMENT_ADDRESS,
                challenge=Allocation(a.policy).challenge(), issued_at=now, expires_at=now+60, channels=channels)
    receipt = dict(body=body, signature=key.sign((DOMAIN+canonical(body)).encode('ascii')).hex())
    with g.db:
        Allocation(a.policy).accept_accounting(receipt, a.wallet, 84532, g._context()[1])
    return g, a, receipt, key


def choose(g, channel, **kw):
    return g.select_channel(kw.get('identifier',str(uuid.uuid4())),channel,
                            kw.get('token',g.status()['wallet_selection']['token']))


def monetary_rows(db):
    tables = ('usage','slot_claims','signatures','approvals','spending_requests','allowance_deposits',
              'allowance_observed_channels','allowance_charge_watermarks')
    return {table: db.execute('SELECT * FROM '+table+' ORDER BY rowid').fetchall() for table in tables}


def test_explicit_existing_channel_recovery_preserves_money_and_requires_new_ack(funded, monkeypatch):
    g,a,receipt,_ = funded
    monkeypatch.setattr('src.custody.readiness.inspect',lambda *a,**k:dict(wallet='backed_up',identity='approved',payment_policy='configured'))
    before=g.status()
    wallet_selection.acknowledge(a.policy,token=before['wallet_selection']['token'],wallet_address=a.wallet)
    money=monetary_rows(a.policy.db)
    old_plan=copy.deepcopy(before['plan'])
    identifier=str(uuid.uuid4())
    target=receipt['body']['channels'][1]['channelId']
    after=choose(g,target,identifier=identifier,token=before['wallet_selection']['token'])
    assert after['channel_id']==target and after['channel_salt']=='0x'+'aa'*32
    assert after['wallet_selection']['token']!=before['wallet_selection']['token']
    assert after['wallet_selection']['state']!='ready'
    assert monetary_rows(a.policy.db)==money
    assert after['plan'] is None and after['balance']['state']=='not_checked'
    row=a.policy.db.execute('SELECT previous_plan FROM guided_channel_selections WHERE identifier=?',(identifier,)).fetchone()
    assert row[0]==canonical(old_plan)
    restarted=GuidedSetup(a.policy)
    assert choose(restarted,target,identifier=identifier,token=before['wallet_selection']['token'])['channel_id']==target
    with pytest.raises(ValueError):
        wallet_selection.acknowledge(a.policy,token=before['wallet_selection']['token'],wallet_address=a.wallet)
    wallet_selection.acknowledge(a.policy,token=after['wallet_selection']['token'],wallet_address=a.wallet)
    assert wallet_selection.require_ready(a.policy)['channel_salt']=='0x'+'aa'*32


@pytest.mark.parametrize('reason',['review','stale','wallet','origin','chain','authorizer','delay','withdrawal','pending','token','runtime'])
def test_recovery_fails_closed_without_altering_selection_or_ledger(funded, reason, monkeypatch):
    g,a,receipt,key=funded
    target=receipt['body']['channels'][1]['channelId']
    token=g.status()['wallet_selection']['token']
    if reason=='review': target=receipt['body']['channels'][0]['channelId']
    if reason in {'stale','wallet','origin','chain','authorizer','delay','withdrawal'}:
        # Model expiry/context changes after acceptance, inside the protected fixture only.
        body=copy.deepcopy(receipt['body'])
        if reason=='stale': body['expires_at']=0
        if reason=='wallet': body['wallet_address']='0x'+'99'*20
        if reason=='origin': body['service_origin']='https://other.invalid'
        if reason=='chain': body['network']='eip155:8453'
        if reason=='authorizer': body['channels'][1]['channelConfig']['receiverAuthorizer']='0x'+'99'*20
        if reason=='delay': body['channels'][1]['channelConfig']['withdrawDelay']=172800
        if reason=='withdrawal': body['channels'][1]['withdrawRequestedAt']=1
        a.policy.db.execute('UPDATE allowance_accounting SET body=? WHERE id=1',(canonical(body),));a.policy.db.commit()
    if reason=='pending':
        state=g._load();state['plan']['state']='funding_submitting';g._save(state)
    if reason=='token': token='stale'
    if reason=='runtime': monkeypatch.setattr(runtime,'_active',False)
    before=g._load(); money=monetary_rows(a.policy.db)
    from src.shared.errors import SigningError
    with pytest.raises(SigningError if reason == 'runtime' else ValueError): choose(g,target,token=token)
    assert g._load()==before and monetary_rows(a.policy.db)==money


def test_forged_receipt_cannot_supply_channel_candidates(funded):
    g,a,receipt,_=funded
    invalid=copy.deepcopy(receipt)
    invalid['body']['channels'][0]['state']='ready'
    with pytest.raises(Exception): g.report_accounting(invalid)
    assert g.status()['channel_inventory']['channels'][0]['can_select'] is False


def test_new_voucher_cannot_use_old_channel_after_ack_but_exact_replay_survives(funded,monkeypatch):
    from tests.unit.test_batch_custody import voucher
    from types import SimpleNamespace
    g,a,receipt,_=funded
    monkeypatch.setattr('src.custody.readiness.inspect',lambda *a,**k:dict(wallet='backed_up',identity='approved',payment_policy='configured'))
    before=g.status()
    wallet_selection.acknowledge(a.policy,token=before['wallet_selection']['token'],wallet_address=a.wallet)
    old_config=receipt['body']['channels'][0]['channelConfig']
    old=voucher((SimpleNamespace(address=a.wallet),old_config),1000)
    a.policy.sign('sign_batch_payment',old,lambda:'original-synthetic-signature')
    target=receipt['body']['channels'][1]['channelId']
    after=choose(g,target)
    wallet_selection.acknowledge(a.policy,token=after['wallet_selection']['token'],wallet_address=a.wallet)
    signer=Mock(return_value='must-not-run')
    assert a.policy.sign('sign_batch_payment',old,signer)=='original-synthetic-signature'
    changed=voucher((SimpleNamespace(address=a.wallet),old_config),2000)
    with pytest.raises(ValueError,match='channel differs'):
        a.policy.sign('sign_batch_payment',changed,signer)
    signer.assert_not_called()
    config=receipt['body']['channels'][1]['channelConfig']
    assert a.policy.sign('sign_batch_payment',voucher((SimpleNamespace(address=a.wallet),config),1000),lambda:'new-channel')=='new-channel'


def test_agent_socket_cannot_restore_channel_and_human_notifies(funded):
    from src.custody.daemon import Broker
    from src.custody.human_channel import HumanBroker
    g,a,receipt,_=funded
    broker=object.__new__(Broker);broker.settings={};broker.policy=a.policy
    broker.settings={};broker.notify_selection=Mock()
    request={'operation':'guided_select_channel','arguments':dict(identifier=str(uuid.uuid4()),
             channel_id=receipt['body']['channels'][1]['channelId'],expected_token=g.status()['wallet_selection']['token'])}
    with pytest.raises(ValueError,match='not available to the agent'): broker.dispatch(request)
    result=HumanBroker(broker).dispatch(request)
    assert result['channel_id']==request['arguments']['channel_id']
    broker.notify_selection.assert_called_once()


def test_pending_spending_approval_blocks_recovery(funded):
    g,a,receipt,_=funded
    g.spending.propose(str(uuid.uuid4()),a.wallet,84532,30000000)
    before=g._load(); money=monetary_rows(a.policy.db)
    with pytest.raises(ValueError,match='pending spending approval'):
        choose(g,receipt['body']['channels'][1]['channelId'])
    assert g._load()==before and monetary_rows(a.policy.db)==money


def test_channel_roundtrip_does_not_reactivate_old_receipt_or_token(funded):
    g,a,receipt,key=funded
    body=copy.deepcopy(receipt['body'])
    a.policy.db.execute("UPDATE allowance_accounting SET body=json_set(body,'$.expires_at',0) WHERE id=1")
    a.policy.db.commit()
    body['challenge']=Allocation(a.policy).challenge()
    body['channels'][0].update(state='ready',canAuthorize=True)
    g.report_accounting(dict(body=body,signature=key.sign((DOMAIN+canonical(body)).encode('ascii')).hex()))
    original=g.status()['wallet_selection']['token']
    identifier=str(uuid.uuid4()); target=body['channels'][1]['channelId']
    first=choose(g,target,identifier=identifier,token=original)
    second=choose(g,body['channels'][0]['channelId'])
    third=choose(g,target)
    assert len({original,first['wallet_selection']['token'],second['wallet_selection']['token'],third['wallet_selection']['token']})==4
    with pytest.raises(ValueError,match='no longer current'):
        choose(g,target,identifier=identifier,token=original)


def test_mainnet_existing_channel_is_verified_without_granting_permission(funded,monkeypatch):
    from types import SimpleNamespace
    from src.config import app_config
    from src.services import batch_payment_service as service
    g,a,receipt,key=funded
    monkeypatch.setattr(app_config,'X402_NETWORK','eip155:8453')
    monkeypatch.setattr('src.services.wallet_manager.list_wallets',lambda:[SimpleNamespace(address=a.wallet,chain='evm',chain_id=8453,backup_confirmed_at=1)])
    body=copy.deepcopy(receipt['body'])
    body['network']='eip155:8453'
    body['asset']='0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913'
    a.policy.db.execute("UPDATE allowance_accounting SET body=json_set(body,'$.expires_at',0) WHERE id=1")
    a.policy.db.commit()
    body['challenge']=Allocation(a.policy).challenge()
    for item in body['channels']:
        item['channelConfig']['token']=body['asset']
        item['channelId']=compute_channel_id(ChannelConfig.from_dict(item['channelConfig']),8453).lower()
    g.report_accounting(dict(body=body,signature=key.sign((DOMAIN+canonical(body)).encode('ascii')).hex()))
    before=monetary_rows(a.policy.db)
    result=choose(g,body['channels'][1]['channelId'])
    assert monetary_rows(a.policy.db)==before
    assert result['wallet_selection']['state']=='setup_required'
    monkeypatch.setattr('src.custody.client.configured',lambda:True)
    monkeypatch.setattr('src.custody.client.call',lambda *args:result)
    monkeypatch.setattr(service,'_endpoint',lambda _:g._context()[1]+'/api/v1/x402/channel-status')
    assert service.selected_channel_salt(a.wallet,'eip155:8453')=='0x'+'aa'*32
    result.pop('channel_selection_source')
    from src.services.batch_channels import ChannelUnavailable
    with pytest.raises(ChannelUnavailable,match='Base Sepolia'):
        service.selected_channel_salt(a.wallet,'eip155:8453')


def test_automatic_recovery_preserves_ledgers_rotates_ack_and_is_stable(funded, monkeypatch):
    from src.custody.channel_recovery import recover_automatically
    g,a,receipt,_=funded
    monkeypatch.setattr('src.custody.readiness.inspect',lambda *a,**k:dict(wallet='backed_up',identity='approved',payment_policy='configured'))
    value=g._load();value['plan']=None;g._save(value)
    before=g.status()
    wallet_selection.acknowledge(a.policy,token=before['wallet_selection']['token'],wallet_address=a.wallet)
    money=monetary_rows(a.policy.db)
    assert recover_automatically(g)
    after=g.status()
    assert after['channel_id']==receipt['body']['channels'][1]['channelId']
    assert monetary_rows(a.policy.db)==money
    assert after['wallet_selection']['token']!=before['wallet_selection']['token']
    assert after['wallet_selection']['state']!='ready'
    assert not recover_automatically(GuidedSetup(a.policy))
    assert g.status()['wallet_selection']['token']==after['wallet_selection']['token']
    assert a.policy.db.execute('SELECT count(*) FROM guided_channel_selections').fetchone()[0]==1
    with pytest.raises(ValueError):
        wallet_selection.acknowledge(a.policy,token=before['wallet_selection']['token'],wallet_address=a.wallet)


@pytest.mark.parametrize('reason',['wallet','expired','review','withdrawal','pending_setup','pending_approval','draft','origin','chain'])
def test_automatic_recovery_skips_unsafe_or_unresolved_state(funded,reason):
    from src.custody.channel_recovery import recover_automatically
    g,a,receipt,_=funded
    value=g._load();value['plan']={'state':'draft'} if reason=='draft' else None;g._save(value)
    body=copy.deepcopy(receipt['body'])
    if reason=='wallet': body['wallet_address']='0x'+'99'*20
    if reason=='expired': body['expires_at']=0
    if reason=='origin': body['service_origin']='https://other.invalid'
    if reason=='chain': body['network']='eip155:8453'
    if reason=='review': body['channels'][1].update(state='review',canAuthorize=False)
    if reason=='withdrawal': body['channels'][1]['withdrawRequestedAt']=1
    if reason=='pending_setup':
        value=g._load(); value['plan']={'state':'funding_submitting'};g._save(value)
    if reason=='pending_approval': g.spending.propose(str(uuid.uuid4()),a.wallet,84532,30000000)
    a.policy.db.execute('UPDATE allowance_accounting SET body=? WHERE id=1',(canonical(body),));a.policy.db.commit()
    before=g._load();money=monetary_rows(a.policy.db)
    assert not recover_automatically(g)
    assert g._load()==before and monetary_rows(a.policy.db)==money


def test_signed_report_recovers_channel_and_notifies_agent(funded):
    from src.custody.daemon import Broker
    g,a,receipt,key=funded
    value=g._load();value['plan']=None;g._save(value)
    body=copy.deepcopy(receipt['body'])
    a.policy.db.execute("UPDATE allowance_accounting SET body=json_set(body,'$.expires_at',0) WHERE id=1")
    a.policy.db.commit()
    body['challenge']=Allocation(a.policy).challenge()
    signed=dict(body=body,signature=key.sign((DOMAIN+canonical(body)).encode('ascii')).hex())
    broker=object.__new__(Broker);broker.settings={};broker.policy=a.policy;broker.notify_selection=Mock()
    result=broker.dispatch(dict(operation='guided_accounting_report',arguments=dict(receipt=signed)))
    assert result['channel_id']==body['channels'][1]['channelId']
    broker.notify_selection.assert_called_once()


def test_background_balance_refresh_returns_recovered_channel_balance(funded,monkeypatch):
    g,a,receipt,_=funded
    monkeypatch.setattr('src.custody.accounting_refresh.refresh_accounting',lambda *args:'current')
    monkeypatch.setattr(Allocation,'reconcile_returns',lambda *args:None)
    def balances(wallet):
        selected=g._selection(g._load(),wallet)
        return dict(state='verified',wallet_micro_usd=9000000,
                    escrow_onchain_micro_usd=5000000 if selected else 6000000,checked_at=int(time.time()))
    monkeypatch.setattr(g,'_balances',balances)
    result=g.balance()
    assert result['channel_id']==receipt['body']['channels'][1]['channelId']
    assert result['balance']['escrow_onchain_micro_usd']==5000000
    assert result['accounting_refresh']['state']=='current'
