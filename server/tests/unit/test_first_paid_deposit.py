"""Offline first-tool funding: actual SDK, real signatures, encrypted SQLite."""
import base64
import json

import httpx
import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data
from x402.mechanisms.evm.batch_settlement.types import ChannelConfig
from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id
from x402.schemas import PaymentRequired, PaymentRequirements

from src.services import batch_payer, payment_operations, spend_service
from src.services import batch_payment_service as service
from src.services.batch_channels import ChannelUnavailable
from tests.unit.test_batch_channels import storage, terms  # noqa: F401


@pytest.mark.parametrize('failure', ['none', 'deposit_response_lost', 'voucher_response_lost', 'unapproved', 'zero', 'legacy', 'expired', 'limit', 'verification_refused'])
def test_first_tool_uses_original_approved_deposit_and_real_price(storage, terms, monkeypatch, tmp_path, failure):  # noqa: F811
    from src.config import app_config
    from src.custody import client as custody_client
    from src.custody.policy import Policy, digest
    from src.services import wallet_manager, x402_payer
    account = Account.create()
    config = {**terms[1], 'payer': account.address, 'payerAuthorizer': account.address}
    network = terms[0]
    key = compute_channel_id(ChannelConfig.from_dict(config), network).lower()
    monkeypatch.setattr(app_config, 'X402_BATCH_ENABLED', True)
    monkeypatch.setattr(app_config, 'X402_NETWORK', network)
    monkeypatch.setattr(service, '_identity', lambda: (account.address, network))
    monkeypatch.setattr(service, '_endpoint', lambda _: 'https://mangrove.example/api/v1/x402/channel-status')
    monkeypatch.setattr(service, 'status', lambda *, accounting=False: {'channels': []})
    monkeypatch.setattr(service, '_deposit_terms', lambda *_, **kwargs: ({'amount': '0'}, config, key))
    monkeypatch.setattr(service, 'channel_chain_state', lambda *_: {'balance': '0', 'totalClaimed': '0', 'withdrawRequestedAt': 0})
    prepared = service.prepare_deposit(amount_usdc='6', funding_mode=None if failure == 'legacy' else 'first_paid_tool')
    approval = prepared['approvalRequest']
    monkeypatch.setattr(service, 'deposit_approval_status', lambda _: {'state': 'pending' if failure == 'unapproved' else 'approved'})
    monkeypatch.setattr(custody_client, 'call', lambda *_: {'selected_wallet': account.address, 'chain_id': 84532,
        'service_origin': 'https://mangrove.example', 'limits': {'max_payment_micro_usd': 1000}})
    if failure == 'expired':
        monkeypatch.setattr(service.time, 'time', lambda: approval['arguments']['message']['validBefore'] + 1)
    custody = Policy({'x402_batch': {'wallet_address': account.address, 'chain_id': 84532,
        'receiver': config['receiver'], 'receiver_authorizer': config['receiverAuthorizer'],
        'withdraw_delay_seconds': 86400, 'max_payment_micro_usd': 1000, 'max_channel_micro_usd': 6000000,
        'lifetime_micro_usd': 6000000, 'max_deposit_micro_usd': 6000000, 'lifetime_deposit_micro_usd': 6000000}}, tmp_path)
    import time
    custody.db.execute('INSERT INTO approvals(digest,created_at) VALUES(?,?)', (digest(approval), int(time.time())))
    custody.db.commit()
    calls = []
    def sign(**args):
        args = {**args, 'message': {k: '0x' + v.hex() if isinstance(v, bytes) else v for k, v in args['message'].items()}}
        calls.append(args)
        signed = custody.sign('sign_batch_payment', args, lambda: '0x' + account.sign_typed_data(
            domain_data=args['domain'], message_types=args['types'], message_data=args['message']).signature.hex())
        if (failure == 'deposit_response_lost' and len(calls) == 1 or failure == 'voucher_response_lost' and len(calls) == 2):
            raise TimeoutError('Synthetic lost custody response')
        return bytes.fromhex(signed[2:])
    monkeypatch.setattr(wallet_manager, 'sign_batch_payment', sign)
    # Setup's submit action never signs or transfers new-mode deposits.
    if failure != 'legacy':
        assert service.submit_deposit(prepared['depositId'])['state'] == 'awaiting_tool'
        assert not calls
    operation, _ = payment_operations.begin(payment_operations.fingerprint(
        account.address, network, 'POST', 'https://mangrove.example/tool', b'{}'))
    token = payment_operations.current_operation.set(operation['id'])
    try:
        signer = x402_payer.CustodialSigner(account.address, resource='https://mangrove.example/mcp')
        client = x402_payer.build_sync_payment_client(account.address, signer=signer)
        price = '0' if failure == 'zero' else '1001' if failure == 'limit' else '1000'
        requirements = PaymentRequirements(scheme='batch-settlement', network=network, amount=price,
            asset=config['token'], pay_to=config['receiver'], max_timeout_seconds=600,
            extra={'receiverAuthorizer': config['receiverAuthorizer'], 'withdrawDelay': 86400})
        challenge = PaymentRequired(x402_version=2, accepts=[requirements])
        if failure in {'unapproved', 'zero', 'legacy', 'expired', 'limit'}:
            with pytest.raises(ChannelUnavailable):
                client.create_payment_payload(challenge)
            assert not calls
            return
        if failure.endswith('_lost'):
            with pytest.raises(TimeoutError):
                client.create_payment_payload(challenge)
            batch_payer.restore_prepared_proof(operation['id'])
            with spend_service._budget_transaction() as conn:
                headers = payment_operations.unseal(conn.execute('SELECT payment_headers FROM x402_operations WHERE id=?',
                    (operation['id'],)).fetchone()[0])
            payload = json.loads(base64.b64decode(headers['headers']['PAYMENT-SIGNATURE']))['payload']
        else:
            payload = client.create_payment_payload(challenge).payload
        assert payload['type'] == 'deposit'
        assert payload['deposit']['amount'] == '6000000'
        assert payload['voucher']['maxClaimableAmount'] == '1000'
        assert payload['deposit']['authorization']['erc3009Authorization']['salt'] == approval['arguments']['deposit_salt']
        for signed in calls:
            signature = (payload['voucher']['signature'] if signed['primary_type'] == 'Voucher' else
                payload['deposit']['authorization']['erc3009Authorization']['signature'])
            encoded = encode_typed_data(domain_data=signed['domain'], message_types=signed['types'], message_data=signed['message'])
            assert Account.recover_message(encoded, signature=signature) == account.address
        with spend_service._budget_transaction() as conn:
            row = conn.execute('SELECT * FROM x402_batch_deposits WHERE id=?', (prepared['depositId'],)).fetchone()
        assert payment_operations.unseal(row['request'])['approval'] == approval
        assert payment_operations.unseal(row['request'])['toolOperationId'] == operation['id']
        assert payment_operations.unseal(row['payload']) == payload
        assert row['state'] == 'signed'
        for state, ready in [('funding_confirming', False), ('funding_submitting', False), ('review', False), ('funded', True), ('funding_prepared', True)]:
            monkeypatch.setattr(service, 'request', lambda *a, **k: (200, {'state': state}))
            assert batch_payer.funded_replay_ready(operation['id']) is ready
        for code, body, ready in [(404, {'state': 'not_found'}, True), (401, {}, False), (503, {}, False), (404, {}, False)]:
            monkeypatch.setattr(service, 'request', lambda *a, **k: (code, body))
            assert batch_payer.funded_replay_ready(operation['id']) is ready
        if failure == 'none':
            # Crash after durable proof, before the first HTTP send. The actual
            # tracked entrypoint must replay that proof/body/identity unchanged.
            import asyncio
            batch_payer.restore_prepared_proof(operation['id'])
            monkeypatch.setattr(x402_payer, 'resolve_payer_wallet', lambda _: account.address)
            posts = []
            class Client:
                def __init__(self, **kwargs):
                    pass
                async def __aenter__(self):
                    return self
                async def __aexit__(self, *args):
                    pass
                async def request(self, method, resource, **kwargs):
                    posts.append((method, resource, kwargs))
                    return httpx.Response(202, headers={'X-Payment-Operation-State': 'pending'}, json={})
            monkeypatch.setattr(httpx, 'AsyncClient', Client)
            @payment_operations.tracked_payment
            async def request(url, method='POST', content=b'{}', headers=None, timeout=30):
                pytest.fail('Recovery must never construct another authorization')
            for state, status_code, expected_posts in [('funding_confirming', 200, 0), ('not_found', 404, 1), ('funded', 200, 2)]:
                monkeypatch.setattr(service, 'request', lambda *a, **k: (status_code, {'state': state}))
                result = asyncio.run(request('https://mangrove.example/tool'))
                assert result.payment_state == 'pending'
                assert len(posts) == expected_posts
            assert posts[0] == posts[1]
            assert posts[0][2]['content'] == b'{}'
            assert posts[0][2]['headers']['X-Payment-Operation-Id'] == operation['id']
            replay = json.loads(base64.b64decode(posts[0][2]['headers']['PAYMENT-SIGNATURE']))
            assert replay['payload'] == payload
        # A deposit tx is NOT a per-tool exact settlement receipt.
        receipt = {'success': True, 'transaction': '0x' + 'ab' * 32, 'payer': account.address, 'network': network,
            'extra': {'operationId': operation['id'], 'state': 'complete', 'chargedAmount': '1000',
                'depositState': 'confirmed', 'channelState': {'channelId': key, 'chargedCumulativeAmount': '1000'}}}
        if failure == 'verification_refused':
            receipt['transaction'] = ''
            receipt['extra'].pop('channelState')
            receipt['extra'].update(verificationState='refused', chargedAmount='0', depositState='unconfirmed')
            invalid = {**receipt, 'extra': {**receipt['extra'], 'chargedAmount': '1'}}
            assert batch_payer.accept_receipt(invalid, operation_id=operation['id']) is None
        response = httpx.Response(200, headers={'payment-response': base64.b64encode(json.dumps(receipt).encode()).decode()})
        accepted = x402_payer.decode_settlement(response, payer=account.address, network=network, operation_id=operation['id'])
        assert accepted['scheme'] == 'batch-settlement'
        assert accepted['transaction'] is None
        from mcp.types import CallToolResult
        raw = CallToolResult(content=[], **{'_meta': {x402_payer.MCP_PAYMENT_RESPONSE_META_KEY: receipt}})
        mcp_result = x402_payer.mcp_payment_result(raw, payer=account.address,
            reservations=signer.reservations, resource='https://mangrove.example/mcp')
        assert mcp_result.payment_scheme == 'batch-settlement'
        assert mcp_result.transaction is None

        assert storage.get(key).charged_cumulative_amount == ('0' if failure == 'verification_refused' else '1000')
        assert storage.get(key).signed_max_claimable == '1000'
        with spend_service._budget_transaction() as conn:
            assert conn.execute('SELECT state FROM x402_batch_deposits WHERE id=?', (prepared['depositId'],)).fetchone()[0] == 'signed'
            assert conn.execute('SELECT state FROM x402_payments WHERE operation_id=?', (operation['id'],)).fetchone()[0] == 'authorized'
        # Crash after accepting the charge but before caching its tool result:
        # channel lock is already clear, yet the original result remains recoverable.
        monkeypatch.setattr(service, 'request', lambda *a, **k: (200, {'state': 'complete', 'receipt': receipt,
            'response': {'status': 200, 'content_type': 'application/json', 'body': base64.b64encode(b'{"ok":true}').decode()}}))
        recovered, created = payment_operations.begin(payment_operations.fingerprint(
            account.address, network, 'POST', 'https://mangrove.example/tool', b'{}'))
        assert not created and recovered['id'] == operation['id']
        assert recovered['response'] is not None

    finally:
        payment_operations.current_operation.reset(token)


@pytest.mark.parametrize('signing_started', [False, True, None])
def test_expired_unsigned_review_renewal_requires_custody_evidence(storage, terms, monkeypatch, signing_started):  # noqa: F811
    monkeypatch.setattr(service, '_identity', lambda: (terms[1]['payer'], terms[0]))
    monkeypatch.setattr(service, 'status', lambda *, accounting=False: {'channels': []})
    monkeypatch.setattr(service, '_deposit_terms', lambda *_, **kwargs: ({'amount': '0'}, terms[1], terms[2]['channelId']))
    monkeypatch.setattr(service, 'channel_chain_state', lambda *_: {'balance': '0', 'totalClaimed': '0', 'withdrawRequestedAt': 0})
    original = service.prepare_deposit(amount_usdc='6', funding_mode='first_paid_tool')
    deadline = original['approvalRequest']['arguments']['message']['validBefore']
    monkeypatch.setattr(service.time, 'time', lambda: deadline + 1)
    monkeypatch.setattr(service, 'deposit_approval_status', lambda _: {'signing_started': signing_started})
    if signing_started is False:
        renewed = service.prepare_deposit(amount_usdc='6', funding_mode='first_paid_tool')
        assert renewed['depositId'] == original['depositId']
        new_args = renewed['approvalRequest']['arguments']
        old_args = original['approvalRequest']['arguments']
        assert new_args['message']['validBefore'] > deadline
        assert {k: v for k, v in new_args['message'].items() if k != 'validBefore'} == {
            k: v for k, v in old_args['message'].items() if k != 'validBefore'}
        assert new_args['deposit_salt'] == old_args['deposit_salt']
    else:
        with pytest.raises(ChannelUnavailable, match='may have been signed'):
            service.prepare_deposit(amount_usdc='6', funding_mode='first_paid_tool')
        with spend_service._budget_transaction() as conn:
            record = payment_operations.unseal(conn.execute('SELECT request FROM x402_batch_deposits WHERE id=?',
                (original['depositId'],)).fetchone()[0])
        assert record['approval'] == original['approvalRequest']
