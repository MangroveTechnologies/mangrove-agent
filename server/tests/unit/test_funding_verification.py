"""No real keys/network/state. Exercise the real custody policy and signature journal."""
import copy
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from eth_account import Account

from src.custody import runtime, verification_probe
from src.custody.allocation import Allocation
from src.custody.daemon import Broker
from src.custody.policy import Policy
from src.custody.verification import FundingVerification


@pytest.fixture
def diagnostic(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, '_active', True)
    account = Account.create()
    settings = dict(x402_batch=dict(wallet_address=account.address, chain_id=84532,
                    receiver='0x' + '22' * 20, receiver_authorizer='0x' + '33' * 20,
                    withdraw_delay_seconds=86400, max_payment_micro_usd=1_000_000,
                    max_channel_micro_usd=11_000_000, lifetime_micro_usd=11_000_000,
                    max_deposit_micro_usd=6_000_000, lifetime_deposit_micro_usd=20_000_000))
    p = Policy(settings, tmp_path)
    from src.services import wallet_manager
    monkeypatch.setattr(wallet_manager, 'require_backup_confirmed', lambda address: None)
    monkeypatch.setattr(wallet_manager, '_get_wallet_row', lambda address: {'chain': 'evm'})
    calls = []
    def sign(**args):
        calls.append(args)
        return '0x' + account.sign_typed_data(domain_data=args['domain'], message_types=args['types'], message_data=args['message']).signature.hex()
    monkeypatch.setattr(wallet_manager, 'sign_batch_payment', sign)
    broker = object.__new__(Broker)
    broker.policy, broker.settings = p, {'max_wallets': 16}
    helper = FundingVerification(broker)
    yield helper, p, calls
    p.db.close()


def test_original_state_preserved_exact_retry_and_allocation(diagnostic):
    helper, p, calls = diagnostic
    p.db.execute('CREATE TABLE guided_wallet_setup(id INTEGER PRIMARY KEY,value TEXT)')
    original = json.dumps({'plan': {'id': 'original', 'state': 'needs_review'}})
    p.db.execute('INSERT INTO guided_wallet_setup VALUES(1,?)', (original,))
    p.db.commit()
    review = helper.prepare()
    assert helper.prepare() == review
    assert Allocation(p).components()['committed'] == 6_000_000
    signed = helper.sign(review['revision'])
    assert len(calls) == 2
    assert helper.sign(review['revision']) == signed
    assert len(calls) == 2
    assert Allocation(p).components()['committed'] == 6_000_000  # Fee inside allocation.
    assert p.db.execute('SELECT amount FROM usage WHERE scope="x402"').fetchone()[0] == '1'
    assert p.db.execute('SELECT value FROM guided_wallet_setup').fetchone()[0] == original
    proof = verification_probe.envelope(signed)
    assert proof['paymentRequirements']['amount'] == '1'
    assert proof['paymentPayload']['payload']['deposit']['amount'] == '6000000'
    assert p.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 2


@pytest.mark.parametrize('field,value', [('max_payment_micro_usd', 0), ('max_channel_micro_usd', 0),
    ('lifetime_micro_usd', 5_000_000), ('max_deposit_micro_usd', 5_000_000), ('lifetime_deposit_micro_usd', 5_000_000),
    ('chain_id', 8453)])
def test_policy_limits_are_not_bypassed(diagnostic, field, value):
    helper, p, calls = diagnostic
    p._base_settings['x402_batch'][field] = value
    with pytest.raises(ValueError):
        helper.prepare()
    assert not calls
    assert not p.db.execute('SELECT 1 FROM funding_verification').fetchone()
    assert not p.db.execute('SELECT 1 FROM allowance_deposits').fetchone()


def test_existing_hold_blocks_extra_deposit_without_changing_it(diagnostic):
    helper, p, calls = diagnostic
    review = helper.prepare()
    helper.sign(review['revision'])
    before = p.db.execute('SELECT * FROM allowance_deposits').fetchall()
    signatures = p.db.execute('SELECT * FROM signatures').fetchall()
    original_calls = len(calls)
    # A fresh diagnostic must not forget the original valid signed allocation.
    p.db.execute('DELETE FROM funding_verification')
    p.db.commit()
    with pytest.raises(ValueError):
        helper.prepare()
    assert p.db.execute('SELECT * FROM allowance_deposits').fetchall() == before
    assert p.db.execute('SELECT * FROM signatures').fetchall() == signatures
    assert len(calls) == original_calls



def test_digest_expiry_and_custody_role(diagnostic, monkeypatch):
    helper, p, calls = diagnostic
    review = helper.prepare()
    with pytest.raises(ValueError):
        helper.sign('changed')
    monkeypatch.setattr(time, 'time', lambda: review['authorization_deadline'] + 1)
    assert helper.status()['needs_review']
    with pytest.raises(ValueError):
        helper.sign(review['revision'])
    assert not calls
    monkeypatch.setattr(runtime, '_active', False)
    with pytest.raises(Exception):
        helper.sign(review['revision'])


def test_backup_guard(diagnostic, monkeypatch):
    helper, p, calls = diagnostic
    review = helper.prepare()
    from src.services import wallet_manager
    def refuse(_address):
        raise ValueError('Backup not confirmed')
    monkeypatch.setattr(wallet_manager, 'require_backup_confirmed', refuse)
    with pytest.raises(ValueError):
        helper.sign(review['revision'])
    assert not calls
    assert Allocation(p).components()['committed'] == 6_000_000


def test_partial_sign_failure_resumes_same_signature(diagnostic, monkeypatch):
    helper, p, calls = diagnostic
    review = helper.prepare()
    from src.services import wallet_manager
    original = wallet_manager.sign_batch_payment
    def fail_voucher(**args):
        if args['primary_type'] == 'Voucher':
            raise ValueError('Interrupted')
        return original(**args)
    monkeypatch.setattr(wallet_manager, 'sign_batch_payment', fail_voucher)
    with pytest.raises(ValueError):
        helper.sign(review['revision'])
    assert helper.status()['state'] == 'approved'
    assert len(calls) == 1
    with pytest.raises(ValueError):
        helper.cancel_unsigned(review['revision'])
    monkeypatch.setattr(wallet_manager, 'sign_batch_payment', original)
    helper.sign(review['revision'])
    assert len(calls) == 2
    assert Allocation(p).components()['committed'] == 6_000_000


def test_only_unsigned_diagnostic_cancels(diagnostic):
    helper, p, calls = diagnostic
    review = helper.prepare()
    helper.cancel_unsigned(review['revision'])
    assert Allocation(p).components()['committed'] == 0
    with pytest.raises(ValueError):
        helper.sign(review['revision'])
    assert helper.prepare()['state'] == 'cancelled'  # No hidden replacement.


def test_agent_socket_cannot_prepare_approve_or_sign_diagnostic(diagnostic):
    helper, p, calls = diagnostic
    for name in ('verification_prepare', 'verification_sign', 'verification_record', 'verification_recover'):
        with pytest.raises(ValueError, match='not available'):
            helper.broker.dispatch({'operation': name, 'arguments': {}})
    assert not calls


def test_diagnostic_result_is_not_funding_or_billing(diagnostic):
    helper, p, calls = diagnostic
    review = helper.prepare()
    helper.sign(review['revision'])
    before = p.db.execute('SELECT * FROM allowance_deposits').fetchall()
    result = dict(cdp_http=200, cdp_valid=True, cdp_reason='accepted', simulation='passed', block=123, chain=84532)
    helper.record(review['revision'], result)
    assert p.db.execute('SELECT * FROM allowance_deposits').fetchall() == before
    assert p.db.execute('SELECT 1 FROM allowance_charge_watermarks').fetchone() is None
    with pytest.raises(ValueError):
        helper.cancel_unsigned(review['revision'])
    with pytest.raises(ValueError):
        helper.record(review['revision'], {**result, 'signature': 'secret'})


@pytest.mark.parametrize('accepted', [True, False])
def test_network_allows_only_verify_and_read_calls(diagnostic, monkeypatch, accepted):
    helper, p, calls = diagnostic
    review = helper.prepare()
    signed = helper.sign(review['revision'])
    monkeypatch.setattr(verification_probe, '_headers', lambda *args: {})
    seen = []
    def respond(request):
        seen.append((request.method, str(request.url)))
        if request.url.path.endswith('/supported'):
            return httpx.Response(200, json={'kinds': [{'scheme': 'batch-settlement', 'network': 'eip155:84532', 'x402Version': 2}]})
        if request.url.path.endswith('/verify'):
            body = json.loads(request.content)
            assert body['paymentRequirements']['amount'] == '1'
            return httpx.Response(200 if accepted else 400, json={'isValid': accepted, 'invalidReason': None if accepted else 'invalid_signature'})
        body = json.loads(request.content)
        assert len(body['params']) <= 2  # No state override for the funded-wallet check.
        value = {'eth_chainId': '0x14a34', 'eth_getBlockByNumber': {'number':'0x123'}, 'eth_getCode': '0x1234', 'eth_call':'0x'}[body['method']]
        return httpx.Response(200, json={'jsonrpc':'2.0','id':1,'result':value})
    with httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=False, trust_env=False) as client:
        result = verification_probe.check(signed, {}, client)
    assert result['cdp_valid'] is accepted and result['simulation'] == 'passed'
    assert len([x for x in seen if x[1].endswith('/verify')]) == 1
    assert all('/settle' not in url for _method, url in seen)


def test_redirects_and_provider_secrets_are_not_followed_or_printed(diagnostic, monkeypatch):
    helper, p, calls = diagnostic
    signed = helper.sign(helper.prepare()['revision'])
    monkeypatch.setattr(verification_probe, '_headers', lambda *args: {})
    seen=[]
    def respond(request):
        seen.append(str(request.url))
        return httpx.Response(307, headers={'Location':'https://evil.invalid'}, content=b'sensitive secret')
    with httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=False, trust_env=False) as client:
        result=verification_probe.check(signed, {}, client)
    assert result['cdp_valid'] is None and result['simulation'] == 'unavailable'
    assert 'secret' not in json.dumps(result)
    assert not any('evil' in url for url in seen)


def test_accounting_staleness_refuses_without_a_reservation(diagnostic, monkeypatch):
    helper, p, calls = diagnostic
    def stale(*args, **kwargs):
        raise ValueError('Stale accounting')
    monkeypatch.setattr(Allocation, 'require_accounting_baseline', stale)
    from src.custody.verification import VerificationRefused
    with pytest.raises(VerificationRefused, match='Refresh verified'):
        helper.prepare()
    assert not p.db.execute('SELECT 1 FROM allowance_deposits').fetchone()
    assert not calls


def test_expiry_recovery_does_not_erase_voucher_exposure(diagnostic, monkeypatch):
    helper, p, calls = diagnostic
    review = helper.prepare()
    helper.sign(review['revision'])
    # Synthetic finality proof boundary; existing Allocation.expire has separate RPC tests.
    def expire(allocation, identifier):
        allocation.db.execute("UPDATE allowance_deposits SET state='expired_unused' WHERE identifier=?", (identifier,))
    monkeypatch.setattr(Allocation, 'expire', expire)
    helper.recover_expiry(review['revision'])
    assert Allocation(p).components()['committed'] == 1
    assert p.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 2
    assert p.db.execute("SELECT amount FROM usage WHERE scope='x402_deposits'").fetchone()[0] == '6000000'
    assert helper.status()['state'] == 'expired_unused'


def test_probe_deadline_returns_unknown_not_acceptance(monkeypatch):
    import subprocess
    def timeout(*args, **kwargs):
        assert kwargs['timeout'] == 55
        assert kwargs['stderr'] == subprocess.DEVNULL
        raise subprocess.TimeoutExpired('worker', 55)
    monkeypatch.setattr(subprocess, 'run', timeout)
    result = verification_probe.run({}, {})
    assert result['cdp_valid'] is None and result['simulation'] == 'unavailable'


def test_auth_is_bound_to_verify_and_supported_only():
    import base64
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    credentials = dict(V402_FACILITATOR_API_KEY_ID='test-key',
                       V402_FACILITATOR_API_SECRET=base64.b64encode(key.private_bytes_raw()+key.public_key().public_bytes_raw()).decode())
    header = verification_probe._headers(credentials, 'POST', '/verify')['Authorization']
    parts = header.removeprefix('Bearer ').split('.')
    key.public_key().verify(base64.urlsafe_b64decode(parts[2]+'=='), (parts[0]+'.'+parts[1]).encode())
    claims = json.loads(base64.urlsafe_b64decode(parts[1]+'=='))
    assert claims['uri'] == 'POST api.cdp.coinbase.com/platform/v2/x402/verify'
    with pytest.raises(ValueError):
        verification_probe._headers(credentials, 'POST', '/settle')


@pytest.mark.parametrize('code,supported,expected', [(200, True, True), (401, True, False), (200, False, False)])
def test_preflight_checks_auth_before_wallet_authority(monkeypatch, code, supported, expected):
    monkeypatch.setattr(verification_probe, '_headers', lambda *args: {})
    seen=[]
    def respond(request):
        seen.append((request.method, str(request.url)))
        return httpx.Response(code, json={'kinds': [{'x402Version':2, 'network':'eip155:84532', 'scheme':'batch-settlement'}] if supported else []})
    with httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=False, trust_env=False) as client:
        assert verification_probe.check_preflight({}, client) is expected
    assert seen == [('GET', verification_probe.CDP + '/supported')]


def test_envelope_in_real_isolated_worker_without_environment(diagnostic):
    """The previous validate -> wallet_manager import exited before network work."""
    import subprocess
    import sys
    from pathlib import Path
    helper, p, calls = diagnostic
    signed = helper.sign(helper.prepare()['revision'])
    server = str(Path(__file__).resolve().parents[2])
    code = '''import json,sys
sys.path.insert(0, sys.argv[1])
from src.custody.verification_probe import envelope
proof = envelope(json.load(sys.stdin))
assert proof['paymentRequirements']['amount'] == '1'
assert proof['paymentPayload']['payload']['deposit']['amount'] == '6000000'
assert 'src.services.wallet_manager' not in sys.modules
assert 'src.config.app_config' not in sys.modules
print('isolated_envelope_ok')
'''
    done = subprocess.run([sys.executable, '-I', '-c', code, server], input=json.dumps(signed),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          env={'PATH':'/usr/bin:/bin'}, cwd='/', timeout=15)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == 'isolated_envelope_ok'


@pytest.mark.parametrize('failure,reason', [('timeout','worker_timeout'), ('exit','worker_failed'), ('json','worker_response_invalid')])
def test_worker_failure_reason_is_preserved(monkeypatch, failure, reason):
    import subprocess
    def run(*args, **kwargs):
        if failure == 'timeout':
            raise subprocess.TimeoutExpired('worker', 55)
        if failure == 'exit':
            raise subprocess.CalledProcessError(1, 'worker')
        return SimpleNamespace(stdout=b'not JSON')
    monkeypatch.setattr(subprocess, 'run', run)
    result = verification_probe.run({}, {})
    assert result['cdp_reason'] == reason
    assert result['cdp_valid'] is None
