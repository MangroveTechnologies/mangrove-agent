"""Human-approved cooperative returns, retaining original identities and evidence.

The agent can execute/report an approved request, never create human consent or
assert chain completion. Only finalized receipt verification completes a return.
"""
import json
import re
import time
import uuid

from src.custody.policy import canonical, digest

ACTIVE = {'approved', 'submitted', 'cancel_requested'}


class RefundRequests:
    def __init__(self, policy):
        self.policy, self.db = policy, policy.db
        self.db.execute('CREATE TABLE IF NOT EXISTS human_escrow_returns '
                        '(id TEXT PRIMARY KEY, wallet TEXT NOT NULL, chain INTEGER NOT NULL, '
                        'channel TEXT NOT NULL, value TEXT NOT NULL)')
        self.db.execute('CREATE TABLE IF NOT EXISTS human_escrow_return_events '
                        '(sequence INTEGER PRIMARY KEY, request_id TEXT NOT NULL, state TEXT NOT NULL, at INTEGER NOT NULL)')
        self.db.execute('CREATE INDEX IF NOT EXISTS human_escrow_returns_scope ON human_escrow_returns(wallet,chain,channel)')
        self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS human_escrow_return_transaction ON human_escrow_returns"
                        "(chain,channel,json_extract(value,'$.transaction')) WHERE json_extract(value,'$.transaction') IS NOT NULL")
        self.db.commit()

    def _context(self, token=None):
        from src.custody.guided_setup import GuidedSetup
        current = GuidedSetup(self.policy).status()
        if token is not None and current['wallet_selection']['token'] != token:
            raise ValueError('Wallet selection changed')
        return current

    def _get(self, identifier):
        row = self.db.execute('SELECT value FROM human_escrow_returns WHERE id=?', (identifier,)).fetchone()
        if not row:
            raise ValueError('Unknown original return request')
        return json.loads(row[0])

    def _save(self, record):
        with self.db:
            previous = self.db.execute('SELECT value FROM human_escrow_returns WHERE id=?', (record['id'],)).fetchone()
            if not previous or json.loads(previous[0])['state'] != record['state']:
                self.db.execute('INSERT INTO human_escrow_return_events(request_id,state,at) VALUES(?,?,?)',
                                (record['id'], record['state'], int(time.time())))
            self.db.execute('INSERT INTO human_escrow_returns VALUES(?,?,?,?,?) '
                            'ON CONFLICT(id) DO UPDATE SET value=excluded.value',
                            (record['id'], record['wallet'], record['chainId'], record['channel'], canonical(record)))

    def _latest(self, current, channel):
        rows = self.db.execute('SELECT value FROM human_escrow_returns WHERE wallet=? AND chain=? AND channel=? '
                               "AND json_extract(value,'$.origin')=? ORDER BY rowid DESC LIMIT 1",
                               (current['selected_wallet'], current['chain_id'], channel, current['service_origin'])).fetchall()
        return json.loads(rows[0][0]) if rows else None

    @staticmethod
    def public(record):
        if not record:
            return None
        result = {key: record.get(key) for key in ('id', 'digest', 'wallet', 'chainId', 'channel', 'amount',
                                                 'state', 'transaction', 'errorCode')}
        result['canCancel'] = record['state'] == 'draft' or (record['state'] in {'approved', 'needs_review'}
            and record['refund_id'] is None and not record.get('cancel_requested'))
        return result

    def _terms(self, current, channel):
        if payment_ceiling(self.policy, current['selected_wallet'], current['chain_id'], channel) is not None:
            raise ValueError('Refresh verified accounting or recover the original return before reviewing another')
        row = self.db.execute('SELECT body FROM allowance_accounting WHERE id=1').fetchone()
        body = json.loads(row[0]) if row and row[0] else {}
        if (body.get('wallet_address') != current['selected_wallet']
                or body.get('network') != f"eip155:{current['chain_id']}"
                or body.get('service_origin') != current['service_origin']
                or body.get('expires_at', 0) <= int(time.time())):
            raise ValueError('Refresh verified accounting before reviewing a return')
        entry = next((c for c in body['channels'] if c['channelId'].lower() == channel), None)
        if (not entry or entry['state'] != 'ready' or int(entry['reservedAmount']) != 0
                or int(current['allocation']['pending_deposit_micro_usd']) != 0):
            raise ValueError('Resolve this channel pending payments or deposits first')
        amount = int(entry['balance']) - int(entry['chargedCumulativeAmount'])
        if amount <= 0:
            raise ValueError('No verified unused funds')
        return dict(wallet=current['selected_wallet'], chainId=current['chain_id'], channel=channel,
                    origin=current['service_origin'], receiver=entry['channelConfig']['receiver'].lower(), amount=str(amount),
                    charged=str(int(entry['chargedCumulativeAmount'])))

    def human(self, action, channel_id, expected_token, identifier=None, expected_digest=None):
        if not isinstance(channel_id, str) or not re.fullmatch(r'0x[0-9a-f]{64}', channel_id):
            raise ValueError('Invalid original channel')
        current = self._context(expected_token)
        record = self._latest(current, channel_id)
        if record and record['state'] in ACTIVE and record.get('deadline', 0) <= int(time.time()):
            record.update(state='needs_review', errorCode='RETURN_REVIEW_REQUIRED')
            self._save(record)
        if action == 'read':
            return self.public(record)
        if action == 'prepare':
            if record and record['state'] not in {'confirmed', 'cancelled'}:
                return self.public(record)
            terms = self._terms(current, channel_id)
            anchor = chain_anchor(terms['chainId'])
            record = dict(terms, anchor=anchor, id=str(uuid.uuid4()), digest=digest(terms), state='draft',
                          transaction=None, errorCode=None, attempts=0, next_attempt=0, refund_id=None)
            self._save(record)
        elif action in {'approve', 'cancel', 'retry'}:
            if (not record or record['id'] != identifier or record['digest'] != expected_digest):
                raise ValueError('Original return review changed')
            if action == 'approve':
                if record['state'] != 'draft' or digest(self._terms(current, channel_id)) != expected_digest:
                    raise ValueError('Amounts changed; cancel this unsigned review and review again')
                record.update(state='approved', attempts=0, next_attempt=0, errorCode=None,
                              approved_at=int(time.time()), anchor=chain_anchor(record['chainId']), deadline=int(time.time()) + 7200)
            elif action == 'cancel':
                if record['state'] == 'draft':
                    record['state'] = 'cancelled'
                elif record['state'] in {'approved', 'needs_review'} and record['refund_id'] is None:
                    record.update(state='cancel_requested', cancel_requested=True, attempts=0, next_attempt=0,
                                  deadline=int(time.time()) + 7200, errorCode=None)
                else:
                    raise ValueError('Prepared return retains its original identity and holds')
            else:
                if record['state'] not in {'needs_review', 'approved', 'submitted', 'cancel_requested'}:
                    raise ValueError('Return is not recoverable in this state')
                record.update(state='cancel_requested' if record.get('cancel_requested') else
                              'submitted' if record['refund_id'] else 'approved', attempts=0,
                              next_attempt=0, errorCode=None, deadline=int(time.time()) + 7200)
            self._save(record)
        else:
            raise ValueError('Unsupported return action')
        return self.public(record)

    def work(self):
        current = self._context()
        rows = self.db.execute("SELECT value FROM human_escrow_returns WHERE wallet=? AND chain=? "
                               "AND json_extract(value,'$.origin')=? AND json_extract(value,'$.state') IN ('approved','submitted','cancel_requested') "
                               "AND json_extract(value,'$.next_attempt')<=? ORDER BY rowid LIMIT 20",
                               (current['selected_wallet'], current['chain_id'], current['service_origin'], int(time.time()))).fetchall()
        for row in rows:
            record = json.loads(row[0])
            if record['state'] in ACTIVE and record['next_attempt'] <= int(time.time()):
                # Record a bounded attempt before external work. A process crash
                # retains the same request and becomes reviewable after 5 tries.
                if record['attempts'] >= 5 or record['deadline'] <= int(time.time()):
                    record.update(state='needs_review', errorCode='RETURN_REVIEW_REQUIRED')
                    self._save(record)
                    continue
                record['attempts'] += 1
                record['next_attempt'] = int(time.time()) + 60
                self._save(record)
                return record
        return None

    def report(self, identifier, phase, refund_id=None, amount=None, charged=None, transaction=None):
        record = self._get(identifier)
        current = self._context()
        if (record['wallet'] != current['selected_wallet'] or record['chainId'] != current['chain_id']
                or record['origin'] != current['service_origin'] or record['state'] not in ACTIVE):
            raise ValueError('Return scope is no longer active')
        if phase == 'prepared':
            if (record['state'] == 'cancel_requested' or record.get('cancel_requested')
                    or refund_id != record['id']):
                raise ValueError('Prepared acknowledgement is fenced or differs from protected identity')
            if (str(uuid.UUID(refund_id)) != refund_id or amount != record['amount'] or charged != record['charged']
                    or record['refund_id'] not in {None, refund_id}):
                raise ValueError('Prepared return differs from human review')
            record.update(refund_id=refund_id, state='submitted')
        elif phase == 'cancelled':
            if record['state'] != 'cancel_requested' or record['refund_id'] is not None:
                raise ValueError('Only a never-acknowledged native intent can be cancelled')
            record.update(state='cancelled', errorCode=None)
        elif phase == 'confirmed':
            if not record['refund_id'] or refund_id != record['refund_id']:
                raise ValueError('Original return identity differs')
            if self.db.execute("SELECT 1 FROM human_escrow_returns WHERE id<>? AND chain=? AND channel=? "
                               "AND json_extract(value,'$.transaction')=?",
                               (identifier, record['chainId'], record['channel'], transaction)).fetchone():
                raise ValueError('Transaction already belongs to another return')
            block = verify_return(record, transaction)
            record.update(state='confirmed', transaction=transaction, errorCode=None,
                          confirmed_at=int(time.time()), confirmed_block=block)
        elif phase == 'review':
            record.update(state='needs_review', errorCode='RETURN_REVIEW_REQUIRED')
        elif phase == 'pending':
            # Successful pending observations are not transport failures. Wait
            # through normal chain finality, bounded by the approved deadline.
            record['attempts'] = 0
        else:
            raise ValueError('Unsupported return report')
        self._save(record)
        return self.public(record)


def verify_return(record, transaction):
    """Independent custody proof: exact finalized refund and transfer to payer."""
    from eth_abi import decode
    from eth_utils import keccak
    from x402.mechanisms.evm.batch_settlement.constants import BATCH_SETTLEMENT_ADDRESS

    from src.custody.accounting_chain import PublicChain
    from src.services.x402_inspection import TOKENS
    if not isinstance(transaction, str) or not re.fullmatch(r'0x[0-9a-f]{64}', transaction):
        raise ValueError('Invalid original transaction')
    rpc = PublicChain(record['chainId'])
    try:
        if int(rpc('eth_chainId', []), 16) != record['chainId']:
            raise ValueError('Wrong refund chain')
        receipt = rpc('eth_getTransactionReceipt', [transaction])
        final = rpc('eth_getBlockByNumber', ['finalized', False])
        if (not receipt or receipt.get('transactionHash', '').lower() != transaction
                or receipt.get('status') != '0x1' or not final
                or int(receipt['blockNumber'], 16) > int(final['number'], 16)
                or int(receipt['blockNumber'], 16) <= record['anchor']):
            raise ValueError('Return is not finalized')
        block = rpc('eth_getBlockByNumber', [receipt['blockNumber'], False])
        if not block or block['hash'].lower() != receipt['blockHash'].lower():
            raise ValueError('Return is not canonical')
        contract = BATCH_SETTLEMENT_ADDRESS.lower()
        payer = '0x' + record['wallet'][2:].rjust(64, '0')
        refund_topics = ['0x' + keccak(text='Refunded(bytes32,address,uint128)').hex(), record['channel'],
                         '0x' + record['receiver'][2:].rjust(64, '0')]
        transfer_topics = ['0x' + keccak(text='Transfer(address,address,uint256)').hex(),
                           '0x' + contract[2:].rjust(64, '0'), payer]
        refunded = transferred = False
        for log in receipt.get('logs', []):
            if log.get('removed') or log.get('transactionHash', '').lower() != transaction:
                continue
            topics = [t.lower() for t in log.get('topics', [])]
            if log.get('address', '').lower() == contract and topics == refund_topics:
                refunded |= decode(['uint128'], bytes.fromhex(log['data'][2:]))[0] == int(record['amount'])
            if log.get('address', '').lower() == TOKENS[f"eip155:{record['chainId']}"] and topics == transfer_topics:
                transferred |= decode(['uint256'], bytes.fromhex(log['data'][2:]))[0] == int(record['amount'])
        if not refunded or not transferred:
            raise ValueError('Return does not prove the exact transfer to the original wallet')
        return int(receipt['blockNumber'], 16)
    finally:
        rpc.close()


def chain_anchor(chain):
    from src.custody.accounting_chain import PublicChain
    rpc = PublicChain(chain)
    try:
        if int(rpc('eth_chainId', []), 16) != chain:
            raise ValueError('Wrong return chain')
        block = rpc('eth_getBlockByNumber', ['latest', False])
        value = block.get('number') if isinstance(block, dict) else None
        if not isinstance(value, str) or not re.fullmatch(r'0x[0-9a-fA-F]+', value):
            raise ValueError('Current return block unavailable')
        return int(value, 16)
    finally:
        rpc.close()


def payment_ceiling(policy, wallet, chain, channel):
    """Read within the caller's signing transaction; never commit or create state."""
    if not policy.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='human_escrow_returns'").fetchone():
        return None
    rows = policy.db.execute("SELECT value FROM human_escrow_returns "
                            "WHERE wallet=? AND chain=? AND channel=? "
                            "AND json_extract(value,'$.state') IN ('approved','submitted','needs_review','cancel_requested','confirmed') ORDER BY rowid DESC LIMIT 1",
                            (wallet.lower(), chain, channel.lower())).fetchall()
    # A finalized return is not a fresh accounting receipt. Keep the channel
    # paused until signed accounting observes its block or later; never reinterpret old credit
    # as funds still available after the return.
    body = None
    ceilings = []
    for row in rows:
        record = json.loads(row[0])
        if record['state'] == 'confirmed':
            if body is None:
                table = policy.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='allowance_accounting'").fetchone()
                saved = policy.db.execute('SELECT body FROM allowance_accounting WHERE id=1').fetchone() if table else None
                body = json.loads(saved[0]) if saved and saved[0] else {}
            observed = next((item.get('observedBlock') for item in body.get('channels', [])
                             if item.get('channelId', '').lower() == channel.lower()), None)
            if (body.get('wallet_address') == wallet.lower() and body.get('network') == f'eip155:{chain}'
                    and body.get('service_origin') == record.get('origin')
                    and body.get('expires_at', 0) > int(time.time())
                    and type(observed) is int and type(record.get('confirmed_block')) is int
                    and observed >= record['confirmed_block']):
                continue
        ceilings.append(int(record['charged']))
    return min(ceilings) if ceilings else None


def has_work(policy, current):
    if not policy.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='human_escrow_returns'").fetchone():
        return False
    return policy.db.execute("SELECT 1 FROM human_escrow_returns WHERE wallet=? AND chain=? "
        "AND json_extract(value,'$.origin')=? AND json_extract(value,'$.state') IN ('approved','submitted','cancel_requested') "
        "AND json_extract(value,'$.next_attempt')<=? LIMIT 1", (current['selected_wallet'], current['chain_id'],
        current['service_origin'], int(time.time()))).fetchone() is not None
