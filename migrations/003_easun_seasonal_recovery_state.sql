-- Additive, operator-applied durable state for the seasonal recovery cycle.
-- Applying this migration does not enable or execute inverter writes.
BEGIN;
CREATE TABLE IF NOT EXISTS easun_seasonal_recovery_state (
    device_digest TEXT PRIMARY KEY CHECK (device_digest ~ '^[0-9a-f]{64}$'),
    state_version INTEGER NOT NULL CHECK (state_version = 1),
    session_id TEXT NOT NULL,
    phase TEXT NOT NULL CHECK (length(phase) <= 40),
    payload JSONB NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    updated_at TIMESTAMPTZ NOT NULL
);
COMMIT;
