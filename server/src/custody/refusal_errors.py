"""Fixed public custody diagnostics. Never include request values or exception text."""
import re

REASONS = {
    "CUSTODY_CHANNEL_MISMATCH": "Payment channel changed. Refresh the wallet selection before making a new payment.",
    "CUSTODY_SELECTION_NOT_READY": "Wait for the selected wallet to finish synchronizing with the agent.",
    "CUSTODY_WALLET_MISMATCH": "The request wallet differs from the selected wallet. Synchronize the agent before making a new request.",
    "CUSTODY_PAYMENT_POLICY": "The payment wallet, network, recipient, amount or validity does not match the approved policy.",
    "CUSTODY_IDENTITY_POLICY": "The requested wallet identity, network or service is not approved.",
    "CUSTODY_RETURN_PENDING": "Recover the original return before new payments on this escrow channel.",
    "CUSTODY_CHANNEL_POLICY": "The escrow channel terms do not match the approved wallet and service policy.",
    "CUSTODY_DEPOSIT_LIMIT": "The deposit exceeds its approved limit.",
    "CUSTODY_DEPOSIT_APPROVAL": "The deposit requires its original exact human approval.",
    "CUSTODY_VOUCHER_LIMIT": "The payment exceeds the per-payment or channel limit.",
    "CUSTODY_BUDGET_EXHAUSTED": "The request exceeds the approved spending budget including existing reservations.",
    "CUSTODY_ALLOCATION_LIMIT": "Existing commitments and this request exceed the approved allocation allowance.",
    "CUSTODY_NONCE_CONFLICT": "A different request already used this signing nonce. Recover the original operation.",
    "CUSTODY_REQUEST_REFUSED": "Custody refused the request without a more specific public reason.",
}

class PolicyRefused(ValueError):
    def __init__(self, code, internal_message):
        if code not in REASONS:
            raise ValueError("Unknown custody refusal code")
        self.code = code
        super().__init__(internal_message)

def public_code(value):
    return value if isinstance(value, str) and value in REASONS else None

def diagnostic_id(value):
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) else None
