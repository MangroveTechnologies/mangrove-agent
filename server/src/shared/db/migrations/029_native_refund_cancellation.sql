-- Preserve every ciphertext, operation identity and original cancellation fence.
-- Rebuilding the same columns is restart-safe even if the process exits after
-- this transaction commits but before the migration runner records its marker.
BEGIN IMMEDIATE;
CREATE TABLE x402_batch_refunds_next (
    id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL REFERENCES x402_batch_channels(channel_id),
    request BLOB NOT NULL,
    payload BLOB,
    state TEXT NOT NULL CHECK(state IN ('prepared','submitted','confirmed','review','cancelled')),
    updated_at TEXT NOT NULL
);
INSERT INTO x402_batch_refunds_next SELECT * FROM x402_batch_refunds;
DROP TABLE x402_batch_refunds;
ALTER TABLE x402_batch_refunds_next RENAME TO x402_batch_refunds;
CREATE UNIQUE INDEX x402_batch_pending_refund
ON x402_batch_refunds(channel_id) WHERE state NOT IN ('confirmed','cancelled');
CREATE TABLE IF NOT EXISTS x402_native_refund_cancellations (
    id TEXT PRIMARY KEY,
    wallet TEXT NOT NULL,
    network TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
COMMIT;
