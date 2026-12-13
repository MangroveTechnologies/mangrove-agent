from src.custody.presentation import compact_rows


def test_partial_accounting_remains_visible_and_never_becomes_available_credit():
    rows = dict(compact_rows('Actually spent on tools (verified channels only): 0.145 USDC\n'
        'Allocated escrow restricted from new paid calls (included above): 5.999999 USDC\n'
        'Overall accounting is incomplete.\n1 funded channel(s) require review.', 'overview'))
    assert rows['Tool charges (partial)'] == '0.145 USDC'
    assert rows['Restricted escrow'] == '5.999999 USDC'
    assert 'incomplete' in rows['Needs attention']
    assert 'restricted' in rows['Review needed']
    assert not any('available credit' in key.lower() for key in rows)


def test_expired_and_failed_accounting_are_not_hidden_in_details():
    rows = dict(compact_rows('Signed accounting has expired.\nSigned accounting refresh could not be verified.'))
    assert 'Refresh required' in rows and 'Refresh failed' in rows


def test_review_retains_exact_terms_and_automatic_signing_disclosure():
    rows = dict(compact_rows('Wallet: 0x123\nNetwork: Testnet\nService: https://example.com\n'
        'Allowed recipient: 0x456\n\n1. Spending permission\nNew total allowance: 12 USDC\n'
        'Per-payment safety limit: 1 USDC\nRequested deposit: 5 USDC\nWithdrawal waiting period: 86400 seconds'))
    assert rows['Allowed recipient'] == '0x456'
    assert rows['Service'] == 'https://example.com'
    assert rows['Total spending limit'] == '12 USDC'
    assert rows['Deposit'] == '5 USDC'
    assert rows['Withdrawal delay'] == '24 hours'
    assert 'automatically' in rows['Signing']


def test_uncertain_deposit_status_is_visible_without_opening_details():
    rows = compact_rows('The deposit outcome is not confirmed. Resume the original setup.\n\nWallet: 0x123')
    assert rows[0] == ('Status', 'The deposit outcome is not confirmed. Resume the original setup.')


def test_review_actions_distinguish_new_permission_from_unchanged_setup():
    from src.custody.presentation import review_action_label
    assert review_action_label(12_000_000, 12_000_000, 0) == 'Done'
    assert review_action_label(12_000_000, 15_000_000, 0) == 'Approve spending limit'
    assert review_action_label(12_000_000, 12_000_000, 5_000_000) == 'Review deposit'
    assert review_action_label(12_000_000, 15_000_000, 5_000_000) == 'Approve spending limit'


def test_review_groups_keep_permission_and_deposit_separate():
    from src.custody.presentation import grouped_sections
    warnings, groups = grouped_sections('Wallet: 0x123\nNetwork: Base Sepolia\n'
        'Service: https://example.com\nAllowed recipient: 0x456\n\n'
        '1. Spending permission\nNew total allowance: 12 USDC\n'
        'Requested deposit: 5 USDC\nWithdrawal waiting period: 86400 seconds')
    groups = {title: dict(rows) for title, rows in groups}
    assert groups['Spending permission']['Total spending limit'] == '12 USDC'
    assert groups['Escrow funding']['Deposit'] == '5 USDC'
    assert 'Signing' in groups['Spending permission']
    assert groups['Wallet & network']['Network'] == 'Base Sepolia'
    assert not warnings


def test_restricted_accounting_warning_stays_above_sections():
    from src.custody.presentation import grouped_sections
    warnings, groups = grouped_sections('Wallet: 0x123\nOverall accounting is incomplete.', 'overview')
    assert dict(warnings)['Needs attention']
    assert groups
