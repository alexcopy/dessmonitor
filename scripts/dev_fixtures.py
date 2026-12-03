"""Deterministic, offline fixtures for the local development web host.

local-development-only synthetic-data no-network no-hardware no-database
no-credentials clock-relative-timestamps bounded-history

Everything here is synthetic. Nothing in this module opens a socket, reads a
configuration file, imports Tuya/DESS/MQTT/PostgreSQL clients, or issues a
device command. All timestamps are computed at read time relative to an
injectable clock (``Clock``), never hardcoded dates, so freshness labels in the
real UI behave the same way they would against a live system.

Production interfaces and models are reused wherever possible:

* Tuya loads are real ``RelayChannelDevice`` dataclasses carrying real
  ``DeviceObservationState`` observations.
* The DESS inverter mapping has exactly the shape of ``run.py``'s
  ``_inverter_provider`` (``FakeDess.inverter_snapshot``).
* Winter/coordination diagnostics are real ``WinterDiagnosticSnapshot``
  values; the "disconnected" scenario uses the real
  ``WinterRuntimeDiagnostics().snapshot()`` never-observed state.
* ``FixtureQueries`` implements every function of ``app.web_queries`` with
  the same name, signature and row shape, backed by bounded in-memory data.
* The charging policy is ``DeviceInitializer.normalize_charge_policy({})``
  (pure; the real configuration file is never read).
"""

from __future__ import annotations

import itertools
import json
import math
import os
import tempfile
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

Clock = Callable[[], datetime]

#: Sentinel passed to the routes as "the database URL". It is not a DSN, is
#: never handed to a database driver, and ``FixtureQueries`` ignores it.
SYNTHETIC_DATABASE_URL = "fixture://dessmonitor-dev/no-real-database"

SAMPLE_INTERVAL_SECONDS = 300          # one synthetic DESS receipt every 5 minutes
MAX_HISTORY_SAMPLES = 7 * 24 * 12      # hard bound: at most 7 days of 5-minute samples
MAX_EVENTS = 100                       # same bound as the production event queries
MAX_DECISIONS = 7 * 24 * 4             # one adaptive evaluation per 15 minutes, 7 days


def system_clock() -> datetime:
    """The default clock: current UTC time."""
    return datetime.now(UTC)


def fixed_clock(instant: datetime) -> Clock:
    """A deterministic clock for tests."""
    if instant.tzinfo is None:
        raise ValueError("fixed_clock requires a timezone-aware datetime")
    return lambda: instant


class FixtureDatabaseUnavailable(ConnectionError):
    """Synthetic database outage (the 'database-unavailable' scenario)."""


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Segment:
    """Inverter operating state for samples whose age is within [newer_s, older_s)."""

    newer_s: int
    older_s: int | None          # None = unbounded (oldest history)
    working_mode: str
    output_priority: str         # DESS output priority text, e.g. "Utility", "SBU"
    charger_priority: str        # DESS charger priority text, e.g. "Solar only"


@dataclass(frozen=True)
class Scenario:
    name: str
    description: str
    working_mode: str = "Line Mode"
    mains_status: str = "Mains"
    output_priority: str = "Utility"
    charger_priority: str = "Solar only"
    battery_voltage: float = 26.0
    battery_soc: int = 75
    pv_power_w: float = 620.0
    load_power_w: float = 410.0
    charge_current_a: float = 8.0
    discharge_current_a: float = 0.0
    receipt_age_s: int = 40              # age of the latest successful DESS receipt
    dess_connected: bool = True          # False: no DESS data received by this process
    dess_history_end_age_s: int | None = None  # storage history ends this long ago
    settings_verified: bool = True
    coordination_attached: bool = True
    sbu_trial_enabled: bool = False
    loop_phase: str = "SBU_RETURN_BLOCKED"
    loop_transition_reason: str | None = None
    loop_reasons: tuple[str, ...] = ("BATTERY_ELIGIBILITY_UNAVAILABLE",)
    loop_lockout_minutes: int | None = None
    loop_failure_count: int = 0
    coordination_state: str = "GRID_HOLD"
    winter_decision: str = "WINTER_GRID_HOLD"
    interlock_state: str = "GRID_OUTPUT_HOLD"
    continuity_uncertain: bool = False
    database_available: bool = True
    tuya_online: bool = True
    segments: tuple[Segment, ...] = ()
    sag_window: tuple[int, int, float, float] | None = None  # (newer_s, older_s, from_v, to_v)


def _segments_default(s: Scenario) -> tuple[Segment, ...]:
    return (
        Segment(0, 6 * 3600, s.working_mode, s.output_priority, s.charger_priority),
        # One earlier observed transition so the history tables/graphs are not flat.
        Segment(6 * 3600, 9 * 3600, "Invert Mode", "SBU", "Solar only"),
        Segment(9 * 3600, None, s.working_mode, s.output_priority, s.charger_priority),
    )


SCENARIOS: dict[str, Scenario] = {}


def _register(scenario: Scenario) -> None:
    SCENARIOS[scenario.name] = scenario


_register(Scenario(
    name="normal",
    description="Line Mode on mains, Utility output priority, Solar-only charging, 26.0 V, 75% SOC.",
))
_register(Scenario(
    name="inverter",
    description="Invert Mode running from battery/solar with SBU output priority.",
    working_mode="Invert Mode", output_priority="SBU", mains_status="Mains",
    battery_voltage=26.4, battery_soc=82, pv_power_w=1450.0, load_power_w=620.0,
    charge_current_a=14.0, loop_phase="SBU_ACTIVE", loop_reasons=(),
    coordination_state="SOLAR_OPERATION", winter_decision="BATTERY_USE_ELIGIBLE",
    interlock_state="BATTERY_RETURN_ELIGIBLE", sbu_trial_enabled=True,
))
_register(Scenario(
    name="charging",
    description="Line Mode, Utility output priority, charging from Solar + mains.",
    charger_priority="Solar and utility", battery_voltage=25.4, battery_soc=48,
    pv_power_w=310.0, charge_current_a=30.0, loop_phase="GRID_CHARGING_UTILITY",
    loop_reasons=("GRID_CHARGING_ACTIVE",), winter_decision="WINTER_GRID_HOLD",
    interlock_state="GRID_RECOVERY_ACTIVE", coordination_state="GRID_HOLD",
))
_register(Scenario(
    name="stale",
    description="Last DESS receipt is old (50 minutes); data must be labelled stale.",
    receipt_age_s=50 * 60, dess_history_end_age_s=50 * 60,
))
_register(Scenario(
    name="disconnected",
    description="DESS requests failing: no DESS data received by this process; history ends 2 h ago.",
    dess_connected=False, dess_history_end_age_s=2 * 3600,
))
_register(Scenario(
    name="uncertain",
    description="Setting readbacks unverified: output/charger priority not confirmed by the inverter.",
    settings_verified=False, loop_phase="UNKNOWN_PENDING",
    loop_transition_reason="UNRESOLVED_COMMAND_REQUIRES_RECONCILIATION",
    loop_reasons=("UNRESOLVED_COMMAND_REQUIRES_RECONCILIATION",), continuity_uncertain=True,
))
_register(Scenario(
    name="coordination-disabled",
    description="Inverter coordination loop not attached; SBU trial authorization disabled.",
    coordination_attached=False, sbu_trial_enabled=False, loop_phase="UNCOMMISSIONED",
    loop_reasons=("SAG_PROTECTION_UNCOMMISSIONED",),
))
_register(Scenario(
    name="trial-failed",
    description="SBU trial failed on an observed voltage sag; returned to Line Mode; lockout/cooldown active.",
    battery_voltage=25.1, battery_soc=58, pv_power_w=180.0, load_power_w=780.0,
    loop_phase="LOCKOUT", loop_transition_reason="SBU_TRIAL_FAILED_VOLTAGE_SAG",
    loop_reasons=("SBU_TRIAL_FAILED_LINE_RETURN_WITH_SAG", "LOCKOUT_ACTIVE"),
    loop_lockout_minutes=40, loop_failure_count=1, coordination_state="CHURN_LOCKOUT",
    interlock_state="CHURN_LOCKOUT", sbu_trial_enabled=True,
    segments=(
        Segment(0, 35 * 60, "Line Mode", "Utility", "Solar only"),
        Segment(35 * 60, 50 * 60, "Invert Mode", "SBU", "Solar only"),
        Segment(50 * 60, None, "Line Mode", "Utility", "Solar only"),
    ),
    sag_window=(35 * 60, 50 * 60, 24.3, 26.1),
))
_register(Scenario(
    name="database-unavailable",
    description="Database unreachable: every history/analytics query fails.",
    database_available=False,
))
_register(Scenario(
    name="tuya-offline",
    description="Tuya cloud/devices offline: loads unavailable, sensors unavailable.",
    tuya_online=False,
))

DEFAULT_SCENARIO = "normal"


def get_scenario(name: str) -> Scenario:
    try:
        return SCENARIOS[name]
    except KeyError:
        raise ValueError(f"unknown scenario {name!r}; choose one of: {', '.join(SCENARIOS)}") from None


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------


def _aware(clock: Clock) -> datetime:
    now = clock()
    if now.tzinfo is None:
        raise ValueError("clock must return timezone-aware datetimes")
    return now.astimezone(UTC)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


# ---------------------------------------------------------------------------
# Fake DESS
# ---------------------------------------------------------------------------


_CHARGER_NORMALIZED = {"solar only": "solar_only", "only solar": "solar_only",
                       "solar and utility": "solar_and_mains", "solar and mains": "solar_and_mains",
                       "solar first": "solar_priority", "solar priority": "solar_priority"}


class FakeDess:
    """Simulated DESS cloud responses for one scenario (read-only, offline)."""

    def __init__(self, scenario: Scenario, clock: Clock = system_clock) -> None:
        self.scenario = scenario
        self._clock = clock

    # -- receipts -------------------------------------------------------

    def now(self) -> datetime:
        return _aware(self._clock)

    def latest_receipt_at(self) -> datetime | None:
        if not self.scenario.dess_connected:
            return None
        return self.now() - timedelta(seconds=self.scenario.receipt_age_s)

    def history_end_age_s(self) -> int:
        s = self.scenario
        if s.dess_history_end_age_s is not None:
            return s.dess_history_end_age_s
        return s.receipt_age_s

    # -- deterministic samples -----------------------------------------

    def segment_at(self, age_s: float) -> Segment:
        s = self.scenario
        for seg in (s.segments or _segments_default(s)):
            if age_s >= seg.newer_s and (seg.older_s is None or age_s < seg.older_s):
                return seg
        return Segment(0, None, s.working_mode, s.output_priority, s.charger_priority)

    def sample(self, age_s: float) -> dict[str, Any]:
        """Deterministic inverter reading ``age_s`` seconds before now.

        The newest sample (age equal to the receipt age) equals the scenario's
        current values exactly; older samples vary smoothly around them.
        """
        s = self.scenario
        rel = max(0.0, age_s - self.history_end_age_s())
        seg = self.segment_at(age_s)
        wave = math.sin(2 * math.pi * rel / (6 * 3600))
        voltage = s.battery_voltage + 0.25 * wave
        if s.sag_window is not None:
            newer, older, sag_v, start_v = s.sag_window
            if newer <= age_s < older:
                # Linear sag from start_v (trial start) down to sag_v at the line return.
                progress = (older - age_s) / (older - newer)
                voltage = start_v + (sag_v - start_v) * progress
            elif age_s < newer:
                # Recovery from the sag towards the current value.
                progress = 1.0 - age_s / newer if newer else 1.0
                voltage = sag_v + (s.battery_voltage - sag_v) * progress
        soc = max(5, min(100, round(s.battery_soc + 6 * wave)))
        pv = max(0.0, s.pv_power_w + 280 * math.sin(2 * math.pi * rel / (4 * 3600)))
        load = max(80.0, s.load_power_w + 120 * math.sin(2 * math.pi * rel / (3 * 3600)))
        inverting = seg.working_mode == "Invert Mode"
        return {
            "working_mode": seg.working_mode,
            "output_priority_raw": seg.output_priority,
            "charger_priority_raw": seg.charger_priority,
            "charger_priority": _CHARGER_NORMALIZED.get(seg.charger_priority.lower()),
            "mains_status": s.mains_status,
            "battery_voltage": round(voltage, 2),
            "battery_soc": int(soc),
            "battery_current_chg": round(s.charge_current_a if not inverting else max(0.0, pv - load) / 26.0, 1),
            "battery_current_dis": round(s.discharge_current_a if not inverting else max(0.0, load - pv) / 26.0, 1),
            "pv_power_w": round(pv, 1),
            "output_power_w": round(load, 1),
            "total_load_w": round(load, 1),
            "output_voltage": 230.0,
            "ac_input_voltage": 0.0 if inverting else 231.0,
            "ac_output_load_pct": round(load / 50.0, 1),
        }

    # -- run.py _inverter_provider shape ---------------------------------

    def inverter_snapshot(self) -> dict[str, Any] | None:
        """Exactly the mapping ``run.py``'s ``_inverter_provider`` returns.

        ``None`` while no DESS response has been received (disconnected).
        """
        received = self.latest_receipt_at()
        if received is None:
            return None
        s = self.scenario
        d = self.sample(s.receipt_age_s)
        pv1 = round(d["pv_power_w"] * 0.55, 1)
        return {
            "battery_voltage": d["battery_voltage"],
            "battery_soc": d["battery_soc"],
            "battery_current_chg": d["battery_current_chg"],
            "battery_current_dis": d["battery_current_dis"],
            "pv1_voltage": 96.4, "pv1_power": pv1,
            "pv2_voltage": 94.8, "pv2_power": round(d["pv_power_w"] - pv1, 1),
            "pv_total_power": d["pv_power_w"],
            "output_voltage": d["output_voltage"],
            "output_power": d["output_power_w"],
            "output_apparent_power": round(d["output_power_w"] * 1.08, 1),
            "ac_input_voltage": d["ac_input_voltage"],
            "ac_input_frequency": 50.0 if d["ac_input_voltage"] else 0.0,
            "ac_output_load": d["ac_output_load_pct"],
            "working_mode": d["working_mode"],
            "charger_priority": d["charger_priority_raw"],
            "output_priority": d["output_priority_raw"],
            "coordination_attached": s.coordination_attached,
            "sbu_trial_enabled": s.sbu_trial_enabled,
            "mains_status": s.mains_status,
            "observed_at": None,
            "received_at": received.isoformat(),
            "timestamp_quality": "device_time_unverified",
            "freshness": "receipt_only",
        }

    # -- winter / coordination diagnostics --------------------------------

    def winter_diagnostics(self) -> Any:
        """A real ``WinterDiagnosticSnapshot`` for the scenario."""
        from app.control.winter_runtime_diagnostics import (
            RESERVE_QUALITY_UNVERIFIED,
            RUNTIME_RESERVE_REASON,
            WinterDiagnosticSnapshot,
            WinterRuntimeDiagnostics,
        )

        s = self.scenario
        received = self.latest_receipt_at()
        if received is None:
            # Exactly production's never-observed state.
            return WinterRuntimeDiagnostics().snapshot(now=self.now(), telemetry={"persistence": "fixture"})
        now = self.now()
        age = round((now - received).total_seconds(), 1)
        freshness = "RECEIPT_CURRENT_MEASUREMENT_UNVERIFIED" if age <= 900 else "RECEIPT_STALE"
        current = self.sample(s.receipt_age_s)
        lockout = now + timedelta(minutes=s.loop_lockout_minutes) if s.loop_lockout_minutes else None
        verified = s.settings_verified
        coordination: dict[str, Any] = {
            "state": s.coordination_state,
            "desired_profile": "UTILITY_HOLD" if current["output_priority_raw"] == "Utility" else "SBU",
            "reported_output_priority": current["output_priority_raw"],
            "output_priority_quality": "verified_readback" if verified else "unverified",
            "charger_state": current["charger_priority"],
            "charger_provenance": "DEVICE_READBACK" if verified else "LAST_COMMAND_CACHE",
            "charge_policy_state": None,
            "charge_policy_provenance": "UNKNOWN",
            "charge_policy_verified": False,
            "conflict": False,
            "reasons": list(s.loop_reasons),
            "recovery_cycles": 0,
            "continuity_uncertain": s.continuity_uncertain,
            "mode_changes": 2 if s.sag_window else 0,
            "lockout_expires_at": _iso(lockout),
            "received_at": received.isoformat(),
            "shadow_only": True,
            "command_issued": False,
            "hardware_write_attempted": False,
            "physical_transition_proven": False,
            "seasonal_recovery_status": "NOT_ACTIVE",
            "seasonal_utility_authorization": "READY" if s.coordination_attached else "UNAVAILABLE",
            "sbu_return_status": "BLOCKED",
            "sbu_return_reason": "BATTERY_ELIGIBILITY_UNAVAILABLE",
            "sbu_executor_enabled": False,
        }
        if s.coordination_attached:
            coordination.update({
                "loop_phase": s.loop_phase,
                "loop_desired_output_priority": current["output_priority_raw"],
                "loop_desired_charger_mode": current["charger_priority"],
                "loop_output_readback": current["output_priority_raw"] if verified else "UNVERIFIED",
                "loop_output_readback_at": received.isoformat() if verified else None,
                "loop_charger_readback": current["charger_priority"] if verified else "UNVERIFIED",
                "loop_charger_readback_at": received.isoformat() if verified else None,
                "loop_transition_reason": s.loop_transition_reason,
                "loop_reasons": list(s.loop_reasons),
                "loop_lockout_until": _iso(lockout),
                "loop_lockout_active": lockout is not None,
                "loop_failure_count": s.loop_failure_count,
                "loop_trial_budget_used": 1 if s.sag_window else 0,
                "loop_command_status": None,
                "loop_command_reason": None,
                "loop_command_id": None,
                "loop_command_reported_priority": None,
                "loop_physical_mode_proven": False,
                "loop_trial_assessment": "NOT_ELIGIBLE" if s.sag_window else None,
                "loop_trial_qualification": ["SAG_OBSERVED_ON_FRESH_LINE_MODE_SAMPLE"] if s.sag_window else None,
                "loop_trial_clearance": "DENY" if s.sag_window else None,
                "loop_sbu_trial_authorization": "READY" if s.sbu_trial_enabled else "DISABLED",
                "loop_protective_authorization": "DISABLED",
                "loop_limits_source": "FIXTURE_COMMISSIONED",
            })
        else:
            coordination.update({
                "loop_phase": "UNCOMMISSIONED",
                "loop_sbu_trial_authorization": "DISABLED",
                "loop_protective_authorization": "DISABLED",
                "loop_limits_source": "UNCOMMISSIONED",
                "loop_reasons": list(s.loop_reasons),
            })
        return WinterDiagnosticSnapshot(
            status="ok",
            decision=s.winter_decision,
            profile="WINTER",
            solar_opportunity="LOW" if current["pv_power_w"] < 500 else "MODERATE",
            charging_context="SOLAR_CHARGING" if current["charger_priority"] == "solar_only" else "GRID_CHARGING",
            charger_priority_reported=current["charger_priority_raw"],
            charge_current_a_reported=current["battery_current_chg"],
            reserve_evidence_quality=RESERVE_QUALITY_UNVERIFIED,
            interlock_decision="HOLD" if s.interlock_state != "BATTERY_RETURN_ELIGIBLE" else "ALLOW",
            interlock_state=s.interlock_state,
            interlock_reasons=tuple(s.loop_reasons),
            reasons=(RUNTIME_RESERVE_REASON, *s.loop_reasons),
            missing_requirements=("independently verified BMS/shunt usable reserve",),
            post_recovery_deadlock=False,
            freshness=freshness,
            received_at=received.isoformat(),
            receipt_age_seconds=age,
            measurement_time=None,
            timestamp_quality="device_time_unverified",
            last_successful_evaluation=received.isoformat(),
            last_failure_at=None,
            diagnostic_failure=None,
            failure_count=0,
            persistence_status="available" if s.database_available else "unavailable",
            telemetry={"source": "local-development-fixture"},
            explanation=f"Synthetic fixture scenario '{s.name}': {s.description}",
            coordination=coordination,
        )


# ---------------------------------------------------------------------------
# Fake Tuya
# ---------------------------------------------------------------------------


_LOADS = (
    # id, name, description, type, watts, min_v, max_v, priority, on
    ("dev-load-boiler", "Boiler", "Water heater (synthetic)", "switch", 1500, 25.6, 26.6, 1, True),
    ("dev-load-pump", "Pond pump", "Circulation pump (synthetic)", "pump", 180, 25.2, 26.0, 2, True),
    ("dev-load-heater", "Workshop heater", "Panel heater (synthetic)", "switch", 900, 25.8, 26.8, 3, False),
    ("dev-load-lights", "Garden lights", "Lighting circuit (synthetic)", "switch", 60, 24.8, 25.6, 4, True),
)


class _FixtureDeviceManager:
    def __init__(self, devices_factory: Callable[[], list[Any]]) -> None:
        self._factory = devices_factory

    def get_devices(self) -> list[Any]:
        return self._factory()


class FakeTuya:
    """Simulated Tuya relay channels and sensors (read-only, offline).

    Devices are real ``RelayChannelDevice`` objects with synthetic ids; they
    are rebuilt on every read so observation timestamps follow the clock.
    No controller exists, so no device can be switched.
    """

    def __init__(self, scenario: Scenario, clock: Clock = system_clock) -> None:
        self.scenario = scenario
        self._clock = clock

    def devices(self) -> list[Any]:
        from app.devices.device_observation import (
            DeviceObservationState,
            ObservationValue,
            make_observation_off,
            make_observation_on,
        )
        from app.devices.relay_channel_device import RelayChannelDevice

        now = _aware(self._clock)
        online = self.scenario.tuya_online
        result = []
        for index, (dev_id, name, desc, dtype, watts, min_v, max_v, prio, on) in enumerate(_LOADS):
            if online:
                seen = now - timedelta(seconds=25 + 10 * index)
                observation = (make_observation_on if on else make_observation_off)(source="tuya", observed_at=seen)
            else:
                # Last successful poll 25 minutes ago: beyond the stale window -> unavailable.
                observation = DeviceObservationState(
                    observed_state=ObservationValue.ON if on else ObservationValue.OFF,
                    observed_at=now - timedelta(minutes=25), observation_source="tuya")
            device = RelayChannelDevice(
                id=dev_id, name=name, desc=desc, tuya_device_id=f"synthetic-{dev_id}",
                device_type=dtype, available=online, min_volt=min_v, max_volt=max_v,
                priority=prio, control_key="switch_1", load_in_wt=watts,
                observed_power_w=(float(watts) * 0.93 if (on and online) else (0.0 if online else None)),
                observation=observation, is_healthy=online, enabled=True,
                communication_status="online" if online else "offline",
            )
            result.append(device)
        return result

    def device_manager(self) -> Any:
        return _FixtureDeviceManager(self.devices)

    def sensors(self) -> list[dict[str, Any]]:
        now = _aware(self._clock)
        online = self.scenario.tuya_online
        observed = now - (timedelta(seconds=50) if online else timedelta(minutes=25))
        # Metric values follow app.devices.sensor_telemetry.SensorMetric.
        tank_probe = {
            # Listed first on purpose: a cached reading must not win over a fresh valid one.
            "sensor_id": "dev-sensor-tank",
            "display_name": "Tank water",
            "description": "Backup tank probe (synthetic, cached)",
            "device_type": "thermo",
            "metric": "water_temperature",
            "value": 11.2 if online else None,
            "unit": "celsius",
            "observed_at": (now - timedelta(minutes=9)).isoformat(),
            "source": "tuya",
            "freshness": "stale" if online else "unavailable",
            "status": "cached" if online else "unavailable",
            "communication_status": "online" if online else "offline",
        }
        pond_probe = {
            "sensor_id": "dev-sensor-water",
            "display_name": "Pond water",
            "description": "Water temperature probe (synthetic)",
            "device_type": "thermo",
            "metric": "water_temperature",
            "value": 7.4 if online else None,
            "unit": "celsius",
            "observed_at": observed.isoformat(),
            "source": "tuya",
            "freshness": "fresh" if online else "unavailable",
            "status": "valid" if online else "unavailable",
            "communication_status": "online" if online else "offline",
        }
        return [tank_probe, pond_probe]

    def devices_config(self) -> list[dict[str, Any]]:
        """``/api/devices`` fixture: synthetic configuration, no credentials."""
        return [{
            "id": dev_id, "name": name, "desc": desc, "device_type": dtype,
            "tuya_device_id": f"synthetic-{dev_id}", "control_key": "switch_1",
            "load_in_wt": watts, "min_volt": min_v, "max_volt": max_v, "priority": prio,
            "enabled": True, "available": True,
        } for dev_id, name, desc, dtype, watts, min_v, max_v, prio, _on in _LOADS]


# ---------------------------------------------------------------------------
# Fake storage (web_queries replacement)
# ---------------------------------------------------------------------------


class FixtureQueries:
    """Bounded in-memory replacement for every ``app.web_queries`` function.

    Same function names, signatures and row shapes as the production module.
    The ``database_url`` argument is accepted and ignored. In the
    'database-unavailable' scenario every query raises
    ``FixtureDatabaseUnavailable`` (and the SQLite helper raises
    ``FileNotFoundError``), exercising the routes' existing failure paths.
    """

    def __init__(self, dess: FakeDess, tuya: FakeTuya, clock: Clock = system_clock) -> None:
        self._dess = dess
        self._tuya = tuya
        self._clock = clock

    # -- helpers ----------------------------------------------------------

    @property
    def scenario(self) -> Scenario:
        return self._dess.scenario

    def _check(self) -> None:
        if not self.scenario.database_available:
            raise FixtureDatabaseUnavailable("synthetic fixture: database unavailable")

    def _now(self) -> datetime:
        return _aware(self._clock)

    def _sample_times(self, lower: datetime, upper: datetime) -> list[datetime]:
        """5-minute grid of persisted receipts within [lower, upper], newest first, bounded."""
        now = self._now()
        newest = now - timedelta(seconds=self._dess.history_end_age_s())
        newest = newest.replace(microsecond=0)
        newest = min(newest, upper)
        times = []
        t = newest
        while t >= lower and len(times) < MAX_HISTORY_SAMPLES:
            times.append(t)
            t -= timedelta(seconds=SAMPLE_INTERVAL_SECONDS)
        return times

    def _row(self, t: datetime) -> dict[str, Any]:
        age = (self._now() - t).total_seconds()
        row = self._dess.sample(age)
        row["time"] = t
        return row

    def _history_floor(self) -> datetime:
        return self._now() - timedelta(seconds=SAMPLE_INTERVAL_SECONDS * MAX_HISTORY_SAMPLES)

    # -- adaptive decision journal -----------------------------------------

    def _decision_times(self, lower: datetime, upper: datetime) -> list[datetime]:
        now = self._now()
        newest = (now - timedelta(seconds=self._dess.history_end_age_s())).replace(second=0, microsecond=0)
        newest -= timedelta(minutes=newest.minute % 15)
        times, t = [], min(newest, upper)
        while t >= lower and len(times) < MAX_DECISIONS:
            times.append(t)
            t -= timedelta(minutes=15)
        return times

    def _decision_entry(self, t: datetime) -> dict[str, Any]:
        sample = self._row(t)
        age = (self._now() - t).total_seconds()
        stale = self.scenario.receipt_age_s > 900 and age < 3600
        reasons = ["SHADOW_ONLY", "PRODUCTIVE_SOLAR" if sample["pv_power_w"] >= 500 else "PV_DEFICIT",
                   "MAINS_DWELL_UNPROVEN"]
        if stale:
            reasons.insert(0, "STALE_TELEMETRY")
        evaluation_id = f"dev-eval-{int(t.timestamp())}"
        return {
            "evaluation_id": evaluation_id,
            "evaluated_at": t.isoformat(),
            "algorithm_version": "local-dev-fixture",
            "decision": "INSUFFICIENT_DATA",
            "threshold": None,
            "proposed_voltage": None,
            "observation_time": None,
            "receipt_time": t.isoformat(),
            "collection_time": t.isoformat(),
            "mode": sample["working_mode"],
            "pv_w": sample["pv_power_w"],
            "load_w": sample["total_load_w"],
            "battery_v_reported_raw": sample["battery_voltage"],
            "battery_v_status": "VALID",
            "battery_v": sample["battery_voltage"],
            "charge_a": sample["battery_current_chg"],
            "discharge_a": sample["battery_current_dis"],
            "soc": sample["battery_soc"],
            "confidence": "LOW",
            "evidence_level": "EXPLORATORY",
            "reason_codes": reasons,
            "safety_blockers": ["SHADOW_ONLY"],
            "explanation": "Synthetic local-development evaluation; no hardware write.",
            "hardware_write_attempted": False,
            "time_provenance": "RECEIPT_TIME_ONLY",
            "worker_health": {
                "enabled": True, "status": "healthy" if not stale else "degraded",
                "last_evaluation_at": t.isoformat(), "last_successful_evaluation_at": t.isoformat(),
                "last_error": None, "blocking_reason": "STALE_TELEMETRY" if stale else None,
                "observation_count": 12, "collection_count": 12, "effective_window_seconds": 3600,
            },
        }

    def _decision_row(self, t: datetime) -> dict[str, Any]:
        entry = self._decision_entry(t)
        return {"evaluation_id": entry["evaluation_id"], "evaluated_at": t, "entry": json.dumps(entry)}

    async def decision_journal(self, database_url, lower_bound, upper_bound, limit, after_time=None, after_id=None):
        self._check()
        rows = [self._decision_row(t) for t in self._decision_times(lower_bound, upper_bound)]
        if after_time is not None:
            rows = [r for r in rows if (r["evaluated_at"], r["evaluation_id"]) < (after_time, after_id or "")]
        return rows[:max(0, int(limit))]

    async def latest_decision(self, database_url):
        self._check()
        times = self._decision_times(self._history_floor(), self._now())
        return self._decision_row(times[0]) if times else None

    async def journal_v2_status(self, database_url, events_limit=50):
        self._check()
        return {"mode": "v1", "v2_installed": False}

    async def stream_decisions(self, database_url, days, chunk_size=500) -> AsyncIterator[dict[str, Any]]:
        self._check()
        upper = self._now()
        for t in self._decision_times(upper - timedelta(days=int(days)), upper):
            yield self._decision_row(t)

    # -- inverter history ---------------------------------------------------

    async def battery_observations(self, database_url, lower_bound, upper_bound, limit, after_time=None,
                                   context_rows=0):
        self._check()
        fields = ("time", "working_mode", "battery_voltage", "battery_soc", "battery_current_chg",
                  "battery_current_dis", "pv_power_w", "output_power_w")
        page_upper = upper_bound if after_time is None else min(upper_bound, after_time - timedelta(microseconds=1))
        page = [self._row(t) for t in self._sample_times(lower_bound, page_upper)][:max(0, int(limit))]
        rows = [{**{k: r[k] for k in fields}, "is_context": False} for r in page]
        if page and context_rows:
            oldest = page[-1]["time"]
            ctx_times = self._sample_times(self._history_floor(), oldest - timedelta(seconds=1))
            rows += [{**{k: r[k] for k in fields}, "is_context": True}
                     for r in (self._row(t) for t in ctx_times[:int(context_rows)])]
        return rows

    async def charge_history(self, database_url, window_start, as_of):
        self._check()
        fields = ("time", "working_mode", "charger_priority", "charger_priority_raw", "output_priority_raw",
                  "mains_status", "battery_voltage", "battery_soc", "battery_current_chg", "battery_current_dis",
                  "pv_power_w", "output_power_w", "output_voltage", "ac_input_voltage", "ac_output_load_pct")
        selected = [self._row(t) for t in self._sample_times(window_start, as_of)]
        before = self._sample_times(self._history_floor(), window_start - timedelta(seconds=1))
        verified_since = self._history_floor()
        rows = [{**{k: r[k] for k in fields}, "is_context": False, "verified_since": verified_since}
                for r in selected]
        if before:
            r = self._row(before[0])
            rows.append({**{k: r[k] for k in fields}, "is_context": True, "verified_since": verified_since})
        return rows

    async def inverter_metrics(self, database_url):
        self._check()
        upper = self._now()
        return [{k: r[k] for k in ("time", "working_mode", "pv_power_w", "battery_voltage", "battery_soc",
                                    "battery_current_dis", "output_power_w", "total_load_w", "ac_output_load_pct")}
                for r in (self._row(t) for t in self._sample_times(upper - timedelta(hours=6), upper)[:50])]

    async def charts_inverter(self, database_url, value):
        self._check()
        hours = max(1, min(int(value), 168))
        upper = self._now()
        rows = [self._row(t) for t in self._sample_times(upper - timedelta(hours=hours), upper)]
        return [{k: r[k] for k in ("time", "pv_power_w", "battery_voltage", "battery_soc", "output_power_w",
                                    "working_mode")}
                for r in reversed(rows)]

    # -- events ---------------------------------------------------------------

    def _events(self, operator_only: bool) -> list[dict[str, Any]]:
        now = self._now()
        upper = now
        rows = [self._row(t) for t in self._sample_times(now - timedelta(hours=24), upper)]
        events: list[dict[str, Any]] = []
        # Observed mode transitions (newest first).
        for newer, older in itertools.pairwise(rows):
            if newer["working_mode"] != older["working_mode"]:
                events.append(self._event(newer["time"], "mode_transition", older["working_mode"],
                                          newer["working_mode"], newer, changed=["working_mode"]))
        if not operator_only:
            for r in rows[::12][:20]:   # hourly checkpoints, bounded
                events.append(self._event(r["time"], "checkpoint", None, r["working_mode"], r))
        s = self.scenario
        end_age = self._dess.history_end_age_s()
        if end_age > 900 or not s.dess_connected:
            gap_start = now - timedelta(seconds=end_age)
            for k in range(3):
                at = gap_start + timedelta(minutes=5 * (k + 1))
                if at < now:
                    events.append(self._event(at, "dess_api_request_failure", None, None, None,
                                              extra={"error_type": "TimeoutError",
                                                     "cause_evidence": ["DESS_API_REQUEST_FAILURE"]}))
            events.append(self._event(gap_start + timedelta(minutes=15), "telemetry_interruption", None, None, None,
                                      extra={"gap_start_at": gap_start.isoformat(),
                                             "first_missing_at": (gap_start + timedelta(minutes=5)).isoformat(),
                                             "detected_at": (gap_start + timedelta(minutes=15)).isoformat(),
                                             "threshold_seconds": 900.0,
                                             "cause": "DESS API requests failed",
                                             "cause_evidence": ["DESS_API_REQUEST_FAILURE"],
                                             "boundary_source": "three_failed_dess_polls",
                                             "telemetry_available": False}))
        events.sort(key=lambda e: e["time"], reverse=True)
        return events[:MAX_EVENTS]

    @staticmethod
    def _event(at: datetime, kind: str, from_mode: str | None, to_mode: str | None,
               sample: dict[str, Any] | None, changed: list[str] | None = None,
               extra: dict[str, Any] | None = None) -> dict[str, Any]:
        metadata: dict[str, Any] = {
            "event_kind": kind,
            "event_at": at.isoformat(),
            "receipt_at": at.isoformat(),
            "timestamp_quality": "device_time_unverified",
            "changed_fields": changed or [],
        }
        if sample is not None:
            metadata["quantized_values"] = {k: sample[k] for k in (
                "pv_power_w", "battery_voltage", "battery_current_chg", "battery_current_dis",
                "output_power_w", "ac_output_load_pct", "ac_input_voltage")}
        metadata.update(extra or {})
        return {"time": at, "from_mode": from_mode, "to_mode": to_mode,
                "battery_soc": sample["battery_soc"] if sample else None, "metadata": metadata}

    async def telemetry_events(self, database_url):
        self._check()
        return self._events(operator_only=False)

    async def operational_events(self, database_url):
        self._check()
        return self._events(operator_only=True)

    # -- energy / device analytics ----------------------------------------------

    async def energy_daily_balance(self, database_url, value):
        self._check()
        today = self._now().date()
        rows = []
        for i in range(max(1, min(int(value), 366))):
            pv = round(3.2 + 1.1 * math.sin(i / 3.0), 3)
            grid = round(2.4 + 0.8 * math.cos(i / 4.0), 3)
            battery = round(1.1 + 0.3 * math.sin(i / 2.0), 3)
            total = round(pv + grid, 3)
            rows.append({"day": today - timedelta(days=i), "pv_kwh": pv, "grid_kwh": grid,
                         "battery_load_kwh": battery, "total_load_kwh": total,
                         "self_pct": round(100 * pv / total, 1)})
        return rows

    async def energy_devices_today(self, database_url):
        self._check()
        hours_today = (self._now() - self._now().replace(hour=0, minute=0, second=0, microsecond=0)).total_seconds() / 3600
        rows = []
        for i, d in enumerate(self._tuya.devices()):
            on_hours = round(min(hours_today, 2.5 + i), 2)
            rows.append({"device_name": d.name, "on_count": int(on_hours * 30), "on_hours": on_hours,
                         "avg_power_w": round(d.load_in_wt * 0.93, 1),
                         "real_wh": round(d.load_in_wt * 0.93 * on_hours, 1),
                         "delta_kwh": round(d.load_in_wt * 0.9 * on_hours / 1000, 3) if i == 0 else None,
                         "has_energy_meter": 1 if i == 0 else 0})
        return rows

    async def energy_meter_daily(self, database_url, value):
        self._check()
        today = self._now().date()
        rows, end = [], 812.4
        for i in range(max(1, min(int(value), 366))):
            consumed = round(4.1 + 0.9 * math.sin(i / 2.5), 3)
            rows.append({"day": today - timedelta(days=i), "device_name": "Boiler",
                         "consumed_kwh": consumed, "end_kwh": round(end, 3), "samples": 720})
            end -= consumed
        return rows

    async def charts_hourly_load(self, database_url, value):
        self._check()
        hours = max(1, min(int(value), 168))
        top = self._now().replace(minute=0, second=0, microsecond=0)
        return [{"hour": top - timedelta(hours=h), "avg_power_w": round(450 + 260 * math.sin(h / 3.0), 1),
                 "device_count": 3} for h in range(hours - 1, -1, -1)]

    async def charts_weather(self, database_url, value):
        self._check()
        hours = max(1, min(int(value), 168))
        upper = self._now().replace(second=0, microsecond=0)
        return [{"time": upper - timedelta(minutes=30 * k),
                 "ambient_temp": round(4.0 + 3.5 * math.sin(k / 8.0), 1),
                 "humidity": round(78 + 9 * math.cos(k / 10.0), 1)}
                for k in range(hours * 2 - 1, -1, -1)]

    async def sqlite_energy_daily(self, days):
        if not self.scenario.database_available:
            raise FileNotFoundError("synthetic fixture: local SQLite unavailable")
        today = self._now().date()
        records = []
        for i in range(max(1, min(int(days), 31)) - 1, -1, -1):
            day = (today - timedelta(days=i)).isoformat()
            records.append((day, round(2900 + 500 * math.sin(i), 1), round(900 + 120 * math.cos(i), 1),
                            round(2100 + 300 * math.sin(i / 2), 1), round(1300 + 200 * math.cos(i / 2), 1),
                            round(5200 + 400 * math.sin(i / 3), 1)))
        return records


# ---------------------------------------------------------------------------
# Bundle
# ---------------------------------------------------------------------------


@dataclass
class DevEnvironment:
    """Everything the development host injects into the real app factory."""

    scenario: Scenario
    clock: Clock
    dess: FakeDess
    tuya: FakeTuya
    queries: FixtureQueries
    state: dict[str, Any]
    workdir: str
    runtime_state_provider: Callable[[], dict[str, Any] | None] = field(repr=False, default=lambda: None)

    def overload_log_path(self) -> str:
        """Write today's synthetic overload lines and return the file path."""
        path = os.path.join(self.workdir, "important.log")
        today = date.today()
        now_local = datetime.now()
        lines = []
        if self.scenario.name in ("trial-failed", "inverter"):
            stamp = (now_local - timedelta(minutes=42)).replace(year=today.year, month=today.month, day=today.day)
            lines.append(f"{stamp:%Y-%m-%d %H:%M:%S} [IMPORTANT] [OVERLOAD] Load 91% for 12 s (synthetic fixture)")
        with open(path, "w", encoding="utf-8") as stream:
            stream.write("\n".join(lines) + ("\n" if lines else ""))
        return path

    def data_sources(self) -> Any:
        from app.device_initializer import DeviceInitializer
        from app.web_data_sources import WebDataSources

        policy = DeviceInitializer.normalize_charge_policy({})
        return WebDataSources(
            queries=self.queries,
            database_url=lambda: SYNTHETIC_DATABASE_URL,
            device_manager=self.tuya.device_manager,
            state=lambda: self.state,
            devices_config=self.tuya.devices_config,
            charge_policy=lambda: dict(policy),
            overload_log_path=self.overload_log_path,
            adaptive_worker_enabled=lambda: True,
            writes_enabled=False,
        )


def build_dev_environment(scenario_name: str = DEFAULT_SCENARIO, clock: Clock = system_clock,
                          workdir: str | None = None) -> DevEnvironment:
    """Assemble fake DESS, Tuya and storage for one scenario."""
    from app.web_runtime_integration import create_runtime_state_provider

    scenario = get_scenario(scenario_name)
    dess = FakeDess(scenario, clock)
    tuya = FakeTuya(scenario, clock)
    queries = FixtureQueries(dess, tuya, clock)
    workdir = workdir or tempfile.mkdtemp(prefix="dessmonitor-dev-")
    os.chmod(workdir, 0o700)
    current = dess.sample(scenario.receipt_age_s)
    state: dict[str, Any] = {
        "battery_voltage": current["battery_voltage"] if scenario.dess_connected else None,
        "forecast_clouds_pct": 35,
        "sunrise_hour": 7,
        "sunset_hour": 17,
        "overload_alert": {"level": "warning", "message": "Load 91% (synthetic)"}
        if scenario.name == "trial-failed" else {"level": "ok"},
        "charge_policy_status": {"source": "local-development-fixture", "applied": False},
    }
    env = DevEnvironment(scenario=scenario, clock=clock, dess=dess, tuya=tuya, queries=queries,
                         state=state, workdir=workdir)
    # The real production read-model builder, fed by fake providers.
    env.runtime_state_provider = create_runtime_state_provider(
        tuya.devices,
        startup_reset_status_provider=lambda: "completed",
        startup_reset_gate_open_provider=lambda: True,
        per_device_results_provider=lambda: {d[0]: "confirmed_off" for d in _LOADS},
        sensors_provider=tuya.sensors,
        inverter_provider=dess.inverter_snapshot,
    )
    return env


__all__ = [
    "DEFAULT_SCENARIO",
    "SCENARIOS",
    "SYNTHETIC_DATABASE_URL",
    "Clock",
    "DevEnvironment",
    "FakeDess",
    "FakeTuya",
    "FixtureDatabaseUnavailable",
    "FixtureQueries",
    "Scenario",
    "build_dev_environment",
    "fixed_clock",
    "get_scenario",
    "system_clock",
]
