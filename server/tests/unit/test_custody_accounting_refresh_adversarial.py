"""Synthetic SQLite/crypto only; never contacts custody or a remote service."""
import time
from unittest.mock import Mock

import httpx
import pytest

from src.custody import accounting_refresh, receipt_transport, runtime
from src.custody.allocation import DOMAIN
from src.custody.policy import canonical
from tests.unit.test_custody_allocation import allocation, channel, prepare, sign, receipt, accept
from tests.unit.test_partial_accounting_ui import populated


@pytest.mark.parametrize('state', ['review', 'pending', 'withdrawing'])
def test_verified_restricted_escrow_display_never_mutates_holds(allocation, state):
    a,ch,key=allocation
    populated(a,ch,key)
    a.db.execute('UPDATE allowance_accounting SET challenge=?,challenge_at=?',('c'*64,int(time.time())))
    value=receipt(a,ch,key,charged=1)
    value['body']['channels'][0].update(fundingChargedCumulativeAmount='1',toolChargedCumulativeAmount='0')
    value['body']['channels'][0]['state']=state
    value['signature']=key.sign((DOMAIN+canonical(value['body'])).encode('ascii')).hex()
    accept(a,ch,value)
    before=list(a.db.iterdump())
    result=a.snapshot(ch[0].address)
    assert result['verified_channel_subtotals']['escrow_micro_usd']==5999999
    assert result['state']=='accounting_unavailable'
    assert result['unallocated_micro_usd']==3999999
    assert result['committed_micro_usd']==6000001
    assert list(a.db.iterdump())==before


def test_expiration_hides_current_balance_without_releasing_capacity(allocation, monkeypatch):
    a,ch,key=allocation
    populated(a,ch,key)
    before=a.snapshot(ch[0].address)
    observed=time.time()
    monkeypatch.setattr(time,'time',lambda:observed+120)
    after=a.snapshot(ch[0].address)
    assert after['escrow_allocation_micro_usd'] is None
    assert after['verified_channel_subtotals'] is None
    for field in ['committed_micro_usd','unallocated_micro_usd','exposure_hold_micro_usd']:
        assert after[field]==before[field]


@pytest.mark.parametrize('suffix', [
    '/api/v1/x402/channel-status?challenge='+'a'*64+'&paid=1',
    '/api/v1/x402/channel-status?challenge='+'a'*64+'&challenge='+'b'*64,
    '/api/v1/x402/channel-status?challenge='+'A'*64,
    '/api/v1/x402/channel-status/../payment?challenge='+'a'*64,
    '/api/v1/x402/channel-status?challenge='+'a'*64+'#fragment',
    '/api/x402/tool?challenge='+'a'*64,
])
def test_accounting_transport_rejects_destination_changes_before_process(monkeypatch,suffix):
    process=Mock()
    monkeypatch.setattr(receipt_transport.subprocess,'Popen',process)
    with pytest.raises(ValueError):
        receipt_transport.get_accounting('https://example.com'+suffix,'aGVsbG8=',4)
    process.assert_not_called()


def test_non_custody_runtime_cannot_refresh_or_sign(allocation, monkeypatch):
    a,ch,_=allocation
    monkeypatch.setattr(runtime,'_active',False)
    transport=Mock()
    monkeypatch.setattr(receipt_transport,'get_accounting',transport)
    before=list(a.db.iterdump())
    with pytest.raises(Exception,match='isolated custody'):
        accounting_refresh.refresh_accounting(a.policy,ch[0].address,84532)
    transport.assert_not_called()
    assert list(a.db.iterdump())==before


@pytest.mark.parametrize('problem',['wrong_wallet','wrong_challenge','bad_signature','expired'])
def test_refresh_rejects_invalid_receipt_without_releasing_hold(allocation,monkeypatch,problem):
    a,ch,key=allocation
    populated(a,ch,key)
    before=a.components()
    a.db.execute('UPDATE allowance_accounting SET challenge=?,challenge_at=?',('c'*64,int(time.time())))
    value=receipt(a,ch,key,charged=1)
    value['body']['channels'][0].update(fundingChargedCumulativeAmount='1',toolChargedCumulativeAmount='0')
    if problem=='wrong_wallet':
        value['body']['wallet_address']='0x'+'99'*20
    elif problem=='wrong_challenge':
        value['body']['challenge']='f'*64
    elif problem=='expired':
        value['body']['expires_at']=int(time.time())-1
    value['signature']=key.sign((DOMAIN+canonical(value['body'])).encode('ascii')).hex()
    if problem=='bad_signature':
        value['signature']='00'*64
    monkeypatch.setattr(runtime,'_active',True)
    monkeypatch.setattr(accounting_refresh.SpendingApprovals,'_destination',lambda _:('https://example.com','unused'))
    from src.shared.x402 import siwx
    monkeypatch.setattr(siwx,'build_siwx_header_for_wallet',lambda *args:'aGVsbG8=')
    monkeypatch.setattr(receipt_transport,'get_accounting',lambda *args,**kwargs:httpx.Response(200,json={'accounting_receipt':value},request=httpx.Request('GET',args[0])))
    with pytest.raises(Exception):
        accounting_refresh.refresh_accounting(a.policy,ch[0].address,84532)
    assert a.components()==before


def test_successful_refresh_uses_fixed_siwx_read_without_client_or_payment(allocation,monkeypatch):
    import base64
    import json
    from src.services import wallet_manager
    a,ch,key=allocation
    populated(a,ch,key)
    before=a.components()
    a.db.execute('UPDATE allowance_accounting SET challenge=?,challenge_at=?',('c'*64,int(time.time())))
    value=receipt(a,ch,key,charged=1)
    value['body']['channels'][0].update(state='review',fundingChargedCumulativeAmount='1',toolChargedCumulativeAmount='0')
    value['signature']=key.sign((DOMAIN+canonical(value['body'])).encode('ascii')).hex()
    monkeypatch.setattr(runtime,'_active',True)
    monkeypatch.setattr(accounting_refresh.SpendingApprovals,'_destination',lambda _:('https://example.com','unused'))
    signer=Mock(return_value='0x'+'11'*65)
    monkeypatch.setattr(wallet_manager,'sign_siwx_message',signer)
    from src.config import app_config
    from src.shared.clients import mangrove
    monkeypatch.setattr(mangrove,'_payment_destination',lambda _: {'base_url':'https://example.com/api/v1'})
    monkeypatch.setattr(app_config,'X402_NETWORK','eip155:84532')
    monkeypatch.setattr(wallet_manager,'_get_wallet_row',lambda _: {'chain':'evm'})
    a.policy._base_settings.update(siwx_origins=['https://example.com'],identity_chains=['eip155:84532'],identity_wallets=[ch[0].address])
    real_sign=a.policy.sign
    operations=[]
    def policy_sign(operation,arguments,callback):
        operations.append(operation)
        assert operation=='sign_siwx_message'
        assert arguments['wallet_address']==ch[0].address
        assert arguments['domain']=='example.com'
        return real_sign(operation,arguments,callback)
    monkeypatch.setattr(a.policy,'sign',policy_sign)
    requests=[]
    def get(url,identity,timeout_seconds):
        requests.append(url)
        assert url=='https://example.com/api/v1/x402/channel-status?challenge='+'c'*64
        assert timeout_seconds==4
        proof=json.loads(base64.b64decode(identity))
        assert proof['address']==ch[0].address
        assert proof['uri']==url
        assert proof['statement']=='Sign in to MangroveAI'
        return httpx.Response(200,json={'accounting_receipt':value},request=httpx.Request('GET',url))
    monkeypatch.setattr(receipt_transport,'get_accounting',get)
    assert accounting_refresh.refresh_accounting(a.policy,ch[0].address,84532)=='refreshed'
    assert operations==['sign_siwx_message']
    assert len(requests)==1
    assert a.components()==before
    assert a.snapshot(ch[0].address)['verified_channel_subtotals']['escrow_micro_usd']==5999999
    assert accounting_refresh.refresh_accounting(a.policy,ch[0].address,84532)=='current'
    assert len(requests)==1


def test_two_reviewed_deposits_keep_exact_partial_total_and_missing_voucher_hold(allocation):
    from tests.unit.test_batch_custody import voucher
    a,ch,key=allocation
    a.policy._base_settings['x402']['lifetime_micro_usd']=12000000
    a.policy._base_settings['x402_batch']['lifetime_micro_usd']=12000000
    populated(a,ch,key)
    second=(ch[0],{**ch[1],'salt':'0x'+'22'*32})
    args,record=prepare(a,second,value=5000000)
    sign(a,args)
    a.confirmed(record['identifier'])
    a.db.execute('UPDATE allowance_accounting SET challenge=?,challenge_at=?',('c'*64,int(time.time())))
    value=receipt(a,ch,key,charged=1)
    first=value['body']['channels'][0]
    first.update(state='review',fundingChargedCumulativeAmount='1',toolChargedCumulativeAmount='0')
    other={**first,'channelId':voucher(second)['message']['channelId'],'channelConfig':second[1],'balance':'5000000'}
    value['body']['channels'].append(other)
    value['signature']=key.sign((DOMAIN+canonical(value['body'])).encode('ascii')).hex()
    accept(a,ch,value)
    before=list(a.db.iterdump())
    result=a.snapshot(ch[0].address)
    assert result['state']=='accounting_unavailable'
    assert result['escrow_allocation_micro_usd'] is None
    assert result['unallocated_micro_usd']==999999
    assert result['exposure_hold_micro_usd']==1
    partial=result['verified_channel_subtotals']
    assert partial['escrow_micro_usd']==10999998
    assert partial['funding_charges_micro_usd']==2
    assert partial['tool_spent_micro_usd']==0
    assert partial['missing_channel_count']==1
    assert partial['channel_count']==2
    assert list(a.db.iterdump())==before


@pytest.mark.parametrize('scope',[{'wallet':'0x'+'99'*20},{'chain':8453},{'origin':'https://different.example'}])
def test_fresh_cache_from_other_scope_requests_new_challenge(allocation,scope):
    a,ch,key=allocation
    populated(a,ch,key)
    assert a.challenge(wallet=ch[0].address,chain=84532,origin='https://example.com') is None
    requested={'wallet':ch[0].address,'chain':84532,'origin':'https://example.com',**scope}
    challenge=a.challenge(**requested)
    assert isinstance(challenge,str) and len(challenge)==64
