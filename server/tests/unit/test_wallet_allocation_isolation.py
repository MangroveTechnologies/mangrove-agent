"""Wallet boundaries must not change retained monetary history."""
import copy

import pytest
from eth_account import Account

from src.custody.allocation import Allocation
from src.custody.policy import Policy, canonical
from tests.unit import test_custody_allocation as fixtures
from tests.unit.test_batch_custody import voucher
from tests.unit.test_custody import payment
from tests.unit.test_custody_allocation import accept, prepare, receipt, sign

allocation = fixtures.allocation
channel = fixtures.channel


def switch(a, channel, cap=10_000_000):
    account, config = channel
    for name in ('x402', 'x402_batch'):
        a.policy._base_settings[name]['wallet_address'] = account.address
        a.policy._base_settings[name]['lifetime_micro_usd'] = cap


def second_channel(channel):
    account = Account.create()
    config = dict(channel[1], payer=account.address, payerAuthorizer=account.address)
    return account, config


def test_deposits_and_vouchers_do_not_consume_another_wallet_allowance(allocation):
    a, first, key = allocation
    args, record = prepare(a, first)
    sign(a, args)
    with a.db:
        a.confirmed(record['identifier'], 100)
    a.policy.sign('sign_batch_payment', voucher(first, 2_000_000), lambda: 'first-voucher')
    accept(a, first, receipt(a, first, key))
    history = a.db.execute('SELECT * FROM signatures').fetchall()
    second = second_channel(first)
    switch(a, second, 5_000_000)
    assert a.components()['committed'] == 0
    assert a.snapshot(second[0].address)['actual_spent_micro_usd'] is None
    args2, record2 = prepare(a, second, 5_000_000)
    sign(a, args2)
    assert a.components()['committed'] == 5_000_000
    switch(a, first)
    assert a.components()['committed'] == 6_000_000
    assert a.policy.sign('sign_batch_payment', args, lambda: pytest.fail('Exact retry signed again')) == 'synthetic-signature'
    assert a.db.execute('SELECT * FROM signatures').fetchall()[:len(history)] == history
    assert a._usage('x402_deposits') == 11_000_000


def test_observed_external_escrow_is_scoped_and_survives_restart(allocation, tmp_path):
    a, first, key = allocation
    accept(a, first, receipt(a, first, key))
    second = second_channel(first)
    switch(a, second)
    assert a.components()['external'] == 0
    a.db.commit()
    restarted = Policy(copy.deepcopy(a.policy._base_settings), tmp_path)
    try:
        other = Allocation(restarted)
        assert other.components()['committed'] == 0
        switch(other, first)
        assert other.components()['committed'] == 6_000_000
    finally:
        restarted.db.close()


def test_direct_payment_usage_is_scoped_without_resetting_global_journal(allocation):
    a, first, _ = allocation
    request = payment(first[0], value=3_000_000)
    a.policy.sign(request['operation'], request['arguments'], lambda: 'direct')
    second = second_channel(first)
    switch(a, second)
    assert a.components()['direct'] == 0
    assert a._usage('x402') == 3_000_000
    switch(a, first)
    assert a.components()['direct'] == 3_000_000


def test_unattributable_legacy_usage_remains_held_for_every_wallet(allocation):
    a, first, _ = allocation
    a.policy._add_usage('x402_deposits', 2_000_000)
    a.db.commit()
    assert a.components()['committed'] == 2_000_000
    switch(a, second_channel(first))
    assert a.components()['committed'] == 2_000_000
    assert a.snapshot()['unattributed_hold_micro_usd'] == 2_000_000


def test_foreign_pending_decrease_does_not_lower_selected_wallet_ceiling(allocation):
    a, first, _ = allocation
    other = second_channel(first)
    with a.db:
        a.db.execute('INSERT INTO spending_requests VALUES(?,?,?,?,?,NULL,NULL)',
                     ('foreign', canonical({'wallet_address': other[0].address.lower(), 'chain_id': 84532,
                                             'total_limit_micro_usd': 1}), 'revision', 'base', 'approved_pending_sync'))
    prepare(a, first, 5_000_000)
    assert a.components()['committed'] == 5_000_000


def test_same_wallet_channels_remain_additive_and_bound_to_one_allowance(allocation):
    a, first, _ = allocation
    args, _ = prepare(a, first, 6_000_000)
    sign(a, args)
    other = first[0], dict(first[1], salt='0x' + 'ab' * 32)
    with pytest.raises(ValueError, match='unallocated'):
        prepare(a, other, 5_000_000)
    assert a.components()['committed'] == 6_000_000


def test_migration_recovers_owners_from_original_deposits_without_changing_journals(allocation, tmp_path):
    a, first, _ = allocation
    args, _ = prepare(a, first)
    sign(a, args)
    a.policy.sign('sign_batch_payment', voucher(first, 2_000_000), lambda: 'voucher')
    before = {t: a.db.execute('SELECT * FROM ' + t).fetchall() for t in ('usage', 'slot_claims', 'signatures', 'allowance_deposits')}
    a.db.execute('DROP TABLE allowance_channel_owners')
    a.db.commit()
    switch(a, second_channel(first))
    for _ in range(2):
        restarted = Policy(copy.deepcopy(a.policy._base_settings), tmp_path)
        try:
            assert Allocation(restarted).components()['committed'] == 0
            for table, records in before.items():
                assert restarted.db.execute('SELECT * FROM ' + table).fetchall() == records
        finally:
            restarted.db.close()


def test_unknown_voucher_cannot_disappear_on_selection_or_migration(allocation, tmp_path):
    a, first, _ = allocation
    a.policy.sign('sign_batch_payment', voucher(first, 2_000_000), lambda: 'voucher')
    a.db.execute('DROP TABLE allowance_channel_owners')
    a.db.commit()  # Simulate old voucher-only history with no proposal or receipt.
    switch(a, second_channel(first))
    restarted = Policy(copy.deepcopy(a.policy._base_settings), tmp_path)
    try:
        state = Allocation(restarted).snapshot()
        assert state['committed_micro_usd'] == 2_000_000
        assert state['unattributed_hold_micro_usd'] == 2_000_000
        assert state['actual_spent_micro_usd'] is None
    finally:
        restarted.db.close()


def test_conflicting_owner_evidence_is_rejected(allocation):
    from src.custody.allocation_scope import bind_channel
    a, first, _ = allocation
    channel_id = voucher(first)['message']['channelId']
    with a.db:
        bind_channel(a.db, channel_id, first[1], 84532)
    other = second_channel(first)
    with pytest.raises(ValueError, match='ownership evidence'):
        with a.db:
            bind_channel(a.db, channel_id, other[1], 84532)
    assert a.db.execute('SELECT wallet FROM allowance_channel_owners').fetchone()[0] == first[0].address.lower()


def test_enrolled_signing_ceiling_is_wallet_scoped_and_global_history_is_preserved(allocation):
    from src.custody.allocation_scope import bind_channel
    a, first, _ = allocation
    # Isolate the reserve gate from the independent accounting/selection gates.
    a.policy._base_settings['enrollment_revision'] = 'synthetic-enrollment'
    first_slot = 'batch-voucher:' + voucher(first)['message']['channelId']
    with a.db:
        bind_channel(a.db, first_slot.removeprefix('batch-voucher:'), first[1], 84532)
        a.policy._reserve(first_slot, [('x402', 9_000_000, 10_000_000)])
        a.policy._confirm_released(first_slot, [('x402', 9_000_000, 10_000_000)])
    second = second_channel(first)
    switch(a, second, 5_000_000)
    slot = 'batch-voucher:' + voucher(second)['message']['channelId']
    with a.db:
        bind_channel(a.db, slot.removeprefix('batch-voucher:'), second[1], 84532)
        a.policy._reserve(slot, [('x402', 5_000_000, 5_000_000)])
        a.policy._confirm_released(slot, [('x402', 5_000_000, 5_000_000)])
    assert a._usage('x402') == 14_000_000
    assert a.policy._budget_usage('x402') == 5_000_000
    with pytest.raises(ValueError, match='exhausted'):
        with a.db:
            a.policy._reserve(slot, [('x402', 5_000_001, 5_000_000)])
    switch(a, first)
    assert a.policy._budget_usage('x402') == 9_000_000


def test_legacy_administrator_signing_ceiling_remains_installation_wide(allocation):
    a, first, _ = allocation
    request = payment(first[0], value=6_000_000)
    a.policy.sign(request['operation'], request['arguments'], lambda: 'direct')
    second = second_channel(first)
    switch(a, second, 5_000_000)
    request = payment(second[0], value=1)
    with pytest.raises(ValueError, match='exhausted'):
        a.policy.sign(request['operation'], request['arguments'], lambda: pytest.fail('Bypassed global ceiling'))


def test_scoped_expiry_credit_never_credits_a_different_wallet(allocation):
    a, first, _ = allocation
    args, record = prepare(a, first)
    sign(a, args)
    # The independent finalized-unused proof is covered by the expiry suite.
    with a.db:
        a.db.execute("UPDATE allowance_deposits SET state='expired_unused' WHERE identifier=?", (record['identifier'],))
    a.policy._base_settings['enrollment_revision'] = 'synthetic-enrollment'
    assert a.policy._budget_usage('x402_deposits') == 0
    switch(a, second_channel(first))
    assert a.policy._budget_usage('x402_deposits') == 0
    assert a._usage('x402_deposits') == 6_000_000


def test_same_wallet_different_network_is_not_shared_permission(allocation):
    a, first, _ = allocation
    args, _ = prepare(a, first)
    sign(a, args)
    for name in ('x402', 'x402_batch'):
        a.policy._base_settings[name]['chain_id'] = 8453
    assert a.components()['committed'] == 0
    assert a.components(first[0].address, 84532)['committed'] == 6_000_000


def test_failed_new_signature_preserves_previous_wallet_and_unsigned_proposal(allocation):
    a, first, _ = allocation
    args, _ = prepare(a, first)
    sign(a, args)
    other = second_channel(first)
    switch(a, other)
    args2, _ = prepare(a, other, 5_000_000)
    with a.db:
        import time

        from src.custody.policy import digest
        a.db.execute('INSERT INTO approvals VALUES(?,?)', (digest({'operation':'sign_batch_payment','arguments':args2}), int(time.time())))
    def fail():
        raise RuntimeError('synthetic signing failure')
    with pytest.raises(RuntimeError):
        a.policy.sign('sign_batch_payment', args2, fail)
    assert a.components()['pending'] == 5_000_000
    assert a._usage('x402_deposits') == 6_000_000
    switch(a, first)
    assert a.components()['committed'] == 6_000_000


def test_foreign_deposit_proposal_cannot_borrow_selected_wallet_permission(allocation):
    a, first, _ = allocation
    with pytest.raises(ValueError, match='unallocated'):
        prepare(a, second_channel(first), 5_000_000)
    assert a.db.execute('SELECT count(*) FROM allowance_deposits').fetchone()[0] == 0


def test_approval_status_and_new_proposal_use_requested_wallet_history(allocation, monkeypatch):
    import uuid

    from src.custody.spending_approvals import SpendingApprovals
    a, first, key = allocation
    req = payment(first[0], value=6_000_000)
    a.policy.sign(req['operation'], req['arguments'], lambda: 'direct')
    second = second_channel(first)
    switch(a, second)
    monkeypatch.setattr(SpendingApprovals, '_destination', lambda _: ('https://example.com', 'https://example.com/api'))
    a.policy._base_settings['enrollment_revision'] = 'synthetic-enrollment'
    store = SpendingApprovals(a.policy)
    assert store.status(second[0].address, 84532)['usage_micro_usd'] == 0
    with pytest.raises(ValueError, match='accounting'):
        store.propose(str(uuid.uuid4()), second[0].address, 84532, 5_000_000)
    accept(a, second, fixtures.empty_receipt(a, second, key))
    result = store.propose(str(uuid.uuid4()), second[0].address, 84532, 5_000_000)
    assert result['request']['usage_micro_usd'] == 0
    assert a._usage('x402') == 6_000_000


def test_unknown_voucher_and_observed_channel_are_one_hold_not_two(allocation, tmp_path):
    a, first, key = allocation
    a.policy.sign('sign_batch_payment', voucher(first, 2_000_000), lambda: 'voucher')
    accept(a, first, receipt(a, first, key))
    assert a.components()['committed'] == 6_000_000
    # Old installations retained the observed channel but only the most recent
    # wallet's receipt. No payer can be inferred from the channel hash alone.
    a.db.execute('DROP TABLE allowance_channel_owners')
    a.db.execute('DELETE FROM allowance_accounting')
    a.db.commit()
    switch(a, second_channel(first))
    restarted = Policy(copy.deepcopy(a.policy._base_settings), tmp_path)
    try:
        result = Allocation(restarted).snapshot()
        assert result['unattributed_hold_micro_usd'] == 6_000_000
        assert result['committed_micro_usd'] == 6_000_000
    finally:
        restarted.db.close()


def test_expired_retained_receipt_migrates_ownership_but_never_current_credit(allocation, tmp_path):
    import json
    import time
    a, first, key = allocation
    accept(a, first, receipt(a, first, key))
    row = a.db.execute('SELECT body FROM allowance_accounting').fetchone()
    body = json.loads(row[0])
    body['expires_at'] = int(time.time()) - 1
    a.db.execute('UPDATE allowance_accounting SET body=?', (canonical(body),))
    a.db.execute('DROP TABLE allowance_channel_owners')
    a.db.commit()
    switch(a, second_channel(first))
    restarted = Policy(copy.deepcopy(a.policy._base_settings), tmp_path)
    try:
        other = Allocation(restarted)
        assert other.components()['committed'] == 0
        switch(other, first)
        assert other.components()['committed'] == 6_000_000
        assert other.snapshot()['actual_spent_micro_usd'] is None
        assert other.snapshot()['accounting_state'] == 'stale'
    finally:
        restarted.db.close()


def test_isolation_does_not_hide_selected_wallet_own_overallocation(allocation):
    from src.custody.allocation import DOMAIN
    a, first, key = allocation
    r = receipt(a, first, key, charged=0)
    config = dict(first[1], salt='0x' + 'ef' * 32)
    second_id = voucher((first[0], config))['message']['channelId']
    second_record = dict(r['body']['channels'][0], channelId=second_id, channelConfig=config, balance='5000000')
    r['body']['channels'].append(second_record)
    r['signature'] = key.sign((DOMAIN + canonical(r['body'])).encode()).hex()
    accept(a, first, r)  # This wallet has 11 USDC of externally observed holds.
    other = second_channel(first)
    switch(a, other)
    args, record = prepare(a, other, 8_000_000)
    sign(a, args)
    with a.db:
        a.confirmed(record['identifier'], 100)
    switch(a, first, 8_000_000)
    result = a.snapshot()
    assert result['committed_micro_usd'] == 11_000_000  # Not the installation sum of 19.
    assert result['exposure_hold_micro_usd'] == 11_000_000
    assert result['state'] == 'overallocated'
    with pytest.raises(ValueError, match='unallocated'):
        a.require_capacity()
    assert a.db.execute('SELECT state FROM allowance_deposits').fetchone()[0] == 'confirmed'
