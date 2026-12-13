-- Inclusion is revocable evidence, never finalized deposit state or released
-- allowance. Keep the original deposit and signed request unchanged.
CREATE TABLE IF NOT EXISTS x402_batch_included_funding (
    deposit_id TEXT PRIMARY KEY REFERENCES x402_batch_deposits(id),
    transaction_hash TEXT NOT NULL,
    verified_at INTEGER NOT NULL,
    quarantined INTEGER NOT NULL DEFAULT 0 CHECK(quarantined IN (0,1))
);
