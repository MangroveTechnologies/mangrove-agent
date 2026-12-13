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
