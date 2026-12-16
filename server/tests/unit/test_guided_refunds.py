from unittest.mock import Mock
import pytest
from src.services import guided_refunds as bridge
from src.services import batch_payment_service as batch


@pytest.fixture
def case(monkeypatch):
    request = dict(id='intent', wallet='payer', chainId=8453, origin='https://service.test', channel='channel',
                   amount='4999999', charged='1', refund_id=None)
    snapshot = dict(selected_wallet='payer', chain_id=8453, service_origin='https://service.test')
    calls = []
    def call(operation, args):
        calls.append((operation, args))
        return request if operation == 'refund_work' else {}
    monkeypatch.setattr(bridge.client, 'call', call)
    prepare = Mock(return_value=dict(refundId='original', amount='4999999', charged='1'))
    submit = Mock(return_value=dict(state='pending'))
    monkeypatch.setattr(batch, 'prepare_refund', prepare)
    monkeypatch.setattr(batch, 'submit_refund', submit)
    return request, snapshot, calls, prepare, submit


def test_prepared_identity_is_recorded_before_submission(case):
    request, snapshot, calls, prepare, submit = case
    def execute(identifier):
        assert calls[-1][1]['phase'] == 'prepared'
        assert calls[-1][1]['refund_id'] == identifier
        return {'state': 'pending'}
    submit.side_effect = execute
    bridge.progress(snapshot)
    prepare.assert_called_once_with('channel', expected_amount='4999999', expected_charged='1', requested_refund_id='intent')
    assert calls[-1][1]['phase'] == 'pending'


def test_uncertain_retry_never_prepares_replacement(case):
    request, snapshot, calls, prepare, submit = case
    request['refund_id'] = 'original'
    submit.side_effect = TimeoutError()
    bridge.progress(snapshot)
    prepare.assert_not_called()
    submit.assert_called_once_with('original')


def test_changed_terms_never_submit(case):
    request, snapshot, calls, prepare, submit = case
    prepare.return_value['amount'] = '1'
    bridge.progress(snapshot)
    submit.assert_not_called()
    assert calls[-1][1]['phase'] == 'review'


def test_missing_human_intent_does_nothing(case, monkeypatch):
    _, snapshot, _, prepare, submit = case
    monkeypatch.setattr(bridge.client, 'call', lambda *_: None)
    bridge.progress(snapshot)
    prepare.assert_not_called()
    submit.assert_not_called()


def test_cancel_tombstone_is_durable_before_protected_guard_releases(case, monkeypatch):
    request, snapshot, calls, prepare, submit = case
    request['cancel_requested'] = True
    cancelled = []
    def cancel(identifier, channel):
        cancelled.append((identifier, channel))
        assert not any(args.get('phase') == 'cancelled' for _, args in calls)
        return {'state': 'cancelled'}
    monkeypatch.setattr(batch, 'cancel_native_refund', cancel)
    bridge.progress(snapshot)
    assert cancelled == [('intent', 'channel')]
    assert calls[-1][1]['phase'] == 'cancelled'
    prepare.assert_not_called()
    submit.assert_not_called()


def test_refused_prepared_ack_cannot_reach_submission(case, monkeypatch):
    request, snapshot, calls, prepare, submit = case
    original = bridge.client.call
    def call(operation, args):
        if operation == 'refund_report' and args['phase'] == 'prepared':
            raise ValueError('Cancellation fenced the acknowledgement')
        return original(operation, args)
    monkeypatch.setattr(bridge.client, 'call', call)
    bridge.progress(snapshot)
    submit.assert_not_called()
