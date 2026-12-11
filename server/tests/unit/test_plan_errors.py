"""Human setup errors preserve guards and disclose only fixed diagnostics."""
import pytest
from src.custody.human_client import RemoteApprovals
from src.custody.plan_errors import PlanRefused, display

from tests.unit import test_guided_custody
from tests.unit.test_spending_approvals import approvals  # noqa: F401

guide = test_guided_custody.guide


def test_deposit_ceiling_reports_amounts_without_creating_plan(guide):
    g, a = guide
    a.policy._base_settings['x402_batch']['lifetime_deposit_micro_usd'] = 10_000_000
    a.policy.db.execute("INSERT OR REPLACE INTO usage VALUES('x402_deposits','10000000')")
    with pytest.raises(PlanRefused) as caught:
        g.plan(25_000_000, 8_000_000)
    assert caught.value.code == 'PLAN_DEPOSIT_LIMIT'
    assert caught.value.amounts['used'] == 10_000_000
    assert caught.value.amounts['requested'] == 8_000_000
    assert g._load()['plan'] is None
    assert a.policy.db.execute('SELECT count(*) FROM signatures').fetchone()[0] == 0
    assert '8.000000 USDC' in display(caught.value)


def test_rpc_failure_is_safe_and_distinct(guide, monkeypatch):
    g, _ = guide
    def fail(*args):
        raise RuntimeError('SECRET provider URL and credentials')
    monkeypatch.setattr(g, '_balances', fail)
    with pytest.raises(PlanRefused) as caught:
        g.plan(25_000_000, 8_000_000)
    assert caught.value.code == 'PLAN_BALANCE_UNAVAILABLE'
    assert 'SECRET' not in display(caught.value)
    assert g._load()['plan'] is None


def test_untrusted_diagnostics_cannot_disclose_text():
    assert 'SECRET' not in display(PlanRefused('SECRET', {'used': 'SECRET'}))
    error = PlanRefused('PLAN_DEPOSIT_LIMIT', {'used': True, 'maximum': -1, 'requested': 8_000_000, 'secret': 'SECRET'})
    assert error.amounts == {'requested': 8_000_000}


@pytest.mark.parametrize('operation', ['guided_plan', 'guided_budget_plan'])
def test_timeout_has_fixed_message(operation):
    class Client:
        def call(self, *args):
            raise TimeoutError('SECRET')
    with pytest.raises(PlanRefused) as caught:
        getattr(RemoteApprovals(Client()), operation)(10_000_000, 8_000_000)
    assert caught.value.code == 'PLAN_CONNECTION_UNAVAILABLE'
    assert 'SECRET' not in display(caught.value)


@pytest.mark.parametrize('operation', ['guided_plan', 'guided_budget_plan'])
@pytest.mark.parametrize('known', [True, False])
@pytest.mark.parametrize('human,authorized', [(True, True), (False, True), (True, False)])
def test_diagnostic_wire_only_for_authenticated_human(monkeypatch, human, authorized, operation, known):
    import threading
    from types import SimpleNamespace

    from src.custody import daemon
    from src.custody.human_channel import HumanBroker
    def fail(request):
        if not known:
            raise RuntimeError('SECRET unrecognized exception')
        raise PlanRefused('PLAN_DEPOSIT_LIMIT', {'requested': 8_000_000, 'secret': 'SECRET'})
    broker = object.__new__(HumanBroker) if human else SimpleNamespace()
    broker.dispatch = fail
    monkeypatch.setattr(daemon, 'peer_uid', lambda _: 123 if authorized else 999)
    monkeypatch.setattr(daemon, 'receive', lambda *a, **k: {'operation': operation, 'arguments': {}})
    sent = []
    monkeypatch.setattr(daemon, 'send', lambda connection, result: sent.append(result))
    class Connection:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def settimeout(self, value):
            pass
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    daemon._handle(Connection(), broker, 123, threading.Lock(), slots)
    assert ('plan_code' in sent[0]) == (human and authorized and known)
    assert 'SECRET' not in str(sent)
    if human and authorized and known:
        assert sent[0]['amounts'] == {'requested': 8_000_000}


@pytest.mark.parametrize('operation', ['guided_plan', 'guided_budget_plan'])
def test_human_client_to_display(monkeypatch, operation):
    import stat
    from types import SimpleNamespace

    from src.custody import human_client
    c = object.__new__(human_client.HumanClient)
    c.settings = {'custody_uid': 321}
    c.path = SimpleNamespace(parent='synthetic', lstat=lambda: SimpleNamespace(st_mode=stat.S_IFSOCK, st_uid=321))
    monkeypatch.setattr(c, 'require_role', lambda: None)
    monkeypatch.setattr(human_client, 'check_ancestors', lambda *a, **k: None)
    monkeypatch.setattr(human_client, 'peer_uid', lambda _: 321)
    monkeypatch.setattr(human_client, 'send', lambda *a: None)
    monkeypatch.setattr(human_client, 'receive', lambda *a, **k: {
        'ok': False, 'plan_code': 'PLAN_DEPOSIT_LIMIT', 'amounts': {'used': 10_000_000}, 'error': 'SECRET'})
    class Connection:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def settimeout(self, value):
            pass
        def connect(self, path):
            pass
    monkeypatch.setattr(human_client.socket, 'socket', lambda *a: Connection())
    with pytest.raises(PlanRefused) as caught:
        c.call(operation, {})
    assert 'Deposit-signing capacity in use: 10.000000 USDC' in display(caught.value)
    assert 'SECRET' not in display(caught.value)
