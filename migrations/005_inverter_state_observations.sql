-- Additive, operator-applied, append-only inverter state observations
-- (Task 0088 runtime). Applying this migration enables no write.
BEGIN;
CREATE TABLE IF NOT EXISTS inverter_state_observations (
    id BIGSERIAL PRIMARY KEY,
    observation_id TEXT NOT NULL UNIQUE,
    device_digest TEXT NOT NULL CHECK (device_digest ~ '^[0-9a-f]{64}$'),
    kind TEXT NOT NULL CHECK (kind IN ('PERIODIC', 'CHANGE', 'TRIAL_MONITOR', 'PRE_WRITE',
                                       'POST_WRITE', 'READBACK_FAILED', 'PRE_CHARGE_CHECK',
                                       'PRE_CONTROL')),
    readback_received_at TIMESTAMPTZ NOT NULL,
    device_measured_at TIMESTAMPTZ,
    timestamp_provenance TEXT NOT NULL CHECK (timestamp_provenance IN
        ('DEVICE_TIME_VERIFIED_UNDER_CONTRACT', 'RECEIPT_TIME_ONLY')),
    charger_source TEXT,
    charger_readback_quality TEXT NOT NULL CHECK (charger_readback_quality IN ('VERIFIED', 'UNAVAILABLE')),
    output_priority TEXT,
    output_readback_quality TEXT NOT NULL CHECK (output_readback_quality IN ('VERIFIED', 'UNAVAILABLE')),
    operating_mode TEXT,
    battery_voltage_v DOUBLE PRECISION,
    battery_charge_a DOUBLE PRECISION,
    battery_discharge_a DOUBLE PRECISION,
    pv_power_w DOUBLE PRECISION,
    load_w DOUBLE PRECISION,
    change_origin TEXT NOT NULL CHECK (change_origin IN
        ('NONE', 'EXPECTED_COMMAND', 'EXTERNAL_UNCOMMANDED', 'UNKNOWN')),
    changed_fields TEXT,
    command_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS inverter_state_observations_device_id
    ON inverter_state_observations (device_digest, id DESC);
CREATE OR REPLACE FUNCTION inverter_state_observations_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$ BEGIN
    RAISE EXCEPTION 'inverter state observations are append-only';
END $$;
DROP TRIGGER IF EXISTS inverter_state_observations_append_only_trigger ON inverter_state_observations;
CREATE TRIGGER inverter_state_observations_append_only_trigger
    BEFORE UPDATE OR DELETE ON inverter_state_observations
    FOR EACH ROW EXECUTE FUNCTION inverter_state_observations_append_only();
COMMIT;
