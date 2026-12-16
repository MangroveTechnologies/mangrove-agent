-- Preserve every ciphertext and operation identity while adding an explicit
-- terminal state for custody-proven unsigned cancellation. This migration is
-- restart-safe and runs through the ordinary agent schema lifecycle.
BEGIN IMMEDIATE;
CREATE TABLE x402_batch_deposits_next (
    id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL REFERENCES x402_batch_channels(channel_id),
    request BLOB NOT NULL,
    payload BLOB,
    state TEXT NOT NULL CHECK(state IN ('approval_required','signed','submitted','confirmed','review','expired','cancelled')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
INSERT INTO x402_batch_deposits_next SELECT * FROM x402_batch_deposits;
DROP TABLE x402_batch_deposits;
ALTER TABLE x402_batch_deposits_next RENAME TO x402_batch_deposits;
CREATE UNIQUE INDEX x402_batch_pending_deposit ON x402_batch_deposits(channel_id)
    WHERE state NOT IN ('confirmed','expired','cancelled');
COMMIT;
