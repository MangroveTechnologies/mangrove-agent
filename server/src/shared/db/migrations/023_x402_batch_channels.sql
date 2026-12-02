-- Private client recovery data. Signatures and prepared proofs are encrypted by
-- payment_operations.seal; immutable channel configuration is public metadata.
CREATE TABLE IF NOT EXISTS x402_batch_channels (
    channel_id TEXT PRIMARY KEY,
    network TEXT NOT NULL,
    config_json TEXT NOT NULL,
    context BLOB NOT NULL,
    signed_high_water TEXT NOT NULL DEFAULT '0',
    observed_at INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('active', 'withdrawing', 'unavailable')),
    pending_operation TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS x402_batch_deposits (
    id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL REFERENCES x402_batch_channels(channel_id),
    request BLOB NOT NULL,
    payload BLOB,
    state TEXT NOT NULL CHECK(state IN ('approval_required', 'signed', 'submitted', 'confirmed', 'review', 'expired')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS x402_batch_pending_deposit
ON x402_batch_deposits(channel_id) WHERE state NOT IN ('confirmed','expired');
CREATE TABLE IF NOT EXISTS x402_batch_authorizations (
    operation_id TEXT PRIMARY KEY REFERENCES x402_operations(id),
    channel_id TEXT NOT NULL REFERENCES x402_batch_channels(channel_id),
    reservation_id TEXT NOT NULL UNIQUE REFERENCES x402_payments(id),
    base_cumulative TEXT NOT NULL,
    requested_amount TEXT NOT NULL,
    signed_ceiling TEXT NOT NULL,
    prepared BLOB NOT NULL,
    charged_amount TEXT,
    state TEXT NOT NULL CHECK(state IN ('pending', 'complete', 'review', 'refused')),
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS x402_batch_refunds (
    id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL REFERENCES x402_batch_channels(channel_id),
    request BLOB NOT NULL,
    payload BLOB,
    state TEXT NOT NULL CHECK(state IN ('prepared','submitted','confirmed','review')),
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS x402_batch_pending_refund
ON x402_batch_refunds(channel_id) WHERE state != 'confirmed';
