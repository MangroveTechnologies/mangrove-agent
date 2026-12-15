"""Untrusted exact escrow proposals, delivered to the human screen, never approved."""
import json
import time
import uuid

from src.custody.allocation import Allocation
from src.custody.policy import canonical, digest
from src.custody.review_errors import ReviewRefused


class ActionRequests:
    def __init__(self, policy):
        self.policy, self.db = policy, policy.db
        self.db.execute('''CREATE TABLE IF NOT EXISTS escrow_review_requests (
            identifier TEXT NOT NULL, revision TEXT NOT NULL, request TEXT NOT NULL,
            state TEXT NOT NULL, PRIMARY KEY(identifier,revision))''')
        self.db.commit()

    def propose_escrow(self, identifier, request):
        from src.custody.batch import validate_escrow_request
        identifier = str(uuid.UUID(identifier))
        if not isinstance(request, dict) or not isinstance(request.get('arguments'), dict):
            raise ValueError('Invalid escrow proposal')
        revision = digest(request)
        prior = self.db.execute('SELECT revision,request FROM escrow_review_requests WHERE identifier=? ORDER BY rowid DESC LIMIT 1',
                                (identifier,)).fetchone()
        if prior:
            if prior[0] == revision:
                return self.get_escrow(identifier)
        Allocation(self.policy).ensure_not_cancelled(request['arguments'])
        # A durable exact retry remains inspectable after expiry. New or
        # renewed terms must pass current validation before entering the queue.
        validate_escrow_request(request)
        if prior:
            old = json.loads(prior[1])
            # A renewed deadline is allowed only after the old request expired.
            # No amount, receiver, nonce or wallet can change under an existing ID.
            if old['arguments']['message']['validBefore'] > int(time.time()):
                raise ValueError('Deposit terms changed; preserve the original review')
            old['arguments']['message']['validBefore'] = request['arguments']['message']['validBefore']
            if old != request:
                raise ValueError('Deposit identity belongs to different terms')
        if self.db.execute("SELECT count(*) FROM escrow_review_requests WHERE state='pending' AND json_extract(request,'$.arguments.message.validBefore')>?",
                           (int(time.time()),)).fetchone()[0] >= 50:
            raise ValueError('Review existing escrow requests first')
        with self.db:
            Allocation(self.policy).reserve_deposit(request['arguments'], identifier)
            self.db.execute('INSERT INTO escrow_review_requests VALUES(?,?,?,?)',
                            (identifier, revision, canonical(request), 'pending'))
        return self.get_escrow(identifier)

    def get_escrow(self, identifier):
        identifier = str(uuid.UUID(identifier))
        row = self.db.execute('SELECT revision,request,state FROM escrow_review_requests WHERE identifier=? ORDER BY rowid DESC LIMIT 1',
                              (identifier,)).fetchone()
        if row is None:
            raise ReviewRefused('DEPOSIT_REVIEW_NOT_FOUND', 'Escrow request not found')
        request = json.loads(row[1])
        state = ('expired' if row[2] not in {'cancelled', 'rejected'} and request['arguments']['message']['validBefore'] <= int(time.time()) else row[2])
        result = dict(identifier=identifier, revision=row[0], request=request, state=state)
        # A journal row with no returned signature still means signing may
        # have occurred. Never infer safe renewal from a missing client proof.
        result['signing_started'] = self.db.execute(
            'SELECT 1 FROM signatures s JOIN allowance_deposits d ON s.replay_key=d.replay_key '
            'WHERE d.identifier=?', (identifier,)).fetchone() is not None
        if state == 'rejected' and self.db.execute("SELECT 1 FROM allowance_deposits WHERE identifier=? AND state='cancelled'", (identifier,)).fetchone():
            result['cancellation_proven'] = True
        return result

    def reconcile_status(self, identifier):
        """Tombstone expired, never-approved terms before returning agent status.

        Expiry alone cannot retire an approved or possibly signed request.
        The daemon serializes this check with approval and signing.
        """
        record = self.get_escrow(identifier)
        if record['state'] == 'expired' and self.can_cancel(identifier):
            return self.cancel(identifier, record['revision'])
        return record

    def list_escrow(self):
        return [self.get_escrow(row[0]) for row in self.db.execute(
            'SELECT identifier FROM escrow_review_requests GROUP BY identifier ORDER BY max(rowid) DESC LIMIT 100').fetchall()]

    def history_page(self, wallet_address, chain_id, before=None):
        from src.custody.history import page, scope
        rows = self.db.execute("SELECT identifier,rowid FROM escrow_review_requests e "
            "WHERE lower(json_extract(request,'$.arguments.wallet_address'))=? "
            "AND json_extract(request,'$.arguments.domain.chainId')=? AND rowid<? "
            "AND rowid=(SELECT max(rowid) FROM escrow_review_requests WHERE identifier=e.identifier) "
            "ORDER BY rowid DESC LIMIT 51", scope(wallet_address, chain_id, before)).fetchall()
        return page(rows, self.get_escrow)

    def mark_escrow(self, identifier, expected_digest, state):
        from src.custody import runtime
        runtime.require()
        if state not in {'approved', 'rejected'}:
            raise ValueError('Invalid human decision')
        record = self.get_escrow(identifier)
        if record['revision'] != expected_digest or record['state'] != 'pending':
            raise ValueError('Escrow request changed or is no longer pending')
        with self.db:
            if state == 'rejected':
                Allocation(self.policy).cancel(record['request']['arguments'], identifier)
            self.db.execute('UPDATE escrow_review_requests SET state=? WHERE identifier=? AND revision=?',
                            (state, identifier, expected_digest))
        return self.get_escrow(identifier)

    def can_cancel(self, identifier):
        rows = self.db.execute('SELECT request,state FROM escrow_review_requests WHERE identifier=?', (identifier,)).fetchall()
        return bool(rows) and all(state != 'approved' and Allocation(self.policy).can_cancel(json.loads(raw)['arguments'])
                                  for raw, state in rows)

    def cancel(self, identifier, expected_digest):
        from src.custody import runtime
        runtime.require()
        record = self.get_escrow(identifier)
        if record['revision'] != expected_digest or not self.can_cancel(identifier):
            raise ValueError('Approved, signed or uncertain deposit cannot be cancelled')
        # Caller holds daemon dispatch lock; tombstone and decision commit together.
        with self.db:
            Allocation(self.policy).cancel(record['request']['arguments'], identifier)
            self.db.execute("UPDATE escrow_review_requests SET state='cancelled' WHERE identifier=?", (identifier,))
            self.policy._record('cancel_escrow', expected_digest, 'cancelled')
        return self.get_escrow(identifier)
