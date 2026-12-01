-- Additive, operator-applied, append-only runtime events for the inverter
-- coordination loop (Task 0088). Applying this migration enables no write.
BEGIN;
CREATE TABLE IF NOT EXISTS easun_runtime_events (
    seq BIGSERIAL UNIQUE,
    event_id TEXT PRIMARY KEY,
    device_digest TEXT NOT NULL CHECK (device_digest ~ '^[0-9a-f]{64}$'),
    kind TEXT NOT NULL CHECK (kind IN ('COORDINATION_OBSERVED', 'LOOP_STATE',
                                       'CHARGER_INTENT', 'CHARGER_OUTCOME', 'OPERATOR_OVERRIDE',
                                       'GRID_CURRENT_INTENT', 'GRID_CURRENT_OUTCOME',
                                       'OPERATOR_ALERT', 'TRIAL_RECONCILED')),
    session_id TEXT,
    payload JSONB NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS easun_runtime_events_device_kind_seq
    ON easun_runtime_events (device_digest, kind, seq DESC);
CREATE OR REPLACE FUNCTION easun_runtime_events_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$ BEGIN
    RAISE EXCEPTION 'runtime events are append-only';
END $$;
DROP TRIGGER IF EXISTS easun_runtime_events_append_only_trigger ON easun_runtime_events;
CREATE TRIGGER easun_runtime_events_append_only_trigger
    BEFORE UPDATE OR DELETE ON easun_runtime_events
    FOR EACH ROW EXECUTE FUNCTION easun_runtime_events_append_only();
COMMIT;
