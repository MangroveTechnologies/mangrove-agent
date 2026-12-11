"""Allowlisted public review diagnostics; never serialize exception text or values."""

REVIEW_FAILURES = {
    'DEPOSIT_REVIEW_NOT_FOUND': 'Custody has no exact review for the retained deposit ID.',
    'DEPOSIT_REVIEW_IDENTITY_CONFLICT': 'The prepared deposit ID differs from the deposit saved in this setup.',
    'DEPOSIT_REVIEW_STATE_CONFLICT': 'The saved setup is no longer in a state that can attach a prepared deposit review.',
    'DEPOSIT_REVIEW_WALLET_MISMATCH': 'The deposit wallet differs from the wallet in your saved setup.',
    'DEPOSIT_REVIEW_NETWORK_MISMATCH': 'The deposit network differs from the network in your saved setup.',
    'DEPOSIT_REVIEW_AMOUNT_MISMATCH': 'The deposit amount differs from the amount in your saved setup.',
    'DEPOSIT_REVIEW_RECIPIENT_MISMATCH': 'The deposit recipient differs from the recipient in your saved setup.',
    'DEPOSIT_REVIEW_AUTHORIZER_MISMATCH': 'The escrow authorization wallet differs from the one in your saved setup.',
    'DEPOSIT_REVIEW_DELAY_MISMATCH': 'The withdrawal waiting period differs from your saved setup.',
    'DEPOSIT_REVIEW_CHANNEL_MISMATCH': 'The deposit uses a different escrow channel salt than this setup permits.',
    'DEPOSIT_REVIEW_TERMS_INVALID': 'The saved setup or deposit review is missing required terms or has invalid terms.',
    'DEPOSIT_REVIEW_DELIVERY_REFUSED': 'Custody refused delivery of the prepared deposit review without a specific public reason.',
    'DEPOSIT_REVIEW_CONNECTION_UNAVAILABLE': 'The prepared deposit review could not be delivered or linked because the custody connection could not be verified or completed.',
}


def public_review_code(value):
    return value if isinstance(value, str) and value in REVIEW_FAILURES else None


class ReviewRefused(ValueError):
    """A known review failure; only its validated code may cross the socket."""
    def __init__(self, code, message=None):
        if public_review_code(code) is None:
            raise ValueError('Unknown public review failure')
        self.code = code
        super().__init__(message or REVIEW_FAILURES[code])
