"""Allowlisted desktop history, exact request review and channel selection.

All decisions retain the existing custody methods and original request identity.
No signatures, secrets, arbitrary RPC, or raw service records leave this adapter.
"""
import time

from src.custody.desktop_setup import _identifier
from src.custody.desktop_view import address, amount, channel, selection_token, state


def context(controller, request):
    controller.require_role()
    current = controller.guided_status()
    if (not address(request.get('wallet')) or request['wallet'] != current.get('selected_wallet')
            or type(request.get('chainId')) is not int or request['chainId'] != current.get('chain_id')
            or not selection_token(request.get('token'))
            or request['token'] != (current.get('wallet_selection') or {}).get('token')):
        raise ValueError('Wallet context changed; refresh before continuing')
    return current


def scoped(record, kind, current):
    terms = record.get('request') or {}
    args = terms if kind == 'spending' else terms.get('arguments') or {}
    chain = args.get('chain_id') if kind == 'spending' else (args.get('domain') or {}).get('chainId')
    return address(args.get('wallet_address')) == address(current['selected_wallet']) and chain == current['chain_id']


def records(controller, current, kind=None, before=None):
    requested_kind = kind
    result, cursors = [], {'spending': None, 'deposit': None}
    for entry_kind, read in [('spending', controller.spending.history_page), ('deposit', controller.escrow_history_page)]:
        if requested_kind is not None and requested_kind != entry_kind:
            continue
        page = read(current['selected_wallet'], current['chain_id'], before)
        cursors[entry_kind] = page['next']
        for record in page['records']:
            kind = entry_kind
            if not scoped(record, kind, current):
                continue
            req = record['request']
            result.append(dict(kind=kind, id=_identifier(record['approval_id'] if kind == 'spending' else record['identifier']),
                               state=state(record['state']), amount=amount(req.get('total_limit_micro_usd') if kind == 'spending'
                                                                         else req['arguments']['message']['value'])))
    plan = current.get('plan')
    if (plan and address(plan['summary']['wallet_address']) == address(current['selected_wallet'])
            and plan['summary']['chain_id'] == current['chain_id']):
        result.append(dict(kind='plan', id=_identifier(plan['id']), state=state(plan['state']),
                           amount=amount(plan['summary']['funding_micro_usd'])))
    return result, cursors


def audit_status(controller):
    raw = controller.audit_poll()
    if not isinstance(raw, dict) or not isinstance(raw.get("counts"), dict):
        raise ValueError("Invalid audit status")
    counts = raw["counts"]
    values = {key: counts.get(key, 0) for key in ("pending", "synced", "needs_review")}
    values["retryable"] = raw.get("retryable", 0)
    if any(type(value) is not int or value < 0 for value in values.values()):
        raise ValueError("Invalid audit status")
    return {"enabled": raw.get("enabled") is True, **values}


def review(controller, current, kind, identifier):
    identifier = _identifier(identifier)
    if kind == 'plan':
        record = current.get('plan')
        if not record or record['id'] != identifier:
            raise ValueError('Original setup is unavailable')
        terms = record['summary']
        if address(terms['wallet_address']) != address(current['selected_wallet']) or terms['chain_id'] != current['chain_id']:
            raise ValueError('Setup belongs to a different wallet')
        fields = [('Wallet', terms['wallet_address']), ('Network', str(terms['chain_id'])),
                  ('Service', terms['service_origin']), ('Payment recipient', terms['payee']),
                  ('Lifetime limit (micro USDC)', str(terms['total_limit_micro_usd'])),
                  ('Per-payment limit (micro USDC)', str(terms['max_payment_micro_usd'])),
                  ('Already authorized (micro USDC)', str(terms['used_micro_usd'])),
                  ('Remaining permission (micro USDC)', str(terms['remaining_micro_usd'])),
                  ('Deposit (micro USDC)', str(terms['funding_micro_usd'])),
                  ('Funding charge (micro USDC)', str(terms['funding_charge_micro_usdc'])),
                  ('Channel', terms['channel_id']), ('Receiver authorizer', terms['receiver_authorizer']),
                  ('Withdrawal delay (seconds)', str(terms['withdraw_delay_seconds']))]
        actions = ['cancel'] if record.get('can_cancel') is True else []
        if record['state'] not in {'draft', 'ready', 'cancelled'}:
            actions.append('retry')
        revision = record['review_digest']
    elif kind in {'spending', 'deposit'}:
        record = (controller.spending.review(identifier) if kind == 'spending' else
                  controller.get_escrow_request(identifier))
        if not record or not scoped(record, kind, current):
            raise ValueError('Request belongs to a different wallet or network')
        revision = record['revision']
        terms = record['request']
        if kind == 'spending':
            fields = [('Wallet', terms['wallet_address']), ('Network', str(terms['chain_id'])),
                      ('Service', terms['service_origin']),
                      ('Lifetime limit (micro USDC)', str(terms['total_limit_micro_usd'])),
                      ('Already authorized (micro USDC)', str(terms['usage_micro_usd'])),
                      ('Per-payment limit (micro USDC)', str(terms['max_payment_micro_usd'])),
                      ('Expires (Unix seconds)', str(terms['expires_at']))]
        else:
            args = terms['arguments']
            message = args['message']
            config = args['channel_config']
            fields = [('Wallet', args['wallet_address']), ('Network', str(args['domain']['chainId'])),
                      ('Token', args['domain']['verifyingContract']), ('Deposit contract', message['to']),
                      ('Deposit (micro USDC)', str(message['value'])), ('Recipient', config['receiver']),
                      ('Payer', config['payer']), ('Payer authorizer', config['payerAuthorizer']),
                      ('Receiver authorizer', config['receiverAuthorizer']), ('Channel token', config['token']),
                      ('Channel salt', config['salt']), ('Authorization sender', message['from']),
                      ('Authorization nonce', message['nonce']),
                      ('Token domain', args['domain']['name']), ('Token domain version', args['domain']['version']),
                      ('Valid from (Unix seconds)', str(message['validAfter'])),
                      ('Expires (Unix seconds)', str(message['validBefore'])),
                      ('Withdrawal delay (seconds)', str(config['withdrawDelay'])),
                      ('Funding charge (micro USDC)', str((terms.get('funding_charge') or {}).get('amount_micro_usdc', 0))),
                      ('Cumulative authorization (micro USDC)', str((terms.get('funding_charge') or {}).get('cumulative_micro_usdc', 0)))]
        actions = ['approve', 'reject'] if record['state'] == 'pending' else []
        if kind == 'spending' and record['state'] == 'approved_pending_sync':
            actions.append('retry')
    else:
        raise ValueError('Unsupported review kind')
    fields = [(label.replace('(micro USDC)', '(USDC)'),
               f'{int(value) // 1_000_000}.{int(value) % 1_000_000:06d}' if '(micro USDC)' in label else value)
              for label, value in fields]
    if any(not isinstance(value, str) or len(value) > 2048 for _, value in fields):
        raise ValueError('Invalid public review fields')
    return dict(kind=kind, id=identifier, digest=_identifier(revision), state=state(record['state']),
                fields=[dict(label=label, value=value) for label, value in fields], actions=actions)


def dispatch(controller, request):
    fields = {'history': {'kind', 'before'}, 'audit_retry': set(), 'read': set(), 'claude': set(), 'review': {'kind', 'id'}, 'decide': {'kind', 'id', 'digest', 'decision'},
              'channel': {'id', 'channel'}}
    if (not isinstance(request, dict) or request.get('operation') not in fields
            or set(request) != fields[request['operation']] | {'operation', 'wallet', 'chainId', 'token'}):
        raise ValueError('Unsupported management request')
    current = context(controller, request)
    op = request['operation']
    if op == 'history' and request['kind'] not in {'spending', 'deposit'}:
        raise ValueError('Unsupported history kind')
    if op == 'audit_retry':
        controller.audit_retry()
    if op == 'claude':
        financial = current.get('financial_summary') or {}
        credit = financial.get('selected_channel_credit_micro_usd')
        expires = financial.get('accounting_expires_at')
        if ((current.get('wallet_selection') or {}).get('state') != 'ready'
                or financial.get('accounting_state') != 'current'
                or type(expires) is not int or expires <= time.time()
                or type(credit) is not int or credit <= 0
                or financial.get('blocking_reasons') != []):
            raise ValueError('Wallet is not currently eligible for paid tools')
        # Existing human client rechecks custody acknowledgement and launches only
        # the immutable restricted-user Terminal entry point, never a caller path.
        controller.open_claude(request['token'], request['wallet'])
        return {'records': [], 'review': None}
    if op == 'review':
        return {'records': [], 'review': review(controller, current, request['kind'], request['id'])}
    if op == 'channel':
        key = channel(request['channel'])
        if not key:
            raise ValueError('Invalid channel')
        controller.guided_select_channel(_identifier(request['id']), key, request['token'])
    elif op == 'decide':
        shown = review(controller, current, request['kind'], request['id'])
        decision = request['decision']
        if request['digest'] != shown['digest'] or decision not in shown['actions']:
            raise ValueError('Review changed or decision is unavailable')
        kind, identifier, revision = shown['kind'], shown['id'], shown['digest']
        if kind == 'plan':
            if decision == 'cancel':
                controller.guided_cancel(identifier, revision)
            else:
                controller.guided_retry(identifier)
        elif kind == 'spending':
            if decision == 'retry':
                controller.spending.sync(identifier)
            else:
                (controller.spending.approve if decision == 'approve' else controller.spending.reject)(identifier, revision)
        else:
            (controller.approve_escrow_request if decision == 'approve' else controller.reject_escrow_request)(identifier, revision)
    current = controller.guided_status() if op != 'read' else current
    entries, cursors = records(controller, current, request.get('kind') if op == 'history' else None,
                               request.get('before') if op == 'history' else None)
    try:
        audit = audit_status(controller)
    except (ValueError, OSError):
        audit = None  # Optional audit status must not hide original approvals.
    return {'records': entries, 'pages': cursors, 'audit': audit, 'review': None}
