"""Real synthetic identity signing; no installed wallets, network, or approvals."""
import time

import pytest
from eth_account import Account
from eth_account.messages import encode_defunct

from src.custody import runtime
from src.custody.policy import canonical
from src.shared.x402.siwx import build_siwx_header_for_wallet, format_eip4361
from tests.unit.test_custody_allocation import allocation, channel  # noqa: F401


@pytest.fixture
def identity(allocation, monkeypatch):
    from src.config import app_config
    from src.custody.spending_approvals import SpendingApprovals
    from src.services import wallet_manager
    from src.shared.clients import mangrove
    a, ch, key = allocation
    origin = 'https://example.com'
    monkeypatch.setattr(runtime, '_active', True)
    monkeypatch.setattr(SpendingApprovals, '_destination', lambda _: (origin, 'unused'))
    monkeypatch.setattr(mangrove, '_payment_destination', lambda _: {'base_url': origin + '/api/v1'})
    monkeypatch.setattr(app_config, 'X402_NETWORK', 'eip155:84532')
    monkeypatch.setattr(app_config, 'X402_PAY_TO', ch[1]['receiver'])
    monkeypatch.setattr(wallet_manager, '_get_wallet_row', lambda address:
                        {'chain': 'evm', 'chain_id': 84532} if address.lower() == ch[0].address.lower() else None)
    monkeypatch.setattr(wallet_manager, '_load_secret', lambda _: ch[0].key.hex())
    service = dict(version=1, algorithm='Ed25519', public_key=key.public_key().public_bytes_raw().hex(),
                   service_origin=origin, chain_id=84532, pay_to=ch[1]['receiver'].lower(),
                   receiver_authorizer=ch[1]['receiverAuthorizer'], withdraw_delay_seconds=86400,
                   challenge='a'*64)
    service['signature'] = key.sign(('Mangrove custody enrollment v1\n' + canonical(service)).encode()).hex()
    monkeypatch.setattr(app_config, 'CUSTODY_SERVICE_METADATA', service, raising=False)
    with a.db:
        challenge = a.challenge(wallet=ch[0].address, chain=84532, origin=origin)
    args = {}
    def capture(**values):
        args.update(values)
        return '0x' + '11'*65
    endpoint = origin + '/api/v1/x402/channel-status?challenge=' + challenge
    build_siwx_header_for_wallet(endpoint, ch[0].address, 'eip155:84532', capture)
    return a, ch, args, service


@pytest.mark.parametrize('legacy', [False, True])
def test_accounting_identity_works_without_spending_enrollment(identity, legacy):
    from src.services import wallet_manager
    a, ch, args, _ = identity
    if not legacy:
        a.policy._base_settings.pop('x402')
        a.policy._base_settings.pop('x402_batch')
    before = canonical(a.policy.settings), a.components(), a.db.execute('SELECT * FROM usage').fetchall()
    signature = a.policy.sign('sign_accounting_identity', args,
                              lambda: wallet_manager.sign_siwx_message(**args))
    message = format_eip4361(domain=args['domain'], address=args['wallet_address'], uri=args['uri'],
                            version='1', chain_id=84532, nonce=args['nonce'], issued_at=args['issued_at'],
                            expiration_time=args['expiration_time'], statement='Sign in to MangroveAI')
    assert Account.recover_message(encode_defunct(text=message), signature=signature) == ch[0].address
    assert before == (canonical(a.policy.settings), a.components(), a.db.execute('SELECT * FROM usage').fetchall())
    assert a.db.execute('SELECT count(*) FROM wallet_enrollment').fetchone()[0] == 0
    with pytest.raises(Exception):
        a.policy.sign('sign_siwx_message', args, lambda: pytest.fail('general identity signed'))


@pytest.mark.parametrize('problem', ['path', 'query', 'challenge', 'expired_challenge', 'future_challenge',
                                    'origin', 'network', 'wallet', 'metadata_signature', 'metadata_scope',
                                    'wrong_wallet_network', 'outside_custody'])
def test_accounting_identity_refuses_before_signing(identity, monkeypatch, problem):
    from src.services import wallet_manager
    a, ch, args, service = identity
    if problem == 'path':
        args['uri'] = 'https://example.com/api/x402/tool'
    elif problem == 'query':
        args['uri'] += '&extra=1'
    elif problem == 'challenge':
        args['uri'] = 'https://example.com/api/v1/x402/channel-status?challenge=' + '0'*64
    elif problem in {'expired_challenge', 'future_challenge'}:
        with a.db:
            a.db.execute('UPDATE allowance_accounting SET challenge_at=?',
                         (int(time.time()) + (5 if problem == 'future_challenge' else -61),))
    elif problem == 'origin':
        args['domain'] = 'evil.example'
        args['uri'] = args['uri'].replace('example.com', 'evil.example')
    elif problem == 'network':
        args['chain'] = 'eip155:8453'
    elif problem == 'wallet':
        args['wallet_address'] = '0x' + '99'*20
    elif problem == 'metadata_signature':
        service['signature'] = '00'*64
    elif problem == 'metadata_scope':
        service['service_origin'] = 'https://evil.example'
    elif problem == 'wrong_wallet_network':
        monkeypatch.setattr(wallet_manager, '_get_wallet_row', lambda _: {'chain': 'evm', 'chain_id': 8453})
    elif problem == 'outside_custody':
        monkeypatch.setattr(runtime, '_active', False)
    before = a.components()
    with pytest.raises(Exception):
        a.policy.sign('sign_accounting_identity', args, lambda: pytest.fail('invalid proof signed'))
    assert a.components() == before


def test_internal_accounting_signer_is_not_an_agent_rpc(identity):
    from src.custody.daemon import Broker
    a, _, args, _ = identity
    broker = object.__new__(Broker)
    broker.settings = {}
    broker.policy = a.policy
    with pytest.raises(ValueError, match='not available'):
        broker.dispatch({'operation': 'sign_accounting_identity', 'arguments': args})


def test_exact_identity_retry_never_signs_twice_and_rechecks_challenge(identity):
    a, _, args, _ = identity
    result = a.policy.sign('sign_accounting_identity', args, lambda: 'synthetic-proof')
    assert a.policy.sign('sign_accounting_identity', args, lambda: pytest.fail('signed twice')) == result
    with a.db:
        a.db.execute('UPDATE allowance_accounting SET challenge=?', ('f'*64,))
    with pytest.raises(ValueError, match='challenge'):
        a.policy.sign('sign_accounting_identity', args, lambda: pytest.fail('stale proof signed'))


def test_accounting_can_recover_visibility_without_reactivating_invalid_enrollment(identity):
    a, ch, args, service = identity
    review = dict(wallet_address=ch[0].address.lower(), chain_id=84532,
                  service_origin=service['service_origin'], payee=service['pay_to'],
                  per_payment_micro_usd=1000000)
    with a.db:
        a.db.execute('INSERT INTO wallet_enrollment VALUES(1,?,?)', (canonical(review), 'obsolete-base'))
    before = canonical(a.policy.settings), a.components()
    assert a.policy.settings['identity_wallets'] == []
    assert a.policy.settings['x402']['lifetime_micro_usd'] == 0
    a.policy.sign('sign_accounting_identity', args, lambda: 'synthetic-proof')
    assert before == (canonical(a.policy.settings), a.components())
