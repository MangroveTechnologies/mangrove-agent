"""Funding is allocation; its explicit fee is a separate billed category."""
import copy
import time
import uuid
from unittest.mock import Mock

import pytest

from src.custody import runtime
from src.custody.action_requests import ActionRequests
from src.custody.allocation import DOMAIN, charge_parts
from src.custody.approval_ui import HumanApprovals, ReviewedEscrow, escrow_summary
from src.custody.batch import validate_escrow_request, validate_funding_charge
from src.custody.policy import canonical, digest
from tests.unit.test_custody_allocation import allocation, channel, prepare, sign, receipt, accept
from tests.unit.test_batch_custody import deposit


def fee_request(channel):
    args = deposit(channel)
    args['message']['value'] = 6_000_000
    return {'operation':'sign_batch_payment', 'arguments':args,
            'funding_charge':dict(kind='escrow_funding', amount_micro_usdc=1, cumulative_micro_usdc=1)}


def test_exact_fee_is_visible_and_bound_to_human_review(allocation, monkeypatch):
    a, ch, key = allocation
    monkeypatch.setattr(runtime, '_active', True)
    request = fee_request(ch)
    queue = ActionRequests(a.policy)
    queued = queue.propose_escrow(str(uuid.uuid4()), request)
    controller = HumanApprovals(a.policy, Mock())
    reviewed = ReviewedEscrow(canonical(request), queued['revision'])
    controller.approve_escrow(reviewed)
    assert '0.000001 USDC' in escrow_summary(request)
    assert '5.999999 USDC' in escrow_summary(request)
    assert a.db.execute('SELECT 1 FROM approvals WHERE digest=?',
        (digest({'operation':'sign_batch_payment','arguments':request['arguments']}),)).fetchone()
    changed = copy.deepcopy(request)
    changed['funding_charge']['cumulative_micro_usdc'] = 2
    with pytest.raises(ValueError, match='changed'):
        controller.approve_escrow(ReviewedEscrow(canonical(changed), reviewed.revision))
    assert a.components()['committed'] == 6_000_000


@pytest.mark.parametrize('amount', [0, 2, True, '1'])
def test_fee_amount_cannot_change_or_hide(allocation, amount):
    a, ch, key = allocation
    request = fee_request(ch)
    request['funding_charge']['amount_micro_usdc'] = amount
    with pytest.raises(ValueError):
        validate_escrow_request(request)


def test_fee_cumulative_must_match_verified_bill_not_arbitrary_exposure(allocation):
    a, ch, key = allocation
    request = fee_request(ch)
    request['funding_charge']['cumulative_micro_usdc'] = 2
    with pytest.raises(ValueError, match='exactly'):
        validate_funding_charge(a.policy, request)


def test_funding_fee_and_tools_conserve_original_allowance(allocation, monkeypatch):
    a, ch, key = allocation
    args, record = prepare(a, ch)
    sign(a, args)
    a.confirmed(record['identifier'])
    a.db.commit()
    clock = int(time.time())
    for index, tools in enumerate((0, 100_000)):
        monkeypatch.setattr(time, "time", lambda: clock + index*61)
        value = receipt(a, ch, key, charged=tools+1)
        entry=value['body']['channels'][0]
        entry.update(fundingChargedCumulativeAmount='1', toolChargedCumulativeAmount=str(tools))
        value['signature']=key.sign((DOMAIN+canonical(value['body'])).encode('ascii')).hex()
        accept(a, ch, value)
        s=a.snapshot()
        assert s['funding_charges_micro_usd'] == 1
        assert s['tool_spent_micro_usd'] == tools
        assert s['escrow_allocation_micro_usd'] == 6_000_000-tools-1
        assert s['unallocated_micro_usd'] == 4_000_000
        assert s['funding_charges_micro_usd']+s['tool_spent_micro_usd']+s['escrow_allocation_micro_usd']+s['unallocated_micro_usd'] == 10_000_000
    monkeypatch.setattr(time, "time", lambda: clock + 122)
    old=receipt(a,ch,key,charged=100_001)  # Older server cannot erase recorded funding category.
    with pytest.raises(ValueError, match='category'):
        accept(a,ch,old)


@pytest.mark.parametrize('fee,tools', [('1','99'), ('-1','101'), ('1',None)])
def test_signed_accounting_rejects_inconsistent_categories(fee,tools):
    with pytest.raises(ValueError):
        charge_parts(dict(chargedCumulativeAmount='101', fundingChargedCumulativeAmount=fee, toolChargedCumulativeAmount=tools))
