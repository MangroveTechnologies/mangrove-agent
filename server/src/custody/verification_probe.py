"""Bounded verification-only network worker. No transaction submission interface."""
import base64
import json
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path

CDP = 'https://api.cdp.coinbase.com/platform/v2/x402'
RPC = 'https://sepolia.base.org'
MAX_BYTES = 32768


def validate_result(result):
    if (not isinstance(result, dict) or set(result) != {'cdp_http', 'cdp_valid', 'cdp_reason', 'simulation', 'block', 'chain'}
            or type(result['cdp_http']) is not int or not 0 <= result['cdp_http'] <= 599
            or result['cdp_valid'] is not None and type(result['cdp_valid']) is not bool
            or not isinstance(result['cdp_reason'], str) or not re.fullmatch(r'[A-Za-z0-9_]{0,160}', result['cdp_reason'])
            or result['simulation'] not in {'passed', 'reverted', 'unavailable'}
            or type(result['block']) is not int or result['block'] < 0 or result['chain'] != 84532):
        raise ValueError('Invalid public verification result')


def load_credentials(path):
    with open(path, 'rb') as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError('Configuration too large')
    config = json.loads(raw)
    if config.get('V402_FACILITATOR_URL', '').rstrip('/') != CDP:
        raise ValueError('Expected the CDP x402 facilitator')
    result = {key: config[key] for key in ('V402_FACILITATOR_API_KEY_ID', 'V402_FACILITATOR_API_SECRET')}
    for value in result.values():
        if not isinstance(value, str) or not value or value.startswith('secret:'):
            raise ValueError('Local CDP API credentials are unavailable')
    # Check key shape before any custody approval/signing.
    _headers(result, 'GET', '/supported')
    return result


def _headers(credentials, method, path):
    if (method, path) not in {('GET', '/supported'), ('POST', '/verify')}:
        raise ValueError('Only CDP discovery and verification are permitted')
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key_id = credentials['V402_FACILITATOR_API_KEY_ID']
    key = base64.b64decode(credentials['V402_FACILITATOR_API_SECRET'], validate=True)
    if len(key) != 64:
        raise ValueError('Expected an Ed25519 CDP API credential')
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value, separators=(',', ':')).encode()).rstrip(b'=')
    now = int(time.time())
    header = part({'alg': 'EdDSA', 'typ': 'JWT', 'kid': key_id, 'nonce': secrets.token_hex(16)})
    payload = part({'sub': key_id, 'iss': 'cdp', 'nbf': now, 'exp': now + 120,
                    'uri': method + ' api.cdp.coinbase.com/platform/v2/x402' + path})
    unsigned = header + b'.' + payload
    signature = Ed25519PrivateKey.from_private_bytes(key[:32]).sign(unsigned)
    return {'Authorization': 'Bearer ' + (unsigned + b'.' + base64.urlsafe_b64encode(signature).rstrip(b'=')).decode()}


def envelope(signed):
    from src.custody.batch import validate
    body = signed['body']
    dep, vou = body['deposit'], body['voucher']
    dc, config, amount, chain = validate(**dep)
    vc, other, fee, vchain = validate(**vou)
    if (chain != 84532 or vchain != chain or dc != vc or config != other or amount != 6_000_000 or fee != 1
            or body['purpose'] != 'cdp_verify_only_funding_charge'):
        raise ValueError('Unexpected diagnostic terms')
    for field in ('deposit_signature', 'voucher_signature'):
        if not isinstance(signed[field], str) or not re.fullmatch(r'0x[0-9a-fA-F]{130}', signed[field]):
            raise ValueError('Expected an EOA signature')
    requirements = dict(scheme='batch-settlement', network='eip155:84532', asset=config['token'], amount='1',
                        payTo=config['receiver'], maxTimeoutSeconds=600,
                        extra=dict(receiverAuthorizer=config['receiverAuthorizer'], withdrawDelay=config['withdrawDelay'],
                                   name='USDC', version='2', assetTransferMethod='eip3009'))
    auth = dict(validAfter=str(dep['message']['validAfter']), validBefore=str(dep['message']['validBefore']),
                salt=dep['deposit_salt'], signature=signed['deposit_signature'])
    payload = dict(type='deposit', channelConfig=config,
                   voucher=dict(channelId=dc, maxClaimableAmount='1', signature=signed['voucher_signature']),
                   deposit=dict(amount='6000000', authorization=dict(erc3009Authorization=auth)))
    return dict(x402Version=2, paymentPayload=dict(x402Version=2, accepted=requirements, payload=payload),
                paymentRequirements=requirements)


def preflight(credentials):
    """Authenticate before reserving allowance or requesting wallet signatures."""
    worker = Path(__file__).resolve().parents[3] / 'scripts/custody-verify-funding.py'
    try:
        done = subprocess.run([sys.executable, '-I', str(worker), '--worker'],
                              input=json.dumps({'preflight': True, 'credentials': credentials}).encode(),
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20,
                              cwd='/', env={'PATH': '/usr/bin:/bin'}, check=True)
        return json.loads(done.stdout) == {'preflight': True}
    except Exception:
        return False


def check_preflight(credentials, client):
    with client.stream('GET', CDP + '/supported', headers=_headers(credentials, 'GET', '/supported')) as response:
        raw = bytearray()
        for chunk in response.iter_bytes():
            raw.extend(chunk)
            if len(raw) > MAX_BYTES:
                return False
        if response.status_code != 200:
            return False
        supported = json.loads(raw)
    return any(k.get('x402Version') == 2 and k.get('scheme') == 'batch-settlement'
               and k.get('network') == 'eip155:84532' for k in supported.get('kinds', []))


def check(signed, credentials, client):
    from eth_abi import encode
    from web3 import Web3
    from x402.mechanisms.evm.batch_settlement.abi import BATCH_SETTLEMENT_ABI
    from x402.mechanisms.evm.batch_settlement.constants import (
        BATCH_SETTLEMENT_ADDRESS,
        ERC3009_DEPOSIT_COLLECTOR_ADDRESS,
    )
    proof = envelope(signed)
    result = dict(cdp_http=0, cdp_valid=None, cdp_reason='not_checked', simulation='unavailable', block=0, chain=84532)
    def request(method, url, **kwargs):
        if (method, url) not in {('GET', CDP + '/supported'), ('POST', CDP + '/verify'), ('POST', RPC)}:
            raise ValueError('Endpoint not allowed')
        with client.stream(method, url, **kwargs) as response:
            raw = bytearray()
            for chunk in response.iter_bytes():
                raw.extend(chunk)
                if len(raw) > MAX_BYTES:
                    raise ValueError('Response too large')
            return response.status_code, json.loads(raw)
    try:
        code, supported = request('GET', CDP + '/supported', headers=_headers(credentials, 'GET', '/supported'))
        req = proof['paymentRequirements']
        matches = [kind for kind in supported.get('kinds', []) if kind.get('x402Version') == 2
                   and kind.get('network') == req['network'] and kind.get('scheme') == 'batch-settlement']
        if code != 200 or not matches:
            raise ValueError('No supported batch scheme')
        authorities = [k.get('extra', {}).get('receiverAuthorizer') for k in matches]
        if any(a is not None and a.lower() != req['extra']['receiverAuthorizer'].lower() for a in authorities):
            result['cdp_reason'] = 'receiver_authorizer_mismatch'
        else:
            code, reply = request('POST', CDP + '/verify', headers=_headers(credentials, 'POST', '/verify'), json=proof)
            result['cdp_http'] = code
            value = reply.get('isValid')
            if type(value) is bool and (value is False or (code == 200 and not reply.get('invalidReason'))):
                result['cdp_valid'] = value
            reason = reply.get('invalidReason') or ('accepted' if result['cdp_valid'] else 'verification_unavailable')
            result['cdp_reason'] = reason if isinstance(reason, str) and re.fullmatch(r'[A-Za-z0-9_]{1,160}', reason) else 'provider_reason_withheld'
    except Exception:
        result['cdp_reason'] = 'verification_unavailable'
    try:
        def rpc(method, params):
            if method not in {'eth_chainId', 'eth_getBlockByNumber', 'eth_getCode', 'eth_call'}:
                raise ValueError('Read-only RPC required')
            code, value = request('POST', RPC, json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})
            if code != 200 or ('result' in value) == ('error' in value):
                raise ValueError('RPC unavailable or contradictory')
            return value
        if int(rpc('eth_chainId', [])['result'], 16) != 84532:
            raise ValueError('Wrong simulation chain')
        block = rpc('eth_getBlockByNumber', ['latest', False])['result']
        result['block'] = int(block['number'], 16)
        config = proof['paymentPayload']['payload']['channelConfig']
        for contract in (BATCH_SETTLEMENT_ADDRESS, ERC3009_DEPOSIT_COLLECTOR_ADDRESS, config['token']):
            if len(rpc('eth_getCode', [contract, block['number']])['result']) <= 2:
                raise ValueError('Contract not deployed')
        dep = signed['body']['deposit']
        data = encode(['uint256', 'uint256', 'uint256', 'bytes'],
                      [dep['message']['validAfter'], dep['message']['validBefore'], int(dep['deposit_salt'], 16),
                       bytes.fromhex(signed['deposit_signature'][2:])])
        values = tuple(config[k] for k in ('payer', 'payerAuthorizer', 'receiver', 'receiverAuthorizer', 'token', 'withdrawDelay'))
        values += (bytes.fromhex(config['salt'][2:]),)
        abi = Web3().eth.contract(address=BATCH_SETTLEMENT_ADDRESS, abi=BATCH_SETTLEMENT_ABI)
        calldata = abi.encode_abi('deposit', args=[values, 6_000_000, ERC3009_DEPOSIT_COLLECTOR_ADDRESS, data])
        reply = rpc('eth_call', [{'from': config['payer'], 'to': BATCH_SETTLEMENT_ADDRESS, 'data': calldata}, block['number']])
        if reply.get('result') == '0x':
            result['simulation'] = 'passed'
        elif isinstance(reply.get('error'), dict) and reply['error'].get('code') == 3:
            result['simulation'] = 'reverted'
    except Exception:
        pass  # Fixed unavailable result; never expose signatures, credentials or provider bodies.
    validate_result(result)
    return result


def run(signed, credentials):
    worker = Path(__file__).resolve().parents[3] / 'scripts/custody-verify-funding.py'
    payload = json.dumps(dict(signed=signed, credentials=credentials)).encode()
    if len(payload) > MAX_BYTES:
        raise ValueError('Diagnostic request too large')
    try:
        done = subprocess.run([sys.executable, '-I', str(worker), '--worker'], input=payload,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=55,
                              cwd='/', env={'PATH': '/usr/bin:/bin'}, check=True)
        result = json.loads(done.stdout)
        validate_result(result)
        return result
    except subprocess.TimeoutExpired:
        reason = 'worker_timeout'
    except subprocess.CalledProcessError:
        reason = 'worker_failed'
    except OSError:
        reason = 'worker_unavailable'
    except (ValueError, TypeError, KeyError):
        reason = 'worker_response_invalid'
    return dict(cdp_http=0, cdp_valid=None, cdp_reason=reason,
                simulation='unavailable', block=0, chain=84532)
