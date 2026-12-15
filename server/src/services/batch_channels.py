"""Durable SDK channel state and admission, separate from server billing.

A missing channel and an unavailable status are different. No caller can turn a
failed read into permission to deposit. Signed ceilings are retained even when a
server reports a smaller actual charge; a server response cannot revoke a voucher.
"""
from __future__ import annotations

import json
import time

from eth_utils import to_checksum_address
from x402.mechanisms.evm.batch_settlement.client.storage import BatchSettlementClientContext
from x402.mechanisms.evm.batch_settlement.types import ChannelConfig
from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id

from src.custody.batch import bytes32
from src.services import payment_operations, spend_service
from src.shared.errors import ValidationError


class ChannelUnavailable(ValidationError):
    pass


def amount(value):
    if type(value) is not str or not value.isascii() or not value.isdecimal() or int(value) > 2**128 - 1:
        raise ValueError('Channel amounts must be nonnegative integer strings')
    return int(value)


class ClientChannelStorage:
    """SDK storage backed by the existing private SQLite database.

    Admission must call acquire() before using the SDK. A durable pending marker
    stays held after interruption until the original operation is reconciled.
    """

    def get(self, key):
        key = bytes32(key)
        with spend_service._budget_transaction() as conn:
            row = conn.execute('SELECT context FROM x402_batch_channels WHERE channel_id=?', (key,)).fetchone()
            return BatchSettlementClientContext.from_dict(payment_operations.unseal(row['context'])) if row else None

    def set(self, key, context):
        key = bytes32(key)
        values = context.to_dict()
        for field in ('balance', 'totalClaimed', 'chargedCumulativeAmount', 'signedMaxClaimable'):
            if field in values:
                amount(values[field])
        with spend_service._budget_transaction() as conn:
            row = conn.execute('SELECT signed_high_water, context FROM x402_batch_channels WHERE channel_id=?', (key,)).fetchone()
            if row is None:
                raise ChannelUnavailable('Discover and verify the channel before using it.')
            previous = payment_operations.unseal(row['context'])
            # SDK contexts do not carry admission metadata. Only authenticated
            # status reconciliation may replace it; SDK updates must retain it.
            for field in ('fundingState', 'fundingTransaction', 'fundingObservedAt', 'canAuthorize'):
                if field in previous:
                    values[field] = previous[field]
            high_water = max(int(row['signed_high_water']), amount(values.get('signedMaxClaimable', '0')))
            # SDK response updates may omit the previous signature. Preserve it.
            if high_water > amount(values.get('signedMaxClaimable', '0')):
                values['signedMaxClaimable'] = str(high_water)
                if previous.get('signature'):
                    values['signature'] = previous['signature']
            conn.execute('UPDATE x402_batch_channels SET context=?,signed_high_water=?,updated_at=? WHERE channel_id=?',
                         (payment_operations.seal(values), str(high_water), spend_service._now(), key))

    def delete(self, key):
        raise ChannelUnavailable('Channel history cannot be deleted while signed payment authority may remain valid.')

    def reconcile(self, network, config, snapshot):
        """Apply an authenticated, chain-reconciled MangroveAI channel snapshot.

        The caller verifies HTTP origin and SIWX identity. This method enforces
        exact channel identity and validates balances before changing local state.
        """
        config = {**config, **{field: to_checksum_address(config[field]) for field in
                              ('payer', 'payerAuthorizer', 'receiver', 'receiverAuthorizer', 'token')},
                  'salt': bytes32(config['salt'])}
        key = compute_channel_id(ChannelConfig.from_dict(config), network).lower()
        if snapshot.get('channelId', '').lower() != key or snapshot.get('network') != network:
            raise ChannelUnavailable('Channel status does not match the selected payment channel.')
        state = 'active' if snapshot.get('state') == 'ready' else snapshot.get('state')
        if state not in {'active', 'withdrawing'}:
            raise ChannelUnavailable('Payment channel status is unavailable; no deposit was authorized.')
        values = {field: str(amount(snapshot[field])) for field in
                  ('balance', 'totalClaimed', 'chargedCumulativeAmount', 'reservedAmount')}
        if snapshot.get('fundingState') is not None:
            if (snapshot['fundingState'] not in {'included', 'confirmed'}
                    or type(snapshot.get('fundingObservedAt')) not in {int, float}
                    or type(snapshot.get('canAuthorize')) is not bool):
                raise ChannelUnavailable('Funding readiness evidence is invalid.')
            values.update(fundingState=snapshot['fundingState'],
                          fundingTransaction=bytes32(snapshot.get('fundingTransaction')),
                          fundingObservedAt=snapshot['fundingObservedAt'], canAuthorize=snapshot['canAuthorize'])
        if amount(values['balance']) < amount(values['totalClaimed']):
            raise ChannelUnavailable('Invalid channel accounting snapshot.')
        if amount(values['chargedCumulativeAmount']) < amount(values['totalClaimed']):
            raise ChannelUnavailable('Server accounting is behind confirmed chain charges.')
        recovered_ceiling = snapshot.get('recoveredSignedMaxClaimable')
        if recovered_ceiling is not None:
            recovered_ceiling = amount(recovered_ceiling)
            if recovered_ceiling < amount(values['chargedCumulativeAmount']) + amount(values['reservedAmount']):
                raise ChannelUnavailable('Recovered signing evidence is behind recorded commitments.')
        with spend_service._budget_transaction() as conn:
            row = conn.execute('SELECT * FROM x402_batch_channels WHERE channel_id=?', (key,)).fetchone()
            if row:
                if row['network'] != network or json.loads(row['config_json']) != config:
                    raise ChannelUnavailable('Stored channel identity differs from current configuration.')
                old = payment_operations.unseal(row['context'])
                for field in ('signedMaxClaimable', 'signature'):
                    if field in old:
                        values[field] = old[field]
                conn.execute('UPDATE x402_batch_channels SET context=?,observed_at=?,state=?,updated_at=? WHERE channel_id=?',
                             (payment_operations.seal(values), int(time.time()), state, spend_service._now(), key))
            else:
                if recovered_ceiling is not None:
                    values['signedMaxClaimable'] = str(recovered_ceiling)
                conn.execute('INSERT INTO x402_batch_channels(channel_id,network,config_json,context,observed_at,state,updated_at,signed_high_water) '
                             'VALUES(?,?,?,?,?,?,?,?)', (key, network, json.dumps(config, sort_keys=True),
                             payment_operations.seal(values), int(time.time()), state, spend_service._now(),
                             str(recovered_ceiling or 0)))
        return key

    def acquire(self, key, operation_id, request_amount):
        """Serialize a channel before constructing a cumulative authorization."""
        with spend_service._budget_transaction() as conn:
            return self.acquire_in_transaction(conn, key, operation_id, request_amount)

    def acquire_in_transaction(self, conn, key, operation_id, request_amount, expected=None, funding=None):
        """Claim admission atomically with budget and the recoverable signing request."""
        key = bytes32(key)
        request_amount = amount(request_amount)
        if not operation_id:
            raise ChannelUnavailable('Batch payment requires a durable operation identity.')
        row = conn.execute('SELECT * FROM x402_batch_channels WHERE channel_id=?', (key,)).fetchone()
        if row is None or row['state'] != 'active' or int(time.time()) - row['observed_at'] > 60:
            raise ChannelUnavailable('Refresh channel status before authorizing another payment.')
        deposit = conn.execute("SELECT * FROM x402_batch_deposits WHERE channel_id=? AND state NOT IN ('confirmed','expired','cancelled')", (key,)).fetchone()
        funding_amount = 0
        from src.services.batch_payment_service import included_funding_evidence
        context = payment_operations.unseal(row['context'])
        observed = context.get('fundingObservedAt')
        included = (deposit is not None and deposit['state'] == 'submitted' and funding is None
                    and context.get('canAuthorize') is True
                    and context.get('fundingState') in {'included', 'confirmed'}
                    and type(observed) in {int, float} and 0 <= time.time() - observed <= 60
                    and included_funding_evidence(conn, deposit['id'], context.get('fundingTransaction')))
        if deposit and not included:
            if (funding is None or funding['id'] != deposit['id'] or deposit['state'] != 'approval_required'
                    or deposit['payload'] is not None or deposit['request'] != funding['saved_request']):
                raise ChannelUnavailable('Finish or reconcile the pending escrow deposit before a paid call.')
            record = payment_operations.unseal(deposit['request'])
            if (record.get('fundingMode') != 'first_paid_tool'
                    or record.get('toolOperationId') not in (None, operation_id)
                    or record['approval']['arguments'] != funding['arguments']):
                raise ChannelUnavailable('The original deposit cannot be rebound to another tool.')
            funding_amount = record['approval']['arguments']['message']['value']
            if type(funding_amount) is not int or funding_amount <= 0 or request_amount <= 0:
                raise ChannelUnavailable('Funding requires a positive real tool request.')
        elif funding is not None:
            raise ChannelUnavailable('Approved deposit is no longer pending.')
        if conn.execute("SELECT 1 FROM x402_batch_refunds WHERE channel_id=? AND state NOT IN ('confirmed','cancelled')", (key,)).fetchone():
            raise ChannelUnavailable('Recover the pending escrow refund before another payment.')
        if row['pending_operation'] and row['pending_operation'] != operation_id:
            raise ChannelUnavailable('Recover the outstanding channel operation before another paid call.')
        context = payment_operations.unseal(row['context'])
        if expected is not None and (context['chargedCumulativeAmount'] != expected.charged_cumulative_amount
                or context.get('signedMaxClaimable', '0') != (expected.signed_max_claimable or '0')):
            raise ChannelUnavailable('Channel changed while preparing the payment; refresh first.')
        spent = amount(context['chargedCumulativeAmount']) + amount(context.get('reservedAmount', '0'))
        available = amount(context['balance']) + funding_amount - spent
        if request_amount > available:
            raise ChannelUnavailable('Insufficient escrow funds. An authorized top-up is required.')
        conn.execute('UPDATE x402_batch_channels SET pending_operation=?,updated_at=? WHERE channel_id=?',
                     (operation_id, spend_service._now(), key))
        if funding is not None:
            record['toolOperationId'] = operation_id
            conn.execute('UPDATE x402_batch_deposits SET request=?,updated_at=? WHERE id=?',
                         (payment_operations.seal(record), spend_service._now(), funding['id']))
        return BatchSettlementClientContext.from_dict(context)
    def finish(self, key, operation_id):
        """Release admission only after the original operation has a known outcome."""
        with spend_service._budget_transaction() as conn:
            result = conn.execute('UPDATE x402_batch_channels SET pending_operation=NULL,updated_at=? '
                                  'WHERE channel_id=? AND pending_operation=?',
                                  (spend_service._now(), bytes32(key), operation_id))
            return result.rowcount == 1
