-- Durable, bounded expiry checks; never schedules another payment submission.
CREATE TABLE IF NOT EXISTS x402_deposit_expiry_recovery (
    deposit_id TEXT PRIMARY KEY,
    next_check INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0
);
