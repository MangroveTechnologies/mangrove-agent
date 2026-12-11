"""Public synthetic runtime checks: never load keys, sign, or contact a service."""
import base64
import json


def check_identity_encoding():
    from src.shared.x402.siwx import build_siwx_header_for_wallet
    wallet = '0x' + '11' * 20
    endpoint = 'http://127.0.0.1:5013/api/v1/x402/channel-status?challenge=' + 'a' * 64
    proof = build_siwx_header_for_wallet(endpoint, wallet, 'eip155:84532',
                                       lambda **args: 'synthetic-runtime-check-not-a-signature')
    payload = json.loads(base64.b64decode(proof, validate=True))
    expected = {'domain', 'address', 'uri', 'version', 'chainId', 'type', 'nonce',
                'issuedAt', 'expirationTime', 'statement', 'signature'}
    if (set(payload) != expected or payload['address'] != wallet or payload['uri'] != endpoint
            or payload['chainId'] != 'eip155:84532'
            or payload['signature'] != 'synthetic-runtime-check-not-a-signature'):
        raise ValueError('Custody identity encoding check failed')
