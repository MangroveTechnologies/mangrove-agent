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


@pytest.mark.parametrize('status,code', [
    (401, 'ACCOUNTING_AUTHENTICATION_REFUSED'),
    (403, 'ACCOUNTING_AUTHENTICATION_REFUSED'),
    (503, 'ACCOUNTING_SERVICE_UNAVAILABLE'),
    (302, 'ACCOUNTING_HTTP_REFUSED'),
])
def test_refresh_http_diagnostics_never_expose_remote_content(allocation, monkeypatch, status, code):
    a, ch, key = allocation
    populated(a, ch, key)
    a.db.execute('UPDATE allowance_accounting SET challenge=?,challenge_at=?', ('c'*64, int(time.time())))
    before = a.components()
    monkeypatch.setattr(runtime, '_active', True)
    monkeypatch.setattr(accounting_refresh.SpendingApprovals, '_destination', lambda _: ('https://example.com', 'unused'))
    from src.shared.x402 import siwx
    monkeypatch.setattr(siwx, 'build_siwx_header_for_wallet', lambda *args: 'PRIVATE_PROOF')
    monkeypatch.setattr(receipt_transport, 'get_accounting', lambda *args, **kwargs:
                        httpx.Response(status, text='PRIVATE_REMOTE_BODY',
                                       request=httpx.Request('GET', args[0])))
    with pytest.raises(accounting_refresh.AccountingRefreshFailed) as failure:
        accounting_refresh.refresh_accounting(a.policy, ch[0].address, 84532)
    assert str(failure.value) == code
    assert a.components() == before


@pytest.mark.parametrize('error,code', [
    (httpx.TimeoutException('PRIVATE'), 'ACCOUNTING_TIMEOUT'),
    (httpx.ConnectError('PRIVATE'), 'ACCOUNTING_TRANSPORT_UNAVAILABLE'),
])
def test_refresh_transport_failure_codes(error, code):
    with pytest.raises(accounting_refresh.AccountingRefreshFailed) as failure:
        with accounting_refresh._stage('ACCOUNTING_TRANSPORT_UNAVAILABLE'):
            raise error
    assert str(failure.value) == code
    assert accounting_refresh.failure_code(ValueError('PRIVATE')) == 'ACCOUNTING_REFRESH_UNAVAILABLE'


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
    with pytest.raises(accounting_refresh.AccountingRefreshFailed) as failure:
        accounting_refresh.refresh_accounting(a.policy,ch[0].address,84532)
    expected = {'wrong_wallet': 'ACCOUNTING_SCOPE_MISMATCH',
                'wrong_challenge': 'ACCOUNTING_CHALLENGE_INVALID',
                'bad_signature': 'ACCOUNTING_SIGNATURE_INVALID',
                'expired': 'ACCOUNTING_CHALLENGE_INVALID'}
    assert accounting_refresh.failure_code(failure.value) == expected[problem]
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
    signer=Mock(wraps=wallet_manager.sign_siwx_message)
    monkeypatch.setattr(wallet_manager,'sign_siwx_message',signer)
    monkeypatch.setattr(wallet_manager, '_load_secret', lambda _: ch[0].key.hex())
    from src.config import app_config
    from src.shared.clients import mangrove
    monkeypatch.setattr(mangrove,'_payment_destination',lambda _: {'base_url':'https://example.com/api/v1'})
    monkeypatch.setattr(app_config,'X402_NETWORK','eip155:84532')
    monkeypatch.setattr(wallet_manager,'_get_wallet_row',lambda _: {'chain':'evm', 'chain_id': 84532})
    monkeypatch.setattr(app_config, 'X402_PAY_TO', ch[1]['receiver'])
    metadata = dict(version=1, algorithm='Ed25519', public_key=key.public_key().public_bytes_raw().hex(),
                    service_origin='https://example.com', chain_id=84532, pay_to=ch[1]['receiver'].lower(),
                    receiver_authorizer=ch[1]['receiverAuthorizer'], withdraw_delay_seconds=86400,
                    challenge='a'*64)
    metadata['signature'] = key.sign(('Mangrove custody enrollment v1\n' + canonical(metadata)).encode()).hex()
    monkeypatch.setattr(app_config, 'CUSTODY_SERVICE_METADATA', metadata, raising=False)
    real_sign=a.policy.sign
    operations=[]
    def policy_sign(operation,arguments,callback):
        operations.append(operation)
        assert operation=='sign_accounting_identity'
        assert arguments['wallet_address']==ch[0].address
        assert arguments['domain']=='example.com'
        return real_sign(operation,arguments,callback)
    monkeypatch.setattr(a.policy,'sign',policy_sign)
    requests=[]
    def get(url,identity,timeout_seconds):
        requests.append(url)
        assert url=='https://example.com/api/v1/x402/channel-status?challenge='+'c'*64+'&recovery=1'
        assert timeout_seconds==4
        proof=json.loads(base64.b64decode(identity))
        assert proof['address']==ch[0].address
        assert proof['uri']==url
        assert proof['statement']=='Sign in to MangroveAI'
        return httpx.Response(200,json={'accounting_receipt':value},request=httpx.Request('GET',url))
    monkeypatch.setattr(receipt_transport,'get_accounting',get)
    assert accounting_refresh.refresh_accounting(a.policy,ch[0].address,84532)=='refreshed'
    assert operations==['sign_accounting_identity']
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


@pytest.mark.parametrize('modern', [False, True])
def test_fresh_install_refresh_upgrades_cached_v1_or_reports_server_update(allocation, monkeypatch, modern):
    from tests.unit.test_wallet_recovery import recovered, chain_rpc
    from src.shared.x402 import siwx
    a, ch, key = allocation
    accept(a, ch, receipt(a, ch, key))
    before = a.components()
    for name in ('x402', 'x402_batch'):
        a.policy._base_settings[name]['lifetime_micro_usd'] = 0
    monkeypatch.setattr(runtime, '_active', True)
    monkeypatch.setattr(accounting_refresh.SpendingApprovals, '_destination', lambda _: ('https://example.com', 'unused'))
    monkeypatch.setattr(siwx, 'build_siwx_header_for_wallet', lambda *args: 'synthetic')
    calls = []
    def get(url, *args, **kwargs):
        calls.append(url)
        signed = recovered(a, ch, key) if modern else receipt(a, ch, key)
        return httpx.Response(200, json={('recovery_receipt' if modern else 'accounting_receipt'): signed}, request=httpx.Request('GET', url))
    monkeypatch.setattr(receipt_transport, 'get_accounting', get)
    chain_rpc(monkeypatch)
    if modern:
        assert accounting_refresh.refresh_accounting(a.policy, ch[0].address, 84532) == 'refreshed'
        assert a.snapshot()['escrow_allocation_micro_usd'] == 4_000_000
        assert a.snapshot()['exposure_hold_micro_usd'] == 0
    else:
        with pytest.raises(accounting_refresh.AccountingRefreshFailed, match='ACCOUNTING_RECOVERY_UNSUPPORTED'):
            accounting_refresh.refresh_accounting(a.policy, ch[0].address, 84532)
        assert a.snapshot()['exposure_hold_micro_usd'] == 6_000_000
    assert len(calls) == 1
    assert calls[0].endswith('&recovery=1')
    assert a.components() == before
    assert a.total(ch[0].address, 84532) == 0
