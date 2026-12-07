"""Compact human summaries. Full evidence stays available in View details."""


def compact_rows(text, kind='setup'):
    """Select existing disclosed facts; never derive spendable funds from totals."""
    selected = {
        'Getting started': 'Getting started', 'Wallet': 'Wallet', 'Wallet address': 'Wallet', 'Network': 'Network',
        'Backup': 'Backup', 'Key storage': 'Key storage', 'Service': 'Service',
        'Accounting check': 'Accounting check',
        'Maximum per payment': 'Per-payment limit',
        'New total allowance': 'New lifetime allowance', 'Current total allowance': 'Current allowance',
        'Per-payment safety limit': 'Per-payment limit',
        'Requested deposit': 'Deposit', 'Allowed recipient': 'Allowed recipient',
        'Withdrawal waiting period': 'Withdrawal delay', 'Setup': 'Setup',
        'Total approved allowance': 'Approved allowance',
        'Actually spent on tools': 'Tool charges',
        'Actually spent on tools (verified channels only)': 'Tool charges (partial)',
        'Allocated escrow restricted from new paid calls (included above)': 'Restricted escrow',
    }
    overview = {'Wallet', 'Network', 'Backup', 'Approved allowance', 'Tool charges',
                'Tool charges (partial)', 'Restricted escrow', 'Per-payment limit', 'Setup', 'Accounting check'}
    rows = []
    for line in text.splitlines():
        key, sep, value = line.partition(': ')
        if sep and key in selected:
            label = selected[key]
            if kind == 'overview' and label not in overview:
                continue
            if label == 'Withdrawal delay' and value == '86400 seconds':
                value = '24 hours'
            if not any(existing == label for existing, _ in rows):
                rows.append((label, value))
    if 'Overall accounting is incomplete' in text or 'Verified billing is unavailable' in text:
        rows.append(('Needs attention', 'Accounting is incomplete. Existing holds remain reserved.'))
    if 'Signed accounting has expired' in text:
        rows.append(('Refresh required', 'Refresh balance to verify escrow and charges.'))
    if 'Signed accounting refresh could not be verified' in text:
        rows.append(('Refresh failed', 'Accounting could not be verified. Existing holds remain reserved.'))
    if 'Existing commitments exceed this allowance' in text:
        rows.append(('Blocked', 'Commitments exceed the allowance. Review or recover the original request.'))
    if 'funded channel(s) require review' in text:
        rows.append(('Review needed', 'A funded channel is restricted from new payments.'))
    if 'Maximum per payment:' in text and 'Your new total includes' in text:
        rows.insert(0, ('Permission', 'Lifetime total, including spending and commitments. No funds move.'))
        rows.append(('Signing', 'Payments within approved limits can be signed automatically.'))
    if 'Minimum new deposit:' in text:
        rows = [(label, value) for label, value in rows if label not in {'Wallet', 'Network'}]
        rows.extend([('New deposit', 'Minimum 5 USDC. Enter 0 to use existing escrow.'),
                     ('Funding charge', '0.000001 USDC included in a new standalone deposit.'),
                     ('Approval', 'The exact deposit requires separate approval.')])
    if 'Funding skipped' in text:
        rows.append(('Funding', 'Skipped. Existing credit is checked before each payment.'))
    if '1. Spending permission' in text:
        rows.append(('Signing', 'Payments within approved limits can be signed automatically.'))
    # Recovery failures and in-progress outcomes must remain visible, not hidden
    # behind the disclosure. Their first paragraph is the actionable status.
    first = text.split('\n\n', 1)[0].strip()
    if first and not first.startswith(('Wallet:', 'Wallet address:', 'Maximum per payment:',
                                      'Current total allowance:', 'Previously authorized')):
        if ': ' not in first or first.startswith(('Your exact', 'Recovery', 'The ', 'Spending permission')):
            rows.insert(0, ('Status', first))
    return rows or [('Status', first or 'Not checked')]


def review_action_label(current_total, requested_total, funding):
    if current_total != requested_total:
        return 'Approve allowance'
    return 'Done' if funding == 0 else 'Review deposit'


def grouped_sections(text, kind='setup'):
    """Organize the disclosed facts into the approved visual hierarchy."""
    rows = compact_rows(text, kind)
    alerts = {'Needs attention', 'Refresh required', 'Refresh failed', 'Blocked', 'Review needed', 'Status'}
    warnings = [(label, value) for label, value in rows if label in alerts]
    facts = [(label, value) for label, value in rows if label not in alerts]
    if kind == 'overview':
        groups = [('Spending allowance', [(k, v) for k, v in facts if k in {'Approved allowance', 'Tool charges', 'Tool charges (partial)', 'Per-payment limit'}]),
                  ('Wallet & escrow', [(k, v) for k, v in facts if k not in {'Approved allowance', 'Tool charges', 'Tool charges (partial)', 'Per-payment limit'}])]
    elif '1. Spending permission' in text:
        permission = {'New lifetime allowance', 'Per-payment limit', 'Signing', 'Service', 'Allowed recipient'}
        funding = {'Deposit', 'Withdrawal delay', 'Funding'}
        groups = [('Spending permission', [(k, v) for k, v in facts if k in permission]),
                  ('Escrow funding', [(k, v) for k, v in facts if k in funding])]
        # Wallet and chain remain a compact context line, not another large panel.
        context = [(k, v) for k, v in facts if k not in permission | funding]
        if context:
            groups.append(('Wallet & network', context))
    elif 'Minimum new deposit:' in text:
        groups = [('Funding details', facts)]
    elif 'Your new total includes' in text:
        groups = [('Spending permission', facts)]
    else:
        groups = [('Payment wallet', facts)]
    return warnings, [(title, items) for title, items in groups if items]
