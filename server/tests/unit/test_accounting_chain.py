"""Read-only chain evidence stays bounded and bound to the protected network."""
from unittest.mock import Mock

import httpx
import pytest
from eth_abi import encode
from src.config import app_config
from src.custody import accounting_chain as chain


@pytest.fixture
def wallet(monkeypatch):
    for name, value in dict(X402_NETWORK='eip155:84532', X402_PAY_TO='0x' + '22' * 20,
                            X402_BATCH_RECEIVER_AUTHORIZER='0x' + '22' * 20,
                            X402_BATCH_WITHDRAW_DELAY=86400).items():
        monkeypatch.setattr(app_config, name, value)
    return '0x' + '11' * 20


def test_wrong_chain_cannot_supply_balance(wallet, monkeypatch):
    monkeypatch.setattr(chain, 'PublicChain', lambda _: lambda method, params: '0x1')
    with pytest.raises(ValueError, match='identity'):
        chain.read_balances(wallet)


def test_same_address_has_independent_sepolia_and_mainnet_balances(wallet, monkeypatch):
    observed = []
    def public(chain_id):
        observed.append(chain_id)
        def rpc(method, params):
            if method == 'eth_chainId':
                return hex(chain_id)
            if method == 'eth_getBlockByNumber':
                return {'number': '0x100'}
            if params[0]['data'].startswith('0x70a08231'):
                token = ('0x036CbD53842c5426634e7929541eC2318f3dCF7e' if chain_id == 84532
                         else '0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913')
                assert params[0]['to'].lower() == token.lower()
                return '0x' + encode(['uint256'], [9_000_000 if chain_id == 84532 else 0]).hex()
            return '0x' + encode(['uint128', 'uint128'], [0, 0]).hex()
        return rpc
    monkeypatch.setattr(chain, 'PublicChain', public)
    for network, expected in [('eip155:84532', 9_000_000), ('eip155:8453', 0), ('eip155:84532', 9_000_000)]:
        monkeypatch.setattr(app_config, 'X402_NETWORK', network)
        assert chain.read_balances(wallet)['wallet_micro_usd'] == expected
    assert observed == [84532, 8453, 84532]


def test_balance_reads_exact_wallet_token_and_single_block(wallet, monkeypatch):
    chain_id, token, _ = chain.chain_context(wallet)
    calls = []

    def rpc(method, params):
        calls.append((method, params))
        if method == 'eth_chainId':
            return hex(chain_id)
        if method == 'eth_getBlockByNumber':
            return {'number': '0x100'}
        if params[0]['to'].lower() == token.lower():
            assert params[0]['data'] == '0x70a08231' + wallet[2:].rjust(64, '0')
            return '0x' + encode(['uint256'], [20_000_000]).hex()
        return '0x' + encode(['uint128', 'uint128'], [3_000_000, 1_000_000]).hex()

    monkeypatch.setattr(chain, 'PublicChain', lambda _: rpc)
    result = chain.read_balances(wallet)
    assert result['wallet_micro_usd'] == 20_000_000
    assert result['escrow_onchain_micro_usd'] == 2_000_000
    assert all(params[1] == '0x100' for method, params in calls if method == 'eth_call')


def test_rpc_rejects_mutations_and_expired_absolute_budget(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(chain.time, 'monotonic', lambda: clock[0])
    post = Mock(return_value=httpx.Response(200, json={'jsonrpc': '2.0', 'id': 1, 'result': '0x14a34'},
                                           request=httpx.Request('POST', 'https://example.com')))
    monkeypatch.setattr(chain.receipt_transport, 'post_json', post)
    rpc = chain.PublicChain(84532)
    with pytest.raises(ValueError, match='public chain reads'):
        rpc('eth_sendRawTransaction', ['synthetic'])
    post.assert_not_called()
    clock[0] = 107
    assert rpc('eth_chainId', []) == '0x14a34'
    assert post.call_args.kwargs['timeout_seconds'] == 1
    clock[0] = 109
    with pytest.raises(ValueError, match='deadline'):
        rpc('eth_chainId', [])
    assert post.call_count == 1


@pytest.mark.parametrize('body', [{'id': 1, 'result': 'x'}, {'jsonrpc': '2.0', 'id': 2, 'result': 'x'},
                                 {'jsonrpc': '2.0', 'id': 1, 'error': 'private'}, []])
def test_rpc_rejects_unverified_envelopes(monkeypatch, body):
    monkeypatch.setattr(chain.receipt_transport, 'post_json', lambda *a, **k:
                        httpx.Response(200, json=body, request=httpx.Request('POST', 'https://example.com')))
    with pytest.raises(ValueError, match='verified result'):
        chain.PublicChain(84532)('eth_chainId', [])


@pytest.fixture
def rpc_clock(monkeypatch):
    clock = [100.0]
    delays = []
    monkeypatch.setattr(chain.time, 'monotonic', lambda: clock[0])
    def sleep(seconds):
        delays.append(seconds)
        clock[0] += seconds
    monkeypatch.setattr(chain.time, 'sleep', sleep)
    return clock, delays


def rpc_response(**body):
    return httpx.Response(200, json={'jsonrpc': '2.0', 'id': 1, **body},
                          request=httpx.Request('POST', 'https://example.com'))


def test_head_lag_retries_same_pinned_block_then_succeeds(monkeypatch, rpc_clock):
    post = Mock(side_effect=[rpc_response(error={'code': -32001, 'message': 'block not found: 0x100'}),
                             rpc_response(result='0x123')])
    monkeypatch.setattr(chain.receipt_transport, 'post_json', post)
    params = [{'to': '0x' + '1'*40, 'data': '0x70a08231'}, '0x100']
    assert chain.PublicChain(8453)('eth_call', params) == '0x123'
    assert rpc_clock[1] == [1.0]
    assert post.call_count == 2
    assert all(call.args[1]['params'] == params for call in post.call_args_list)


def test_head_lag_exhaustion_is_bounded_and_unavailable(monkeypatch, rpc_clock):
    post = Mock(return_value=rpc_response(error={'code': -32001, 'message': 'block not found'}))
    monkeypatch.setattr(chain.receipt_transport, 'post_json', post)
    with pytest.raises(ValueError, match='verified result'):
        chain.PublicChain(8453)('eth_call', [{}, '0x100'])
    assert post.call_count == 3
    assert rpc_clock[1] == [1.0, 2.0]


@pytest.mark.parametrize('method,params,error,extra', [
    ('eth_call', [{}, 'latest'], {'code': -32001, 'message': 'block not found'}, {}),
    ('eth_call', [{}, '0x100'], {'code': -32001, 'message': 'block not found: 0x101'}, {}),
    ('eth_call', [{}, '0x100'], {'code': -32000, 'message': 'execution reverted'}, {}),
    ('eth_call', [{}, '0x100'], {'code': -32001, 'message': 'block not found private detail'}, {}),
    ('eth_chainId', [], {'code': -32001, 'message': 'block not found'}, {}),
    ('eth_call', [{}, '0x100'], {'code': -32001, 'message': 'block not found'}, {'result': '0x1'}),
    ('eth_call', [{}, '0x100'], {'code': -32001, 'message': 'block not found'}, {'id': True}),
])
def test_only_verified_pinned_block_propagation_errors_retry(monkeypatch, rpc_clock, method, params, error, extra):
    post = Mock(return_value=rpc_response(error=error, **extra))
    monkeypatch.setattr(chain.receipt_transport, 'post_json', post)
    with pytest.raises(ValueError, match='verified result'):
        chain.PublicChain(8453)(method, params)
    assert post.call_count == 1
    assert rpc_clock[1] == []


def test_retry_does_not_extend_shared_deadline(monkeypatch, rpc_clock):
    clock, delays = rpc_clock
    def post(*args, **kwargs):
        clock[0] += 3.5
        return rpc_response(error={'code': -32001, 'message': 'block not found'})
    request = Mock(side_effect=post)
    monkeypatch.setattr(chain.receipt_transport, 'post_json', request)
    rpc = chain.PublicChain(8453)
    with pytest.raises(ValueError, match='deadline'):
        rpc('eth_call', [{}, '0x100'])
    assert clock[0] == rpc.deadline
    assert request.call_count == 2
    assert delays == [1.0]
    assert request.call_args.kwargs['timeout_seconds'] == 3.5
