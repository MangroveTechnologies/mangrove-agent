"""Independent, administrator-owned spending policy and durable signature journal."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path

from src.custody.refusal_errors import PolicyRefused, public_code


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def integer(value, *, minimum=0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError("Policy requires a nonnegative integer")
    return value


class Policy:
    """The agent cannot raise these bounds or reset this ledger via RPC."""

    def __init__(self, settings: dict, state_dir: Path):
        self._base_settings = settings
        # The daemon reads requests in worker threads and serializes every
        # ledger use behind one dispatch lock, so the connection crosses threads.
        self.db = sqlite3.connect(state_dir / "policy.db", check_same_thread=False)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS usage (scope TEXT PRIMARY KEY, amount TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS signatures (
                replay_key TEXT NOT NULL, digest TEXT NOT NULL,
                policy_digest TEXT NOT NULL, result TEXT,
                PRIMARY KEY (replay_key, digest));
            CREATE TABLE IF NOT EXISTS slot_claims (
                replay_key TEXT NOT NULL, scope TEXT NOT NULL,
                released TEXT NOT NULL, reserved TEXT NOT NULL,
                PRIMARY KEY (replay_key, scope));
            CREATE TABLE IF NOT EXISTS approvals (digest TEXT PRIMARY KEY, created_at INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS audit (
                id INTEGER PRIMARY KEY, at INTEGER NOT NULL, operation TEXT NOT NULL,
                digest TEXT NOT NULL, outcome TEXT NOT NULL, policy_digest TEXT NOT NULL);
        """)
        if 'reason_code' not in {row[1] for row in self.db.execute('PRAGMA table_info(audit)')}:
            self.db.execute('ALTER TABLE audit ADD COLUMN reason_code TEXT')
        self.db.commit()
        from src.custody.spending_approvals import initialize
        initialize(self.db)
        from src.custody.allocation import initialize as initialize_allocation
        initialize_allocation(self.db)
        from src.custody.allocation import Allocation
        Allocation(self).adopt_existing()
        from src.custody.allocation_scope import initialize as initialize_scope
        with self.db:
            initialize_scope(self.db)

    @property
    def approval_base_settings(self):
        from src.custody.wallet_enrollment import settings
        return settings(self)

    @property
    def settings(self):
        from src.custody.spending_approvals import effective_settings
        return effective_settings(self)

    def _record(self, operation, request_digest, outcome, reason_code=None):
        self.db.execute("INSERT INTO audit(at,operation,digest,outcome,policy_digest,reason_code) VALUES(?,?,?,?,?,?)",
                        (int(time.time()), operation, request_digest, outcome, digest(self.settings), public_code(reason_code)))

    def _add_usage(self, scope: str, delta: int):
        row = self.db.execute("SELECT amount FROM usage WHERE scope=?", (scope,)).fetchone()
        total = (int(row[0]) if row else 0) + delta
        self.db.execute("INSERT INTO usage VALUES(?,?) ON CONFLICT(scope) DO UPDATE SET amount=excluded.amount",
                        (scope, str(total)))
        return total

    def _budget_usage(self, scope: str) -> int:
        if scope in {'x402', 'x402_deposits'} and 'enrollment_revision' in self.approval_base_settings:
            from src.custody.allocation_scope import budget_usage, selected
            return budget_usage(self, scope, selected(self))
        return self._global_budget_usage(scope)

    def _global_budget_usage(self, scope: str) -> int:
        """Retain gross history; exclude only custody-proven unused expiries.

        Completed deposits and uncertain signatures still consume the ceiling.
        The unique replay slot prevents repeated recovery from adding credit.
        """
        row = self.db.execute("SELECT amount FROM usage WHERE scope=?", (scope,)).fetchone()
        gross = int(row[0]) if row else 0
        if scope != 'x402_deposits':
            return gross
        credit = 0
        for amount, released, reserved in self.db.execute(
                "SELECT d.amount,s.released,s.reserved FROM allowance_deposits d "
                "JOIN slot_claims s ON s.replay_key=d.replay_key "
                "WHERE d.state='expired_unused' AND s.scope='x402_deposits'"):
            amount, released, reserved = int(amount), int(released), int(reserved)
            if not 0 <= released <= reserved <= amount:
                raise ValueError('Expired deposit exposure conflicts with signing history')
            credit += reserved
        if credit > gross:
            raise ValueError('Expired deposit credit exceeds signing history')
        return gross - credit

    def _slot(self, replay_key: str) -> dict[str, tuple[int, int]]:
        rows = self.db.execute("SELECT scope, released, reserved FROM slot_claims WHERE replay_key=?", (replay_key,))
        return {scope: (int(released), int(reserved)) for scope, released, reserved in rows}

    def _set_slot(self, replay_key: str, scope: str, released: int, reserved: int):
        self.db.execute("INSERT INTO slot_claims VALUES(?,?,?,?) ON CONFLICT(replay_key, scope) DO UPDATE "
                        "SET released=excluded.released, reserved=excluded.reserved",
                        (replay_key, scope, str(released), str(reserved)))

    def _release_unsigned(self, replay_key: str):
        """Refund reservations whose signature never left custody.

        A reservation above ``released`` belongs to an attempt that raised or
        crashed before its signature was stored and returned, so no signature
        for it exists outside this process.
        """
        for scope, (released, reserved) in self._slot(replay_key).items():
            if reserved != released:
                self._add_usage(scope, released - reserved)
                self._set_slot(replay_key, scope, released, released)
        self.db.execute("DELETE FROM slot_claims WHERE replay_key=? AND reserved='0'", (replay_key,))
        self.db.execute("DELETE FROM signatures WHERE replay_key=? AND result IS NULL", (replay_key,))

    def recover_unfinished(self) -> int:
        """Refund every reservation left by a stopped or crashed daemon.

        Call only at startup while holding the daemon's exclusive state lock,
        before any request is accepted. ``sign`` stores a signature's result
        before returning it, and the daemon sends a result only after ``sign``
        returns, so a row whose result is still NULL never released a signature
        outside custody. Released signatures stay counted. Returns the number of
        replay slots refunded.
        """
        self.db.execute("BEGIN IMMEDIATE")
        try:
            keys = [key for (key,) in self.db.execute(
                "SELECT DISTINCT replay_key FROM signatures WHERE result IS NULL")]
            keys += [key for (key,) in self.db.execute(
                "SELECT DISTINCT replay_key FROM slot_claims WHERE released<>reserved") if key not in keys]
            for key in keys:
                self._release_unsigned(key)
                self._record("startup_recovery", digest(key), "released_at_startup")
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        return len(keys)

    def _reserve(self, replay_key: str, claims):
        """Charge each scope up to the largest amount ever signed or reserved at this slot.

        Only one transaction per sender nonce can be included on chain, so the
        per-scope maximum over every signature issued at a nonce bounds what
        that nonce can spend. A replacement charges only its excess over that
        maximum, and every charge is checked against the lifetime cap.
        """
        slot = self._slot(replay_key)
        for scope, amount, cap in claims:
            released, reserved = slot.get(scope, (0, 0))
            target = max(reserved, amount)
            if self._budget_usage(scope) + target - reserved > cap:
                raise PolicyRefused("CUSTODY_BUDGET_EXHAUSTED", "Custody policy budget exhausted")
            self._add_usage(scope, target - reserved)
            self._set_slot(replay_key, scope, released, target)
            slot[scope] = (released, target)

    def _confirm_released(self, replay_key: str, claims):
        """Record that a signature covering ``claims`` has left custody."""
        slot = self._slot(replay_key)
        for scope, amount, _cap in claims:
            released, reserved = slot.get(scope, (0, 0))
            target = max(released, amount)
            if reserved < target:
                self._add_usage(scope, target - reserved)
                reserved = target
            self._set_slot(replay_key, scope, target, reserved)

    def _swap(self, args):
        from src.services.transaction_intent import intent_from_dict, validate_transaction

        intent = intent_from_dict(args["intent"])
        tx = validate_transaction(args["unsigned_tx"], intent, args["wallet_address"], args.get("chain_id"))
        requested = args["intent"]
        kind = requested["kind"]
        token = requested["token_address"] if kind == "approval" else requested["input_token_address"]
        router = requested["spender"] if kind == "approval" else requested["router_address"]
        rule = next((r for r in self.settings.get("swap_rules", [])
                     if r.get("wallet_address", "").lower() == args["wallet_address"].lower()
                     and r["chain_id"] == requested["chain_id"]
                     and r["input_token"].lower() == token.lower()
                     and r["router"].lower() == router.lower()
                     and (kind == "approval" or r["output_token"].lower() == requested["output_token_address"].lower())), None)
        if rule is None:
            raise ValueError("No independently authorized swap rule")
        amount = integer(requested["amount"], minimum=1)
        if amount > integer(rule["max_amount"], minimum=1):
            raise ValueError("Swap exceeds the independently authorized amount")
        if kind == "swap":
            from src.services.transaction_intent import swap_executor

            if integer(requested.get("routing_fee_bps", 0)) > integer(rule.get("max_routing_fee_bps", 0)):
                raise ValueError("Swap routing fee exceeds independently authorized policy")
            if swap_executor(tx) not in {executor.lower() for executor in rule.get("allowed_executors", [])}:
                raise ValueError("Swap executor is not independently authorized")
            numerator = integer(rule["min_rate_numerator"], minimum=1)
            denominator = integer(rule["min_rate_denominator"], minimum=1)
            if integer(requested["min_return_amount"], minimum=1) * denominator < amount * numerator:
                raise ValueError("Swap violates the independently authorized exchange-rate floor")
        gas, fee = integer(tx["gas"], minimum=1), integer(tx.get("maxFeePerGas", tx.get("gasPrice")), minimum=1)
        if (gas > integer(rule["max_gas"], minimum=1)
                or fee > integer(rule["max_fee_per_gas"], minimum=1)
                or gas * fee > integer(rule["max_total_fee_wei"], minimum=1)
                or integer(tx.get("value", 0)) > integer(rule.get("max_native_value", 0))):
            raise ValueError("Swap violates custody gas or native-value policy")
        scope = f"{kind}:{args['wallet_address'].lower()}:{requested['chain_id']}:{token.lower()}:{router.lower()}"
        claims = [(scope, amount, integer(rule["lifetime_amount"], minimum=1)),
                  (f"gas:{args['wallet_address'].lower()}:{requested['chain_id']}",
                   gas * fee, integer(rule["lifetime_total_fee_wei"], minimum=1))]
        return f"tx:{args['wallet_address'].lower()}:{tx['chainId']}:{tx['nonce']}", claims

    def _x402(self, args):
        from src.services.wallet_manager import _validate_x402_authorization

        payee, value, chain_id = _validate_x402_authorization(
            args["domain"], args["types"], args["primary_type"], args["message"], args["wallet_address"])
        rule = self.settings.get("x402", {})
        message = args["message"]
        now = int(time.time())
        if (chain_id != rule.get("chain_id")
                or rule.get("wallet_address", "").lower() != args["wallet_address"].lower()
                or payee.lower() not in {p.lower() for p in rule.get("payees", [])}
                or value <= 0 or value > integer(rule.get("max_payment_micro_usd", 0))
                or message["validAfter"] > now or message["validBefore"] <= now
                or message["validBefore"] - now > integer(rule.get("max_validity_seconds", 0))):
            raise PolicyRefused("CUSTODY_PAYMENT_POLICY", "Payment violates independent custody policy")
        claims = [("x402", value, integer(rule.get("lifetime_micro_usd", 0)))]
        nonce = message["nonce"]
        if isinstance(nonce, str):
            nonce = nonce.removeprefix("0x").lower()
        else:
            nonce = bytes(nonce).hex()
        return f"x402:{args['wallet_address'].lower()}:{chain_id}:{nonce}", claims

    def authorize(self, operation, args):
        """Validate against policy; return the replay key and its budget claims."""
        if operation == 'sign_accounting_identity':
            from src.custody.accounting_identity import authorize
            return authorize(self, args)
        if operation == "sign":
            return self._swap(args)
        if operation == "sign_x402_authorization":
            return self._x402(args)
        if operation == "sign_batch_payment":
            return self._batch(args)
        if operation == "sign_batch_withdrawal":
            return self._batch_withdrawal(args)
        if operation == "sign_siwx_message":
            from urllib.parse import urlsplit

            from src.services.wallet_manager import _validate_siwx

            _validate_siwx(**args)
            target = urlsplit(args["uri"])
            origin = f"{target.scheme}://{target.netloc}"
            if (origin not in self.settings.get("siwx_origins", [])
                    or args["chain"] not in self.settings.get("identity_chains", [])
                    or args["wallet_address"].lower() not in {wallet.lower() for wallet in self.settings.get("identity_wallets", [])}):
                raise PolicyRefused("CUSTODY_IDENTITY_POLICY", "Identity destination is not authorized by custody policy")
            return "siwx:" + digest(args), []
        if operation == "sign_marketplace_proof":
            from src.services.wallet_manager import _validate_marketplace_proof

            _validate_marketplace_proof(**args)
            request_digest = digest({"operation": operation, "arguments": args})
            approved = self.db.execute("SELECT created_at FROM approvals WHERE digest=?", (request_digest,)).fetchone()
            if not approved or approved[0] < int(time.time()) - 600:
                raise ValueError("Marketplace proof requires an exact, recent human approval")
            self.db.execute("DELETE FROM approvals WHERE digest=?", (request_digest,))
            return "marketplace:" + request_digest, []
        raise ValueError("Unknown signing operation")

    def _batch(self, args, *, replay=False):
        from src.custody.batch import validate

        channel_id, config, amount, chain = validate(**args)
        from src.custody.refund_requests import payment_ceiling
        ceiling = payment_ceiling(self, config['payer'], chain, channel_id)
        if ceiling is not None and (args['primary_type'] != 'Voucher' or (amount > ceiling and not replay)):
            raise PolicyRefused('CUSTODY_RETURN_PENDING', 'Recover the original return before new payments on this channel')

        rule = self.settings.get("x402_batch", {})
        if (rule.get("wallet_address", "").lower() != config["payer"].lower()
                or rule.get("chain_id") != chain
                or config["receiver"].lower() != rule.get("receiver", "").lower()
                or config["receiverAuthorizer"].lower() != rule.get("receiver_authorizer", "").lower()
                or config["withdrawDelay"] != rule.get("withdraw_delay_seconds")):
            raise PolicyRefused("CUSTODY_CHANNEL_POLICY", "Batch channel is not independently authorized")
        if args["primary_type"] == "ReceiveWithAuthorization":
            request_digest = digest({"operation": "sign_batch_payment", "arguments": args})
            if amount > integer(rule.get("max_deposit_micro_usd", 0)):
                raise PolicyRefused("CUSTODY_DEPOSIT_LIMIT", "Escrow deposit exceeds independent policy")
            if not replay:
                approval = self.db.execute("SELECT created_at FROM approvals WHERE digest=?", (request_digest,)).fetchone()
                if not approval or approval[0] < int(time.time()) - 600:
                    raise PolicyRefused("CUSTODY_DEPOSIT_APPROVAL", "Escrow deposit requires an exact, recent human approval")
                self.db.execute("DELETE FROM approvals WHERE digest=?", (request_digest,))
            from src.custody.batch import bytes32
            return f"batch-deposit:{config['payer'].lower()}:{chain}:" + bytes32(args['message']['nonce']), [("x402_deposits", amount,
                                                       integer(rule.get("lifetime_deposit_micro_usd", 0)))]
        slot = "batch-voucher:" + channel_id
        _released, reserved = self._slot(slot).get("x402", (0, 0))
        # A failed/partially charged call can make the next requested ceiling
        # smaller. Signing less authority is safe; the old larger authority
        # stays counted by the slot's high-water mark and is never revoked here.
        from src.custody.wallet_recovery import payment_baseline
        baseline = max(reserved, payment_baseline(self, config['payer'], chain, channel_id))
        if (amount - baseline > integer(rule.get("max_payment_micro_usd", 0))
                or amount > integer(rule.get("max_channel_micro_usd", 0))):
            raise PolicyRefused("CUSTODY_VOUCHER_LIMIT", "Batch voucher exceeds independent payment or channel policy")
        return slot, [("x402", amount, integer(rule.get("lifetime_micro_usd", 0)))]

    def _batch_withdrawal(self, args):
        from x402.mechanisms.evm.batch_settlement.constants import VOUCHER_TYPES
        from x402.mechanisms.evm.batch_settlement.types import ChannelConfig
        from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id, get_batch_settlement_eip712_domain

        from src.custody.batch import validate_withdrawal

        config, chain = validate_withdrawal(**args)
        channel = compute_channel_id(ChannelConfig.from_dict(config), chain)
        self._batch(dict(domain=get_batch_settlement_eip712_domain(chain), types=VOUCHER_TYPES,
            primary_type='Voucher', message={'channelId': channel, 'maxClaimableAmount': 0},
            wallet_address=args['wallet_address'], channel_config=config))
        rule, tx = self.settings['x402_batch'], args['unsigned_tx']
        if (tx['gas'] > integer(rule.get('max_withdraw_gas', 0))
                or tx['gasPrice'] > integer(rule.get('max_withdraw_gas_price', 0))
                or tx['gas'] * tx['gasPrice'] > integer(rule.get('max_withdraw_fee_wei', 0))):
            raise ValueError('Escrow withdrawal exceeds independently authorized gas limits')
        request_digest = digest({'operation': 'sign_batch_withdrawal', 'arguments': args})
        approved = self.db.execute('SELECT created_at FROM approvals WHERE digest=?', (request_digest,)).fetchone()
        if not approved or approved[0] < int(time.time()) - 600:
            raise ValueError('Escrow withdrawal requires an exact, recent human approval')
        self.db.execute('DELETE FROM approvals WHERE digest=?', (request_digest,))
        return f"tx:{config['payer'].lower()}:{chain}:{tx['nonce']}", [
            (f"gas:{config['payer'].lower()}:{chain}", tx['gas'] * tx['gasPrice'],
             integer(rule.get('lifetime_withdraw_fee_wei', 0)))]

    def sign(self, operation: str, args: dict, sign_function):
        """Reserve, sign and journal one request.

        - An exact retry returns the stored signature without signing again or
          reserving budget. Under unchanged policy, only time-bound validity is
          rechecked; under changed policy, the request must pass the current
          policy in full.
        - A reservation whose signing raised or never completed is refunded and
          its slot freed, because its signature never left custody.
        - A different transaction at a ``tx:`` nonce slot is allowed when it
          passes policy on its own; the slot is charged per scope at the
          maximum of everything signed there (see ``_reserve``).
        - A different x402, SIWX or marketplace request at a slot that already
          released a signature is refused.
        """
        request_digest = digest({"operation": operation, "arguments": args})
        self.db.execute("BEGIN IMMEDIATE")
        try:
            policy_digest = digest(self.settings)
            from src.custody.allocation import Allocation
            allocation = Allocation(self)
            allocation_key = None
            if operation == "sign_batch_payment" and args["primary_type"] == "ReceiveWithAuthorization":
                allocation.ensure_not_cancelled(args)
            # Exact retries return the protected stored signature and never sign
            # or reserve twice, whatever policy was active when it was signed.
            previous = self.db.execute("SELECT result, policy_digest FROM signatures WHERE digest=? AND result IS NOT NULL",
                                       (request_digest,)).fetchone()
            if previous:
                # A cached signature can still be spendable. Recheck time-bound
                # proof/payment validity without claiming another budget unit or
                # consuming the already used human marketplace approval. A
                # changed policy must authorize the cached request again in full.
                if previous[1] != policy_digest:
                    self.authorize(operation, args)
                elif operation == "sign_x402_authorization":
                    self._x402(args)
                elif operation == "sign_batch_payment":
                    self._batch(args, replay=True)
                elif operation in {"sign_siwx_message", "sign_accounting_identity"}:
                    self.authorize(operation, args)
                elif operation == "sign_marketplace_proof":
                    from src.services.wallet_manager import _validate_marketplace_proof
                    _validate_marketplace_proof(**args)
                self._record(operation, request_digest, "replayed")
                self.db.commit()
                return json.loads(previous[0])
            if operation in {'sign_x402_authorization', 'sign_batch_payment'}:
                from src.custody.wallet_selection import require_new_payment
                require_new_payment(self, args['wallet_address'],
                                    args.get('channel_config') if operation == 'sign_batch_payment' else None)
            replay_key, claims = self.authorize(operation, args)
            if operation == 'sign_batch_payment':
                from src.custody.allocation_scope import bind_channel
                from src.custody.batch import validate
                channel, config, _amount, chain = validate(**args)
                bind_channel(self.db, channel, config, chain)
            self._release_unsigned(replay_key)
            other = self.db.execute("SELECT 1 FROM signatures WHERE replay_key=? AND digest<>? AND result IS NOT NULL",
                                    (replay_key, request_digest)).fetchone()
            if other and not replay_key.startswith(("tx:", "batch-voucher:", "batch-deposit:")):
                raise PolicyRefused("CUSTODY_NONCE_CONFLICT", "A different request already used this signing nonce")
            allocation_key = allocation.before_sign(operation, args)
            self._reserve(replay_key, claims)
            if operation in {"sign_x402_authorization", "sign_batch_payment"}:
                allocation.require_capacity()
            self.db.execute("INSERT INTO signatures(replay_key,digest,policy_digest,result) VALUES(?,?,?,NULL)",
                            (replay_key, request_digest, policy_digest))
            self._record(operation, request_digest, "replacement_reserved" if other else "reserved")
            # Commit BEFORE signing: a crash after signing must not release budget.
            self.db.commit()
        except Exception as error:
            self.db.rollback()
            self._record(operation, request_digest, "refused",
                         error.code if isinstance(error, PolicyRefused) else "CUSTODY_REQUEST_REFUSED")
            self.db.commit()
            raise
        try:
            result = sign_function()
        except Exception:
            self.db.execute("BEGIN IMMEDIATE")
            self._release_unsigned(replay_key)
            self._record(operation, request_digest, "released_unsigned")
            self.db.commit()
            raise
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute("UPDATE signatures SET result=? WHERE replay_key=? AND digest=?",
                        (canonical(result), replay_key, request_digest))
        self._confirm_released(replay_key, claims)
        allocation.signed(allocation_key)
        self._record(operation, request_digest, "signed")
        self.db.commit()
        return result
