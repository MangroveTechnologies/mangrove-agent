"""Narrow human-desktop setup adapter; no general RPC or secret projection."""
import re

from src.custody.desktop_view import address, amount, channel, stamp, state
from src.custody.review_errors import REVIEW_FAILURES


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-zA-Z0-9-]{1,128}', value):
        raise ValueError('Invalid review identity')
    return value


def _units(value):
    if not isinstance(value, str) or not re.fullmatch(r'0|[1-9][0-9]{0,38}', value):
        raise ValueError('Invalid exact amount')
    return int(value)


def project(current):
    plan = current.get('plan')
    if not plan:
        return {'plan': None}
    summary = plan['summary']
    budget = summary.get('budget_review')
    # Legacy plans remain recoverable in the existing UI; never reinterpret them.
    if not budget:
        return {'plan': None, 'legacyPending': plan['state'] not in {'draft', 'ready'}}
    funding = plan.get('funding_request')
    review = None
    if funding and funding['state'] == 'pending':
        request = funding['request']
        args = request['arguments']
        message, config = args['message'], args['channel_config']
        if (address(args['wallet_address']) != address(summary['wallet_address'])
                or args['domain']['chainId'] != summary['chain_id']
                or message['value'] != summary['funding_micro_usd']):
            raise ValueError('Funding terms do not match this setup')
        charge = request.get('funding_charge') or {}
        review = dict(id=_identifier(funding['identifier']), digest=_identifier(funding['revision']),
                      amount=amount(message['value']), fee=amount(charge.get('amount_micro_usdc', 0)),
                      cumulative=amount(charge.get('cumulative_micro_usdc', 0)),
                      wallet=address(args['wallet_address']), chainId=args['domain']['chainId'],
                      contract=address(message['to']), token=address(args['domain']['verifyingContract']), recipient=address(config['receiver']),
                      expiresAt=stamp(message['validBefore']), withdrawDelay=config['withdrawDelay'])
    return {'plan': dict(id=_identifier(plan['id']), digest=_identifier(plan['review_digest']),
                        state=state(plan['state']),
                        errorCode=plan.get('error_code') if plan.get('error_code') in REVIEW_FAILURES or plan.get('error_code') in {
                            'AGENT_UNAVAILABLE', 'PREPARATION_UNAVAILABLE', 'SUBMISSION_UNCERTAIN', 'CHAIN_UNAVAILABLE',
                            'PERMISSION_REVIEW_REQUIRED', 'FUNDING_REVIEW_REQUIRED', 'SETUP_POLICY_UNAVAILABLE', 'DEPOSIT_REVIEW_UNAVAILABLE'} else None,
                        errorMessage=REVIEW_FAILURES.get(plan.get('error_code')) or {
                            'AGENT_UNAVAILABLE': 'The restricted agent is unavailable. The original request is retained.',
                            'PREPARATION_UNAVAILABLE': 'The original deposit could not be prepared or recovered. No replacement was created.',
                            'SUBMISSION_UNCERTAIN': 'Submission is uncertain. Recover the original transaction before doing anything else.',
                            'CHAIN_UNAVAILABLE': 'Blockchain verification is unavailable. Existing holds remain reserved.',
                            'PERMISSION_REVIEW_REQUIRED': 'The original spending permission needs review.',
                            'FUNDING_REVIEW_REQUIRED': 'The original deposit approval expired, was rejected, or needs review. It is not confirmed escrow credit.',
                            'SETUP_POLICY_UNAVAILABLE': 'The saved setup does not currently match the protected wallet policy.',
                            'DEPOSIT_REVIEW_UNAVAILABLE': 'The original deposit review could not be linked to this setup.',
                        }.get(plan.get('error_code')),
                        fundingState=state(funding['state']) if funding else None,
                        wallet=address(summary['wallet_address']),
                        chainId=summary['chain_id'], budget=amount(budget['remaining_budget_micro_usd']),
                        spent=amount(budget['actual_spent_micro_usd']), total=amount(summary['total_limit_micro_usd']),
                        deposit=amount(summary['funding_micro_usd']), fee=amount(summary['funding_charge_micro_usdc']),
                        walletBalance=amount(budget['wallet_micro_usd']), escrowBalance=amount(budget['escrow_micro_usd']),
                        perPayment=amount(summary['max_payment_micro_usd']), payee=address(summary['payee']),
                        origin=summary['service_origin'], authorizer=address(summary['receiver_authorizer']),
                        channel=channel(summary['channel_id']), withdrawDelay=summary['withdraw_delay_seconds'],
                        canCancel=plan.get('can_cancel') is True, funding=review)}


def dispatch(controller, request):
    if not isinstance(request, dict):
        raise ValueError('Invalid setup request')
    operation = request.get('operation')
    fields = {'read': set(), 'prepare': {'budget', 'deposit'},
              'approve': {'id', 'digest'}, 'cancel': {'id', 'digest'},
              'retry': {'id'}, 'deposit': {'id', 'digest'}}
    if operation not in fields or set(request) != fields[operation] | {'operation'}:
        raise ValueError('Unsupported setup request')
    if operation == 'prepare':
        current = controller.guided_budget_plan(_units(request['budget']), _units(request['deposit']))
    elif operation in {'approve', 'cancel', 'retry'}:
        args = [_identifier(request['id'])]
        if operation != 'retry':
            args.append(_identifier(request['digest']))
        method = {'approve': controller.guided_approve, 'cancel': controller.guided_cancel,
                  'retry': controller.guided_retry}[operation]
        current = method(*args)
    elif operation == 'deposit':
        current = controller.guided_status()
        public = project(current)['plan']
        reviewed = public and public['funding']
        if not reviewed or reviewed['id'] != request['id'] or reviewed['digest'] != request['digest']:
            raise ValueError('Deposit terms changed; review again')
        controller.approve_escrow_request(_identifier(request['id']), _identifier(request['digest']))
        current = controller.guided_status()
    else:
        current = controller.guided_status()
    return project(current)
