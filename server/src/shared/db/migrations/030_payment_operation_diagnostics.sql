-- Add only sanitized diagnostics. Never store raw responses or recovery proofs.
-- IF NOT EXISTS tolerates a restart before the migration marker is recorded.
CREATE TABLE IF NOT EXISTS x402_operation_diagnostics (
    operation_id TEXT PRIMARY KEY REFERENCES x402_operations(id),
    metadata TEXT NOT NULL,
    observed_at TEXT NOT NULL
);
