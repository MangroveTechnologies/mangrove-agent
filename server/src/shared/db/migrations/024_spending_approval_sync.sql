-- Audit which acknowledged custody policy was reflected in the existing period.
-- No payment, period, reservation, usage, or reconciliation record is reset.
CREATE TABLE IF NOT EXISTS x402_policy_sync (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    revision TEXT NOT NULL,
    approval_id TEXT NOT NULL
);
