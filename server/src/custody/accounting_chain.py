"""Bounded public chain evidence for custody allocation accounting."""
import json
import re
import time

from src.custody import receipt_transport

DEFAULT_CHANNEL_SALT = '0x0000000000000000000000000000000000000000000000000000000000000000'
RPC_DEFAULTS = {84532: "https://sepolia.base.org", 8453: "https://mainnet.base.org"}


class PublicChain:
    """Read-only, absolute eight-second budget; no environment credentials."""
    def __init__(self, chain):
        from src.config import app_config
        urls = getattr(app_config, 'X402_RECONCILIATION_RPC_URLS', None) or {}
        if isinstance(urls, str):
            urls = json.loads(urls)
        if not isinstance(urls, dict):
            raise ValueError('Invalid protected chain configuration')
        self.url = urls.get(f'eip155:{chain}') or RPC_DEFAULTS[chain]
        self.deadline = time.monotonic() + 8
        self.receipt_block = None

    def __call__(self, method, params):
        if method not in {'eth_chainId', 'eth_getBlockByNumber', 'eth_call', 'eth_getTransactionReceipt'}:
            raise ValueError('Only public chain reads are available')
        # Only retry an explicit replica propagation error for an immutable
        # block. Never change the evidence block or retry arbitrary failures.
        for attempt in range(3):
            body = self._request(method, params)
            if 'error' not in body:
                break
            if attempt == 2 or not self._block_unavailable(body, method, params):
                raise ValueError('Chain read did not return a verified result')
            delay = (1.0, 2.0)[attempt]
            if self.deadline - time.monotonic() <= delay:
                raise ValueError('Chain read deadline exceeded')
            time.sleep(delay)
        result = body['result']
        if method == 'eth_getTransactionReceipt' and isinstance(result, dict) and re.fullmatch(r'0x[0-9a-fA-F]+', result.get('blockNumber', '')):
            self.receipt_block = int(result['blockNumber'], 16)
        return result

    @staticmethod
    def _block_unavailable(body, method, params):
        error = body.get('error')
        if (method != 'eth_call' or len(params) != 2 or not isinstance(params[1], str)
                or not re.fullmatch(r'0x[0-9a-fA-F]+', params[1])
                or not isinstance(error, dict) or type(error.get('code')) is not int
                or error['code'] != -32001 or not isinstance(error.get('message'), str)
                or len(error['message']) > 128):
            return False
        match = re.fullmatch(r'block not found(?:: (0x[0-9a-f]+))?', error['message'].strip().casefold())
        return match is not None and (match[1] is None or int(match[1], 16) == int(params[1], 16))

    def _request(self, method, params):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError('Chain read deadline exceeded')
        response = receipt_transport.post_json(self.url, {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params},
                                               timeout_seconds=min(remaining, 4))
        response.raise_for_status()
        body = response.json()
        if (not isinstance(body, dict) or body.get('jsonrpc') != '2.0'
                or type(body.get('id')) is not int or body['id'] != 1
                or ('error' in body) == ('result' in body)):
            raise ValueError('Chain read did not return a verified result')
        if time.monotonic() >= self.deadline:
            raise ValueError('Chain read deadline exceeded')
        return body

    def close(self):
        pass  # Each bounded transport child closes and reaps its own connection.


def chain_context(wallet, service_terms=None):
    from eth_utils import to_checksum_address
    from x402.mechanisms.evm.batch_settlement.types import ChannelConfig
    from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id

    from src.config import app_config
    from src.services.x402_inspection import TOKENS
    network = str(app_config.X402_NETWORK)
    if network not in {'eip155:84532', 'eip155:8453'}:
        raise ValueError('Unsupported protected network')
    chain = int(network.split(':')[1])
    selected = service_terms or {'pay_to': app_config.X402_PAY_TO,
        'receiver_authorizer': app_config.X402_BATCH_RECEIVER_AUTHORIZER,
        'withdraw_delay_seconds': app_config.X402_BATCH_WITHDRAW_DELAY}
    payee = to_checksum_address(selected['pay_to'])
    authorizer = to_checksum_address(selected['receiver_authorizer'])
    token = TOKENS[network]
    config = dict(payer=to_checksum_address(wallet), payerAuthorizer=to_checksum_address(wallet), receiver=payee,
                  receiverAuthorizer=authorizer, token=to_checksum_address(token),
                  withdrawDelay=int(selected['withdraw_delay_seconds']), salt=selected.get('channel_salt', DEFAULT_CHANNEL_SALT))
    channel = compute_channel_id(ChannelConfig.from_dict(config), network).lower()
    return chain, token, channel


def read_balances(wallet, service_terms=None, finalized=False):
    from eth_abi import decode
    from eth_utils import keccak
    from x402.mechanisms.evm.batch_settlement.constants import BATCH_SETTLEMENT_ADDRESS
    chain, token, channel = chain_context(wallet, service_terms)
    rpc = PublicChain(chain)
    if int(rpc('eth_chainId', []), 16) != chain:
        raise ValueError('Chain identity differs from the selected network')
    block = rpc('eth_getBlockByNumber', ['finalized' if finalized else 'latest', False])
    if not isinstance(block, dict) or not re.fullmatch(r'0x[0-9a-fA-F]+', block.get('number', '')):
        raise ValueError('Chain block is unavailable')
    def call(to, data):
        result = rpc('eth_call', [{'to': to, 'data': data}, block['number']])
        if not isinstance(result, str) or not re.fullmatch(r'0x[0-9a-fA-F]+', result):
            raise ValueError('Token balance is unavailable')
        return bytes.fromhex(result[2:])
    balance, = decode(['uint256'], call(token, '0x70a08231' + wallet[2:].lower().rjust(64, '0')))
    deposited, claimed = decode(['uint128', 'uint128'], call(BATCH_SETTLEMENT_ADDRESS,
        '0x' + keccak(text='channels(bytes32)')[:4].hex() + channel[2:]))
    if claimed > deposited:
        raise ValueError('Escrow chain state is inconsistent')
    extra = {}
    if finalized:
        _amount, withdrawal = decode(['uint128', 'uint40'], call(BATCH_SETTLEMENT_ADDRESS,
            '0x' + keccak(text='pendingWithdrawals(bytes32)')[:4].hex() + channel[2:]))
        extra = {'escrow_deposited_micro_usd': deposited, 'escrow_claimed_micro_usd': claimed,
                 'withdraw_requested_at': withdrawal}
    return {**extra, 'state': 'verified', 'wallet_micro_usd': balance, 'escrow_onchain_micro_usd': deposited - claimed,
            'checked_at': int(time.time()), 'token_address': token, 'block_number': int(block['number'], 16)}
