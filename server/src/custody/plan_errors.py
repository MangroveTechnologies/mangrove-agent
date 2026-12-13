"""Fixed human-only setup diagnostics; no provider text or signing material."""
MESSAGES = {
    'PLAN_EXISTING_REQUEST': 'Resolve the existing setup or spending request first.',
    'PLAN_ALLOWANCE_LIMIT': 'The allowance or funding amount is outside custody limits.',
    'PLAN_UNALLOCATED_LIMIT': 'The deposit exceeds the unallocated allowance.',
    'PLAN_BALANCE_UNAVAILABLE': 'Custody could not refresh the on-chain wallet balance.',
    'PLAN_INSUFFICIENT_BALANCE': 'The verified wallet balance is below the requested deposit.',
    'PLAN_DEPOSIT_LIMIT': 'The requested deposit exceeds a custody deposit-signing limit.',
    'PLAN_AUTHORITY_UNAVAILABLE': 'Custody could not resolve the configured escrow authority.',
    'PLAN_VALIDATION_REFUSED': 'Custody could not validate the setup inputs or protected policy.',
    'PLAN_CONNECTION_UNAVAILABLE': 'The setup review connection timed out or became unavailable. Check status before retrying.',
}
FIELDS = {'requested': 'Requested deposit', 'maximum': 'Per-deposit ceiling',
          'lifetime': 'Lifetime signing ceiling', 'used': 'Deposit-signing capacity in use'}


def details(value):
    if not isinstance(value, dict):
        return {}
    return {key: value[key] for key in FIELDS
            if type(value.get(key)) is int and 0 <= value[key] < 2**128}


class PlanRefused(ValueError):
    def __init__(self, code, amounts=None):
        self.code = code if isinstance(code, str) and code in MESSAGES else 'PLAN_VALIDATION_REFUSED'
        self.amounts = details(amounts) if self.code == 'PLAN_DEPOSIT_LIMIT' else {}
        super().__init__(MESSAGES[self.code])


def display(error):
    if not isinstance(error, PlanRefused):
        return None
    text = MESSAGES[error.code] + '\nDiagnostic: ' + error.code
    for key, value in error.amounts.items():
        text += f'\n{FIELDS[key]}: {value // 1_000_000}.{value % 1_000_000:06d} USDC'
    return text
