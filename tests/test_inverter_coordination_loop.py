"""Year-round inverter coordination loop: fake-transport end-to-end tests.

Every cycle runs the production path: InverterMonitor.run_once ->
DessAPI.fetch_device_data/_parse_device_data (real parser over raw fake DESS
payloads) -> run.py observers (make_runtime_observers) -> real
BatteryChargeController -> RuntimeUtilityHold.tick (real LiveDessTransport
readbacks over the fake DESS request function) -> durable loop state ->
real Task 0076/0080 evaluation -> InverterCoordinationLoop.

Only the DESS request function, the journal and the clock are fakes. All
limits below are TEST PARAMETERS, not hardware or BMS limits. Nothing here is
reserve evidence or commissioning.
"""

import asyncio
import json
import logging
import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from app.api import DessAPI
from app.control.adaptive_output_policy import OutputPolicyBaseline
from app.control.adaptive_telemetry import AdaptiveTelemetryRecorder
from app.control.inverter_coordination_loop import (
    BLOCKING_CLEARANCE_REASONS_V1, TOLERATED_CLEARANCE_REASONS_V1, BoundedTrialAssessment,
    BoundedTrialAuthorization, CoordinationLimits, LoopObservation, TrialAssessmentResult,
    QualificationSample, base_policy_blocked_only_by_history, build_forecast_observation, evaluate_battery_sag,
    evaluate_bounded_trial_clearance, BatteryRiskProof,
    parse_coordination_commissioning, qualify_bounded_trial,
)
from app.control.inverter_coordination_runtime import (
    attach_utility_charge_gate, make_runtime_observers, wire_inverter_coordination,
)
from app.control.grid_charge_output_coordination import SettingObservation
from app.control.grid_output_interlock import ChargerObservation, ChargerProvenance, InterlockReason, StateSource
from app.control.runtime_utility_hold import RuntimeUtilityHold, build_authorization
from app.control.shadow_output_monitor import ShadowOutputMonitor
from app.control.winter_runtime_diagnostics import WinterRuntimeDiagnostics
from app.device_initializer import DeviceInitializer
from app.service.battery_charge_controller import BatteryChargeController
from app.weather.openweather_service import OpenWeatherService
from service.inverter_monitor import InverterMonitor

UTC = timezone.utc
PRIORITY = "los_output_source_priority"
GRID_CURRENT = "eybond_ctrl_5"
CHARGER = "bat_charger_source_priority"
AUTH_ENV = {
    "DESS_UTILITY_HOLD_ENABLED": "true", "DESS_UTILITY_HOLD_VOLTAGE_CLASS": "24",
    "DESS_UTILITY_HOLD_MODEL_VERIFIED": "true", "DESS_UTILITY_HOLD_FIRMWARE_VERIFIED": "true",
    "DESS_UTILITY_HOLD_CATALOGUE_VERIFIED": "true", "DESS_UTILITY_HOLD_BACKUP_VERIFIED": "true",
    "DESS_UTILITY_HOLD_ROLLBACK_ACKNOWLEDGED": "true",
}
# TEST PARAMETERS ONLY; none of these values is a hardware or BMS limit.
# Every duration is the production code default, so the base policy still
# demands 480 minutes of history. The bounded-trial path must not need it.
TEST_BASELINE = OutputPolicyBaseline(
    exit_battery_v=24.5, enter_battery_v=25.5, max_battery_voltage_v=29.0, max_battery_discharge_a=60.0,
    max_battery_charge_a=60.0)
# 27.0 / 27.5 V are the operator's proposed qualification voltages, used here
# only as test parameters; production values come from commissioning.
TEST_LIMITS = {
    "trial_min_start_voltage_v": 27.0, "trial_accelerated_voltage_v": 27.5,
    "qualification_window_seconds": 1800.0, "accelerated_min_seconds": 300.0,
    "voltage_trend_tolerance_v": 0.05,
    "trial_max_load_w": 800.0, "trial_min_pv_w": 600.0,
    "trial_min_pv_margin_w": 100.0, "solar_only_settle_seconds": 300.0, "assessment_validity_seconds": 120.0,
    "severe_sag_voltage_v": 24.2, "protective_voltage_v": 24.8, "protective_persistence_seconds": 120.0,
    "protective_hysteresis_v": 0.4, "max_discharge_current_a": 40.0, "telemetry_max_age_seconds": 180.0,
    "readback_max_age_seconds": 180.0, "trial_max_duration_seconds": 3600.0, "lockout_seconds": 1800.0,
    "lockout_escalation_factor": 2.0, "max_lockout_seconds": 7200.0, "success_cooldown_seconds": 1800.0,
    "daily_trial_budget": 2,
}


class Clock:
    def __init__(self, at):
        self.at = at

    def __call__(self):
        return self.at

    def advance(self, seconds):
        self.at += timedelta(seconds=seconds)


class FakeDess(DessAPI):
    """The DESS cloud and inverter behind the real DessAPI request seam."""

    @classmethod
    def create(cls, clock):
        api = cls.__new__(cls)
        api.pn, api.dev_code, api.dev_addr, api.sn = "PN-TEST", 2452, 1, "SN-TEST"
        api.token, api.secret = "token", "secret"
        api.logger = logging.getLogger("fake-dess")
        api.clock = clock
        api.output, api.charger = "Utility", "Solar only"
        api.voltage, api.load, api.pv, api.charge_a = 26.2, 600.0, 900.0, 0.0
        api.timestamp_override, api.working_mode_override = None, None
        api.writes, api.fail_reads, api.fail_write, api.ignore_output_write = [], set(), False, False
        api.grid = True              # AC input present (test parameter)
        api.fail_write_fields, api.on_locked_read, api.on_write = set(), None, None
        api.grid_current_key, api.grid_current_apply = "0", True
        api.ack_lost_after_apply = set()   # "0" ~ 10A, "1" ~ 2A (test catalogue)
        return api

    def _ensure_authenticated(self):
        return None

    def _do_api_request(self, params, need_auth=True, base_url=None, transport="api", reject_redirects=False, **_):
        action = params.get("action")
        if action == "queryDeviceLastData":
            return {"err": 0, "dat": self._telemetry()}
        if action == "queryDeviceCtrlField":
            if "catalogue" in self.fail_reads:
                raise RuntimeError("catalogue read failed")
            return {"err": 0, "dat": {"field": [{"id": PRIORITY, "item": [
                {"key": "0", "val": "Utility"}, {"key": "1", "val": "Solar"}, {"key": "2", "val": "SBU"}]},
                {"id": GRID_CURRENT, "item": [{"key": "0", "val": "10A"}, {"key": "1", "val": "2A"}]}]}}
        if action == "queryDeviceCtrlValue":
            if params["id"] in self.fail_reads:
                raise RuntimeError("readback failed")
            if self.on_locked_read is not None and getattr(self, "_journal", None) and self._journal.locked:
                hook, self.on_locked_read = self.on_locked_read, None
                hook()
            if params["id"] == GRID_CURRENT:
                return {"err": 0, "dat": {"id": GRID_CURRENT, "val": {"0": "10A", "1": "2A"}[self.grid_current_key]}}
            return {"err": 0, "dat": {"id": params["id"],
                                      "val": self.output if params["id"] == PRIORITY else self.charger}}
        if action == "ctrlDevice":
            self.writes.append((params["id"], params["val"]))
            if params["id"] == GRID_CURRENT and self.grid_current_apply:
                self.grid_current_key = params["val"]
            if self.on_write is not None:
                self.on_write(params["id"], params["val"])
            if self.fail_write or params["id"] in self.fail_write_fields:
                raise RuntimeError("acknowledgement lost")
            if params["id"] == PRIORITY and not self.ignore_output_write:
                self.output = {"0": "Utility", "1": "Solar", "2": "SBU"}[params["val"]]
            elif params["id"] == CHARGER:
                self.charger = {"0": "Solar priority", "1": "Solar and mains", "2": "Solar only"}[params["val"]]
            if params["id"] in self.ack_lost_after_apply:
                raise RuntimeError("applied, acknowledgement lost")
            return {"err": 0}
        raise AssertionError("unexpected DESS action %r" % action)

    def _telemetry(self):
        line = self.output != "SBU" or self.charger == "Solar and mains"
        stamp = (self.timestamp_override or
                 (self.clock() - timedelta(seconds=20)).strftime("%Y-%m-%d %H:%M:%S"))
        values = {
            "Timestamp": stamp, "Working State": self.working_mode_override or
                ("Line Mode" if line else "Invert Mode"),
            "Battery Voltage": self.voltage, "Battery Charging Current": self.charge_a if line else 0.0,
            "Battery Discharge Current": 0.0 if line else round(self.load / self.voltage, 1),
            "PV Total Power": self.pv, "Output Active Power": self.load,
            "Charger Source Priority": self.charger, "Output Source Priority": self.output,
            "AC Input Voltage": 230.0 if self.grid else 0.0,
        }
        return [{"title": key, "val": str(value)} for key, value in values.items()]

    def control_writes(self):
        return [item for item in self.writes if item[0] in (PRIORITY, CHARGER)]

    def output_writes(self):
        return [value for field, value in self.writes if field == PRIORITY]

    def current_writes(self):
        return [value for field, value in self.writes if field == GRID_CURRENT]

    def charger_writes(self):
        return [value for field, value in self.writes if field == CHARGER]


class FakeJournal:
    """In-memory PostgresJournal surface, append-only runtime events, injectable failures."""

    def __init__(self):
        self.rows, self.observations, self.recovery, self.runtime = {}, [], None, []
        self.locked = False
        self.events_status, self.append_fails, self.confirm_fails = "VERIFIED", False, False
        self.observations_table, self.observation_fails, self.observation_fail_kinds = [], False, set()
        self.finish_fails, self.readback_audit_fails = False, False
        self.fail_runtime_kinds: set[str] = set()

    async def acquire(self):
        if self.locked or getattr(self, "refuse_lock", False):
            return False
        self.locked = True
        return True

    async def release(self):
        self.locked = False

    async def available(self):
        assert self.locked

    async def unresolved(self):
        return any(row["status"] != "VERIFIED" for row in self.rows.values())

    async def find_by_command_key(self, key):
        return next((row for row in self.rows.values() if row["command_key"] == key), None)

    async def intent(self, ident, field, old, new, key):
        self.rows[ident] = {"field": field, "old": old, "new": new, "command_key": key, "status": "INTENT"}

    async def record_observation(self, event_id, command_id, kind, value):
        if self.readback_audit_fails and kind == "POST_WRITE_READBACK":
            raise RuntimeError("audit append failed")
        self.observations.append((command_id, kind, value))

    async def finish(self, ident, status):
        if self.finish_fails:
            raise RuntimeError("journal finalization failed")
        self.rows[ident]["status"] = status

    async def load_recovery_session(self, digest):
        return self.recovery

    async def save_recovery_session(self, digest, session_id, phase, payload):
        self.recovery = {"state_version": 1, "session_id": session_id, "phase": phase, "payload": payload}

    async def runtime_events_status(self):
        assert self.locked
        return self.events_status

    async def append_runtime_event(self, event_id, digest, kind, session_id, payload):
        assert self.locked
        if self.append_fails or kind in self.fail_runtime_kinds:
            raise RuntimeError("write failed")
        if not any(item[0] == event_id for item in self.runtime):
            self.runtime.append((event_id, digest, kind, payload))

    async def confirm_runtime_event(self, event_id, digest, kind, payload):
        if self.confirm_fails:
            return False
        return any(item == (event_id, digest, kind, payload) for item in self.runtime)

    async def append_state_observation(self, record):
        assert self.locked
        if self.observation_fails or record["kind"] in self.observation_fail_kinds:
            raise RuntimeError("observation table unavailable")
        if not any(row["observation_id"] == record["observation_id"] for row in self.observations_table):
            self.observations_table.append(dict(record))

    async def load_state_observation(self, observation_id):
        return next((dict(row) for row in self.observations_table if row["observation_id"] == observation_id), None)

    async def load_latest_state_observation(self, digest):
        rows = [row for row in self.observations_table if row["device_digest"] == digest]
        return dict(rows[-1]) if rows else None

    def state_rows(self, kind=None):
        return [row for row in self.observations_table if kind is None or row["kind"] == kind]

    async def load_latest_runtime_event(self, digest, kind):
        matches = [item[3] for item in self.runtime if item[1] == digest and item[2] == kind]
        return matches[-1] if matches else None


def commissioning_section(digest, **overrides):
    section = {
        "version": 1, "record_id": "TEST-ONLY-SYNTHETIC", "device_identity_digest": digest,
        "limits": dict(TEST_LIMITS),
        "pv_context": {"curtailment": "ABSENT", "external_controller": "ABSENT",
                       "installation_timezone": "UTC", "timezone_evidence_ref": "TEST-ONLY"},
        "measurement_time_contract": {"format": "%Y-%m-%d %H:%M:%S", "timezone": "UTC",
                                      "max_latency_seconds": 120, "contract_reference": "TEST-ONLY"},
        "forecast": {"response_time_as_issue_time_accepted": True},
        "protective_fallback": {"enabled": True},
    }
    section.update(overrides)
    return section


class FakeDatetime(datetime):
    clock = None

    @classmethod
    def now(cls, tz=None):
        value = cls.clock()
        return value.astimezone(tz) if tz is not None else value.replace(tzinfo=None)


class Rig:
    """Production construction path with fake DESS, journal and clock."""

    def __init__(self, start, *, commissioned=True, trial_enabled=True, journal=None, section_overrides=None):
        self.clock = Clock(start)
        self.api = FakeDess.create(self.clock)
        self.journal = journal or FakeJournal()
        self.state = {}
        with patch.dict(os.environ, AUTH_ENV):
            self.auth = build_authorization(self.api)
        self.runtime = RuntimeUtilityHold(self.api, self.journal, self.auth)
        for executor in (self.runtime.executor, self.runtime.seasonal_executor, self.runtime.sbu_executor):
            executor.clock = self.clock
        self.runtime.clock = self.clock
        self.controller = BatteryChargeController(self.api)
        self.controller._load_policy = lambda: None
        self.controller.policy = DeviceInitializer.normalize_charge_policy({"seasonal_topup": {
            "enabled": True, "mode": "always", "start_time": "02:00", "end_time": "07:00",
            "target_voltage_v": 26.0, "daylight_threshold_hours": 12.0}})
        self.controller.clock = self.clock
        attach_utility_charge_gate(self.controller, self.runtime, clock=self.clock, state=self.state)
        commissioning = None
        if commissioned:
            commissioning = parse_coordination_commissioning(
                commissioning_section(self.auth.device_identity_digest, **(section_overrides or {})),
                device_identity_digest=self.auth.device_identity_digest, source="TEST_PARAMETERS")
        trial = None
        if commissioned and trial_enabled:
            trial = BoundedTrialAuthorization(  # TEST PARAMETER: production wiring keeps this disabled
                enabled=True, device_identity_digest=self.auth.device_identity_digest,
                commissioning_record_digest=commissioning.record_digest, limits_source="TEST_PARAMETERS")
        self.api._journal = self.journal
        self.wiring = wire_inverter_coordination(
            utility_runtime=self.runtime, utility_authorization=self.auth, config_path=None, state=self.state,
            commissioning=commissioning, trial_authorization=trial, clock=self.clock,
            charge_controller=self.controller)
        self.loop = self.wiring.loop
        self.shadow = ShadowOutputMonitor(TEST_BASELINE, logging.getLogger("shadow-test"))
        recorder = AdaptiveTelemetryRecorder(forecast_max_age_seconds=TEST_BASELINE.forecast_max_age_seconds)
        self.diagnostics = WinterRuntimeDiagnostics(
            baseline=TEST_BASELINE, history_provider=lambda: tuple(self.shadow.history),
            pv_context_provider=self.wiring.pv_context_provider, forecast_provider=self.wiring.forecast_provider)
        self.diagnostics.clock = self.clock
        observe, post_charge, pre_control, _request_failures = make_runtime_observers(
            wiring=self.wiring, telemetry_recorder=recorder, winter_diagnostics=self.diagnostics,
            utility_runtime=self.runtime, state=self.state, logger=logging.getLogger("rig"))
        with patch("service.inverter_monitor.InverterLogger", lambda: SimpleNamespace(log=lambda _dd: None)):
            self.monitor = InverterMonitor(self.api, charge_controller=self.controller, shadow_monitor=self.shadow,
                                           observation_observer=observe, post_charge_observer=post_charge,
                                           pre_control_observer=pre_control)
        self.monitor.clock = self.clock
        FakeDatetime.clock = self.clock
        self.weather = SimpleNamespace(_to_local_hour=OpenWeatherService._to_local_hour)

    def _update_weather(self):
        now = self.clock()
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        hour = now.replace(minute=0, second=0, microsecond=0)
        ts = lambda value: int(value.timestamp())  # noqa: E731
        OpenWeatherService._update_shared_state(self.weather, {
            "timezone_offset": 0,
            "current": {"dt": ts(now - timedelta(seconds=30)), "sunrise": ts(day.replace(hour=7, minute=30)),
                        "sunset": ts(day.replace(hour=16, minute=30)), "clouds": 10},
            "hourly": [{"dt": ts(hour), "clouds": 10, "pop": 0.0}, {"dt": ts(hour + timedelta(hours=1)), "clouds": 10}],
        })

    def cycle(self, count=1):
        with patch("service.inverter_monitor.shared_state", self.state), \
             patch("app.service.battery_charge_controller.shared_state", self.state), \
             patch("app.weather.openweather_service.shared_state", self.state), \
             patch("app.service.battery_charge_controller.datetime", FakeDatetime):
            for _ in range(count):
                self._update_weather()
                asyncio.run(self.monitor.run_once())
                self.clock.advance(60)
        return self.status

    @property
    def status(self):
        return self.diagnostics.snapshot(self.clock()).coordination

    def daylight(self, voltage=27.1, load=600.0, pv=900.0, charge_a=5.0):
        self.api.voltage, self.api.load, self.api.pv, self.api.charge_a = voltage, load, pv, charge_a


def morning_profile(rig):
    """Synthetic morning: sunrise 07:30, PV to 900 W by 08:30, solar charging 26.3 -> 27.1 V."""
    now = rig.clock()
    hours = now.hour + now.minute / 60.0
    if rig.api.charger != "Solar only":
        return
    ramp = min(1.0, max(0.0, (hours - 7.5)))
    rig.api.pv, rig.api.load = 900.0 * ramp, 600.0 if hours >= 7.5 else 400.0
    rig.api.voltage = round(26.3 + 0.8 * ramp, 3)
    rig.api.charge_a = 10.0 * ramp


def run_morning(rig, *, until):
    while rig.clock() < until:
        morning_profile(rig)
        rig.cycle()
        if rig.api.output == "SBU":
            rig.trial_start_assessment = rig.loop.last_status.assessment
            return rig.status.get("loop_phase") == "TRIAL_WRITE_PENDING"
    return False


def set_override(rig, active=True):
    """Record an operator override exactly as scripts/inverter_operator.py does."""
    from app.control.inverter_state_observations import set_operator_override
    assert asyncio.run(set_operator_override(rig.journal, rig.auth.device_identity_digest, active=active,
                                             reason="test operator", at=rig.clock()))


def override_row_from_another_process(rig, active=True):
    """An override written while this process holds the execution lock."""
    payload = json.dumps({"active": active, "reason": "concurrent", "at": rig.clock().isoformat()},
                         sort_keys=True, separators=(",", ":"))
    rig.journal.runtime.append(("override-" + rig.clock().isoformat(), rig.auth.device_identity_digest,
                                "OPERATOR_OVERRIDE", payload))


def warm_to_trial(rig, max_cycles=90):
    """Run cycles through the first genuinely fresh observation after SBU readback."""
    for _ in range(max_cycles):
        rig.cycle()
        if rig.api.output == "SBU":
            rig.trial_start_assessment = rig.loop.last_status.assessment
            if rig.status.get("loop_phase") != "SBU_ACTIVE":
                rig.cycle()
            return rig.status.get("loop_phase") == "SBU_ACTIVE"
    return False


class GridChargingRequiresUtility(unittest.TestCase):
    def test_discretionary_grid_charge_reads_back_utility_before_charger_request(self):
        rig = Rig(datetime(2026, 12, 10, 3, tzinfo=UTC))
        rig.api.voltage, rig.api.pv, rig.api.load = 25.0, 0.0, 400.0
        status = rig.cycle()
        self.assertEqual(rig.api.charger_writes(), ["1"])  # Solar + mains requested
        self.assertEqual(rig.api.output_writes(), [])      # Utility was already verified; no write
        self.assertEqual(rig.journal.recovery["phase"], "CHARGING")
        status = rig.cycle()
        self.assertEqual(status["loop_phase"], "GRID_CHARGING_UTILITY")
        self.assertEqual(status["loop_desired_output_priority"], "Utility")
        self.assertEqual(status["loop_output_readback"], "Utility")
        self.assertEqual(status["loop_charger_readback"], "solar_and_mains")

    def test_grid_charging_while_sbu_moves_output_to_utility_and_leaves_charger(self):
        rig = Rig(datetime(2026, 12, 10, 3, tzinfo=UTC))
        rig.api.output, rig.api.voltage, rig.api.pv, rig.api.load = "SBU", 23.8, 0.0, 400.0
        status = rig.cycle()
        # Emergency charging is immediate; the existing Utility hold then
        # moves SBU to Utility after the charger readback shows Solar + mains.
        self.assertEqual(rig.api.control_writes(), [(CHARGER, "1"), (PRIORITY, "0")])
        self.assertEqual(rig.api.output, "Utility")
        self.assertEqual(status["loop_phase"], "EMERGENCY")
        self.assertIn("EMERGENCY_RECOVERY_PRECEDENCE", status["loop_reasons"])


class FullYearRoundCycle(unittest.TestCase):
    def _full_cycle(self, night):
        rig = Rig(night)
        # Night: discretionary grid recovery behind verified Utility.
        rig.api.voltage, rig.api.pv, rig.api.load = 25.0, 0.0, 400.0
        rig.cycle()
        self.assertEqual(rig.api.control_writes(), [(CHARGER, "1")])
        rig.api.voltage, rig.api.charge_a = 26.3, 20.0
        rig.cycle(2)  # target reached -> controller releases to Solar only
        self.assertEqual(rig.api.charger, "Solar only")
        self.assertEqual(rig.api.charger_writes(), ["1", "2"])
        # Continuous night -> morning (no clock jump), ~5 h of history only.
        self.assertTrue(run_morning(rig, until=night.replace(hour=10)), rig.status)
        self.assertLess(rig.clock(), night.replace(hour=9, minute=30))
        pending = rig.status
        self.assertIn("QUALIFIED_STANDARD_WINDOW", rig.trial_start_assessment.reasons)
        self.assertEqual(pending["loop_command_status"], "VERIFIED")
        self.assertEqual(pending["loop_phase"], "TRIAL_WRITE_PENDING")
        self.assertEqual(pending["loop_trial_clearance"], "CLEAR")
        status = rig.cycle()  # next fresh DESS measurement confirms physical mode
        self.assertEqual(status["loop_phase"], "SBU_ACTIVE")
        self.assertEqual(rig.api.output_writes(), ["2"])            # exactly one SBU write
        self.assertEqual(rig.api.charger_writes(), ["1", "2"])      # charger untouched by the loop
        self.assertFalse(status["loop_physical_mode_proven"])
        self.assertFalse(status["loop_reserve_verified"])
        # Battery sag in SBU: protective Utility, Solar only retained, lockout.
        rig.api.voltage = 24.1
        status = rig.cycle()
        self.assertEqual(rig.api.output_writes(), ["2", "0"])
        self.assertEqual(rig.api.charger_writes(), ["1", "2"])
        self.assertEqual(rig.api.charger, "Solar only")
        self.assertEqual(status["loop_phase"], "LOCKOUT")
        self.assertIn("SEVERE_SAG", status["loop_reasons"])
        self.assertIn("SOLAR_ONLY_RETAINED", status["loop_reasons"])
        self.assertTrue(status["loop_lockout_active"])
        # Lockout prevents oscillation even with ideal conditions.
        rig.daylight()
        for _ in range(25):
            status = rig.cycle()
            self.assertEqual(status["loop_phase"], "LOCKOUT")
        self.assertEqual(rig.api.output_writes(), ["2", "0"])
        return status

    def test_winter_cycle(self):
        self._full_cycle(datetime(2026, 12, 10, 3, tzinfo=UTC))

    def test_summer_cycle_follows_the_same_rules(self):
        self._full_cycle(datetime(2027, 6, 21, 3, tzinfo=UTC))


class MorningReturn(unittest.TestCase):
    def test_morning_return_after_restart_needs_no_eight_hour_history(self):
        night = datetime(2026, 12, 10, 3, tzinfo=UTC)
        rig = Rig(night)
        rig.api.voltage, rig.api.pv, rig.api.load = 25.0, 0.0, 400.0
        rig.cycle()
        rig.api.voltage, rig.api.charge_a = 26.3, 20.0
        rig.cycle(2)
        while rig.clock() < night.replace(hour=8):
            morning_profile(rig)
            rig.cycle()
        # Process restart at 08:00: all in-memory history is lost.
        restarted = Rig(rig.clock(), journal=rig.journal)
        restarted.api.output, restarted.api.charger = rig.api.output, rig.api.charger
        self.assertTrue(run_morning(restarted, until=night.replace(hour=10)), restarted.status)
        # 27.0 V is first reached at about 08:22 in this profile; the return
        # follows one 30-minute qualification window, not eight hours.
        self.assertLessEqual(restarted.clock(), night.replace(hour=8, minute=58))
        self.assertEqual(restarted.api.output_writes(), ["2"])
        self.assertIn("QUALIFIED_STANDARD_WINDOW", restarted.trial_start_assessment.reasons)
        status = restarted.cycle()  # independently confirm the first fresh post-write mode sample
        self.assertEqual(status["loop_phase"], "SBU_ACTIVE")
        # The base policy still lacked its long history when SBU was cleared.
        decision = restarted.diagnostics.last_coordination_decision
        self.assertIn("INSUFFICIENT_HISTORY", [r.value for r in decision.interlock.base_reason_codes])
        self.assertLess(len(restarted.shadow.history), 60)

    def test_accelerated_qualification_at_high_voltage(self):
        rig = Rig(datetime(2026, 12, 10, 8, tzinfo=UTC))
        rig.daylight(voltage=26.8)          # observed Line dwell builds below the start voltage
        rig.cycle(46)
        rig.daylight(voltage=27.6)
        jump = rig.clock()
        self.assertTrue(warm_to_trial(rig, 40))
        self.assertLess(rig.clock() - jump, timedelta(minutes=12))
        self.assertIn("QUALIFIED_ACCELERATED_HIGH_VOLTAGE", rig.trial_start_assessment.reasons)

    def test_without_observed_line_dwell_unknown_battery_risk_denies(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight(voltage=27.6)          # fresh start: no proof of the 45-minute mains dwell
        for _ in range(40):
            rig.cycle()
        self.assertEqual(rig.api.control_writes(), [])
        self.assertIn("BATTERY_RISK_NOT_PROVEN_HISTORY_ONLY", rig.status["loop_reasons"])

    def test_below_start_voltage_never_qualifies(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight(voltage=26.9)
        self.assertFalse(warm_to_trial(rig, 60))
        self.assertIn("VOLTAGE_BELOW_TRIAL_START", rig.status["loop_trial_qualification"])
        self.assertEqual(rig.api.control_writes(), [])

    def test_declining_voltage_does_not_qualify(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight(voltage=27.45)
        for index in range(60):
            rig.api.voltage = round(27.45 - 0.005 * index, 3)  # slow decline, stays >= 27.0
            rig.cycle()
        self.assertEqual(rig.api.control_writes(), [])
        self.assertIn("VOLTAGE_DECLINING_DURING_QUALIFICATION", rig.status["loop_trial_qualification"])

    def test_non_history_base_veto_still_denies_trial(self):
        unapproved = OutputPolicyBaseline(exit_battery_v=24.5, enter_battery_v=25.5, max_battery_voltage_v=29.0,
                                          max_battery_discharge_a=60.0)  # no approved charge limit
        with patch(__name__ + ".TEST_BASELINE", unapproved):
            rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight(charge_a=8.0)   # solar charging observed, limit unapproved
        self.assertFalse(warm_to_trial(rig, 60))
        self.assertIn("BASE_UNKNOWN_BATTERY_CURRENT_SAFETY", rig.status["loop_reasons"])
        self.assertEqual(rig.api.control_writes(), [])

def _gap_scenario(test, *, restart):
    """Night recovery, morning qualification, a 20-minute DESS gap at 08:10-08:30."""
    night = datetime(2026, 12, 10, 3, tzinfo=UTC)
    rig = Rig(night)
    rig.api.voltage, rig.api.pv, rig.api.load = 25.0, 0.0, 400.0
    rig.cycle()
    rig.api.voltage, rig.api.charge_a = 26.3, 20.0
    rig.cycle(2)
    while rig.clock() < night.replace(hour=8, minute=10):
        morning_profile(rig)
        rig.cycle()
    rig.clock.advance(20 * 60)   # no DESS response at all for 20 minutes (> 900 s limit)
    if restart:
        restarted = Rig(rig.clock(), journal=rig.journal)
        restarted.api.output, restarted.api.charger = rig.api.output, rig.api.charger
        rig = restarted
    segment_seen = False
    while rig.clock() < night.replace(hour=12):
        morning_profile(rig)
        status = rig.cycle()
        segment_seen |= "TRIAL_EVALUATED_ON_CONTINUOUS_SEGMENT_AFTER_GAP" in (status.get("loop_reasons") or [])
        if rig.api.output == "SBU":
            return rig, rig.clock() - timedelta(seconds=60), segment_seen
    return rig, None, segment_seen


class TelemetryGapVersusRestart(unittest.TestCase):
    def test_same_gap_gives_the_same_decision_with_and_without_restart(self):
        night = datetime(2026, 12, 10, 3, tzinfo=UTC)
        kept, kept_at, kept_segment = _gap_scenario(self, restart=False)
        restarted, restart_at, _ = _gap_scenario(self, restart=True)
        self.assertIsNotNone(kept_at, kept.status)       # an old gap no longer blocks for ~8 h
        self.assertEqual(kept_at, restart_at)            # restart neither speeds up nor slows down
        # Both require a fresh, complete qualification window after the gap.
        self.assertGreaterEqual(kept_at, night.replace(hour=8, minute=30) + timedelta(minutes=30))
        self.assertTrue(kept_segment)
        self.assertEqual(kept.api.output_writes(), ["2"])
        self.assertEqual(restarted.api.output_writes(), ["2"])

    def test_gap_resets_qualification_and_moves_recovery_end_like_a_restart(self):
        kept, _, _ = _gap_scenario(self, restart=False)
        restarted, _, _ = _gap_scenario(self, restart=True)
        for rig in (kept, restarted):
            state = rig.loop._state
            self.assertGreaterEqual(state.recovery_ended_at, datetime(2026, 12, 10, 8, 30, tzinfo=UTC))

    def test_interlock_lockout_is_persisted_and_survives_restart(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight()
        self.assertTrue(warm_to_trial(rig))
        rig.api.voltage = 24.0
        loop_only = rig.cycle()["loop_lockout_until"]
        rig.daylight()
        persisted = rig.cycle()
        self.assertEqual(persisted["loop_transition_reason"], "INTERLOCK_LOCKOUT_PERSISTED")
        self.assertGreater(persisted["loop_lockout_until"], loop_only)
        restarted = Rig(rig.clock(), journal=rig.journal)   # in-memory history is gone
        restarted.api.output, restarted.api.charger = rig.api.output, rig.api.charger
        restarted.daylight()
        status = restarted.cycle()
        self.assertEqual(status["loop_phase"], "LOCKOUT")
        self.assertEqual(status["loop_lockout_until"], persisted["loop_lockout_until"])
        self.assertEqual(restarted.api.output_writes(), [])

    def test_protective_violation_timer_survives_restart(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight()
        self.assertTrue(warm_to_trial(rig))
        rig.api.voltage = 24.7                    # below protective, above severe: timer starts
        self.assertEqual(rig.cycle()["loop_phase"], "SBU_ACTIVE")
        restarted = Rig(rig.clock(), journal=rig.journal)
        restarted.api.output, restarted.api.charger, restarted.api.voltage = "SBU", rig.api.charger, 24.7
        restarted.api.load, restarted.api.pv = rig.api.load, rig.api.pv
        restarted.cycle()                         # 60 s after the violation began
        status = restarted.cycle()                # 120 s: persistence limit reached, not reset by restart
        self.assertEqual(status["loop_phase"], "LOCKOUT")
        self.assertIn("PROTECTIVE_LIMIT_PERSISTED", status["loop_reasons"])
        self.assertEqual(restarted.api.output_writes(), ["0"])

    def test_full_history_vetoes_still_deny_after_a_gap(self):
        from test_grid_output_interlock import BASELINE as IB, NOON, run, series
        line = series(NOON - timedelta(minutes=19), [("Line Mode", 20, 900, 600, 27.1, 0.0, 0.0)])
        segment_decision = run(line)
        self.assertEqual(segment_decision.state.value, "SOLAR_RETURN_CANDIDATE")
        gapped = series(NOON - timedelta(minutes=80), [("Line Mode", 30, 900, 600, 27.1, 0.0, 0.0)]) + line
        stale_full = run(gapped)
        self.assertIn(InterlockReason.STALE_TELEMETRY, stale_full.reason_codes)
        vetoed_full = run(gapped, charger=None)          # charger readback unverified in the full view
        auth = BoundedTrialAuthorization(enabled=True, device_identity_digest="a" * 64,
                                         commissioning_record_digest="d", limits_source="TEST_PARAMETERS")
        limits = CoordinationLimits(source="TEST_PARAMETERS", **TEST_LIMITS)
        samples = tuple(QualificationSample(NOON - timedelta(minutes=30 - i), 27.1, 600.0, 900.0, 0.0, True)
                        for i in range(31))
        assessment = qualify_bounded_trial(samples, limits, NOON)
        proof = BatteryRiskProof(True, 2700.0, 2700.0)   # observed 45 min continuous Line dwell
        kwargs = dict(durable_source=StateSource.PERSISTED, assessment=assessment, authorization=auth,
                      commissioning_record_digest="d", persistence_available=True, now=NOON,
                      battery_risk_proof=proof)
        allowed = evaluate_bounded_trial_clearance(segment_decision, full_interlock=stale_full, **kwargs)
        self.assertTrue(allowed.clear, allowed.reasons)
        denied = evaluate_bounded_trial_clearance(segment_decision, full_interlock=vetoed_full, **kwargs)
        self.assertFalse(denied.clear)
        self.assertIn("FULL_HISTORY_CHARGER_STATE_UNVERIFIED", denied.reasons)
        # Without the proof the same evidence is denied.
        unproven = evaluate_bounded_trial_clearance(segment_decision, full_interlock=stale_full,
                                                    **dict(kwargs, battery_risk_proof=None))
        self.assertFalse(unproven.clear)

    def test_hidden_full_history_base_veto_denies(self):
        from test_grid_output_interlock import NOON, run, series
        line = series(NOON - timedelta(minutes=19), [("Line Mode", 20, 900, 600, 27.1, 0.0, 0.0)])
        segment_decision = run(line)
        # Before the gap: charging current with no approved charge limit in this
        # fixture, so current safety is unverified in the full history only.
        charging = series(NOON - timedelta(minutes=80), [("Line Mode", 30, 900, 600, 27.1, 80.0, 0.0)])
        hidden_full = run(charging + line)
        self.assertIn("UNKNOWN_BATTERY_CURRENT_SAFETY", [code.value for code in hidden_full.base_reason_codes])
        self.assertNotIn("UNKNOWN_BATTERY_CURRENT_SAFETY",
                         [code.value for code in segment_decision.base_reason_codes])
        auth = BoundedTrialAuthorization(enabled=True, device_identity_digest="a" * 64,
                                         commissioning_record_digest="d", limits_source="TEST_PARAMETERS")
        limits = CoordinationLimits(source="TEST_PARAMETERS", **TEST_LIMITS)
        samples = tuple(QualificationSample(NOON - timedelta(minutes=30 - i), 27.1, 600.0, 900.0, 0.0, True)
                        for i in range(31))
        clearance = evaluate_bounded_trial_clearance(
            segment_decision, full_interlock=hidden_full, durable_source=StateSource.PERSISTED,
            assessment=qualify_bounded_trial(samples, limits, NOON), authorization=auth,
            commissioning_record_digest="d", persistence_available=True, now=NOON,
            battery_risk_proof=BatteryRiskProof(True, 2700.0, 2700.0))
        self.assertFalse(clearance.clear)
        self.assertIn("FULL_HISTORY_BASE_UNKNOWN_BATTERY_CURRENT_SAFETY", clearance.reasons)


class PersistentStateObservations(unittest.TestCase):
    def test_periodic_every_five_minutes_and_every_cycle_during_trial(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        self.assertEqual(rig.monitor.interval, 300)  # real DESS request cadence
        rig.daylight(voltage=26.5)          # below trial start: steady Utility, no trial
        rig.cycle(16)
        periodic = rig.journal.state_rows("PERIODIC")
        self.assertEqual(len(periodic), 4)  # 09:00, 09:05, 09:10, 09:15 - not every 60 s poll
        row = periodic[-1]
        self.assertEqual((row["charger_source"], row["output_priority"]), ("solar_only", "Utility"))
        self.assertEqual(row["timestamp_provenance"], "DEVICE_TIME_VERIFIED_UNDER_CONTRACT")
        self.assertEqual(row["operating_mode"], "Line Mode")
        self.assertIsNotNone(row["battery_voltage_v"])
        trial = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        trial.daylight()
        self.assertTrue(warm_to_trial(trial))
        before = len(trial.journal.state_rows("TRIAL_MONITOR"))
        trial.cycle(3)
        self.assertEqual(len(trial.journal.state_rows("TRIAL_MONITOR")) - before, 3)   # each active DESS observation

    def test_controller_uses_persisted_observation_never_the_requested_command(self):
        rig = Rig(datetime(2026, 12, 10, 3, tzinfo=UTC))
        rig.journal.observation_fails = True          # nothing can be persisted
        rig.api.voltage, rig.api.pv, rig.api.load = 23.8, 0.0, 400.0
        rig.cycle(2)                                  # emergency: charger requested, not blocked
        self.assertIn((CHARGER, "1"), rig.api.control_writes())
        policy = rig.state["charge_policy_status"]
        self.assertEqual(policy["observed_state_source"], "CURRENT_CYCLE_READBACK")
        # The observed mode is this cycle's readback, never the request just sent.
        self.assertEqual(policy["observed_charger_mode"], rig.runtime.state_observer.current.charger_source)
        self.assertEqual(rig.status["state_observation"], "MISSING_OR_STALE")
        # Emergency precedence wrote without a persisted observation, and says so.
        self.assertIn("EMERGENCY_WRITE_WITHOUT_PERSISTED_OBSERVATION", rig.runtime.charger_guard.alerts)

    def test_phone_app_output_change_is_detected_and_blocks_discretionary_sbu(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight()
        rig.cycle(10)
        rig.api.output = "SBU"                        # phone app, not via our transport
        status = rig.cycle()
        change = rig.journal.state_rows("CHANGE")[-1]
        self.assertEqual(change["change_origin"], "EXTERNAL_UNCOMMANDED")
        self.assertEqual(change["changed_fields"], "output")
        self.assertEqual(status["state_observation_external_changes"], ["output"])
        self.assertTrue(status["loop_lockout_active"])
        self.assertEqual(rig.api.output_writes(), [])
        rig.api.output = "Utility"                    # phone app back to Utility
        for _ in range(25):
            status = rig.cycle()
            self.assertEqual(status["loop_phase"], "LOCKOUT")
        self.assertEqual(rig.api.output_writes(), [])
        # Protection still applies to an externally selected SBU.
        rig.api.output, rig.api.voltage = "SBU", 24.0
        rig.cycle()
        self.assertEqual(rig.api.output_writes(), ["0"])
        self.assertEqual(rig.api.charger, "Solar only")

    def test_phone_app_change_while_application_down_is_detected_after_restart(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight()
        rig.cycle(3)
        restarted = Rig(rig.clock() + timedelta(minutes=10), journal=rig.journal)
        restarted.api.output, restarted.api.charger = "SBU", "Solar only"   # changed in the app meanwhile
        restarted.daylight()
        status = restarted.cycle()
        self.assertEqual(restarted.journal.state_rows("CHANGE")[-1]["change_origin"], "EXTERNAL_UNCOMMANDED")
        self.assertEqual(status["state_observation_external_changes"], ["output"])

    def test_our_charger_command_is_not_reported_as_external(self):
        rig = Rig(datetime(2026, 12, 10, 3, tzinfo=UTC))
        rig.api.voltage, rig.api.pv, rig.api.load = 25.0, 0.0, 400.0
        rig.cycle(2)
        change = [row for row in rig.journal.state_rows() if row["changed_fields"] == "charger"][-1]
        self.assertEqual(change["kind"], "POST_WRITE")
        self.assertEqual(change["change_origin"], "EXPECTED_COMMAND")
        self.assertEqual(rig.journal.state_rows("PRE_CHARGE_CHECK")[-1]["output_priority"], "Utility")

    def test_missing_observations_never_authorize_sbu(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.journal.observation_fails = True          # table unavailable from the start
        rig.daylight()
        self.assertFalse(warm_to_trial(rig, 60))
        self.assertEqual(rig.status["state_observation"], "MISSING_OR_STALE")
        self.assertEqual(rig.api.control_writes(), [])   # no SBU and no blind charger write

    def test_unpersisted_pre_write_observation_blocks_an_otherwise_cleared_trial(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.journal.observation_fail_kinds = {"PRE_WRITE"}
        rig.daylight()
        self.assertFalse(warm_to_trial(rig, 60))
        self.assertEqual(rig.status["loop_transition_reason"], "PRE_WRITE_OBSERVATION_UNVERIFIED")
        self.assertEqual(rig.status["loop_trial_clearance"], "CLEAR")   # everything else allowed it
        self.assertEqual(rig.api.control_writes(), [])

    def test_stale_persisted_observation_is_not_controller_state(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight()
        rig.cycle(2)
        self.assertEqual(rig.runtime.state_observer.controller_charger_mode(), "solar_only")
        rig.journal.observation_fails = True
        rig.clock.advance(400)                         # older than interval + one poll
        self.assertIsNone(rig.runtime.state_observer.controller_charger_mode())

    def test_confirmed_post_write_state_after_trial_and_fallback(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight()
        self.assertTrue(warm_to_trial(rig))
        status = rig.status
        pre = rig.journal.state_rows("PRE_WRITE")[-1]
        post = rig.journal.state_rows("POST_WRITE")[-1]
        self.assertEqual((pre["output_priority"], pre["charger_source"]), ("Utility", "solar_only"))
        self.assertEqual(post["output_priority"], "SBU")
        self.assertEqual(post["change_origin"], "EXPECTED_COMMAND")
        self.assertEqual(post["command_id"], rig.loop._state.trial_command_id)
        self.assertIsNotNone(post["command_id"])
        self.assertIn("SBU_SETTING_VERIFIED", status["loop_reasons"])
        self.assertEqual(status["loop_phase"], "SBU_ACTIVE")
        rig.api.voltage = 24.0
        status = rig.cycle()
        post = rig.journal.state_rows("POST_WRITE")[-1]
        self.assertEqual((post["output_priority"], post["charger_source"]), ("Utility", "solar_only"))
        self.assertIn("POST_WRITE_OBSERVATION_CONFIRMED", status["loop_reasons"])

    def test_sbu_setting_readback_waits_for_a_new_physical_measurement(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight()
        for _ in range(90):
            status = rig.cycle()
            if rig.api.output == "SBU":
                break
        self.assertEqual(rig.api.output_writes(), ["2"])
        self.assertEqual(status["loop_phase"], "TRIAL_WRITE_PENDING")
        self.assertTrue(rig.loop._state.trial_setting_confirmed)  # verified setting only
        self.assertFalse(rig.loop._state.trial_invert_observed)

        # DESS returns the same measurement timestamp with a changed voltage.
        # It cannot confirm mode or turn cached values into a sag observation.
        rig.api.timestamp_override = rig.loop._state.trial_last_measurement_at.strftime("%Y-%m-%d %H:%M:%S")
        rig.api.voltage = 24.0
        status = rig.cycle()
        self.assertEqual(status["loop_phase"], "TRIAL_MEASUREMENT_UNKNOWN")
        self.assertIn("NO_SAG_INFERENCE", status["loop_reasons"])
        self.assertEqual(rig.api.output_writes(), ["2"])
        self.assertEqual(status["loop_failure_count"], 0)

        rig.api.timestamp_override = None
        rig.api.voltage = 27.1
        status = rig.cycle()
        self.assertEqual(status["loop_phase"], "SBU_ACTIVE")
        self.assertTrue(rig.loop._state.trial_invert_observed)

    def test_setting_readback_without_observed_invert_expires_as_unknown(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight()
        rig.api.working_mode_override = "Line Mode"
        for _ in range(90):
            status = rig.cycle()
            if rig.api.output == "SBU":
                break
        self.assertEqual(status["loop_phase"], "TRIAL_WRITE_PENDING")
        status = rig.cycle()
        self.assertEqual(status["loop_phase"], "TRIAL_SETTING_CONFIRMED")
        self.assertFalse(rig.loop._state.trial_invert_observed)
        rig.clock.advance(TEST_LIMITS["trial_max_duration_seconds"])
        status = rig.cycle()
        self.assertEqual(rig.api.output_writes(), ["2", "0"])
        self.assertIn("TRIAL_DURATION_EXPIRED_TELEMETRY_UNKNOWN", status["loop_reasons"])
        self.assertEqual(status["loop_failure_count"], 0)

    def test_fresh_line_return_with_sag_fails_trial_and_lockout_survives_restart(self):
        rig = _trial_running()
        rig.api.working_mode_override = "Line Mode"
        rig.api.voltage = 24.0
        status = rig.cycle()
        self.assertEqual(status["loop_phase"], "LOCKOUT")
        self.assertEqual(status["loop_transition_reason"], "SBU_TRIAL_FAILED_LINE_RETURN_WITH_SAG")
        self.assertEqual(status["loop_failure_count"], 1)
        self.assertEqual(rig.api.output_writes(), ["2", "0"])
        self.assertEqual(rig.api.charger, "Solar only")
        lockout_until = status["loop_lockout_until"]
        latest = [json.loads(row[3]) for row in rig.journal.runtime if row[2] == "LOOP_STATE"][-1]
        self.assertEqual(latest["transition_reason"], "SBU_TRIAL_FAILED_LINE_RETURN_WITH_SAG")

        restarted = Rig(rig.clock(), journal=rig.journal)
        restarted.api.output, restarted.api.charger = rig.api.output, rig.api.charger
        restarted.api.working_mode_override = "Line Mode"
        restarted.daylight()
        status = restarted.cycle()
        self.assertEqual(status["loop_phase"], "LOCKOUT")
        self.assertEqual(status["loop_lockout_until"], lockout_until)
        self.assertEqual(status["loop_failure_count"], 1)
        self.assertEqual(restarted.api.output_writes(), [])

    def test_external_phone_app_utility_change_with_fresh_line_sag_is_recorded(self):
        rig = _trial_running()
        rig.api.output = "Utility"  # external phone-app change, no command journal intent
        rig.api.working_mode_override = "Line Mode"
        rig.api.voltage = 24.0
        status = rig.cycle()
        self.assertEqual(status["loop_phase"], "LOCKOUT")
        self.assertEqual(status["loop_transition_reason"], "SBU_TRIAL_FAILED_LINE_RETURN_WITH_SAG")
        self.assertEqual(status["loop_failure_count"], 1)
        self.assertEqual(rig.api.output_writes(), ["2"])  # Utility was already verified
        self.assertEqual(rig.api.charger, "Solar only")

    def test_failed_command_is_recorded_and_never_treated_as_state(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight()
        rig.api.fail_write = True
        for _ in range(90):
            status = rig.cycle()
            if rig.api.output_writes():
                break
        self.assertEqual(status["loop_phase"], "UNKNOWN_PENDING")
        post = rig.journal.state_rows("POST_WRITE")[-1]
        self.assertEqual(post["output_priority"], "Utility")       # the observed state, not the request
        self.assertEqual(status["state_observation_output"], "Utility")
        rig.api.fail_write = False
        rig.cycle(5)
        self.assertEqual(rig.api.output_writes(), ["2"])             # no retry


def _trial_running(rig_start=datetime(2026, 12, 10, 9, tzinfo=UTC), **kwargs):
    rig = Rig(rig_start, **kwargs)
    rig.daylight()
    assert warm_to_trial(rig), rig.status
    return rig


def _emergency_then_release(rig):
    """Daytime emergency charge, then the battery recovers above the release voltage."""
    rig.api.output, rig.api.voltage, rig.api.pv, rig.api.load = "Utility", 23.8, 0.0, 400.0
    rig.cycle(2)
    assert rig.api.charger == "Solar and mains", rig.api.writes
    rig.api.voltage, rig.api.charge_a = 25.2, 10.0      # above release_above_v (24.5), below target


class FailureInjection(unittest.TestCase):
    # 1. Observations ----------------------------------------------------------
    def test_phone_app_charger_change_is_detected_before_writes_and_respected(self):
        rig = Rig(datetime(2026, 12, 10, 12, tzinfo=UTC))
        rig.daylight(voltage=26.0)
        rig.cycle(3)
        rig.api.charger = "Solar and mains"            # phone app, at noon, controller wants Solar only
        status = rig.cycle()
        rows = [row for row in rig.journal.state_rows() if row["changed_fields"] == "charger"]
        self.assertEqual(rows[0]["kind"], "CHANGE")    # recorded by the pre-control readback
        self.assertEqual(rows[0]["change_origin"], "EXTERNAL_UNCOMMANDED")
        rig.cycle(5)
        self.assertEqual(rig.api.charger_writes(), [])  # never reverted automatically
        self.assertEqual(rig.state["charge_policy_status"]["charger_write_guard_reason"],
                         "EXTERNAL_CHARGER_SETTING_RESPECTED")
        self.assertTrue(rig.state["charge_policy_status"]["operator_attention_required"])

    def test_failed_persistence_never_advances_the_change_baseline(self):
        rig = Rig(datetime(2026, 12, 10, 12, tzinfo=UTC))
        rig.daylight(voltage=26.0)
        rig.cycle(3)
        rig.journal.observation_fails = True
        rig.api.output = "SBU"                         # phone app while PostgreSQL is failing
        for _ in range(3):
            status = rig.cycle()
            self.assertIn("output", status["state_observation_external_changes"])   # still detected
        rig.journal.observation_fails = False
        rig.cycle()
        change = [row for row in rig.journal.state_rows() if row["changed_fields"] == "output"][-1]
        self.assertEqual(change["change_origin"], "EXTERNAL_UNCOMMANDED")

    def test_old_snapshot_never_authorizes_a_discretionary_charger_write(self):
        rig = Rig(datetime(2026, 12, 10, 3, tzinfo=UTC))
        rig.api.voltage, rig.api.pv, rig.api.load = 25.0, 0.0, 400.0   # discretionary top-up wanted
        rig.cycle()                                    # rows exist from this cycle
        rig.api.writes.clear()
        rig.journal.observation_fails = True           # only old snapshots remain
        rig.api.charger = "Solar only"
        rig.cycle(4)
        self.assertEqual(rig.api.charger_writes(), [])

    # 2. Uncertain commands ------------------------------------------------------
    def test_journal_finalization_failure_after_sbu_write_is_unknown_not_refused(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight()
        rig.journal.finish_fails = True
        for _ in range(90):
            status = rig.cycle()
            if rig.api.output_writes():
                break
        self.assertEqual(rig.api.output_writes(), ["2"])
        self.assertEqual(status["loop_command_status"], "UNKNOWN")
        self.assertEqual(status["loop_command_reason"], "JOURNAL_FINALIZATION_FAILED")
        self.assertEqual(status["loop_phase"], "UNKNOWN_PENDING")
        rig.journal.finish_fails = False
        rig.api.voltage = 24.0                         # severe sag while uncertain
        status = rig.cycle()
        self.assertEqual(rig.api.output_writes(), ["2"])   # no retry, no opposing command
        self.assertIn("PROTECTIVE_FALLBACK_BLOCKED_BY_UNRESOLVED_COMMAND", status["loop_reasons"])
        self.assertIn("TRIAL_IDENTITY_RETAINED", status["loop_reasons"])

    def test_post_write_audit_failure_after_utility_write_is_unknown(self):
        rig = _trial_running()
        rig.journal.readback_audit_fails = True
        rig.api.voltage = 24.0
        status = rig.cycle()
        self.assertEqual(rig.api.output_writes(), ["2", "0"])
        self.assertEqual(status["loop_phase"], "UNKNOWN_PENDING")
        self.assertEqual(status["loop_command_status"], "UNKNOWN")
        rig.journal.readback_audit_fails = False
        rig.cycle(3)
        self.assertEqual(rig.api.output_writes(), ["2", "0"])

    def test_unresolved_command_survives_restart(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight()
        rig.journal.finish_fails = True
        for _ in range(90):
            rig.cycle()
            if rig.api.output_writes():
                break
        rig.journal.finish_fails = False
        restarted = Rig(rig.clock(), journal=rig.journal)
        restarted.api.output, restarted.api.charger = rig.api.output, rig.api.charger
        restarted.daylight()
        status = restarted.cycle()
        self.assertEqual(status["loop_phase"], "UNKNOWN_PENDING")
        self.assertEqual(restarted.api.output_writes(), [])

    def test_uncertain_release_without_readback_is_not_retried_until_operator_reconciles(self):
        rig = Rig(datetime(2026, 12, 10, 12, tzinfo=UTC))
        _emergency_then_release(rig)
        rig.api.fail_write_fields = {CHARGER}
        rig.api.on_write = lambda field, value: (field == CHARGER and value == "2"
                                                 and rig.api.fail_reads.add(CHARGER))
        rig.cycle()                                          # release write fails, then readback is lost
        rig.api.fail_write_fields = set()
        rig.cycle(4)
        self.assertEqual(rig.api.charger_writes(), ["1", "2"])        # no retry without evidence
        guard = rig.runtime.charger_guard
        self.assertIn("CHARGER_COMMAND_UNCERTAIN", guard.durable_alerts)
        self.assertFalse(rig.state["charge_policy_status"]["solar_only_release_verified"])
        rig.api.fail_reads = set()
        from app.control.inverter_state_observations import operator_reconcile_charger
        ok, reason = asyncio.run(_with_rig_time(rig, operator_reconcile_charger(
            rig.journal, rig.runtime.transport, rig.auth.device_identity_digest,
            command_id=guard.pending["command_id"], note="checked inverter display")))
        self.assertTrue(ok, reason)
        rig.api.on_write = None
        rig.cycle()
        self.assertEqual(rig.api.charger_writes(), ["1", "2", "2"])   # one new journaled attempt

    def test_emergency_charging_keeps_precedence_over_an_uncertain_charger_command(self):
        rig = Rig(datetime(2026, 12, 10, 12, tzinfo=UTC))
        rig.daylight(voltage=26.0)
        rig.cycle(2)
        rig.api.fail_write_fields = {CHARGER}
        rig.api.voltage, rig.api.pv = 23.8, 0.0       # emergency; first write is uncertain
        rig.cycle()
        rig.api.fail_write_fields = set()
        rig.clock.advance(180)                          # past the controller's 120 s re-send grace
        rig.cycle()
        self.assertEqual(rig.api.charger_writes(), ["1", "1"])
        self.assertIn("EMERGENCY_OVERRIDES_UNCERTAIN_CHARGER_COMMAND", rig.runtime.charger_guard.alerts)

    # 3. Active trial ------------------------------------------------------------
    def test_trial_survives_readback_failure_and_its_deadline_still_applies(self):
        rig = _trial_running()
        rig.api.fail_reads = {CHARGER, PRIORITY}
        for _ in range(3):
            status = rig.cycle()
            self.assertIn("TRIAL_IDENTITY_RETAINED", status["loop_reasons"])
        rig.clock.advance(TEST_LIMITS["trial_max_duration_seconds"])   # deadline passes while blind
        rig.api.fail_reads = set()
        status = rig.cycle()
        self.assertNotEqual(status["loop_phase"], "EXTERNAL_SBU_OBSERVED")
        self.assertEqual(rig.api.output_writes(), ["2", "0"])          # bounded exit, not unbounded SBU
        self.assertIn("TRIAL_DURATION_COMPLETE", status["loop_reasons"])

    def test_crash_after_sbu_write_with_persistence_failure_fails_closed(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight()

        def database_fails_right_after_the_write(field, value):
            if field == PRIORITY and value == "2":
                rig.journal.fail_runtime_kinds.add("LOOP_STATE")
                rig.journal.observation_fails = True
        rig.api.on_write = database_fails_right_after_the_write
        for _ in range(90):
            status = rig.cycle()
            if rig.api.output_writes():
                break
        self.assertEqual(status["loop_phase"], "TRIAL_UNCONFIRMED")
        self.assertIn("OPERATOR_ATTENTION_REQUIRED", status["loop_reasons"])
        stored = [json.loads(item[3]) for item in rig.journal.runtime if item[2] == "LOOP_STATE"]
        self.assertEqual(stored[-1]["phase"], "TRIAL_WRITE_PENDING")     # identity saved BEFORE the write
        self.assertIsNotNone(stored[-1]["trial_deadline"])
        self.assertIsNotNone(stored[-1]["trial_command_id"])
        # Process crash: the in-memory latch is gone; PostgreSQL is back.
        rig.journal.fail_runtime_kinds.clear()
        rig.journal.observation_fails = False
        restarted = Rig(rig.clock(), journal=rig.journal)
        restarted.api.output, restarted.api.charger = "SBU", rig.api.charger
        restarted.daylight()
        for _ in range(3):
            status = restarted.cycle()
            self.assertEqual(status["loop_phase"], "TRIAL_UNCONFIRMED")   # never EXTERNAL_SBU_OBSERVED
            self.assertIn("TRIAL_UNCONFIRMED_OPERATOR_RECONCILIATION_REQUIRED", status["loop_reasons"])
        self.assertEqual(restarted.api.output_writes(), [])               # no new trial
        alerts = [json.loads(item[3])["reason"] for item in restarted.journal.runtime if item[2] == "OPERATOR_ALERT"]
        self.assertIn("TRIAL_UNCONFIRMED_OPERATOR_RECONCILIATION_REQUIRED", alerts)
        restarted.api.voltage = 24.0                                       # protection still applies
        status = restarted.cycle()
        self.assertEqual(restarted.api.output_writes(), ["0"])
        self.assertEqual(restarted.api.charger, "Solar only")

    def test_unconfirmed_trial_is_still_bounded_by_its_stored_deadline(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight()
        rig.api.on_write = lambda field, value: (field == PRIORITY and value == "2"
                                                 and rig.journal.fail_runtime_kinds.add("LOOP_STATE"))
        for _ in range(90):
            rig.cycle()
            if rig.api.output_writes():
                break
        rig.journal.fail_runtime_kinds.clear()
        restarted = Rig(rig.clock() + timedelta(seconds=TEST_LIMITS["trial_max_duration_seconds"]),
                        journal=rig.journal)
        restarted.api.output, restarted.api.charger = "SBU", rig.api.charger
        restarted.daylight()
        status = restarted.cycle()
        self.assertEqual(restarted.api.output_writes(), ["0"])
        self.assertIn("TRIAL_DURATION_EXPIRED_TELEMETRY_UNKNOWN", status["loop_reasons"])

    def test_verified_setting_readback_waits_for_measurement_after_post_write_observation_failure(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight()
        rig.api.on_write = lambda field, value: (field == PRIORITY and value == "2"
                                                 and setattr(rig.journal, "observation_fails", True))
        for _ in range(90):
            status = rig.cycle()
            if rig.api.output_writes():
                break
        self.assertEqual(status["loop_phase"], "TRIAL_WRITE_PENDING")
        self.assertTrue(rig.loop._state.trial_setting_confirmed)             # command readback was verified
        rig.journal.observation_fails = False
        self.assertEqual(rig.cycle()["loop_phase"], "SBU_ACTIVE")

    def test_store_failure_mid_trial_keeps_identity_and_alerts(self):
        rig = _trial_running()
        rig.journal.confirm_fails = True
        status = rig.cycle()
        self.assertIn("TRIAL_IDENTITY_RETAINED", status["loop_reasons"])
        self.assertIn("PROTECTIVE_FALLBACK_UNAVAILABLE_DURABLE_STORE", status["loop_reasons"])
        rig.journal.confirm_fails = False
        status = rig.cycle()
        self.assertEqual(status["loop_phase"], "SBU_ACTIVE")

    # 5. Write-time checks -------------------------------------------------------
    def test_manual_override_arriving_under_the_lock_stops_the_sbu_write(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight()
        rig.api.on_locked_read = lambda: override_row_from_another_process(rig)
        for _ in range(90):
            status = rig.cycle()
            if status.get("loop_command_reason", "") and "WRITE_TIME" in status["loop_command_reason"]:
                break
        self.assertEqual(status["loop_command_reason"], "WRITE_TIME_MANUAL_OVERRIDE")
        self.assertEqual(rig.api.output_writes(), [])

    def test_no_grid_evidence_blocks_the_trial_and_the_protective_write(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.api.grid = False
        rig.daylight()
        self.assertFalse(warm_to_trial(rig, 90))
        self.assertIn("PROTECTIVE_PATH_NOT_ARMED_GRID_UNAVAILABLE_OR_UNKNOWN", rig.status["loop_reasons"])
        running = _trial_running()
        running.api.grid, running.api.voltage = False, 24.0
        status = running.cycle()
        self.assertEqual(running.api.output_writes(), ["2"])
        self.assertIn("WRITE_TIME_GRID_UNAVAILABLE_OR_UNKNOWN", status["loop_reasons"])
        self.assertIn("OPERATOR_ATTENTION_REQUIRED", status["loop_reasons"])

    # 6. Emergency release -----------------------------------------------------
    def test_release_after_emergency_escalates_when_only_persistence_fails(self):
        rig = Rig(datetime(2026, 12, 10, 12, tzinfo=UTC))
        _emergency_then_release(rig)
        rig.journal.observation_fails = True           # PostgreSQL down, DESS readback works
        rig.cycle(3)
        policy = rig.state["charge_policy_status"]
        self.assertEqual(rig.api.charger_writes(), ["1"])          # not yet
        self.assertTrue(policy["release_status"].startswith("RELEASE_PENDING_"))
        self.assertFalse(policy["solar_only_release_verified"])
        self.assertTrue(policy["operator_attention_required"])
        rig.cycle(3)
        self.assertEqual(rig.api.charger_writes(), ["1", "2"])     # bounded, alerted escalation
        self.assertIn("RELEASE_ESCALATED_WITHOUT_PERSISTED_OBSERVATION", rig.runtime.charger_guard.alerts)
        rig.cycle()
        self.assertTrue(rig.state["charge_policy_status"]["solar_only_release_verified"])

    def test_release_is_never_claimed_without_any_readback(self):
        rig = Rig(datetime(2026, 12, 10, 12, tzinfo=UTC))
        _emergency_then_release(rig)
        rig.journal.observation_fails = True
        rig.api.fail_reads = {CHARGER}                 # no readback at all
        rig.cycle(8)
        policy = rig.state["charge_policy_status"]
        self.assertEqual(rig.api.charger_writes(), ["1"])
        self.assertFalse(policy["solar_only_release_verified"])
        self.assertTrue(policy["operator_attention_required"])
        self.assertEqual(rig.api.charger, "Solar and mains")


async def _with_rig_time(rig, coroutine):
    with patch("app.service.battery_charge_controller.shared_state", rig.state):
        return await coroutine


class RemainingOperationalDefects(unittest.TestCase):
    # 1. Grid-current command --------------------------------------------------
    def test_grid_current_write_is_journaled_before_and_verified_after(self):
        rig = Rig(datetime(2026, 12, 10, 12, tzinfo=UTC))
        _emergency_then_release(rig)
        self.assertEqual(rig.api.writes[:2], [(GRID_CURRENT, "1"), (CHARGER, "1")])
        kinds = [item[2] for item in rig.journal.runtime]
        self.assertLess(kinds.index("GRID_CURRENT_INTENT"), kinds.index("GRID_CURRENT_OUTCOME"))
        outcome = json.loads([item[3] for item in rig.journal.runtime if item[2] == "GRID_CURRENT_OUTCOME"][-1])
        self.assertEqual(outcome["status"], "VERIFIED")        # "2A" readback mapped to key "1"
        restarted = Rig(rig.clock(), journal=rig.journal)      # new process: readback shows it is set
        restarted.api.grid_current_key = "1"
        restarted.api.output, restarted.api.voltage, restarted.api.pv = "Utility", 23.8, 0.0
        restarted.cycle()
        self.assertEqual(restarted.api.current_writes(), [])

    def test_uncertain_grid_current_write_is_never_retried_even_in_an_emergency(self):
        rig = Rig(datetime(2026, 12, 10, 12, tzinfo=UTC))
        rig.api.grid_current_apply = False                   # not applied ...
        rig.api.fail_write_fields = {GRID_CURRENT}           # ... and no acknowledgement
        rig.api.output, rig.api.voltage, rig.api.pv, rig.api.load = "Utility", 23.8, 0.0, 400.0
        rig.cycle()
        self.assertEqual(rig.api.writes[:2], [(GRID_CURRENT, "1"), (CHARGER, "1")])   # charging not blocked
        rig.api.fail_write_fields = set()
        rig.cycle(3)
        restarted = Rig(rig.clock(), journal=rig.journal)
        restarted.api.output, restarted.api.charger, restarted.api.voltage = "Utility", "Solar only", 23.8
        restarted.api.pv = 0.0
        restarted.cycle(2)
        self.assertEqual(rig.api.current_writes() + restarted.api.current_writes(), ["1"])   # no retry
        self.assertIn("1", restarted.api.charger_writes())                # emergency still charges
        self.assertIn("GRID_CURRENT_UNCERTAIN_OPERATOR_RECONCILIATION_REQUIRED",
                      restarted.runtime.charger_guard.durable_alerts)

    def test_grid_current_applied_but_unacknowledged_is_reconciled_by_readback(self):
        rig = Rig(datetime(2026, 12, 10, 12, tzinfo=UTC))
        rig.api.ack_lost_after_apply = {GRID_CURRENT}
        rig.api.output, rig.api.voltage, rig.api.pv, rig.api.load = "Utility", 23.8, 0.0, 400.0
        rig.cycle(3)
        self.assertEqual(rig.api.current_writes(), ["1"])
        outcome = json.loads([item[3] for item in rig.journal.runtime if item[2] == "GRID_CURRENT_OUTCOME"][-1])
        self.assertIn(outcome["status"], ("VERIFIED", "VERIFIED_BY_READBACK"))

    def test_emergency_charging_proceeds_when_the_journal_is_unavailable(self):
        rig = Rig(datetime(2026, 12, 10, 12, tzinfo=UTC))
        rig.daylight(voltage=26.0)
        rig.cycle(2)
        rig.journal.refuse_lock = True                    # PostgreSQL unreachable
        rig.api.voltage, rig.api.pv = 23.8, 0.0
        rig.cycle()
        self.assertIn((CHARGER, "1"), rig.api.writes)     # emergency charging not interrupted
        self.assertEqual(rig.api.current_writes(), [])    # uncertain-able write not made blind
        self.assertIn("EMERGENCY_WRITE_WITHOUT_PERSISTED_OBSERVATION", rig.runtime.charger_guard.alerts)

    # 3. Emergency Solar-only release ----------------------------------------
    def test_failed_release_attempts_are_bounded_then_need_the_operator(self):
        rig = Rig(datetime(2026, 12, 10, 12, tzinfo=UTC))
        _emergency_then_release(rig)
        rig.api.fail_write_fields = {CHARGER}             # every release write fails, not applied
        rig.cycle(10)
        releases = [value for value in rig.api.charger_writes() if value == "2"]
        self.assertEqual(len(releases), 3)                # RELEASE_MAX_ATTEMPTS
        policy = rig.state["charge_policy_status"]
        self.assertEqual(policy["charger_write_guard_reason"],
                         "RELEASE_ATTEMPTS_EXHAUSTED_OPERATOR_INTERVENTION_REQUIRED")
        self.assertFalse(policy["solar_only_release_verified"])
        self.assertTrue(policy["operator_attention_required"])
        alerts = [json.loads(item[3])["reason"] for item in rig.journal.runtime if item[2] == "OPERATOR_ALERT"]
        self.assertIn("RELEASE_ATTEMPTS_EXHAUSTED_OPERATOR_INTERVENTION_REQUIRED", alerts)
        outcomes = [json.loads(item[3])["status"] for item in rig.journal.runtime if item[2] == "CHARGER_OUTCOME"]
        self.assertEqual(outcomes.count("NOT_APPLIED_BY_READBACK"), 2)   # every retry followed evidence

    def test_release_success_is_reported_only_from_a_verified_readback(self):
        rig = Rig(datetime(2026, 12, 10, 12, tzinfo=UTC))
        _emergency_then_release(rig)
        rig.api.ack_lost_after_apply = {CHARGER}          # applied, but the command "failed"
        rig.cycle()
        self.assertEqual(rig.api.charger_writes(), ["1", "2"])
        rig.api.ack_lost_after_apply = set()
        rig.cycle(2)
        self.assertEqual(rig.api.charger_writes(), ["1", "2"])           # no second write
        self.assertTrue(rig.state["charge_policy_status"]["solar_only_release_verified"])
        outcomes = [json.loads(item[3])["status"] for item in rig.journal.runtime if item[2] == "CHARGER_OUTCOME"]
        self.assertIn("VERIFIED_BY_READBACK", outcomes)


class SafetyPaths(unittest.TestCase):
    def test_lockout_and_failure_count_survive_restart(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight()
        self.assertTrue(warm_to_trial(rig))
        rig.api.voltage = 24.0
        rig.cycle()
        until = rig.status["loop_lockout_until"]
        restarted = Rig(rig.clock(), journal=rig.journal)
        restarted.api.output, restarted.api.charger = rig.api.output, rig.api.charger
        restarted.daylight()
        status = restarted.cycle()
        self.assertEqual(status["loop_phase"], "LOCKOUT")
        self.assertEqual(status["loop_lockout_until"], until)
        self.assertEqual(status["loop_failure_count"], 1)
        self.assertEqual(restarted.api.output_writes(), [])

    def test_repeated_failures_escalate_lockout_and_budget_caps_attempts(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight()
        self.assertTrue(warm_to_trial(rig))
        rig.api.voltage = 24.0
        first = rig.cycle()
        first_span = (datetime.fromisoformat(first["loop_lockout_until"]) - (rig.clock() - timedelta(seconds=60)))
        self.assertAlmostEqual(first_span.total_seconds(), 1800, delta=1)
        rig.daylight()
        # Lockout, then settle, then the interlock's post-lockout mains dwell.
        self.assertTrue(warm_to_trial(rig, 140), rig.status)
        self.assertGreaterEqual(rig.clock() - timedelta(seconds=60),
                                datetime.fromisoformat(first["loop_lockout_until"]))
        rig.api.voltage = 24.0
        second = rig.cycle()
        second_span = (datetime.fromisoformat(second["loop_lockout_until"]) - (rig.clock() - timedelta(seconds=60)))
        self.assertAlmostEqual(second_span.total_seconds(), 3600, delta=1)  # escalated
        self.assertEqual(second["loop_failure_count"], 2)
        rig.daylight()
        # The interlock's own escalated failed-trial lockout (from in-memory
        # history) is persisted too, so it survives any restart.
        persisted = rig.cycle()
        self.assertEqual(persisted["loop_transition_reason"], "INTERLOCK_LOCKOUT_PERSISTED")
        self.assertGreater(datetime.fromisoformat(persisted["loop_lockout_until"]),
                           datetime.fromisoformat(second["loop_lockout_until"]))
        self.assertFalse(warm_to_trial(rig, 200))  # daily budget of 2 exhausted
        self.assertIn("DAILY_TRIAL_BUDGET_EXHAUSTED", rig.status["loop_reasons"])
        self.assertEqual(rig.api.output_writes(), ["2", "0", "2", "0"])

    def test_explicit_manual_override_suspends_every_automatic_write(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight()
        self.assertTrue(warm_to_trial(rig))
        set_override(rig)
        rig.api.voltage = 24.0
        status = rig.cycle()
        self.assertEqual(status["loop_phase"], "MANUAL_OVERRIDE")
        self.assertEqual(rig.api.output_writes(), ["2"])
        self.assertEqual(rig.api.output, "SBU")
        # Respected, but never silent.
        self.assertIn("SEVERE_SAG", status["loop_reasons"])
        self.assertIn("PROTECTIVE_FALLBACK_BLOCKED_BY_MANUAL_OVERRIDE", status["loop_reasons"])
        self.assertIn("OPERATOR_ATTENTION_REQUIRED", status["loop_reasons"])

    def test_manual_override_with_emergency_grid_charging_in_sbu_alerts_and_holds(self):
        rig = Rig(datetime(2026, 12, 10, 3, tzinfo=UTC))
        set_override(rig)
        rig.api.output, rig.api.voltage, rig.api.pv, rig.api.load = "SBU", 23.8, 0.0, 400.0
        rig.cycle()   # emergency charging is never delayed by the override
        status = rig.cycle()
        self.assertEqual(rig.api.control_writes(), [(CHARGER, "1")])   # no output write at all
        self.assertEqual(status["loop_phase"], "MANUAL_OVERRIDE")
        self.assertIn("GRID_CHARGING_WITH_SBU_UNDER_MANUAL_OVERRIDE", status["loop_reasons"])
        self.assertIn("OPERATOR_ATTENTION_REQUIRED", status["loop_reasons"])
        self.assertNotEqual(status.get("utility_hold_hardware_write_attempted"), True)

    def test_manual_override_refuses_discretionary_grid_charge(self):
        rig = Rig(datetime(2026, 12, 10, 3, tzinfo=UTC))
        set_override(rig)
        rig.api.output, rig.api.voltage, rig.api.pv, rig.api.load = "Utility", 25.0, 0.0, 400.0
        rig.cycle(2)
        self.assertEqual(rig.api.control_writes(), [])   # neither Utility nor Solar + mains
        self.assertEqual(rig.runtime._seasonal_status, "MANUAL_OVERRIDE_BLOCKS_DISCRETIONARY_CHARGE")

    def test_manual_override_blocks_sbu_return(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight()
        set_override(rig)
        self.assertFalse(warm_to_trial(rig, 80))
        self.assertEqual(rig.status["loop_phase"], "MANUAL_OVERRIDE")
        self.assertEqual(rig.api.control_writes(), [])

    def test_readback_failure_during_sbu_sag_holds_without_speculative_write(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight()
        self.assertTrue(warm_to_trial(rig))
        rig.api.fail_reads.add(CHARGER)
        rig.api.voltage = 24.0
        status = rig.cycle()
        self.assertEqual(status["loop_phase"], "FAULT_HOLD")
        self.assertIn("PROTECTIVE_PRECONDITION_UNAVAILABLE", status["loop_reasons"])
        self.assertIn("OPERATOR_ATTENTION_REQUIRED", status["loop_reasons"])
        self.assertEqual(rig.api.output_writes(), ["2"])
        self.assertEqual(status["loop_charger_readback"], "UNVERIFIED")

    def test_uncertain_protective_write_freezes_until_reconciled(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight()
        self.assertTrue(warm_to_trial(rig))
        rig.api.fail_write = True
        rig.api.voltage = 24.0
        status = rig.cycle()
        self.assertEqual(status["loop_phase"], "UNKNOWN_PENDING")
        self.assertEqual(status["loop_command_status"], "UNKNOWN")
        rig.api.fail_write = False
        for _ in range(5):
            status = rig.cycle()
            self.assertEqual(status["loop_phase"], "UNKNOWN_PENDING")
        self.assertEqual(rig.api.output_writes(), ["2", "0"])  # no retry, no opposite write

    def test_readback_mismatch_after_sbu_write_is_not_success(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.daylight()
        rig.api.ignore_output_write = True
        for _ in range(90):
            status = rig.cycle()
            if rig.api.output_writes():
                break
        self.assertEqual(rig.api.output_writes(), ["2"])
        self.assertEqual(status["loop_phase"], "UNKNOWN_PENDING")
        self.assertEqual(status["loop_command_status"], "MISMATCH")
        rig.cycle(5)
        self.assertEqual(rig.api.output_writes(), ["2"])

    def test_event_store_unavailable_fails_closed(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC))
        rig.journal.confirm_fails = True  # reads succeed, writes cannot be confirmed
        rig.daylight()
        self.assertFalse(warm_to_trial(rig, 80))
        status = rig.status
        self.assertEqual(status["loop_phase"], "FAULT_HOLD")
        self.assertFalse(status["loop_event_persistence"])
        self.assertIn("EVENT_PERSISTENCE_UNAVAILABLE", status["reasons"])
        self.assertEqual(status["state"], "FAULT_HOLD")
        self.assertEqual(rig.api.control_writes(), [])

    def test_default_wiring_never_actuates_sbu(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC), trial_enabled=False)
        rig.daylight()
        self.assertFalse(warm_to_trial(rig, 90))
        status = rig.status
        self.assertEqual(status["loop_phase"], "SBU_RETURN_BLOCKED")
        self.assertIn("SBU_TRIAL_AUTHORIZATION_DISABLED", status["loop_reasons"])
        self.assertEqual(status["loop_sbu_trial_authorization"], "DISABLED")
        self.assertEqual(rig.api.control_writes(), [])

    def test_uncommissioned_runtime_reports_only(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC), commissioned=False)
        self.assertIsNone(rig.loop)
        rig.daylight()
        rig.api.output, rig.api.voltage = "SBU", 24.0
        rig.cycle(3)
        self.assertEqual(rig.api.output_writes(), [])
        self.assertNotIn("loop_phase", rig.status)
        self.assertIsNone(rig.diagnostics.snapshot().measurement_time)

    def test_no_contract_never_reports_candidate_on_any_cycle(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC), section_overrides={"measurement_time_contract": None})
        rig.daylight()
        for _ in range(80):
            rig.cycle()
            decision = rig.diagnostics.last_coordination_decision
            self.assertIsNone(rig.diagnostics.snapshot(rig.clock()).measurement_time)
            self.assertIsNotNone(decision.interlock)
            self.assertNotEqual(decision.interlock.state.value, "SOLAR_RETURN_CANDIDATE")
        self.assertEqual(rig.api.control_writes(), [])

    def test_unverified_measurement_time_keeps_trial_unreachable(self):
        rig = Rig(datetime(2026, 12, 10, 9, tzinfo=UTC), section_overrides={"measurement_time_contract": None})
        rig.daylight()
        self.assertFalse(warm_to_trial(rig, 80))
        self.assertIn("MEASUREMENT_TIME_UNVERIFIED_OR_STALE", rig.status["loop_reasons"])
        self.assertEqual(rig.api.control_writes(), [])


def observation(now, voltage, *, received_age=10.0, measured_age=10.0, discharge=10.0):
    return LoopObservation(
        now=now, received_at=now - timedelta(seconds=received_age),
        measured_at=now - timedelta(seconds=measured_age) if measured_age is not None else None,
        battery_voltage=voltage, discharge_current_a=discharge, load_w=500.0, pv_w=100.0,
        working_mode="Invert Mode", charger=ChargerObservation(), output=SettingObservation())


class PureEvaluators(unittest.TestCase):
    def setUp(self):
        self.limits = CoordinationLimits(source="TEST_PARAMETERS", **TEST_LIMITS)
        self.now = datetime(2026, 12, 10, 12, tzinfo=UTC)

    def test_protective_violation_requires_persistence_and_hysteresis(self):
        first = evaluate_battery_sag(observation(self.now, 24.7), self.limits, None)
        self.assertIsNone(first.trigger)
        later = self.now + timedelta(seconds=60)
        within_band = evaluate_battery_sag(observation(later, 25.0), self.limits, first.violation_since)
        self.assertIsNone(within_band.trigger)
        self.assertEqual(within_band.violation_since, first.violation_since)
        persisted = evaluate_battery_sag(observation(self.now + timedelta(seconds=120), 24.7),
                                         self.limits, within_band.violation_since)
        self.assertEqual(persisted.trigger, "PROTECTIVE_LIMIT_PERSISTED")
        recovered = evaluate_battery_sag(observation(later, 25.3), self.limits, first.violation_since)
        self.assertIsNone(recovered.violation_since)

    def test_severe_sag_requires_fresh_measurement_and_telemetry_loss_is_unknown(self):
        self.assertEqual(evaluate_battery_sag(observation(self.now, 24.2), self.limits, None).trigger, "SEVERE_SAG")
        stale = evaluate_battery_sag(observation(self.now, 24.0, received_age=400), self.limits, None)
        self.assertIsNone(stale.trigger)
        self.assertEqual(stale.reasons, ("TELEMETRY_OBSERVATION_UNKNOWN",))
        missing = evaluate_battery_sag(observation(self.now, 24.0, measured_age=None), self.limits, None)
        self.assertIsNone(missing.trigger)
        self.assertEqual(missing.reasons, ("TELEMETRY_OBSERVATION_UNKNOWN",))
        incomplete = evaluate_battery_sag(observation(self.now, None), self.limits, None)
        self.assertIsNone(incomplete.trigger)
        self.assertEqual(incomplete.reasons, ("TELEMETRY_OBSERVATION_INCOMPLETE",))

    def test_limits_are_never_defaulted(self):
        with self.assertRaises(TypeError):
            CoordinationLimits(source="COMMISSIONED")
        broken = dict(TEST_LIMITS, severe_sag_voltage_v=25.0)
        with self.assertRaises(ValueError):
            CoordinationLimits(source="TEST_PARAMETERS", **broken)
        result = parse_coordination_commissioning({"version": 1}, device_identity_digest="a" * 64)
        self.assertIsNone(result.limits)

    def test_commissioning_bound_to_device_identity(self):
        result = parse_coordination_commissioning(commissioning_section("b" * 64), device_identity_digest="a" * 64)
        self.assertIsNone(result.limits)
        self.assertEqual(result.reason, "DEVICE_IDENTITY_MISMATCH")

    def test_assessment_never_claims_reserve(self):
        with self.assertRaises(ValueError):
            BoundedTrialAssessment(TrialAssessmentResult.BOUNDED_TRIAL_CANDIDATE, (), self.now, None, "x",
                                   reserve_verified=True)

    def _samples(self, voltages, *, step=60, end=None, pv=900.0, load=600.0):
        end = end or self.now
        start = end - timedelta(seconds=step * (len(voltages) - 1))
        return tuple(QualificationSample(start + timedelta(seconds=step * i), v, load, pv, 0.0, True)
                     for i, v in enumerate(voltages))

    def test_standard_window_needs_full_thirty_minutes(self):
        short = qualify_bounded_trial(self._samples([27.1] * 30), self.limits, self.now)   # 29 min span
        self.assertIs(short.result, TrialAssessmentResult.NOT_ELIGIBLE)
        full = qualify_bounded_trial(self._samples([27.1] * 31), self.limits, self.now)    # 30 min span
        self.assertIs(full.result, TrialAssessmentResult.BOUNDED_TRIAL_CANDIDATE)
        self.assertFalse(full.reserve_verified)

    def test_accelerated_needs_its_own_span_above_the_higher_voltage(self):
        one = qualify_bounded_trial(self._samples([27.6]), self.limits, self.now)
        self.assertIs(one.result, TrialAssessmentResult.NOT_ELIGIBLE)
        ok = qualify_bounded_trial(self._samples([27.6] * 6), self.limits, self.now)       # 5 min span
        self.assertIn("QUALIFIED_ACCELERATED_HIGH_VOLTAGE", ok.reasons)

    def test_gap_or_bad_sample_restarts_qualification(self):
        samples = list(self._samples([27.1] * 31))
        samples[10] = QualificationSample(samples[10].measured_at, 27.1, 600.0, 100.0, 0.0, True)  # weak PV
        self.assertIs(qualify_bounded_trial(tuple(samples), self.limits, self.now).result,
                      TrialAssessmentResult.NOT_ELIGIBLE)
        gapped = self._samples([27.1] * 31)
        gapped = gapped[:10] + gapped[14:]  # 5-minute hole > telemetry_max_age
        self.assertIs(qualify_bounded_trial(gapped, self.limits, self.now).result, TrialAssessmentResult.NOT_ELIGIBLE)
        stale = qualify_bounded_trial(self._samples([27.1] * 31, end=self.now - timedelta(minutes=10)),
                                      self.limits, self.now)
        self.assertIs(stale.result, TrialAssessmentResult.UNKNOWN)

    def test_only_history_length_base_reasons_are_excused(self):
        from app.control.adaptive_output_policy import OutputPolicyReason as B
        proven = BatteryRiskProof(True, 2700.0, 2700.0)
        history_only = SimpleNamespace(base_reason_codes=(B.SHADOW_ONLY, B.PRODUCTIVE_SOLAR, B.INSUFFICIENT_HISTORY,
                                                          B.UNKNOWN_BATTERY_RISK, B.MODE_HISTORY_UNCERTAIN))
        self.assertTrue(base_policy_blocked_only_by_history(history_only, proven))
        # A coexisting history reason does not prove the battery risk is history-only.
        self.assertFalse(base_policy_blocked_only_by_history(history_only))
        self.assertFalse(base_policy_blocked_only_by_history(history_only, BatteryRiskProof(True, 2000.0, 2700.0)))
        self.assertFalse(base_policy_blocked_only_by_history(history_only, BatteryRiskProof(False, 9000.0, 2700.0)))
        for veto in (B.UNKNOWN_BATTERY_CURRENT_SAFETY, B.FAST_VOLTAGE_SAG, B.BATTERY_GUARD, B.HIGH_MEASURED_LOAD,
                     B.STALE_TELEMETRY, B.FORECAST_UNAVAILABLE, B.COOLDOWN, B.EXCESSIVE_MODE_CHANGES):
            blocked = SimpleNamespace(base_reason_codes=history_only.base_reason_codes + (veto,))
            self.assertFalse(base_policy_blocked_only_by_history(blocked, proven), veto)
        self.assertFalse(base_policy_blocked_only_by_history(
            SimpleNamespace(base_reason_codes=(B.SHADOW_ONLY, B.UNKNOWN_BATTERY_RISK)), proven))

    def test_clearance_reason_sets_partition_the_interlock_enum(self):
        self.assertEqual(TOLERATED_CLEARANCE_REASONS_V1 | BLOCKING_CLEARANCE_REASONS_V1, frozenset(InterlockReason))
        self.assertFalse(TOLERATED_CLEARANCE_REASONS_V1 & BLOCKING_CLEARANCE_REASONS_V1)

    def test_forecast_validity_comes_from_the_entry_slot(self):
        start = datetime(2026, 12, 10, 12, tzinfo=UTC)
        evidence = {"response_calculated_at": start + timedelta(minutes=5), "slot_start": start,
                    "next_slot_start": start + timedelta(hours=1), "clouds_pct": 20, "precipitation_probability": 0.1}
        now = start + timedelta(minutes=10)
        forecast = build_forecast_observation(evidence, accepted=True, now=now)
        self.assertEqual(forecast.valid_at, start + timedelta(hours=1))
        self.assertEqual(forecast.observed_at, start + timedelta(minutes=5))
        self.assertIsNone(build_forecast_observation(evidence, accepted=False, now=now))
        self.assertIsNone(build_forecast_observation(evidence, accepted=True, now=start + timedelta(hours=1)))  # expired
        self.assertIsNone(build_forecast_observation(evidence, accepted=True, now=start + timedelta(minutes=2)))  # future
        self.assertIsNone(build_forecast_observation(dict(evidence, next_slot_start=start + timedelta(hours=3)),
                                                     accepted=True, now=now))
        self.assertIsNone(build_forecast_observation(dict(evidence, response_calculated_at=start - timedelta(minutes=1)),
                                                     accepted=True, now=now))


if __name__ == "__main__":
    unittest.main()
