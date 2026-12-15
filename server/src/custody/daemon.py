"""Dedicated-UID narrow signing service. No administrator RPCs exist."""
from __future__ import annotations

import argparse
import fcntl
import inspect
import os
import signal
import socket
import threading
from contextlib import nullcontext
from pathlib import Path

from src.custody.bootstrap import initialize, validate_human_channel
from src.custody.policy import Policy
from src.custody.reconciliation import Reconciliation
from src.custody.review_errors import ReviewRefused, public_review_code
from src.custody.transport import peer_uid, receive, send


class Broker:
    def __init__(self, settings):
        self.settings = settings
        self.policy = Policy(settings.get("policy", {}), Path(settings["state_dir"]))
        self.selection_changed = threading.Condition()
        self.selection_generation = 0

    def notify_selection(self):
        with self.selection_changed:
            self.selection_generation += 1
            self.selection_changed.notify_all()

    def agent_request(self, request):
        from src.custody.agent_scope import validate_request, installed_record, scope, READ_ONLY
        expected = self.settings.get('_agent_scope')
        if self.settings.get('_installed_agent_scope'):
            # Probes must work during initial install and transactional upgrades.
            if request.get('operation') in READ_ONLY and 'agent_scope' not in request:
                return validate_request(request, None)
            from src.config import app_config
            expected = scope(installed_record())
            if expected['network'] != app_config.X402_NETWORK:
                raise ValueError('Agent network publication is incomplete')
        return validate_request(request, expected)

    def dispatch(self, request):
        request = self.agent_request(request)
        from src.services import wallet_manager

        if set(request) != {"operation", "arguments"} or not isinstance(request["arguments"], dict):
            raise ValueError("Invalid custody request")
        operation, arguments = request["operation"], request["arguments"]
        if operation == 'wallet_selection_ack':
            from src.custody.wallet_selection import acknowledge
            return acknowledge(self.policy, **arguments)
        if operation == 'wallet_selection_check':
            from src.custody.wallet_selection import require_ready
            return require_ready(self.policy, **arguments)
        if operation == 'propose_escrow_review':
            from src.custody.action_requests import ActionRequests
            return ActionRequests(self.policy).propose_escrow(**arguments)
        if operation == 'escrow_review_status':
            from src.custody.action_requests import ActionRequests
            return ActionRequests(self.policy).reconcile_status(**arguments)
        if operation in {'refund_work', 'refund_report'}:
            from src.custody.refund_requests import RefundRequests
            returns = RefundRequests(self.policy)
            if operation == 'refund_work' and not arguments:
                return returns.work()
            if operation == 'refund_report':
                return returns.report(**arguments)
            raise ValueError('Invalid return inspection')
        if operation in {'guided_setup_status', 'guided_setup_report', 'guided_accounting_report'}:
            from src.custody.guided_setup import GuidedSetup
            guide = GuidedSetup(self.policy)
            if operation == 'guided_setup_status' and not arguments:
                return guide.status(agent=True)
            if operation == 'guided_setup_report':
                return guide.report(**arguments)
            if operation == 'guided_accounting_report':
                result = guide.report_accounting(**arguments)
                self.notify_selection()
                return result
            raise ValueError('Invalid guided setup inspection')
        if operation in {"propose_spending_limit", "spending_limit_status", "spending_request_status"}:
            from src.custody.spending_approvals import SpendingApprovals
            approvals = SpendingApprovals(self.policy)
            method = {"propose_spending_limit": approvals.propose,
                      "spending_limit_status": approvals.status,
                      "spending_request_status": approvals.review}[operation]
            return method(**arguments)
        if operation == "readiness":
            from src.custody.readiness import inspect as inspect_readiness

            return inspect_readiness(self.policy, **arguments)
        if operation == "list_wallets" and not arguments:
            return [item.model_dump(mode="json") for item in wallet_manager.list_wallets()]
        if operation == "create_wallet":
            raise ValueError("Wallet creation requires independent human approval")
        allowed = {"sign", "sign_x402_authorization", "sign_siwx_message", "sign_marketplace_proof", "sign_batch_payment"}
        if operation not in allowed:
            raise ValueError("Operation is not available to the agent")
        inspect.signature(getattr(wallet_manager, operation)).bind(**arguments)
        # Deterministic metadata preconditions do not create a signature and
        # must not consume a nonce or budget. A later human backup can then
        # retry the same operation normally.
        if operation in {"sign", "sign_x402_authorization", "sign_marketplace_proof", "sign_batch_payment"}:
            wallet_manager.require_backup_confirmed(arguments["wallet_address"])
        row = wallet_manager._get_wallet_row(arguments["wallet_address"])
        if not row or (operation != "sign_marketplace_proof" and row["chain"] != "evm"):
            raise ValueError("Signing wallet has the wrong chain adapter")

        def perform():
            forwarded = dict(arguments)
            if operation == "sign":
                from src.services.transaction_intent import intent_from_dict
                forwarded["intent"] = intent_from_dict(forwarded["intent"])
            result = getattr(wallet_manager, operation)(**forwarded)
            return "0x" + result.hex() if isinstance(result, bytes) else result

        return self.policy.sign(operation, arguments, perform)


MAX_CONNECTIONS = 8
READ_DEADLINE_SECONDS = 10


def _acquire_state_lock(state_dir: Path) -> int:
    """Hold an exclusive lock on the state directory for the daemon's lifetime.

    The startup reservation sweep is safe only when no other daemon can be
    signing from the same ledger, so a second daemon refuses to start.
    """
    descriptor = os.open(state_dir / "daemon.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        raise ValueError("A custody daemon is already running for this state directory") from None
    return descriptor


def _ignore_shutdown_signals() -> None:
    """Stop SIGTERM and SIGINT from interrupting a shutdown that has started."""
    try:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    except ValueError:
        pass  # Off the main thread, no Python signal handler can interrupt this thread.


def _handle(connection, broker, agent_uid, dispatch_lock, slots):
    """Read, authorize and answer one client; only dispatch is serialized."""
    try:
        with connection:
            connection.settimeout(READ_DEADLINE_SECONDS)
            request = None
            try:
                if peer_uid(connection) != agent_uid:
                    raise ValueError("Unauthorized custody peer")
                request = receive(connection, timeout_seconds=READ_DEADLINE_SECONDS)
                if request.get('operation') == 'wallet_selection_wait' and isinstance(broker, Broker):
                    request = broker.agent_request(request)
                    args = request.get('arguments')
                    if (set(request) != {'operation', 'arguments'} or not isinstance(args, dict)
                            or set(args) != {'token', 'timeout'} or not isinstance(args['token'], str)
                            or len(args['token']) != 64 or type(args['timeout']) is not int
                            or not 1 <= args['timeout'] <= 30):
                        raise ValueError('Invalid selection watch')
                    from src.custody.wallet_selection import current
                    with broker.selection_changed:
                        generation = broker.selection_generation
                    with dispatch_lock:
                        selected = current(broker.policy)
                    if selected is None or selected['token'] == args['token']:
                        # Never hold the signing/approval lock while waiting.
                        with broker.selection_changed:
                            broker.selection_changed.wait_for(lambda: broker.selection_generation != generation,
                                                              timeout=args['timeout'])
                    with dispatch_lock:
                        result = current(broker.policy)
                    send(connection, {'ok': True, 'result': result})
                    return
                with dispatch_lock:
                    result = broker.dispatch(request)
                send(connection, {"ok": True, "result": result})
            except Exception as error:
                # Never reflect a request, signature, internal exception or secret.
                response = {"ok": False, "error": "Custody operation refused"}
                from src.custody.policy import digest
                from src.custody.refusal_errors import PolicyRefused, public_code
                if isinstance(request, dict) and str(request.get('operation', '')).startswith('sign'):
                    response['code'] = (public_code(error.code) if isinstance(error, PolicyRefused)
                                        else None) or 'CUSTODY_REQUEST_REFUSED'
                    # Same digest as the signing audit; no arguments or secrets are exposed.
                    try:
                        response['diagnostic_id'] = digest(request)
                    except (ValueError, TypeError):
                        pass

                if (isinstance(error, ReviewRefused) and isinstance(request, dict)
                        and request.get('operation') in {'guided_setup_report', 'propose_escrow_review', 'escrow_review_status'}
                        and public_review_code(error.code)):
                    response['code'] = error.code
                from src.custody.human_channel import HumanBroker
                from src.custody.plan_errors import PlanRefused, details
                if (isinstance(broker, HumanBroker) and isinstance(error, PlanRefused)
                        and isinstance(request, dict) and request.get('operation') in {'guided_plan', 'guided_budget_plan'}):
                    response['plan_code'] = error.code
                    response['amounts'] = details(error.amounts)
                from src.custody.launch_eligibility import LaunchRefused
                if (isinstance(broker, HumanBroker) and isinstance(request, dict)
                        and request.get('operation') == 'wallet_launch_check'):
                    response['launch_code'] = error.code if isinstance(error, LaunchRefused) else 'LAUNCH_CHECK_UNAVAILABLE'
                from src.custody.verification import VerificationRefused
                if (isinstance(broker, HumanBroker) and isinstance(error, VerificationRefused)
                        and isinstance(request, dict) and str(request.get('operation', '')).startswith('verification_')):
                    response['verification_code'] = error.code
                try:
                    send(connection, response)
                except (OSError, ValueError):
                    pass  # The client disconnected or stalled; it gets no response.
    finally:
        slots.release()


class HumanListener:
    """Separate human admission; same serialized custody policy and wallet state."""
    def __init__(self, settings, broker, dispatch_lock):
        from src.custody.human_channel import HumanBroker
        self.path = validate_human_channel(settings)
        if self.path is None or self.path.exists() or self.path.is_symlink():
            raise ValueError('Human endpoint is missing or already exists')
        self.uid = settings['human_uid']
        self.broker = HumanBroker(broker)
        self.dispatch_lock = dispatch_lock
        self.slots = threading.BoundedSemaphore(4)
        self.stopping = threading.Event()
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)

    def __enter__(self):
        try:
            self.listener.bind(str(self.path))
            self.path.chmod(0o666)
            self.listener.settimeout(0.5)
            self.listener.listen(8)
            self.thread = threading.Thread(target=self._accept, daemon=True)
            self.thread.start()
            return self
        except BaseException:
            self.listener.close()
            self.path.unlink(missing_ok=True)
            raise

    def _accept(self):
        while not self.stopping.is_set():
            try:
                connection, _ = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            if not self.slots.acquire(blocking=False):
                connection.close()
                continue
            threading.Thread(target=_handle,
                             args=(connection, self.broker, self.uid, self.dispatch_lock, self.slots),
                             daemon=True).start()

    def __exit__(self, *_error):
        self.stopping.set()
        self.listener.close()
        self.thread.join(timeout=1)
        self.path.unlink(missing_ok=True)


def serve(settings):
    from src.custody.startup_status import mark
    mark('policy_recovery')
    path = Path(settings["socket_path"])
    if path.exists() or path.is_symlink():
        # Do not unlink an existing daemon's endpoint or arbitrary files.
        raise ValueError("Custody socket already exists; stop the old service and remove its stale socket as the administrator")
    # Each client reads its request in its own thread, so a silent or slow
    # client holds one slot until its read deadline instead of blocking the
    # service. Policy and signing still run one request at a time.
    dispatch_lock = threading.Lock()
    state_lock = _acquire_state_lock(Path(settings["state_dir"]))
    try:
        broker = Broker(settings)
        broker.policy.recover_unfinished()
        def terminate(_signum, _frame):
            _ignore_shutdown_signals()
            raise SystemExit(0)
        signal.signal(signal.SIGTERM, terminate)
        signal.signal(signal.SIGINT, terminate)
        slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        human = HumanListener(settings, broker, dispatch_lock) if validate_human_channel(settings) else nullcontext()
        mark('listeners')
        with Reconciliation(settings, broker.policy, dispatch_lock), human, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            # Traversal is read-only to the agent; peer UID authenticates every call.
            path.chmod(0o666)
            listener.listen(16)
            mark('ready')
            try:
                while True:
                    connection, _ = listener.accept()
                    if not slots.acquire(blocking=False):
                        with connection:
                            connection.settimeout(1)
                            try:
                                send(connection, {"ok": False, "error": "Custody service is busy"})
                            except (OSError, ValueError):
                                pass  # A refused client that does not read gets nothing.
                        continue
                    threading.Thread(target=_handle, args=(connection, broker, settings["agent_uid"], dispatch_lock, slots),
                                     daemon=True).start()
            finally:
                path.unlink(missing_ok=True)
    finally:
        # Release the state lock only once no request can still sign. Taking
        # dispatch_lock and keeping it waits for a request that is reserving,
        # signing or journaling and stops any later one, so every reservation
        # has its signature stored or has been refunded before a successor's
        # startup sweep can run. Stop signals are ignored first, and the
        # handler ignores repeats, so no signal can cut the wait short.
        try:
            _ignore_shutdown_signals()
        finally:
            try:
                dispatch_lock.acquire()
            finally:
                os.close(state_lock)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    settings = initialize(args.config)
    if Path(args.config) == Path('/Library/MangroveCustody/configuration/policy.json'):
        settings['_installed_agent_scope'] = True
    serve(settings)


if __name__ == "__main__":
    main()
