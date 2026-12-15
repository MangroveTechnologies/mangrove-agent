"""Public-only approval interface for the independently enrolled human UID.

Secrets stay in the existing administrator backup/import workflow. This client
uses the authenticated human socket and never opens custody state or signs.
"""
from __future__ import annotations

import argparse
import json
import sys

from src.custody.human_client import initialize


def confirm(summary, phrase):
    # JSON escaping prevents public labels or remote fields controlling the tty.
    print(json.dumps(summary, indent=2, ensure_ascii=True))
    if input(f'Type {phrase} to confirm, or anything else to cancel: ') != phrase:
        raise ValueError('Human action cancelled')


def execute(controller, args):
    controller.require_role()
    if args.action == 'guided-status':
        return controller.guided_status()
    if args.action == 'guided-balance':
        return controller.guided_balance()
    if args.action == 'guided-select':
        current = controller.guided_status()
        confirm({'wallet': args.address, 'chain_id': current['chain_id'],
                 'service_origin': current['service_origin'],
                 'selection': current['wallet_selection']}, 'SELECT WALLET')
        return controller.guided_select_checked(args.address, current['wallet_selection']['token'])
    if args.action == 'guided-plan':
        return controller.guided_plan(args.total, args.funding)
    if args.action in {'guided-approve', 'guided-cancel', 'guided-retry'}:
        plan = controller.guided_status().get('plan')
        if not plan or plan['id'] != args.identifier:
            raise ValueError('Inspect the current original plan before acting')
        confirm(plan, args.action.upper())
        if args.action == 'guided-retry':
            return controller.guided_retry(plan['id'])
        method = controller.guided_approve if args.action == 'guided-approve' else controller.guided_cancel
        return method(plan['id'], plan['review_digest'])
    if args.action in {'escrow-approve', 'escrow-reject'}:
        record = controller.get_escrow_request(args.identifier)
        confirm(record, args.action.upper())
        method = (controller.approve_escrow_request if args.action == 'escrow-approve'
                  else controller.reject_escrow_request)
        return method(args.identifier, record['revision'])
    if args.action == 'create':
        chain = controller.guided_status()['chain_id']
        if chain not in {8453, 84532} or (args.mainnet and chain != 8453):
            raise ValueError('Switch the protected network before creating a wallet on another chain')
        network = 'Base Mainnet (real funds)' if chain == 8453 else 'Base Sepolia (test funds)'
        confirm({'action': 'Create wallet', 'network': network,
                 'spending_authorized': False}, 'CREATE WALLET')
        return {'address': controller.create_wallet(network),
                'next_step': 'Use the independent custody administrator backup and confirm-backup commands.'}
    if args.action == 'requests':
        return controller.spending.list_requests()
    if args.action in {'approve', 'reject'}:
        record = controller.spending.review(args.identifier)
        confirm(record, args.action.upper())
        method = controller.spending.approve if args.action == 'approve' else controller.spending.reject
        return method(args.identifier, record['revision'])
    if args.action == 'sync':
        record = controller.spending.review(args.identifier)
        confirm(record, 'RETRY RECEIPT')
        return controller.spending.sync(args.identifier)
    if args.action == 'enroll':
        review = controller.enrollment_review(args.address, args.per_payment, args.total)
        confirm(review, 'APPROVE ENROLLMENT')
        return controller.enrollment_approve(review['review_digest'], args.address, args.per_payment, args.total)
    if args.action == 'refresh':
        return controller.client.call('refresh_accounting', {'wallet_address': args.address, 'chain_id': args.chain_id})
    if args.action == 'audit':
        return controller.audit_poll()
    if args.action == 'audit-retry':
        confirm(controller.audit_poll(), 'RETRY AUDIT')
        return controller.audit_retry()
    raise ValueError('Unknown human operation')


def argument_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    commands = parser.add_subparsers(dest='action', required=True)
    create = commands.add_parser('create')
    create.add_argument('--mainnet', action='store_true')
    for name in ('requests', 'audit', 'audit-retry'):
        commands.add_parser(name)
    for name in ('approve', 'reject', 'sync'):
        commands.add_parser(name).add_argument('identifier')
    enroll = commands.add_parser('enroll')
    enroll.add_argument('address')
    enroll.add_argument('--per-payment', type=int, required=True, help='Exact micro-USDC per payment')
    enroll.add_argument('--total', type=int, required=True, help='Exact lifetime micro-USDC, including prior usage')
    refresh = commands.add_parser('refresh')
    refresh.add_argument('address')
    refresh.add_argument('--chain-id', type=int, choices=(84532, 8453), required=True)
    for name in ('guided-status', 'guided-balance'):
        commands.add_parser(name)
    commands.add_parser('guided-select').add_argument('address')
    plan = commands.add_parser('guided-plan')
    plan.add_argument('--total', type=int, required=True, help='Exact lifetime allowance in micro-USDC')
    plan.add_argument('--funding', type=int, required=True, help='Exact proposed deposit in micro-USDC; zero for no deposit')
    for name in ('guided-approve', 'guided-cancel', 'guided-retry', 'escrow-approve', 'escrow-reject'):
        commands.add_parser(name).add_argument('identifier')
    return parser


def main():
    args = argument_parser().parse_args()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError('Use the independent human terminal')
    controller = initialize(args.config)
    print(json.dumps(execute(controller, args), indent=2, ensure_ascii=True))
