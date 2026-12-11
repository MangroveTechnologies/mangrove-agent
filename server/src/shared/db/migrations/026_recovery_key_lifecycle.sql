-- Retain initialization history even when payment journals are empty. A missing
-- key after initialization is a recovery problem, never permission to replace it.
CREATE TABLE IF NOT EXISTS recovery_key_lifecycle (
    id INTEGER PRIMARY KEY CHECK (id = 1)
);
