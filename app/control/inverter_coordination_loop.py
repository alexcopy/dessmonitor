"""Year-round inverter output coordination loop (Task 0088 runtime).

Permanent invariants, independent of season:

1. Discretionary grid charging (Solar + mains) requires a verified Utility
   output readback first (enforced by the existing seasonal/Utility executors
   and BatteryChargeController). An SBU output during grid charging is moved
   to Utility by the existing UtilityHoldCoordinator.
2. With a verified Solar-only charger and verified Utility output, return to
   SBU only through a bounded trial: commissioned limits, an advisory
   assessment (never reserve evidence), the narrow Task 0076 clearance, a
   distinct default-disabled authorization and a durable command budget.
3. Battery sag (or telemetry loss) in SBU triggers the protective Utility
   executor. It never touches the charger, so Solar-only is retained. A
   durable, escalating lockout follows.
4. Explicit manual override and emergency charging take precedence; no
   discretionary write happens under either.
5. Every state is exposed for diagnostics. Readbacks are reported as read;
   a reported setting is never presented as physical operating mode.

No limit is defaulted. Without commissioned limits the loop only reports.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from math import isfinite
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Mapping

from app.control.easun_output_mapping import OutputField, parse_reported, validate_catalogue_value
from app.control.easun_utility_hold import UtilityHoldResult, _catalogue_is_exact
from app.control.grid_charge_output_coordination import SettingObservation
from app.control.grid_output_interlock import (
    ChargerObservation,
    ChargerProvenance,
    DurableInterlockState,
    InterlockAction,
    InterlockDecision,
    InterlockReason,
    InterlockState,
    KnownStatus,
    StateSource,
    TrialPhase,
)

UTILITY = "Utility"
SBU = "SBU"
SOLAR_ONLY = "solar_only"
SOLAR_AND_MAINS = "solar_and_mains"
LIMIT_SOURCES = frozenset({"COMMISSIONED", "TEST_PARAMETERS"})
# The bounded-trial path qualifies on its own short, measured window; it never
# needs the base policy's multi-hour anti-flap history.
MAX_QUALIFICATION_SECONDS = 30 * 60
STATE_SCHEMA_VERSION = 1


def _utc(value: object) -> datetime | None:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(timezone.utc)


def _fresh(value: object, now: datetime, limit: float) -> bool:
    stamp = _utc(value)
    return stamp is not None and 0 <= (now - stamp).total_seconds() <= limit


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return _utc(datetime.fromisoformat(value))
    except ValueError:
        return None


# ── Commissioned limits ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class CoordinationLimits:
    """Equipment-specific limits. Every value is required; none is defaulted."""

    source: str
    trial_min_start_voltage_v: float
    trial_accelerated_voltage_v: float
    qualification_window_seconds: float
    accelerated_min_seconds: float
    voltage_trend_tolerance_v: float
    trial_max_load_w: float
    trial_min_pv_w: float
    trial_min_pv_margin_w: float
    solar_only_settle_seconds: float
    assessment_validity_seconds: float
    severe_sag_voltage_v: float
    protective_voltage_v: float
    protective_persistence_seconds: float
    protective_hysteresis_v: float
    max_discharge_current_a: float
    telemetry_max_age_seconds: float
    readback_max_age_seconds: float
    trial_max_duration_seconds: float
    lockout_seconds: float
    lockout_escalation_factor: float
    max_lockout_seconds: float
    success_cooldown_seconds: float
    daily_trial_budget: int

    def __post_init__(self) -> None:
        if self.source not in LIMIT_SOURCES:
            raise ValueError("limits source must be COMMISSIONED or TEST_PARAMETERS")
        for name in self.__dataclass_fields__:
            if name == "source":
                continue
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
                raise ValueError(f"{name} must be a finite number")
            if value < 0 or (value == 0 and name not in ("trial_min_pv_margin_w", "voltage_trend_tolerance_v")):
                raise ValueError(f"{name} must be positive")
        if type(self.daily_trial_budget) is not int:
            raise ValueError("daily_trial_budget must be an integer")
        if not self.severe_sag_voltage_v < self.protective_voltage_v < self.trial_min_start_voltage_v:
            raise ValueError("require severe_sag < protective < trial_min_start voltages")
        if self.protective_voltage_v + self.protective_hysteresis_v > self.trial_min_start_voltage_v:
            raise ValueError("protective hysteresis band must stay below trial start voltage")
        if self.lockout_escalation_factor < 1 or self.max_lockout_seconds < self.lockout_seconds:
            raise ValueError("invalid lockout escalation")
        if self.trial_accelerated_voltage_v <= self.trial_min_start_voltage_v:
            raise ValueError("accelerated qualification voltage must exceed the trial start voltage")
        if not self.accelerated_min_seconds <= self.qualification_window_seconds <= MAX_QUALIFICATION_SECONDS:
            raise ValueError("require accelerated_min <= qualification window <= 30 minutes")

    def lockout_for_failure(self, failure_count: int) -> float:
        count = max(1, int(failure_count))
        return min(self.lockout_seconds * self.lockout_escalation_factor ** (count - 1), self.max_lockout_seconds)


@dataclass(frozen=True)
class CoordinationCommissioning:
    """Parsed ``inverter_coordination`` section; digest binds every value."""

    limits: CoordinationLimits | None
    curtailment: KnownStatus = KnownStatus.UNKNOWN
    external_controller: KnownStatus = KnownStatus.UNKNOWN
    timezone_verified: bool = False
    measurement_time: Mapping[str, Any] | None = None
    forecast_response_time_accepted: bool = False
    protective_fallback_enabled: bool = False
    record_digest: str | None = None
    device_identity_digest: str | None = None
    reason: str = "UNCOMMISSIONED"


_SECTION_KEYS = {"version", "record_id", "device_identity_digest", "limits", "pv_context",
                 "measurement_time_contract", "forecast", "protective_fallback"}


def parse_coordination_commissioning(section: object, *, device_identity_digest: str | None,
                                     source: str = "COMMISSIONED") -> CoordinationCommissioning:
    """Strictly validate the commissioning section; any defect leaves it unconfigured."""
    if section is None:
        return CoordinationCommissioning(None, reason="UNCOMMISSIONED")
    try:
        if not isinstance(section, Mapping) or set(section) - _SECTION_KEYS:
            raise ValueError("unknown or invalid keys")
        if section.get("version") != 1 or not isinstance(section.get("record_id"), str) or not section["record_id"]:
            raise ValueError("version 1 and record_id are required")
        digest = section.get("device_identity_digest")
        if not isinstance(digest, str) or digest != device_identity_digest:
            return CoordinationCommissioning(None, reason="DEVICE_IDENTITY_MISMATCH")
        limits_raw = section.get("limits")
        if not isinstance(limits_raw, Mapping):
            raise ValueError("limits are required")
        names = set(CoordinationLimits.__dataclass_fields__) - {"source"}
        if set(limits_raw) != names:
            raise ValueError("limits must list every field exactly")
        limits = CoordinationLimits(source=source, **{name: limits_raw[name] for name in names})
        pv = section.get("pv_context") or {}
        if not isinstance(pv, Mapping) or set(pv) - {"curtailment", "external_controller",
                                                     "installation_timezone", "timezone_evidence_ref"}:
            raise ValueError("invalid pv_context")
        tz_verified = bool(isinstance(pv.get("installation_timezone"), str) and pv.get("installation_timezone")
                           and isinstance(pv.get("timezone_evidence_ref"), str) and pv.get("timezone_evidence_ref"))
        contract = section.get("measurement_time_contract")
        if contract is not None and not isinstance(contract, Mapping):
            raise ValueError("invalid measurement_time_contract")
        forecast = section.get("forecast") or {}
        protective = section.get("protective_fallback") or {}
        if not isinstance(forecast, Mapping) or not isinstance(protective, Mapping):
            raise ValueError("invalid forecast/protective_fallback")
        canonical = json.dumps(section, sort_keys=True, separators=(",", ":"), default=str)
        return CoordinationCommissioning(
            limits=limits,
            curtailment=KnownStatus(pv.get("curtailment", "UNKNOWN")),
            external_controller=KnownStatus(pv.get("external_controller", "UNKNOWN")),
            timezone_verified=tz_verified,
            measurement_time=dict(contract) if contract is not None else None,
            forecast_response_time_accepted=forecast.get("response_time_as_issue_time_accepted") is True,
            protective_fallback_enabled=protective.get("enabled") is True,
            record_digest=hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
            device_identity_digest=digest,
            reason="COMMISSIONED" if source == "COMMISSIONED" else "TEST_PARAMETERS",
        )
    except (ValueError, TypeError, KeyError):
        return CoordinationCommissioning(None, reason="COMMISSIONING_INVALID")


def load_coordination_commissioning(config_path: str, *, device_identity_digest: str | None) -> CoordinationCommissioning:
    """Read ``inverter_coordination`` from the existing device configuration file."""
    try:
        import yaml
        with open(config_path, "r", encoding="utf-8") as handle:
            document = yaml.safe_load(handle) or {}
    except FileNotFoundError:
        return CoordinationCommissioning(None, reason="UNCOMMISSIONED")
    except Exception:
        return CoordinationCommissioning(None, reason="COMMISSIONING_UNREADABLE")
    if not isinstance(document, dict):
        return CoordinationCommissioning(None, reason="COMMISSIONING_INVALID")
    return parse_coordination_commissioning(document.get("inverter_coordination"),
                                            device_identity_digest=device_identity_digest)


def build_forecast_observation(evidence: object, *, accepted: bool, now: datetime | None = None) -> Any:
    """Forecast bound to hourly[0].dt; validity is the entry's own slot.

    The provider gives no model issue time. ``observed_at`` is the response
    calculation time and is used only when commissioning accepted that
    limitation. No configured duration participates.
    """
    from app.control.adaptive_output_policy import ForecastObservation
    if accepted is not True or not isinstance(evidence, Mapping):
        return None
    response = _utc(evidence.get("response_calculated_at"))
    start, end = _utc(evidence.get("slot_start")), _utc(evidence.get("next_slot_start"))
    if response is None or start is None or end is None:
        return None
    if (end - start).total_seconds() != 3600 or not (start <= response < end):
        return None
    current = _utc(now) or datetime.now(timezone.utc)
    if response > current or end <= current:
        return None  # future response or expired slot: no forecast, never a STALE one
    pop = _number(evidence.get("precipitation_probability"))
    try:
        return ForecastObservation(
            observed_at=response, valid_at=end,
            clouds_pct=_number(evidence.get("clouds_pct")),
            rain_mm=_number(evidence.get("rain_mm")),
            precipitation_probability_pct=pop * 100.0 if pop is not None else None,
        )
    except (TypeError, ValueError):
        return None


def build_pv_context(commissioning: CoordinationCommissioning) -> Any:
    from app.control.grid_output_interlock import PvContext
    if commissioning.limits is None:
        return PvContext()
    return PvContext(curtailment=commissioning.curtailment, external_controller=commissioning.external_controller,
                     timezone_verified=commissioning.timezone_verified)


# ── Authorizations ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class BoundedTrialAuthorization:
    """Distinct from SbuReturnAuthorization; never grants verified reserve."""

    enabled: bool = False
    device_identity_digest: str | None = None
    commissioning_record_digest: str | None = None
    limits_source: str | None = None

    @property
    def ready(self) -> bool:
        return (self.enabled is True and isinstance(self.device_identity_digest, str)
                and bool(self.device_identity_digest)
                and isinstance(self.commissioning_record_digest, str) and bool(self.commissioning_record_digest)
                and self.limits_source in LIMIT_SOURCES)


@dataclass(frozen=True)
class ProtectiveUtilityAuthorization:
    """Separate from the trial authorization; trial expiry never revokes it."""

    enabled: bool = False
    utility_authorization_ready: bool = False
    device_identity_digest: str | None = None
    commissioning_record_digest: str | None = None

    @property
    def ready(self) -> bool:
        return (self.enabled is True and self.utility_authorization_ready is True
                and isinstance(self.device_identity_digest, str) and bool(self.device_identity_digest)
                and isinstance(self.commissioning_record_digest, str) and bool(self.commissioning_record_digest))


# ── Advisory assessment, clearance and sag evaluation (pure) ─────────────────


class TrialAssessmentResult(str, Enum):
    BOUNDED_TRIAL_CANDIDATE = "BOUNDED_TRIAL_CANDIDATE"
    NOT_ELIGIBLE = "NOT_ELIGIBLE"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class LoopObservation:
    """One observation, with readbacks from RuntimeUtilityHold.tick."""

    now: datetime
    received_at: datetime | None
    measured_at: datetime | None  # verified measurement time only
    battery_voltage: float | None
    discharge_current_a: float | None
    load_w: float | None
    pv_w: float | None
    working_mode: str | None
    charger: ChargerObservation
    output: SettingObservation
    policy_state: str | None = None
    desired_charger_mode: str | None = None
    emergency_active: bool = False
    manual_override: bool = False
    fingerprint: str | None = None
    external_changes: tuple[str, ...] = ()   # from persisted state observations
    grid_available: bool | None = None        # fresh AC-input evidence; None = unknown


@dataclass(frozen=True)
class BoundedTrialAssessment:
    result: TrialAssessmentResult
    reasons: tuple[str, ...]
    evaluated_at: datetime
    expires_at: datetime | None
    evidence_digest: str
    reserve_verified: bool = False  # never True: this is not reserve evidence

    def __post_init__(self) -> None:
        if self.reserve_verified is not False:
            raise ValueError("a bounded-trial assessment never verifies reserve")


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(float(value)):
        return None
    return float(value)


@dataclass(frozen=True)
class QualificationSample:
    """One verified-time observation taken while Solar only and Utility were read back."""

    measured_at: datetime
    voltage: float | None
    load_w: float | None
    pv_w: float | None
    discharge_a: float | None
    line_mode: bool


def sample_from_observation(obs: LoopObservation) -> QualificationSample | None:
    measured = _utc(obs.measured_at)
    if measured is None:
        return None
    return QualificationSample(measured, _number(obs.battery_voltage), _number(obs.load_w), _number(obs.pv_w),
                               _number(obs.discharge_current_a),
                               (obs.working_mode or "").strip().lower() in ("line mode", "line"))


def _sample_problems(sample: QualificationSample, limits: CoordinationLimits) -> list[str]:
    if sample.voltage is None or sample.load_w is None or sample.pv_w is None:
        return ["TRIAL_EVIDENCE_INCOMPLETE"]
    problems = []
    if not sample.line_mode:
        problems.append("NOT_IN_LINE_MODE")
    if sample.voltage < limits.trial_min_start_voltage_v:
        problems.append("VOLTAGE_BELOW_TRIAL_START")
    if sample.load_w > limits.trial_max_load_w:
        problems.append("LOAD_ABOVE_TRIAL_LIMIT")
    if sample.pv_w < limits.trial_min_pv_w:
        problems.append("PV_BELOW_TRIAL_MINIMUM")
    if sample.pv_w < sample.load_w + limits.trial_min_pv_margin_w:
        problems.append("PV_DOES_NOT_COVER_LOAD_MARGIN")
    if sample.discharge_a is not None and sample.discharge_a > limits.max_discharge_current_a:
        problems.append("DISCHARGE_CURRENT_ABOVE_LIMIT")
    return problems


def _qualified_span(samples: list[QualificationSample], limits: CoordinationLimits) -> tuple[float, bool]:
    """Span of the samples and whether voltage stayed rising or stable."""
    if len(samples) < 2:
        return 0.0, True
    peak, stable = samples[0].voltage, True
    for sample in samples[1:]:
        if sample.voltage < peak - limits.voltage_trend_tolerance_v:
            stable = False
        peak = max(peak, sample.voltage)
    return (samples[-1].measured_at - samples[0].measured_at).total_seconds(), stable


def qualify_bounded_trial(samples: tuple[QualificationSample, ...], limits: CoordinationLimits,
                          now: datetime) -> BoundedTrialAssessment:
    """Advisory bounded-trial qualification from at most 30 minutes of measurements.

    STANDARD: every sample in a contiguous run spanning the commissioned
    qualification window meets the start voltage, PV, load and current limits
    with rising or stable voltage. ACCELERATED: the same checks over a shorter
    commissioned span while every sample is at or above the accelerated voltage.
    Not reserve evidence; Task 0076 vetoes are applied separately in clearance.
    """
    current = _utc(now) or datetime.now(timezone.utc)
    ordered = sorted(samples, key=lambda item: item.measured_at)
    material = json.dumps([[_iso(item.measured_at), item.voltage, item.load_w, item.pv_w] for item in ordered[-40:]],
                          default=str)
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()

    def result(kind: TrialAssessmentResult, reasons: list[str]) -> BoundedTrialAssessment:
        candidate = kind is TrialAssessmentResult.BOUNDED_TRIAL_CANDIDATE
        return BoundedTrialAssessment(kind, tuple(reasons), current,
                                      current + timedelta(seconds=limits.assessment_validity_seconds)
                                      if candidate else None, digest)

    if not ordered or not _fresh(ordered[-1].measured_at, current, limits.telemetry_max_age_seconds):
        return result(TrialAssessmentResult.UNKNOWN, ["MEASUREMENT_TIME_UNVERIFIED_OR_STALE"])
    latest_problems = _sample_problems(ordered[-1], limits)
    if latest_problems:
        kind = (TrialAssessmentResult.UNKNOWN if latest_problems == ["TRIAL_EVIDENCE_INCOMPLETE"]
                else TrialAssessmentResult.NOT_ELIGIBLE)
        return result(kind, latest_problems)
    # Longest contiguous, individually acceptable run ending at the latest sample.
    run = [ordered[-1]]
    for sample in reversed(ordered[:-1]):
        gap = (run[0].measured_at - sample.measured_at).total_seconds()
        if gap <= 0 or gap > limits.telemetry_max_age_seconds or _sample_problems(sample, limits):
            break
        run.insert(0, sample)
    # Keep only the window ending at the latest sample, anchored on the last
    # sample at or before its start; older evidence is never needed.
    cutoff = run[-1].measured_at - timedelta(seconds=limits.qualification_window_seconds)
    anchors = [index for index, sample in enumerate(run) if sample.measured_at <= cutoff]
    if anchors:
        run = run[anchors[-1]:]
    span, stable = _qualified_span(run, limits)
    if not stable:
        return result(TrialAssessmentResult.NOT_ELIGIBLE, ["VOLTAGE_DECLINING_DURING_QUALIFICATION"])
    if span >= limits.qualification_window_seconds - 1e-6:
        return result(TrialAssessmentResult.BOUNDED_TRIAL_CANDIDATE,
                      ["QUALIFIED_STANDARD_WINDOW", "ADVISORY_CANDIDATE_NOT_RESERVE"])
    accelerated = []
    for sample in reversed(run):
        if sample.voltage < limits.trial_accelerated_voltage_v:
            break
        accelerated.insert(0, sample)
    accel_span, accel_stable = _qualified_span(accelerated, limits)
    if len(accelerated) >= 2 and accel_stable and accel_span >= limits.accelerated_min_seconds:
        return result(TrialAssessmentResult.BOUNDED_TRIAL_CANDIDATE,
                      ["QUALIFIED_ACCELERATED_HIGH_VOLTAGE", "ADVISORY_CANDIDATE_NOT_RESERVE"])
    return result(TrialAssessmentResult.NOT_ELIGIBLE, ["QUALIFYING_%dS_OF_%dS" % (
        int(span), int(limits.qualification_window_seconds))])


TOLERATED_CLEARANCE_REASONS_V1 = frozenset({
    InterlockReason.SHADOW_ONLY_NO_COMMAND, InterlockReason.OBSERVED_MODE_NOT_COMMAND,
    InterlockReason.SOLAR_RETURN_CANDIDATE, InterlockReason.RESERVE_EVIDENCE_MISSING,
    InterlockReason.POST_RECOVERY_RESERVE_UNPROVEN,
})
BLOCKING_CLEARANCE_REASONS_V1 = frozenset(InterlockReason) - TOLERATED_CLEARANCE_REASONS_V1
# BASE_POLICY_NOT_SATISFIED stays a blocking reason. The bounded-trial path
# alone excuses it, and only when every base-policy reason is one of these
# history-length reasons, because its own short qualification replaces them.
# Every other base reason (battery guard, current safety, sag, load, telemetry,
# forecast, cooldown, churn ...) still denies.
from app.control.adaptive_output_policy import OutputPolicyReason as _BaseReason  # noqa: E402

TRIAL_HISTORY_ONLY_BASE_REASONS_V1 = frozenset({
    _BaseReason.SHADOW_ONLY, _BaseReason.PRODUCTIVE_SOLAR, _BaseReason.SUNRISE_OPPORTUNITY,
    _BaseReason.INSUFFICIENT_HISTORY, _BaseReason.MODE_HISTORY_UNCERTAIN,
})
_HISTORY_LENGTH_REASONS = frozenset({_BaseReason.INSUFFICIENT_HISTORY, _BaseReason.MODE_HISTORY_UNCERTAIN})


@dataclass(frozen=True)
class BatteryRiskProof:
    """Positive evidence that UNKNOWN_BATTERY_RISK has no cause but history length.

    adaptive_output_policy._assess_battery also returns UNKNOWN for: unknown
    mode, measurement issues or non-fresh data (each raises its own blocking
    base reason); unverified current safety (UNKNOWN_BATTERY_CURRENT_SAFETY,
    blocking); an unconfigured max_battery_voltage_v; and a line dwell shorter
    than min_mains_dwell_seconds. The last two carry no reason of their own,
    so they must be excluded positively here.
    """

    max_battery_voltage_configured: bool
    observed_line_dwell_seconds: float
    required_line_dwell_seconds: float

    @property
    def proven(self) -> bool:
        return (self.max_battery_voltage_configured is True
                and self.observed_line_dwell_seconds >= self.required_line_dwell_seconds > 0)


def base_policy_blocked_only_by_history(interlock: Any, proof: BatteryRiskProof | None = None) -> bool:
    base = frozenset(interlock.base_reason_codes)
    if not base & _HISTORY_LENGTH_REASONS:
        return False
    allowed = TRIAL_HISTORY_ONLY_BASE_REASONS_V1
    if _BaseReason.UNKNOWN_BATTERY_RISK in base:
        if proof is None or not proof.proven:
            return False
        allowed = allowed | {_BaseReason.UNKNOWN_BATTERY_RISK}
    return base <= allowed


def continuous_segment(history: tuple[Any, ...], latest: Any, max_gap_seconds: float) -> tuple[tuple[Any, ...], bool]:
    """History points in the continuous run ending at ``latest`` and whether a gap cut it."""
    points = sorted((item for item in history if _utc(getattr(item, "observed_at", None)) is not None),
                    key=lambda item: item.observed_at)
    segment: list[Any] = []
    previous = _utc(latest.observed_at)
    for item in reversed(points):
        if item.observed_at >= previous:
            continue
        if (previous - item.observed_at).total_seconds() > max_gap_seconds:
            return tuple(segment), True
        segment.insert(0, item)
        previous = item.observed_at
    return tuple(segment), False


def evaluate_segment_interlock(inputs: Any, evaluated_at: datetime) -> tuple[InterlockDecision | None, bool]:
    """Task 0076 recomputed on the current continuous segment only.

    A restart yields exactly this view (in-memory history starts after it).
    Evaluating the trial on the same segment after a DESS gap makes the gap
    and restart cases identical. The full-history decision is still checked.
    """
    from app.control.grid_output_interlock import evaluate_interlock
    telemetry = inputs.snapshot.telemetry
    if _utc(telemetry.observed_at) is None:
        return None, False
    segment, truncated = continuous_segment(inputs.recent_history, telemetry,
                                            inputs.baseline.output.max_telemetry_gap_seconds)
    if not truncated:
        return None, False
    return evaluate_interlock(inputs.snapshot, inputs.baseline, segment, inputs.durable_state,
                              evaluated_at=evaluated_at), True


# Reasons a full-history decision may add beyond the segment decision when a
# gap was cut: the gap's own staleness and the candidate/base-history reasons.
FULL_HISTORY_GAP_REASONS_V1 = frozenset({
    InterlockReason.STALE_TELEMETRY, InterlockReason.BASE_POLICY_NOT_SATISFIED,
    InterlockReason.SOLAR_RETURN_CANDIDATE,
})


@dataclass(frozen=True)
class BoundedTrialClearance:
    clear: bool
    reasons: tuple[str, ...]


def evaluate_bounded_trial_clearance(interlock: InterlockDecision | None, *, durable_source: StateSource | None,
                                     assessment: BoundedTrialAssessment | None,
                                     authorization: BoundedTrialAuthorization,
                                     commissioning_record_digest: str | None,
                                     persistence_available: bool, now: datetime,
                                     full_interlock: InterlockDecision | None = None,
                                     battery_risk_proof: BatteryRiskProof | None = None) -> BoundedTrialClearance:
    """Accepted G-2 contract: tolerate only the named reserve-evidence gap.

    ``full_interlock`` is supplied when ``interlock`` was recomputed on the
    continuous segment after a telemetry gap. Every veto in the full-history
    decision other than that gap's staleness still denies, as does any lockout.
    """
    reasons: list[str] = []
    if type(interlock) is not InterlockDecision:
        return BoundedTrialClearance(False, ("INTERLOCK_UNAVAILABLE",))
    if full_interlock is not None:
        if type(full_interlock) is not InterlockDecision:
            return BoundedTrialClearance(False, ("FULL_HISTORY_INTERLOCK_UNAVAILABLE",))
        extra = sorted(code.value for code in full_interlock.reason_codes
                       if code not in TOLERATED_CLEARANCE_REASONS_V1 | FULL_HISTORY_GAP_REASONS_V1)
        reasons.extend("FULL_HISTORY_" + code for code in extra)
        if full_interlock.lockout_expires_at is not None:
            reasons.append("FULL_HISTORY_LOCKOUT")
        # Every full-history base-policy reason is examined, not just the
        # top-level BASE_POLICY_NOT_SATISFIED. Only the gap's own staleness and
        # history-length reasons (plus a proven history-only battery risk) pass.
        full_allowed = TRIAL_HISTORY_ONLY_BASE_REASONS_V1 | {_BaseReason.STALE_TELEMETRY}
        if battery_risk_proof is not None and battery_risk_proof.proven:
            full_allowed = full_allowed | {_BaseReason.UNKNOWN_BATTERY_RISK}
        reasons.extend("FULL_HISTORY_BASE_" + code.value
                       for code in full_interlock.base_reason_codes if code not in full_allowed)
    if interlock.state is not InterlockState.SOLAR_RETURN_CANDIDATE:
        reasons.append("INTERLOCK_STATE_" + interlock.state.value)
    if interlock.decision is not InterlockAction.HOLD:
        reasons.append("INTERLOCK_ACTION_NOT_HOLD")
    if interlock.lockout_expires_at is not None or interlock.trial_phase is not TrialPhase.NONE:
        reasons.append("INTERLOCK_LOCKOUT_OR_TRIAL_PHASE")
    if durable_source is not StateSource.PERSISTED:
        # Approved R5.1: only confirmed persisted state reaches runtime clearance.
        reasons.append("DURABLE_STATE_NOT_PERSISTED")
    codes = set(interlock.reason_codes)
    if InterlockReason.RESERVE_EVIDENCE_MISSING not in codes:
        reasons.append("RESERVE_GAP_NOT_NAMED")
    candidate = (type(assessment) is BoundedTrialAssessment
                 and assessment.result is TrialAssessmentResult.BOUNDED_TRIAL_CANDIDATE)
    excused = set()
    if (InterlockReason.BASE_POLICY_NOT_SATISFIED in codes and candidate
            and base_policy_blocked_only_by_history(interlock, battery_risk_proof)):
        excused.add(InterlockReason.BASE_POLICY_NOT_SATISFIED)
    blocked = sorted(code.value for code in codes if code not in TOLERATED_CLEARANCE_REASONS_V1 | excused)
    reasons.extend("BLOCKING_" + code for code in blocked)
    if InterlockReason.BASE_POLICY_NOT_SATISFIED in codes and not excused:
        reasons.extend("BASE_" + code.value for code in interlock.base_reason_codes
                       if code not in TRIAL_HISTORY_ONLY_BASE_REASONS_V1)
        if (_BaseReason.UNKNOWN_BATTERY_RISK in interlock.base_reason_codes
                and not (battery_risk_proof is not None and battery_risk_proof.proven)):
            reasons.append("BATTERY_RISK_NOT_PROVEN_HISTORY_ONLY")
    if (type(assessment) is not BoundedTrialAssessment
            or assessment.result is not TrialAssessmentResult.BOUNDED_TRIAL_CANDIDATE
            or assessment.expires_at is None or not (assessment.evaluated_at <= now < assessment.expires_at)):
        reasons.append("ASSESSMENT_NOT_CURRENT_CANDIDATE")
    if not authorization.ready:
        reasons.append("SBU_TRIAL_AUTHORIZATION_DISABLED")
    elif authorization.commissioning_record_digest != commissioning_record_digest:
        reasons.append("COMMISSIONING_DIGEST_MISMATCH")
    if persistence_available is not True:
        reasons.append("EVENT_PERSISTENCE_UNAVAILABLE")
    return BoundedTrialClearance(not reasons, tuple(reasons) or ("CLEAR_RESERVE_GAP_ACCEPTED_FOR_BOUNDED_TRIAL",))


@dataclass(frozen=True)
class SagAssessment:
    trigger: str | None
    violation_since: datetime | None
    reasons: tuple[str, ...]


def evaluate_battery_sag(obs: LoopObservation, limits: CoordinationLimits,
                         violation_since: datetime | None) -> SagAssessment:
    """Evaluate sag only from a fresh measured sample, never a cached receipt."""
    now = _utc(obs.now)
    if now is None or not _fresh(obs.received_at, now, limits.telemetry_max_age_seconds):
        return SagAssessment(None, violation_since, ("TELEMETRY_OBSERVATION_UNKNOWN",))
    measured = _utc(obs.measured_at)
    if measured is None or not _fresh(measured, now, limits.telemetry_max_age_seconds):
        return SagAssessment(None, violation_since, ("TELEMETRY_OBSERVATION_UNKNOWN",))
    voltage = _number(obs.battery_voltage)
    load = _number(obs.load_w)
    if voltage is None or load is None:
        return SagAssessment(None, violation_since, ("TELEMETRY_OBSERVATION_INCOMPLETE",))
    if voltage <= limits.severe_sag_voltage_v:
        return SagAssessment("SEVERE_SAG", violation_since or now, ("SEVERE_SAG_FIRST_SAMPLE",))
    discharge = _number(obs.discharge_current_a)
    violated = voltage < limits.protective_voltage_v or (
        discharge is not None and discharge > limits.max_discharge_current_a)
    if violated:
        since = violation_since or now
        if (now - since).total_seconds() >= limits.protective_persistence_seconds:
            return SagAssessment("PROTECTIVE_LIMIT_PERSISTED", since, ("PROTECTIVE_LIMIT_PERSISTED",))
        return SagAssessment(None, since, ("PROTECTIVE_LIMIT_VIOLATION_PENDING",))
    if violation_since is not None and voltage < limits.protective_voltage_v + limits.protective_hysteresis_v:
        return SagAssessment(None, violation_since, ("WITHIN_HYSTERESIS_BAND",))
    return SagAssessment(None, None, ("BATTERY_WITHIN_LIMITS",))


# ── Typed executors (single audited write, readback, no retry) ───────────────


def _charger_mode(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = "_".join(value.strip().lower().split())
    return {"solar_only": SOLAR_ONLY, "only_solar": SOLAR_ONLY, "solar_and_mains": SOLAR_AND_MAINS,
            "solar_and_utility": SOLAR_AND_MAINS}.get(normalized, normalized)


async def _audited_priority_write(journal: Any, transport: Any, clock: Callable[[], datetime], limit: float, *,
                                  command_id: str, expected_before: str, target: str,
                                  writer: Callable[[str], Awaitable[None]],
                                  prewrite_check: Callable[[], Any] | None = None) -> UtilityHoldResult:
    """One audited output-priority write.

    Once the intent is recorded the command may have executed. Any later failure
    (write, readback, audit append or journal finalization) is therefore
    UNKNOWN, never REFUSED. The intent stays unresolved and blocks any retry or
    opposing command until an operator reconciles it.
    ``prewrite_check`` runs under the execution lock, after the race readback,
    and refuses on any returned reason.
    """
    acquired = intent_recorded = False
    current: str | None = None
    try:
        catalogue_read = await transport.read_catalogue()
        now = _utc(clock())
        if now is None or not _catalogue_is_exact(catalogue_read.catalogue) or not _fresh(
                catalogue_read.received_at, now, limit):
            return UtilityHoldResult("REFUSED", "CATALOGUE_MAPPING_UNVERIFIED", command_id)
        target_key = validate_catalogue_value(OutputField.PRIORITY, target, catalogue_read.catalogue,
                                              installation_voltage_class=24)
        before = await transport.read_setting()
        current = parse_reported(OutputField.PRIORITY, before.value)
        charger = await transport.read_charger_setting()
        checked = _utc(clock())
        if (checked is None or not _fresh(before.received_at, checked, limit)
                or not _fresh(charger.received_at, checked, limit)):
            return UtilityHoldResult("REFUSED", "PREWRITE_READBACK_STALE", command_id, current)
        if _charger_mode(charger.value) != SOLAR_ONLY:
            return UtilityHoldResult("REFUSED", "CHARGER_NOT_VERIFIED_SOLAR_ONLY", command_id, current)
        if current == target:
            return UtilityHoldResult("NOOP", "ALREADY_" + target.upper(), command_id, current)
        if current != expected_before:
            return UtilityHoldResult("REFUSED", "PREWRITE_OUTPUT_NOT_" + expected_before.upper(), command_id, current)
        if not await journal.acquire():
            return UtilityHoldResult("REFUSED", "LOCK_UNAVAILABLE", command_id, current)
        acquired = True
        await journal.available()
        if await journal.find_by_command_key(command_id) is not None or await journal.unresolved():
            return UtilityHoldResult("REFUSED", "IDEMPOTENCY_OR_UNRESOLVED_INTENT", command_id, current)
        race = await transport.read_setting()
        race_charger = await transport.read_charger_setting()
        race_at = _utc(clock())
        if (race_at is None or parse_reported(OutputField.PRIORITY, race.value) != current
                or _charger_mode(race_charger.value) != SOLAR_ONLY
                or not _fresh(race.received_at, race_at, limit)
                or not _fresh(race_charger.received_at, race_at, limit)):
            return UtilityHoldResult("REFUSED", "PREWRITE_RACE", command_id, current)
        if prewrite_check is not None:
            refusal = prewrite_check()
            if asyncio.iscoroutine(refusal):
                refusal = await refusal          # may read the store under the held lock
            if refusal:
                return UtilityHoldResult("REFUSED", "WRITE_TIME_" + refusal, command_id, current)
        await journal.intent(command_id, OutputField.PRIORITY.value, current, target, command_id)
        intent_recorded = True
        try:
            await journal.record_observation(command_id + "-attempt", command_id, "WRITE_ATTEMPT", target_key)
        except Exception:
            # The intent is durable and nothing was sent yet; stay unresolved.
            return UtilityHoldResult("UNKNOWN", "AUDIT_APPEND_FAILED_BEFORE_WRITE", command_id, current)
        try:
            await writer(target_key)
            after = await transport.read_setting()
            value = parse_reported(OutputField.PRIORITY, after.value)
        except asyncio.CancelledError:
            raise
        except BaseException:
            try:
                await asyncio.shield(journal.record_observation(command_id + "-unknown", command_id,
                                                                "POST_WRITE_READBACK", "UNKNOWN"))
            except BaseException:
                pass
            return UtilityHoldResult("UNKNOWN", "WRITE_OUTCOME_UNCERTAIN", command_id, current,
                                     hardware_write_attempted=True)
        fresh = _fresh(after.received_at, _utc(clock()) or now, limit)
        status = "VERIFIED" if fresh and value == target else "MISMATCH" if fresh else "UNKNOWN"
        try:
            await journal.record_observation(command_id + "-readback", command_id, "POST_WRITE_READBACK",
                                             value if fresh else "STALE")
            await journal.finish(command_id, status)
        except asyncio.CancelledError:
            raise
        except Exception:
            # The device may have changed, but the audit did not close: uncertain.
            return UtilityHoldResult("UNKNOWN", "JOURNAL_FINALIZATION_FAILED", command_id, value,
                                     hardware_write_attempted=True)
        if status == "VERIFIED":
            return UtilityHoldResult("VERIFIED", "REPORTED_SETTING_ONLY", command_id, value,
                                     hardware_write_attempted=True)
        return UtilityHoldResult(status, "POST_WRITE_READBACK_MISMATCH", command_id, value,
                                 hardware_write_attempted=True)
    except asyncio.CancelledError:
        raise
    except Exception:
        if intent_recorded:
            return UtilityHoldResult("UNKNOWN", "WRITE_OR_AUDIT_UNCERTAIN", command_id, current,
                                     hardware_write_attempted=True)
        return UtilityHoldResult("REFUSED", "EXECUTION_PRECONDITION_FAILED", command_id)
    finally:
        if acquired:
            try:
                await journal.release()
            except Exception:
                pass


class BoundedTrialSbuExecutor:
    """One audited Utility → SBU write for a cleared bounded trial."""

    def __init__(self, journal: Any, transport: Any, authorization: BoundedTrialAuthorization,
                 *, clock: Callable[[], datetime], freshness_limit_seconds: float):
        self.journal, self.transport, self.authorization = journal, transport, authorization
        self.clock, self.limit = clock, freshness_limit_seconds

    def command_id(self, session_id: str, attempt: int) -> str:
        return hashlib.sha256("|".join((
            "bounded-trial-sbu/v1", self.authorization.device_identity_digest or "", session_id,
            str(attempt))).encode()).hexdigest()

    async def start_trial(self, *, clearance: BoundedTrialClearance, session_id: str, attempt: int,
                          prewrite_check: Callable[[], str | None] | None = None) -> UtilityHoldResult:
        if self.authorization.ready is not True:
            return UtilityHoldResult("REFUSED", "SBU_TRIAL_AUTHORIZATION_DISABLED")
        if type(clearance) is not BoundedTrialClearance or clearance.clear is not True:
            return UtilityHoldResult("REFUSED", "BOUNDED_TRIAL_NOT_CLEARED")
        command_id = self.command_id(session_id, attempt)
        return await _audited_priority_write(
            self.journal, self.transport, self.clock, self.limit, command_id=command_id,
            expected_before=UTILITY, target=SBU, writer=lambda _key: self.transport.write_sbu_priority(),
            prewrite_check=prewrite_check)


class ProtectiveUtilityExecutor:
    """Solar-only-preserving SBU → Utility write. Never calls the charger writer."""

    def __init__(self, journal: Any, transport: Any, authorization: ProtectiveUtilityAuthorization,
                 *, clock: Callable[[], datetime], freshness_limit_seconds: float):
        self.journal, self.transport, self.authorization = journal, transport, authorization
        self.clock, self.limit = clock, freshness_limit_seconds

    async def fallback(self, *, trigger: str, event_id: str,
                       prewrite_check: Callable[[], str | None] | None = None) -> UtilityHoldResult:
        if self.authorization.ready is not True:
            return UtilityHoldResult("REFUSED", "PROTECTIVE_UTILITY_AUTHORIZATION_DISABLED")
        command_id = hashlib.sha256("|".join((
            "protective-utility/v1", self.authorization.device_identity_digest, event_id, trigger)).encode()).hexdigest()
        return await _audited_priority_write(
            self.journal, self.transport, self.clock, self.limit, command_id=command_id,
            expected_before=SBU, target=UTILITY, writer=self.transport.write_output_priority,
            prewrite_check=prewrite_check)


# ── Durable loop state (append-only runtime events) ──────────────────────────


class LoopPhase(str, Enum):
    UNCOMMISSIONED = "UNCOMMISSIONED"
    MANUAL_OVERRIDE = "MANUAL_OVERRIDE"
    EMERGENCY = "EMERGENCY"
    FAULT_HOLD = "FAULT_HOLD"
    UNKNOWN_PENDING = "UNKNOWN_PENDING"
    GRID_CHARGING_UTILITY = "GRID_CHARGING_UTILITY"
    SOLAR_ONLY_SETTLING = "SOLAR_ONLY_SETTLING"
    SBU_RETURN_BLOCKED = "SBU_RETURN_BLOCKED"
    SBU_ACTIVE = "SBU_ACTIVE"
    TRIAL_SETTING_CONFIRMED = "TRIAL_SETTING_CONFIRMED"
    TRIAL_MEASUREMENT_UNKNOWN = "TRIAL_MEASUREMENT_UNKNOWN"
    EXTERNAL_SBU_OBSERVED = "EXTERNAL_SBU_OBSERVED"
    FALLBACK_PENDING = "FALLBACK_PENDING"
    TRIAL_WRITE_PENDING = "TRIAL_WRITE_PENDING"
    TRIAL_UNCONFIRMED = "TRIAL_UNCONFIRMED"
    LOCKOUT = "LOCKOUT"


@dataclass(frozen=True)
class LoopDurableState:
    phase: str = LoopPhase.FAULT_HOLD.value
    recovery_in_progress: bool | None = None
    recovery_ended_at: datetime | None = None
    lockout_until: datetime | None = None
    last_lockout_until: datetime | None = None
    failure_count: int = 0
    trial_started_at: datetime | None = None
    trial_attempt: int = 0
    budget_day: str | None = None
    budget_used: int = 0
    transition_reason: str = "INITIALIZED"
    updated_at: datetime | None = None
    # Protective-violation start, persisted so a restart never resets the timer.
    violation_since: datetime | None = None
    # Bounded-trial identity: set before the SBU write and cleared only on a
    # verified exit. A recovered SBU readback stays bounded by this deadline.
    trial_command_id: str | None = None
    trial_deadline: datetime | None = None
    trial_setting_confirmed: bool = False
    trial_last_measurement_at: datetime | None = None
    trial_invert_observed: bool = False

    def to_payload(self) -> dict[str, Any]:
        data = asdict(self)
        for key, value in list(data.items()):
            if isinstance(value, datetime):
                data[key] = value.isoformat()
        data["schema_version"] = STATE_SCHEMA_VERSION
        return data

    @classmethod
    def from_payload(cls, payload: object) -> "LoopDurableState | None":
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                return None
        if not isinstance(payload, dict) or payload.get("schema_version") != STATE_SCHEMA_VERSION:
            return None
        try:
            phase = LoopPhase(payload["phase"]).value
            values = {name: payload.get(name) for name in cls.__dataclass_fields__}
            values["trial_setting_confirmed"] = payload.get("trial_setting_confirmed", False)
            values["trial_invert_observed"] = payload.get("trial_invert_observed", False)
            for name in ("recovery_ended_at", "lockout_until", "last_lockout_until", "trial_started_at", "updated_at",
                         "violation_since", "trial_deadline", "trial_last_measurement_at"):
                raw = values.get(name)
                values[name] = _parse_iso(raw) if raw is not None else None
                if raw is not None and values[name] is None:
                    return None
            if values["recovery_in_progress"] not in (True, False, None):
                return None
            if type(values["trial_setting_confirmed"]) is not bool or type(values["trial_invert_observed"]) is not bool:
                return None
            for name in ("failure_count", "trial_attempt", "budget_used"):
                if type(values[name]) is not int or values[name] < 0:
                    return None
            values["phase"] = phase
            return cls(**values)
        except (KeyError, ValueError, TypeError):
            return None


@dataclass(frozen=True)
class CyclePreparation:
    durable_state: DurableInterlockState
    persistence_available: bool
    loop_state: LoopDurableState | None
    reason: str


@dataclass(frozen=True)
class LoopStatus:
    phase: str
    desired_output_priority: str | None
    transition_reason: str
    reasons: tuple[str, ...]
    lockout_until: datetime | None
    command: UtilityHoldResult | None = None
    assessment: BoundedTrialAssessment | None = None
    clearance: BoundedTrialClearance | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class InverterCoordinationLoop:
    """Connects readbacks, evaluators and typed executors once per observation."""

    def __init__(self, *, journal: Any, transport: Any, device_identity_digest: str | None,
                 commissioning: CoordinationCommissioning,
                 trial_authorization: BoundedTrialAuthorization,
                 protective_authorization: ProtectiveUtilityAuthorization,
                 clock: Callable[[], datetime] | None = None,
                 grid_charge_utility_executor: Any | None = None):
        self.journal, self.transport = journal, transport
        self.device_digest = device_identity_digest
        self.commissioning = commissioning
        self.limits = commissioning.limits
        self.trial_authorization = trial_authorization
        self.protective_authorization = protective_authorization
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        limit = self.limits.readback_max_age_seconds if self.limits else 180.0
        self.trial_executor = BoundedTrialSbuExecutor(journal, transport, trial_authorization,
                                                      clock=self.clock, freshness_limit_seconds=limit)
        self.protective_executor = ProtectiveUtilityExecutor(journal, transport, protective_authorization,
                                                             clock=self.clock, freshness_limit_seconds=limit)
        self._process_started_at = _utc(self.clock())
        self._last_received_at: datetime | None = None
        self._interlock_inputs: Any | None = None
        self._unpersisted: LoopDurableState | None = None   # newest state not yet durable
        self._alerted: set[tuple[str, str | None]] = set()
        self._line_since: datetime | None = None             # observed continuous Line dwell
        self._last_line_at: datetime | None = None
        self.manual_override_provider: Callable[[], bool] | None = None
        self._restart_applied = False
        self._state: LoopDurableState | None = None
        self._solar_only_since: datetime | None = None
        # In-memory qualification samples (<= 30 min). A restart simply
        # requalifies; nothing here relies on the base policy's long history.
        self._qualification: list[QualificationSample] = []
        self._violation_since: datetime | None = None
        self._persistence_available = False
        self.last_status: LoopStatus | None = None
        # The existing audited UtilityHoldCoordinator (Solar + mains, SBU -> Utility).
        self.grid_charge_utility_executor = grid_charge_utility_executor
        # Persisted inverter state observations (attached by the runtime wiring).
        self.state_observer: Any | None = None

    async def _observe_write(self, kind: str, obs: LoopObservation, *, expected: str | None = None,
                             command_id: str | None = None) -> Any | None:
        """Fresh, persisted readback immediately around an output write."""
        observer = self.state_observer
        if observer is None:
            return None
        if expected is not None:
            observer.expect("output", expected)
        snapshot = SimpleNamespace(working_state=obs.working_mode, battery_voltage=obs.battery_voltage,
                                   battery_charging_current=None, battery_discharging_current=obs.discharge_current_a,
                                   pv_total_power=obs.pv_w, output_power=obs.load_w)
        try:
            return await observer.capture(kind, data=snapshot, command_id=command_id, measured_at=obs.measured_at)
        except asyncio.CancelledError:
            raise
        except Exception:
            return None

    async def _alert_once(self, reason: str, command_id: str | None) -> None:
        key = (reason, command_id)
        if key in self._alerted:
            return
        self._alerted.add(key)
        await self._append_confirmed("OPERATOR_ALERT", {"reason": reason, "command_id": command_id,
                                                        "at": (_utc(self.clock()) or datetime.now(timezone.utc)).isoformat()})

    async def _trial_reconciled(self, command_id: str | None) -> bool:
        if not command_id:
            return False
        try:
            raw = await self._store(lambda: self.journal.load_latest_runtime_event(self.device_digest, "TRIAL_RECONCILED"))
        except asyncio.CancelledError:
            raise
        except Exception:
            return False
        try:
            return bool(raw) and json.loads(raw).get("command_id") == command_id
        except ValueError:
            return False

    async def _override_under_lock(self) -> bool:
        """Re-read the durable operator override while the execution lock is held."""
        from app.control.inverter_state_observations import load_operator_override
        if await load_operator_override(self.journal, self.device_digest):
            return True
        provider = self.manual_override_provider
        try:
            return provider is not None and provider() is True
        except Exception:
            return True

    def _protective_path_refusal(self, obs: LoopObservation) -> str | None:
        """Protective Utility must be possible before and at the moment of any write."""
        if not (self.protective_authorization.ready and self.commissioning.protective_fallback_enabled):
            return "AUTHORIZATION_DISABLED"
        if obs.grid_available is not True:
            return "GRID_UNAVAILABLE_OR_UNKNOWN"
        return None

    def _track_line_dwell(self, obs: LoopObservation, now: datetime) -> None:
        """Observed continuous Line Mode; reset by any other mode, unknown mode, gap or restart."""
        received = _utc(obs.received_at)
        max_gap = (self._interlock_inputs.baseline.output.max_telemetry_gap_seconds
                   if self._interlock_inputs is not None else 900.0)
        line = (obs.working_mode or "").strip().lower() in ("line mode", "line")
        if received is None or not line or (self._last_line_at is not None
                                            and (received - self._last_line_at).total_seconds() > max_gap):
            self._line_since = None
        if received is not None and line:
            self._line_since = self._line_since or received
            self._last_line_at = received
        elif not line:
            self._last_line_at = None

    def _battery_risk_proof(self, now: datetime) -> BatteryRiskProof:
        baseline = self._interlock_inputs.baseline.output if self._interlock_inputs is not None else None
        dwell = (now - self._line_since).total_seconds() if self._line_since is not None else 0.0
        return BatteryRiskProof(
            max_battery_voltage_configured=bool(baseline is not None and baseline.max_battery_voltage_v is not None),
            observed_line_dwell_seconds=dwell,
            required_line_dwell_seconds=baseline.min_mains_dwell_seconds if baseline is not None else 0.0)

    def _reset_qualification(self) -> None:
        self._solar_only_since = None
        self._qualification = []

    def _record_qualification_sample(self, obs: LoopObservation, now: datetime) -> None:
        sample = sample_from_observation(obs)
        if sample is None or (self._qualification and sample.measured_at <= self._qualification[-1].measured_at):
            return  # unverified, duplicate or non-monotonic measurement time: not evidence
        keep_after = now - timedelta(seconds=self.limits.qualification_window_seconds
                                     + self.limits.telemetry_max_age_seconds)
        self._qualification = [item for item in self._qualification if item.measured_at >= keep_after] + [sample]

    async def _grid_charge_utility(self, obs: LoopObservation, now: datetime, other_write: bool) -> UtilityHoldResult | None:
        """Invariant 1: never leave SBU while the charger reads back Solar + mains."""
        if (other_write or obs.output.value != SBU or self.grid_charge_utility_executor is None
                or not obs.fingerprint):
            return None
        result = await self.grid_charge_utility_executor.hold(
            obs.charger, obs.output, evaluated_at=now, observation_fingerprint=obs.fingerprint,
            working_mode=obs.working_mode, manual_override=obs.manual_override)
        if getattr(result, "hardware_write_attempted", False):
            await self._observe_write("POST_WRITE", obs, expected=UTILITY, command_id=result.command_id)
        return result

    # -- durable store ------------------------------------------------------

    async def _store(self, operation: Callable[[], Awaitable[Any]]) -> Any:
        if not await self.journal.acquire():
            raise RuntimeError("journal lock unavailable")
        try:
            await self.journal.available()
            if await self.journal.runtime_events_status() != "VERIFIED":
                raise RuntimeError("runtime event store unavailable")
            return await operation()
        finally:
            await self.journal.release()

    async def _append_confirmed(self, kind: str, payload: dict[str, Any], session_id: str | None = None) -> bool:
        event_id = hashlib.sha256(json.dumps([kind, payload, self.device_digest], sort_keys=True,
                                             default=str).encode()).hexdigest()
        text = json.dumps(payload, sort_keys=True, separators=(",", ":"))

        async def op() -> bool:
            await self.journal.append_runtime_event(event_id, self.device_digest, kind, session_id, text)
            return await self.journal.confirm_runtime_event(event_id, self.device_digest, kind, text) is True
        try:
            return bool(await self._store(op))
        except asyncio.CancelledError:
            raise
        except Exception:
            return False

    async def _persist_state(self, state: LoopDurableState) -> bool:
        ok = await self._append_confirmed("LOOP_STATE", state.to_payload())
        # In memory the newest state is authoritative either way; an unsaved one
        # is latched and overrides the store until it has been persisted.
        self._state = state
        self._unpersisted = None if ok else state
        return ok

    async def prepare_cycle(self, *, charger: ChargerObservation, output: SettingObservation,
                            policy_status: object, fingerprint: str) -> CyclePreparation:
        """Read durable state and prove event-write capability for this cycle."""
        now = _utc(self.clock())
        if self.device_digest is None or now is None:
            self._persistence_available = False
            return CyclePreparation(DurableInterlockState(), False, None, "DEVICE_IDENTITY_UNAVAILABLE")
        if self._unpersisted is not None:
            # Never let an older stored state replace a newer unsaved one.
            if not await self._persist_state(replace(self._unpersisted, updated_at=now)):
                self._persistence_available = False
                return CyclePreparation(DurableInterlockState(), False, self._unpersisted,
                                        "UNPERSISTED_STATE_RETAINED")
        try:
            raw = await self._store(lambda: self.journal.load_latest_runtime_event(self.device_digest, "LOOP_STATE"))
        except asyncio.CancelledError:
            raise
        except Exception:
            self._persistence_available = False
            return CyclePreparation(DurableInterlockState(), False, self._state, "RUNTIME_EVENT_STORE_UNAVAILABLE")
        state = LoopDurableState.from_payload(raw) if raw is not None else None
        reason = "PERSISTED_LOOP_STATE"
        if raw is not None and state is None:
            self._persistence_available = False
            return CyclePreparation(DurableInterlockState(), False, None, "LOOP_STATE_INCOMPATIBLE")
        if state is None:
            state = self._genesis(now, charger, policy_status)
            reason = "GENESIS_CONSERVATIVE"
            if state is None:
                self._persistence_available = False
                return CyclePreparation(DurableInterlockState(), False, None, "GENESIS_EVIDENCE_UNAVAILABLE")
        elif not self._restart_applied and state.recovery_in_progress is False and self._process_started_at:
            # A restart may hide a recovery that happened while stopped: treat
            # recovery as having ended no earlier than this process start.
            if state.recovery_ended_at is None or state.recovery_ended_at < self._process_started_at:
                state = replace(state, recovery_ended_at=self._process_started_at,
                                transition_reason="RESTART_CONSERVATIVE_RECOVERY_END")
                reason = "RESTART_CONSERVATIVE_RECOVERY_END"
        if not self._restart_applied:
            self._violation_since = state.violation_since
        self._restart_applied = True
        self._state = state
        observed = {"fingerprint": fingerprint, "evaluated_at": now.isoformat(),
                    "output": output.value, "charger": charger.mode}
        self._persistence_available = await self._append_confirmed("COORDINATION_OBSERVED", observed)
        if self._persistence_available and reason != "PERSISTED_LOOP_STATE":
            self._persistence_available = await self._persist_state(state)
        lockout = state.lockout_until if state.lockout_until and state.lockout_until > now else None
        durable = DurableInterlockState(
            source=StateSource.PERSISTED if self._persistence_available else StateSource.UNAVAILABLE,
            recovery_in_progress=state.recovery_in_progress if self._persistence_available else None,
            recovery_ended_at=state.recovery_ended_at,
            lockout_expires_at=lockout,
            last_lockout_expires_at=state.last_lockout_until,
        )
        return CyclePreparation(durable, self._persistence_available, state,
                                reason if self._persistence_available else "EVENT_WRITE_UNCONFIRMED")

    def _genesis(self, now: datetime, charger: ChargerObservation, policy_status: object) -> LoopDurableState | None:
        limit = self.limits.readback_max_age_seconds if self.limits else 180.0
        if (charger.provenance is not ChargerProvenance.DEVICE_READBACK
                or not _fresh(charger.observed_at, now, limit)):
            return None
        if charger.mode == SOLAR_AND_MAINS:
            return LoopDurableState(phase=LoopPhase.GRID_CHARGING_UTILITY.value, recovery_in_progress=True,
                                    transition_reason="GENESIS_GRID_CHARGING", updated_at=now)
        if charger.mode == SOLAR_ONLY and isinstance(policy_status, dict) and policy_status.get("state") == "idle":
            # Conservative: an unseen earlier recovery is treated as just ended.
            return LoopDurableState(phase=LoopPhase.SOLAR_ONLY_SETTLING.value, recovery_in_progress=False,
                                    recovery_ended_at=now, transition_reason="GENESIS_CONSERVATIVE_RECOVERY_END",
                                    updated_at=now)
        return None

    # -- one cycle ----------------------------------------------------------

    async def step(self, obs: LoopObservation, *, interlock: InterlockDecision | None,
                   preparation: CyclePreparation, other_write_this_cycle: bool = False,
                   interlock_inputs: Any | None = None) -> LoopStatus:
        self._interlock_inputs = interlock_inputs
        status = await self._step(obs, interlock, preparation, other_write_this_cycle)
        self.last_status = status
        return status

    def _readbacks(self, obs: LoopObservation, now: datetime) -> tuple[bool, bool]:
        limit = self.limits.readback_max_age_seconds if self.limits else 180.0
        charger_ok = (obs.charger.provenance is ChargerProvenance.DEVICE_READBACK
                      and obs.charger.mode in (SOLAR_ONLY, SOLAR_AND_MAINS)
                      and _fresh(obs.charger.observed_at, now, limit))
        output_ok = (obs.output.value in (UTILITY, SBU, "Solar") and obs.output.readback_verified is True
                     and obs.output.catalogue_verified is True and _fresh(obs.output.observed_at, now, limit))
        return charger_ok, output_ok

    async def _transition(self, state: LoopDurableState, phase: LoopPhase, reason: str, now: datetime,
                          **changes: Any) -> tuple[LoopDurableState, bool]:
        new = replace(state, phase=phase.value, transition_reason=reason, updated_at=now, **changes)
        comparable = lambda s: replace(s, updated_at=None)  # noqa: E731
        if comparable(new) == comparable(state):
            self._state = new
            return new, True
        return new, await self._persist_state(new)

    def _track_recovery(self, state: LoopDurableState, interlock: InterlockDecision | None,
                        charger_ok: bool, obs: LoopObservation, now: datetime) -> LoopDurableState:
        # A telemetry gap hides whether grid charging happened, exactly like a
        # restart: treat recovery as ending no earlier than evidence resumed.
        received = _utc(obs.received_at)
        max_gap = (self._interlock_inputs.baseline.output.max_telemetry_gap_seconds
                   if self._interlock_inputs is not None else 900.0)
        if (received is not None and self._last_received_at is not None
                and (received - self._last_received_at).total_seconds() > max_gap
                and state.recovery_in_progress is False
                and (state.recovery_ended_at is None or state.recovery_ended_at < received)):
            state = replace(state, recovery_ended_at=received, transition_reason="TELEMETRY_GAP_CONSERVATIVE_RECOVERY_END")
            self._reset_qualification()
        if received is not None:
            self._last_received_at = received
        # Interlock-derived lockouts (churn, failed external runs) come from
        # in-memory history; persist them so a restart cannot erase them.
        if type(interlock) is InterlockDecision and interlock.lockout_expires_at is not None \
                and interlock.lockout_expires_at > now \
                and (state.lockout_until is None or interlock.lockout_expires_at > state.lockout_until):
            until = interlock.lockout_expires_at
            state = replace(state, lockout_until=until, transition_reason="INTERLOCK_LOCKOUT_PERSISTED",
                            last_lockout_until=max(until, state.last_lockout_until or until))
        if obs.output.value != SBU and state.violation_since is not None:
            state = replace(state, violation_since=None)
        if charger_ok and obs.charger.mode == SOLAR_AND_MAINS:
            return replace(state, recovery_in_progress=True)
        if type(interlock) is InterlockDecision:
            updated = interlock.updated_state
            if updated.recovery_in_progress is False and state.recovery_in_progress is True:
                return replace(state, recovery_in_progress=False,
                               recovery_ended_at=updated.recovery_ended_at or now)
        return state

    async def _step(self, obs: LoopObservation, interlock: InterlockDecision | None,
                    prep: CyclePreparation, other_write: bool) -> LoopStatus:
        now = _utc(obs.now) or _utc(self.clock())
        desired_charger = obs.desired_charger_mode
        if prep.loop_state is None or not prep.persistence_available:
            # Without a confirmed durable store no discretionary or protective
            # transition can be recorded first; hold and alert. A trial in
            # progress keeps its identity and deadline (in memory and latched).
            self._reset_qualification()
            reasons = ["DURABLE_STATE_UNAVAILABLE", prep.reason, "OPERATOR_ATTENTION_REQUIRED"]
            held = prep.loop_state or self._state
            if held is not None and held.trial_deadline is not None:
                reasons += ["TRIAL_IDENTITY_RETAINED", "PROTECTIVE_FALLBACK_UNAVAILABLE_DURABLE_STORE"]
            return LoopStatus(LoopPhase.FAULT_HOLD.value, None, "DURABLE_STATE_UNAVAILABLE", tuple(reasons),
                              held.lockout_until if held is not None else None,
                              extra={"desired_charger_mode": desired_charger})
        state = self._state or prep.loop_state
        charger_ok, output_ok = self._readbacks(obs, now)
        tracked = self._track_recovery(state, interlock, charger_ok, obs, now)
        if replace(tracked, updated_at=None) != replace(state, updated_at=None):
            # Recovery, gap, lockout and timer facts are durable before anything else.
            tracked = replace(tracked, updated_at=now)
            if not await self._persist_state(tracked):
                return LoopStatus(LoopPhase.FAULT_HOLD.value, None, "DURABLE_STATE_NOT_PERSISTED",
                                  ("DURABLE_STATE_NOT_PERSISTED", "OPERATOR_ATTENTION_REQUIRED"), tracked.lockout_until)
        state = tracked
        lockout_active = state.lockout_until is not None and state.lockout_until > now
        trial_active = state.trial_deadline is not None
        self._track_line_dwell(obs, now)

        if self.limits is None:
            state, _ = await self._transition(state, LoopPhase.UNCOMMISSIONED, "LIMITS_UNCOMMISSIONED", now)
            return LoopStatus(LoopPhase.UNCOMMISSIONED.value, None, "LIMITS_UNCOMMISSIONED",
                              ("LIMITS_UNCOMMISSIONED", "SBU_RETURN_DISABLED", "SAG_PROTECTION_UNCOMMISSIONED",
                               self.commissioning.reason),
                              state.lockout_until, extra={"desired_charger_mode": desired_charger})
        limits = self.limits

        # Any unresolved command intent (this process, another or before a
        # restart) freezes every loop write: no retry and no opposing command.
        try:
            unresolved = bool(await self._store(self.journal.unresolved))
        except asyncio.CancelledError:
            raise
        except Exception:
            unresolved = True
        if unresolved:
            if state.phase != LoopPhase.UNKNOWN_PENDING.value:
                state, _ = await self._transition(state, LoopPhase.UNKNOWN_PENDING,
                                                  "UNRESOLVED_COMMAND_INTENT", now)
            reasons = ["UNRESOLVED_COMMAND_REQUIRES_RECONCILIATION", "NO_RETRY_NO_OPPOSING_COMMAND"]
            if trial_active:
                reasons.append("TRIAL_IDENTITY_RETAINED")
            if output_ok and obs.output.value == SBU:
                sag = evaluate_battery_sag(obs, limits, self._violation_since)
                self._violation_since = sag.violation_since
                if sag.trigger is not None:
                    reasons += [sag.trigger, "PROTECTIVE_FALLBACK_BLOCKED_BY_UNRESOLVED_COMMAND",
                                "OPERATOR_ATTENTION_REQUIRED"]
            return LoopStatus(LoopPhase.UNKNOWN_PENDING.value, None, state.transition_reason,
                              tuple(reasons), state.lockout_until)
        if state.phase == LoopPhase.UNKNOWN_PENDING.value:
            state, _ = await self._transition(state, LoopPhase.LOCKOUT if lockout_active else LoopPhase.FAULT_HOLD,
                                              "RECONCILED_BY_OPERATOR", now)

        if obs.manual_override:
            self._reset_qualification()
            changes: dict[str, Any] = {}
            if trial_active:
                until = now + timedelta(seconds=limits.success_cooldown_seconds)
                changes = {"lockout_until": max(until, state.lockout_until or until),
                           "last_lockout_until": max(until, state.last_lockout_until or until),
                           "trial_started_at": None, "trial_deadline": None, "trial_command_id": None,
                           "trial_setting_confirmed": False, "trial_last_measurement_at": None,
                           "trial_invert_observed": False}
            state, _ = await self._transition(state, LoopPhase.MANUAL_OVERRIDE, "EXPLICIT_MANUAL_OVERRIDE", now, **changes)
            # The override is respected (no automatic write), but an unsafe
            # combination is never silent: evaluate it and demand attention.
            reasons = ["MANUAL_OVERRIDE", "AUTOMATIC_OUTPUT_WRITES_SUSPENDED"]
            if not (charger_ok and output_ok):
                reasons += ["READBACK_UNVERIFIED_UNDER_MANUAL_OVERRIDE", "OPERATOR_ATTENTION_REQUIRED"]
            elif obs.output.value == SBU:
                if obs.charger.mode == SOLAR_AND_MAINS:
                    reasons += ["GRID_CHARGING_WITH_SBU_UNDER_MANUAL_OVERRIDE", "OPERATOR_ATTENTION_REQUIRED"]
                sag = evaluate_battery_sag(obs, limits, self._violation_since)
                self._violation_since = sag.violation_since
                if sag.trigger is not None:
                    reasons += [sag.trigger, "PROTECTIVE_FALLBACK_BLOCKED_BY_MANUAL_OVERRIDE",
                                "OPERATOR_ATTENTION_REQUIRED"]
            return LoopStatus(LoopPhase.MANUAL_OVERRIDE.value, None, "EXPLICIT_MANUAL_OVERRIDE",
                              tuple(dict.fromkeys(reasons)), state.lockout_until)

        if obs.emergency_active or obs.policy_state == "emergency_recovery":
            self._reset_qualification()
            state, _ = await self._transition(state, LoopPhase.EMERGENCY, "EMERGENCY_CHARGING_PRECEDENCE", now)
            command = None
            if charger_ok and output_ok and obs.charger.mode == SOLAR_AND_MAINS:
                # Charging is never delayed; the output follows to Utility afterwards.
                command = await self._grid_charge_utility(obs, now, other_write)
            return LoopStatus(LoopPhase.EMERGENCY.value, UTILITY, "EMERGENCY_CHARGING_PRECEDENCE",
                              ("EMERGENCY_RECOVERY_PRECEDENCE", "SBU_RETURN_BLOCKED"), state.lockout_until,
                              command=command, extra={"desired_charger_mode": desired_charger})

        if not charger_ok or not output_ok:
            self._reset_qualification()
            reasons = ["CHARGER_READBACK_UNVERIFIED"] if not charger_ok else []
            if not output_ok:
                reasons.append("OUTPUT_READBACK_UNVERIFIED")
            if trial_active or obs.output.value == SBU:
                reasons += ["PROTECTIVE_PRECONDITION_UNAVAILABLE", "OPERATOR_ATTENTION_REQUIRED"]
            if trial_active:
                # Fault is reported on top of the trial; identity and deadline stay.
                reasons.append("TRIAL_IDENTITY_RETAINED")
                if state.trial_deadline <= now:
                    reasons.append("TRIAL_DEADLINE_PASSED_EXIT_PENDING_READBACK")
            else:
                state, _ = await self._transition(state, LoopPhase.FAULT_HOLD, reasons[0], now)
            return LoopStatus(LoopPhase.FAULT_HOLD.value, None, reasons[0], tuple(reasons), state.lockout_until,
                              extra={"desired_charger_mode": desired_charger})

        if obs.external_changes:
            # Phone-app or other external change: no discretionary SBU until a
            # durable cooldown passes. Protection and grid-charge rules still apply.
            until = now + timedelta(seconds=limits.success_cooldown_seconds)
            reason = "EXTERNAL_CHANGE_DETECTED_" + "_".join(sorted(obs.external_changes)).upper()
            state, _ = await self._transition(
                state, LoopPhase(state.phase), reason, now,
                lockout_until=max(until, state.lockout_until or until),
                last_lockout_until=max(until, state.last_lockout_until or until))
            self._reset_qualification()

        if obs.charger.mode == SOLAR_AND_MAINS:
            self._reset_qualification()
            changes = {}
            reason = "GRID_CHARGING_REQUIRES_UTILITY"
            if trial_active:
                until = now + timedelta(seconds=limits.success_cooldown_seconds)
                changes = {"lockout_until": max(until, state.lockout_until or until),
                           "last_lockout_until": max(until, state.last_lockout_until or until),
                           "trial_started_at": None, "trial_deadline": None, "trial_command_id": None,
                           "trial_setting_confirmed": False, "trial_last_measurement_at": None,
                           "trial_invert_observed": False}
                reason = "TRIAL_ENDED_BY_GRID_CHARGING"
            state, _ = await self._transition(state, LoopPhase.GRID_CHARGING_UTILITY, reason, now, **changes)
            reasons = (reason,) + (("UTILITY_HOLD_REQUESTED_FROM_SBU",) if obs.output.value == SBU else ("UTILITY_VERIFIED",)
                                   if obs.output.value == UTILITY else ())
            command = await self._grid_charge_utility(obs, now, other_write)
            return LoopStatus(LoopPhase.GRID_CHARGING_UTILITY.value, UTILITY, reason, reasons, state.lockout_until,
                              command=command, extra={"desired_charger_mode": desired_charger})

        # Verified Solar-only charger from here on.
        if obs.output.value == SBU:
            return await self._sbu_cycle(obs, state, now, trial_active, other_write)
        if obs.output.value != UTILITY:
            self._reset_qualification()
            state, _ = await self._transition(state, LoopPhase.FAULT_HOLD, "OUTPUT_PRIORITY_UNSUPPORTED", now)
            return LoopStatus(LoopPhase.FAULT_HOLD.value, None, "OUTPUT_PRIORITY_UNSUPPORTED",
                              ("OUTPUT_PRIORITY_" + str(obs.output.value).upper(),), state.lockout_until)
        return await self._utility_cycle(obs, state, now, trial_active, interlock, prep, other_write)

    async def _sbu_cycle(self, obs: LoopObservation, state: LoopDurableState, now: datetime,
                         trial_active: bool, other_write: bool) -> LoopStatus:
        limits = self.limits
        self._reset_qualification()
        measured = _utc(obs.measured_at)
        previous_measurement = _utc(state.trial_last_measurement_at)
        measurement_fresh = bool(
            measured is not None and _fresh(measured, now, limits.telemetry_max_age_seconds)
            and (previous_measurement is None or measured > previous_measurement)
            and obs.working_mode in ("Line Mode", "Invert Mode")
            and _number(obs.battery_voltage) is not None and _number(obs.load_w) is not None
            and obs.charger.mode == SOLAR_ONLY and obs.output.value == SBU
            and obs.output.readback_verified is True and obs.output.catalogue_verified is True)

        if trial_active and state.phase in (LoopPhase.TRIAL_WRITE_PENDING.value, LoopPhase.TRIAL_UNCONFIRMED.value) \
                and not state.trial_setting_confirmed:
            # A crash after the write leaves only the durable pre-write intent.
            # Do not adopt SBU from telemetry; reconcile the command readback first.
            if await self._trial_reconciled(state.trial_command_id):
                state, persisted = await self._transition(
                    state, LoopPhase.TRIAL_WRITE_PENDING, "TRIAL_SETTING_RECONCILED_AWAITING_FRESH_OBSERVATION", now,
                    trial_setting_confirmed=True)
                if not persisted:
                    return LoopStatus(LoopPhase.FAULT_HOLD.value, None, "TRIAL_RECONCILIATION_NOT_PERSISTED",
                                      ("TRIAL_RECONCILIATION_NOT_PERSISTED", "OPERATOR_ATTENTION_REQUIRED"),
                                      state.lockout_until)
            else:
                if state.phase != LoopPhase.TRIAL_UNCONFIRMED.value:
                    state, _ = await self._transition(state, LoopPhase.TRIAL_UNCONFIRMED,
                                                      "TRIAL_START_UNCONFIRMED", now)
                await self._alert_once("TRIAL_UNCONFIRMED_OPERATOR_RECONCILIATION_REQUIRED", state.trial_command_id)

        returned_to_line = bool(trial_active and state.trial_invert_observed and obs.working_mode == "Line Mode")
        sag = (evaluate_battery_sag(obs, limits, self._violation_since) if measurement_fresh else
               SagAssessment(None, self._violation_since, ("TELEMETRY_OBSERVATION_UNKNOWN",)))
        if measurement_fresh and trial_active and state.trial_setting_confirmed:
            invert_observed = state.trial_invert_observed or obs.working_mode == "Invert Mode"
            phase = LoopPhase.SBU_ACTIVE if obs.working_mode == "Invert Mode" else LoopPhase.TRIAL_SETTING_CONFIRMED
            reason = ("TRIAL_INVERT_MODE_OBSERVED" if obs.working_mode == "Invert Mode" and not state.trial_invert_observed
                      else "TRIAL_RETURNED_TO_LINE_MODE" if returned_to_line
                      else "TRIAL_FRESH_OBSERVATION_CONFIRMED")
            state, persisted = await self._transition(
                state, phase, reason, now, trial_setting_confirmed=True,
                trial_last_measurement_at=measured, trial_invert_observed=invert_observed,
                violation_since=sag.violation_since)
            if not persisted:
                return LoopStatus(LoopPhase.FAULT_HOLD.value, None, "TRIAL_MEASUREMENT_NOT_PERSISTED",
                                  ("TRIAL_MEASUREMENT_NOT_PERSISTED", "OPERATOR_ATTENTION_REQUIRED"),
                                  state.lockout_until)
        if measurement_fresh:
            self._violation_since = sag.violation_since

        trigger = sag.trigger
        success_exit = unknown_exit = False
        if trigger is None and trial_active and state.trial_deadline is not None and now >= state.trial_deadline:
            if measurement_fresh and state.trial_setting_confirmed and state.trial_invert_observed:
                trigger, success_exit = "TRIAL_DURATION_COMPLETE", True
            else:
                trigger, unknown_exit = "TRIAL_DURATION_EXPIRED_TELEMETRY_UNKNOWN", True
        if trigger is None:
            if trial_active and not state.trial_setting_confirmed:
                phase = LoopPhase.TRIAL_UNCONFIRMED if state.phase == LoopPhase.TRIAL_UNCONFIRMED.value \
                    else LoopPhase.TRIAL_WRITE_PENDING
                reasons = ("SBU_SETTING_OUTCOME_UNCONFIRMED",
                           "TRIAL_UNCONFIRMED_OPERATOR_RECONCILIATION_REQUIRED", "OPERATOR_ATTENTION_REQUIRED")
            elif not measurement_fresh:
                phase = LoopPhase.TRIAL_MEASUREMENT_UNKNOWN
                reasons = ("TELEMETRY_OBSERVATION_UNKNOWN", "NO_SAG_INFERENCE", "TRIAL_IDENTITY_RETAINED")
            else:
                phase = (LoopPhase.SBU_ACTIVE if trial_active and obs.working_mode == "Invert Mode"
                         else LoopPhase.TRIAL_SETTING_CONFIRMED if trial_active
                         else LoopPhase.EXTERNAL_SBU_OBSERVED)
                reasons = sag.reasons + (("SBU_SETTING_VERIFIED",) if trial_active else ("SBU_NOT_COMMANDED_BY_LOOP",))
            return LoopStatus(phase.value, SBU, state.transition_reason, reasons, state.lockout_until)

        voltage_trigger = trigger in ("SEVERE_SAG", "PROTECTIVE_LIMIT_PERSISTED")
        failed_trial = bool(trial_active and state.trial_setting_confirmed and state.trial_invert_observed
                            and voltage_trigger)
        sag_trigger = trigger
        if failed_trial and returned_to_line:
            trigger = "SBU_TRIAL_FAILED_LINE_RETURN_WITH_SAG"
        elif failed_trial:
            trigger = "SBU_TRIAL_FAILED_VOLTAGE_SAG"
        if other_write:
            return LoopStatus(state.phase, UTILITY, trigger, (trigger, "ANOTHER_WRITE_THIS_CYCLE"), state.lockout_until)
        # Persist trigger, failure and lockout BEFORE any protective write.
        failures = state.failure_count + 1 if failed_trial else state.failure_count
        seconds = limits.lockout_for_failure(failures) if failed_trial else limits.success_cooldown_seconds
        until = now + timedelta(seconds=seconds)
        state, persisted = await self._transition(
            state, LoopPhase.FALLBACK_PENDING, trigger, now, failure_count=failures,
            violation_since=sag.violation_since,
            lockout_until=max(until, state.lockout_until or until),
            last_lockout_until=max(until, state.last_lockout_until or until))
        if not persisted:
            return LoopStatus(LoopPhase.FAULT_HOLD.value, UTILITY, trigger,
                              (trigger, "FALLBACK_STATE_NOT_PERSISTED", "OPERATOR_ATTENTION_REQUIRED"),
                              state.lockout_until)
        if not (self.protective_authorization.ready and self.commissioning.protective_fallback_enabled):
            state, _ = await self._transition(state, LoopPhase.FAULT_HOLD, trigger, now)
            return LoopStatus(LoopPhase.FAULT_HOLD.value, UTILITY, trigger,
                              (trigger, "PROTECTIVE_UTILITY_AUTHORIZATION_DISABLED", "OPERATOR_ATTENTION_REQUIRED"),
                              state.lockout_until)
        # Pre-write observation is recorded but never delays protection.
        await self._observe_write("PRE_WRITE", obs)
        if self.state_observer is not None:
            self.state_observer.expect("output", UTILITY)
        async def protective_recheck() -> str | None:
            # Under the execution lock: never write against an explicit override,
            # without authorization, or without grid/backup to fall back to.
            if await self._override_under_lock():
                return "MANUAL_OVERRIDE"
            return self._protective_path_refusal(obs)

        result = await self.protective_executor.fallback(trigger=trigger, event_id=now.isoformat(),
                                                         prewrite_check=protective_recheck)
        post = (await self._observe_write("POST_WRITE", obs, expected=UTILITY, command_id=result.command_id)
                if result.hardware_write_attempted else None)
        if result.status in ("VERIFIED", "NOOP"):
            reason = (trigger if failed_trial else "BOUNDED_TRIAL_COMPLETED" if success_exit else
                      "TRIAL_EXITED_WITH_UNKNOWN_OUTCOME" if unknown_exit else "PROTECTIVE_UTILITY_VERIFIED")
            confirm = ("POST_WRITE_OBSERVATION_CONFIRMED" if post is not None and post.output_priority == UTILITY
                       else "POST_WRITE_OBSERVATION_UNAVAILABLE" if result.hardware_write_attempted else "NO_WRITE_NEEDED")
            if post is not None and post.output_priority != UTILITY:
                state, _ = await self._transition(state, LoopPhase.UNKNOWN_PENDING, "POST_WRITE_OBSERVATION_MISMATCH", now)
                return LoopStatus(LoopPhase.UNKNOWN_PENDING.value, UTILITY, "POST_WRITE_OBSERVATION_MISMATCH",
                                  (trigger, "POST_WRITE_OBSERVATION_MISMATCH", "OPERATOR_ATTENTION_REQUIRED"),
                                  state.lockout_until, command=result)
            state, persisted = await self._transition(
                state, LoopPhase.LOCKOUT, reason, now, trial_started_at=None, trial_deadline=None,
                trial_command_id=None, trial_setting_confirmed=False, trial_last_measurement_at=None,
                trial_invert_observed=False)
            self._violation_since = None
            if not persisted:
                return LoopStatus(LoopPhase.LOCKOUT.value, UTILITY, reason,
                                  (trigger, reason, "DURABLE_STATE_NOT_PERSISTED", "OPERATOR_ATTENTION_REQUIRED"),
                                  state.lockout_until, command=result)
            return LoopStatus(LoopPhase.LOCKOUT.value, UTILITY, reason,
                              tuple(dict.fromkeys((trigger, sag_trigger, *sag.reasons, reason,
                                                   "SOLAR_ONLY_RETAINED", confirm))),
                              state.lockout_until, command=result)
        if result.status == "REFUSED":
            state, _ = await self._transition(state, LoopPhase.FAULT_HOLD, trigger, now)
            return LoopStatus(LoopPhase.FAULT_HOLD.value, UTILITY, trigger,
                              (trigger, result.reason, "OPERATOR_ATTENTION_REQUIRED"), state.lockout_until, command=result)
        state, _ = await self._transition(state, LoopPhase.UNKNOWN_PENDING, trigger, now)
        return LoopStatus(LoopPhase.UNKNOWN_PENDING.value, UTILITY, trigger,
                          (trigger, result.reason, "UNRESOLVED_COMMAND_REQUIRES_RECONCILIATION"),
                          state.lockout_until, command=result)

    async def _utility_cycle(self, obs: LoopObservation, state: LoopDurableState, now: datetime,
                             trial_active: bool, interlock: InterlockDecision | None,
                             prep: CyclePreparation, other_write: bool) -> LoopStatus:
        limits = self.limits
        if trial_active:
            # An external setting change can already have returned the
            # inverter to Utility before this cycle. Preserve the failed-trial
            # evidence when the next fresh DESS sample also shows Line Mode
            # and a real sag; a missing or cached sample cannot do so.
            measured = _utc(obs.measured_at)
            fresh_line_sample = bool(
                state.trial_invert_observed and obs.working_mode == "Line Mode"
                and measured is not None and _fresh(measured, now, limits.telemetry_max_age_seconds)
                and (state.trial_last_measurement_at is None or measured > state.trial_last_measurement_at)
                and _number(obs.battery_voltage) is not None and _number(obs.load_w) is not None
                and obs.output.readback_verified is True and obs.charger.provenance is ChargerProvenance.DEVICE_READBACK)
            previous_violation = state.violation_since or self._violation_since
            sag = (evaluate_battery_sag(obs, limits, previous_violation) if fresh_line_sample else
                   SagAssessment(None, previous_violation, ("TELEMETRY_OBSERVATION_UNKNOWN",)))
            if fresh_line_sample:
                self._violation_since = sag.violation_since
            if fresh_line_sample and sag.trigger in ("SEVERE_SAG", "PROTECTIVE_LIMIT_PERSISTED"):
                failures = state.failure_count + 1
                until = now + timedelta(seconds=limits.lockout_for_failure(failures))
                reason = "SBU_TRIAL_FAILED_LINE_RETURN_WITH_SAG"
                state, persisted = await self._transition(
                    state, LoopPhase.LOCKOUT, reason, now, failure_count=failures,
                    trial_started_at=None, trial_deadline=None, trial_command_id=None,
                    trial_setting_confirmed=False, trial_last_measurement_at=None, trial_invert_observed=False,
                    lockout_until=max(until, state.lockout_until or until),
                    last_lockout_until=max(until, state.last_lockout_until or until))
                if not persisted:
                    return LoopStatus(LoopPhase.FAULT_HOLD.value, UTILITY, reason,
                                      (reason, "DURABLE_STATE_NOT_PERSISTED", "OPERATOR_ATTENTION_REQUIRED"),
                                      state.lockout_until)
                return LoopStatus(LoopPhase.LOCKOUT.value, UTILITY, reason,
                                  (reason, "SAG_OBSERVED_ON_FRESH_LINE_MODE_SAMPLE", "SOLAR_ONLY_RETAINED",
                                   "NO_OUTPUT_WRITE_NEEDED"), state.lockout_until)
            if fresh_line_sample and sag.violation_since is not None:
                state, persisted = await self._transition(
                    state, LoopPhase.TRIAL_SETTING_CONFIRMED, "TRIAL_LINE_RETURN_SAG_PENDING", now,
                    trial_last_measurement_at=measured, violation_since=sag.violation_since)
                if not persisted:
                    return LoopStatus(LoopPhase.FAULT_HOLD.value, UTILITY, "TRIAL_LINE_RETURN_SAG_PENDING",
                                      ("TRIAL_LINE_RETURN_SAG_PENDING", "DURABLE_STATE_NOT_PERSISTED",
                                       "OPERATOR_ATTENTION_REQUIRED"), state.lockout_until)
                return LoopStatus(LoopPhase.TRIAL_SETTING_CONFIRMED.value, UTILITY,
                                  "TRIAL_LINE_RETURN_SAG_PENDING",
                                  sag.reasons + ("SOLAR_ONLY_RETAINED", "NO_OUTPUT_WRITE_NEEDED"), state.lockout_until)
            if state.trial_deadline is not None and now >= state.trial_deadline and not fresh_line_sample:
                until = now + timedelta(seconds=limits.success_cooldown_seconds)
                state, persisted = await self._transition(
                    state, LoopPhase.LOCKOUT, "TRIAL_EXITED_WITH_UNKNOWN_OUTCOME", now, trial_started_at=None,
                    trial_deadline=None, trial_command_id=None, trial_setting_confirmed=False,
                    trial_last_measurement_at=None, trial_invert_observed=False,
                    lockout_until=max(until, state.lockout_until or until),
                    last_lockout_until=max(until, state.last_lockout_until or until), violation_since=None)
                if not persisted:
                    return LoopStatus(LoopPhase.FAULT_HOLD.value, UTILITY, "TRIAL_EXITED_WITH_UNKNOWN_OUTCOME",
                                      ("TRIAL_EXITED_WITH_UNKNOWN_OUTCOME", "DURABLE_STATE_NOT_PERSISTED",
                                       "OPERATOR_ATTENTION_REQUIRED"), state.lockout_until)
                return LoopStatus(LoopPhase.LOCKOUT.value, UTILITY, "TRIAL_EXITED_WITH_UNKNOWN_OUTCOME",
                                  ("TRIAL_EXITED_WITH_UNKNOWN_OUTCOME", "NO_SAG_INFERENCE",
                                   "SOLAR_ONLY_RETAINED"), state.lockout_until)
            # Utility observed while a trial was believed active: external return.
            self._violation_since = None
            until = now + timedelta(seconds=limits.success_cooldown_seconds)
            state, _ = await self._transition(
                state, LoopPhase.LOCKOUT, "EXTERNAL_UTILITY_RETURN_DURING_TRIAL", now, trial_started_at=None,
                trial_deadline=None, trial_command_id=None, trial_setting_confirmed=False,
                trial_last_measurement_at=None, trial_invert_observed=False, violation_since=None,
                lockout_until=max(until, state.lockout_until or until),
                last_lockout_until=max(until, state.last_lockout_until or until))
        else:
            self._violation_since = None
        if state.lockout_until is not None and state.lockout_until > now:
            self._reset_qualification()
            state, _ = await self._transition(state, LoopPhase.LOCKOUT, state.transition_reason, now)
            return LoopStatus(LoopPhase.LOCKOUT.value, UTILITY, state.transition_reason,
                              ("LOCKOUT_ACTIVE", "SBU_RETURN_BLOCKED"), state.lockout_until)
        if self._solar_only_since is None:
            self._solar_only_since = now
        self._record_qualification_sample(obs, now)
        settled = (now - self._solar_only_since).total_seconds()
        if settled < limits.solar_only_settle_seconds:
            state, _ = await self._transition(state, LoopPhase.SOLAR_ONLY_SETTLING, "SOLAR_ONLY_VERIFIED", now)
            return LoopStatus(LoopPhase.SOLAR_ONLY_SETTLING.value, UTILITY, "SOLAR_ONLY_VERIFIED",
                              ("SETTLING", "SETTLED_SECONDS_%d" % int(settled)), state.lockout_until)
        assessment = qualify_bounded_trial(tuple(self._qualification), limits, now)
        day = now.date().isoformat()
        used = state.budget_used if state.budget_day == day else 0
        trial_interlock, full_interlock, segment = interlock, None, False
        if self._interlock_inputs is not None and type(interlock) is InterlockDecision:
            recomputed, segment = evaluate_segment_interlock(self._interlock_inputs, interlock.evaluated_at)
            if segment:
                trial_interlock, full_interlock = recomputed, interlock
        proof = self._battery_risk_proof(now)
        clearance_args = dict(durable_source=prep.durable_state.source, assessment=assessment,
                              authorization=self.trial_authorization,
                              commissioning_record_digest=self.commissioning.record_digest,
                              persistence_available=prep.persistence_available, full_interlock=full_interlock,
                              battery_risk_proof=proof)
        clearance = evaluate_bounded_trial_clearance(trial_interlock, now=now, **clearance_args)
        reasons = list(clearance.reasons) + [reason for reason in assessment.reasons
                                             if reason != "ADVISORY_CANDIDATE_NOT_RESERVE"]
        if segment:
            reasons.append("TRIAL_EVALUATED_ON_CONTINUOUS_SEGMENT_AFTER_GAP")
        if used >= limits.daily_trial_budget:
            reasons.append("DAILY_TRIAL_BUDGET_EXHAUSTED")
        if other_write:
            reasons.append("ANOTHER_WRITE_THIS_CYCLE")
        armed = self._protective_path_refusal(obs)
        if armed:
            reasons.append("PROTECTIVE_PATH_NOT_ARMED_" + armed)
        if not clearance.clear or used >= limits.daily_trial_budget or other_write or armed:
            state, _ = await self._transition(state, LoopPhase.SBU_RETURN_BLOCKED, "SBU_RETURN_NOT_CLEARED", now)
            return LoopStatus(LoopPhase.SBU_RETURN_BLOCKED.value, UTILITY, "SBU_RETURN_NOT_CLEARED",
                              tuple(dict.fromkeys(reasons)), state.lockout_until,
                              assessment=assessment, clearance=clearance)
        # A missing or stale observation never authorizes SBU: refresh, persist
        # and verify the readbacks immediately before the write.
        pre = await self._observe_write("PRE_WRITE", obs)
        if pre is None or pre.output_priority != UTILITY or pre.charger_source != SOLAR_ONLY:
            state, _ = await self._transition(state, LoopPhase.SBU_RETURN_BLOCKED, "PRE_WRITE_OBSERVATION_UNVERIFIED", now)
            return LoopStatus(LoopPhase.SBU_RETURN_BLOCKED.value, UTILITY, "PRE_WRITE_OBSERVATION_UNVERIFIED",
                              ("PRE_WRITE_OBSERVATION_UNVERIFIED",), state.lockout_until,
                              assessment=assessment, clearance=clearance)
        attempt = state.trial_attempt + 1
        command_id = self.trial_executor.command_id(day, attempt)
        # Trial identity and deadline are durable BEFORE the write.
        state, persisted = await self._transition(
            state, LoopPhase.TRIAL_WRITE_PENDING, "SBU_TRIAL_INTENT", now, trial_attempt=attempt,
            budget_day=day, budget_used=used + 1, trial_command_id=command_id, trial_started_at=now,
            trial_deadline=now + timedelta(seconds=limits.trial_max_duration_seconds),
            trial_setting_confirmed=False, trial_last_measurement_at=_utc(obs.measured_at),
            trial_invert_observed=False)
        if not persisted:
            # Nothing was written; drop the unsaved intent rather than latch it.
            self._unpersisted = None
            self._state = replace(state, phase=LoopPhase.SBU_RETURN_BLOCKED.value, trial_deadline=None,
                                  trial_command_id=None, trial_started_at=None)
            return LoopStatus(LoopPhase.FAULT_HOLD.value, UTILITY, "TRIAL_INTENT_NOT_PERSISTED",
                              ("TRIAL_INTENT_NOT_PERSISTED",), state.lockout_until)
        self.state_observer.expect("output", SBU)

        async def recheck() -> str | None:
            # Runs under the execution lock, immediately before the write.
            if await self._override_under_lock():
                return "MANUAL_OVERRIDE"
            current = _utc(self.clock()) or now
            held = self._state
            if held is None or held.trial_command_id != command_id:
                return "TRIAL_IDENTITY_CHANGED"
            if held.lockout_until is not None and held.lockout_until > current:
                return "LOCKOUT_ACTIVE"
            if self._unpersisted is not None:
                return "DURABLE_STATE_UNPERSISTED"
            again = evaluate_bounded_trial_clearance(trial_interlock, now=current, **clearance_args)
            if not again.clear:
                return "CLEARANCE_" + again.reasons[0]
            refusal = self._protective_path_refusal(obs)
            return "PROTECTIVE_PATH_" + refusal if refusal else None

        result = await self.trial_executor.start_trial(clearance=clearance, session_id=day, attempt=attempt,
                                                       prewrite_check=recheck)
        post = (await self._observe_write("POST_WRITE", obs, expected=SBU, command_id=result.command_id)
                if result.hardware_write_attempted else None)
        if result.status == "VERIFIED" and post is not None and post.output_priority != SBU:
            result = UtilityHoldResult("MISMATCH", "POST_WRITE_OBSERVATION_MISMATCH", result.command_id,
                                       post.output_priority, hardware_write_attempted=True)
        if result.status == "VERIFIED":
            self._reset_qualification()
            # The command-specific setting readback confirms only the setting.
            # Physical operating mode and load response require the next fresh
            # DESS measurement, strictly newer than the pre-write sample.
            state, persisted = await self._transition(
                state, LoopPhase.TRIAL_WRITE_PENDING, "SBU_SETTING_VERIFIED_AWAITING_FRESH_OBSERVATION", now,
                trial_setting_confirmed=True)
            if not persisted:
                # Post-write evidence or the state save failed: the trial is
                # unconfirmed (latched in memory; the store still holds
                # TRIAL_WRITE_PENDING with identity and deadline). Fail closed:
                # no new trial, sag protection and the deadline still apply.
                self._state = replace(state, phase=LoopPhase.TRIAL_UNCONFIRMED.value)
                self._unpersisted = self._state
                await self._alert_once("TRIAL_UNCONFIRMED_OPERATOR_RECONCILIATION_REQUIRED", state.trial_command_id)
                return LoopStatus(LoopPhase.TRIAL_UNCONFIRMED.value, SBU, "BOUNDED_TRIAL_STARTED",
                                  ("REPORTED_SETTING_ONLY", "DURABLE_STATE_NOT_PERSISTED",
                                   "OPERATOR_ATTENTION_REQUIRED"),
                                  state.lockout_until, command=result, assessment=assessment, clearance=clearance)
            return LoopStatus(LoopPhase.TRIAL_WRITE_PENDING.value, SBU,
                              "SBU_SETTING_VERIFIED_AWAITING_FRESH_OBSERVATION",
                              ("SBU_SETTING_READBACK_VERIFIED", "PHYSICAL_MODE_NOT_YET_CONFIRMED",
                               "WAITING_FOR_NEXT_FRESH_DESS_MEASUREMENT"), state.lockout_until,
                              command=result, assessment=assessment, clearance=clearance)
        if result.status == "REFUSED" or result.status == "NOOP":
            # Refused before any intent: no write happened, so the identity is released.
            state, _ = await self._transition(state, LoopPhase.SBU_RETURN_BLOCKED, result.reason, now,
                                              trial_deadline=None, trial_command_id=None, trial_started_at=None)
            return LoopStatus(LoopPhase.SBU_RETURN_BLOCKED.value, UTILITY, result.reason, (result.reason,),
                              state.lockout_until, command=result, assessment=assessment, clearance=clearance)
        until = now + timedelta(seconds=limits.lockout_for_failure(state.failure_count + 1))
        state, _ = await self._transition(state, LoopPhase.UNKNOWN_PENDING, result.reason, now,
                                          failure_count=state.failure_count + 1,
                                          lockout_until=until, last_lockout_until=max(until, state.last_lockout_until or until))
        return LoopStatus(LoopPhase.UNKNOWN_PENDING.value, None, result.reason,
                          (result.reason, "UNRESOLVED_COMMAND_REQUIRES_RECONCILIATION"), state.lockout_until,
                          command=result, assessment=assessment, clearance=clearance)

    # -- diagnostics --------------------------------------------------------

    def status_fields(self, obs: LoopObservation | None, status: LoopStatus,
                      preparation: CyclePreparation | None) -> dict[str, Any]:
        now = _utc(obs.now) if obs is not None else None
        output = obs.output if obs is not None else SettingObservation()
        charger = obs.charger if obs is not None else ChargerObservation()
        lockout = status.lockout_until
        return {
            "loop_phase": status.phase,
            "loop_desired_output_priority": status.desired_output_priority,
            "loop_desired_charger_mode": status.extra.get("desired_charger_mode",
                                                          obs.desired_charger_mode if obs else None),
            "loop_output_readback": output.value if output.readback_verified else "UNVERIFIED",
            "loop_output_readback_at": _iso(output.observed_at) if output.readback_verified else None,
            "loop_charger_readback": charger.mode if charger.provenance is ChargerProvenance.DEVICE_READBACK else "UNVERIFIED",
            "loop_charger_readback_at": _iso(charger.observed_at),
            "loop_transition_reason": status.transition_reason,
            "loop_reasons": list(status.reasons),
            "loop_lockout_until": _iso(lockout),
            "loop_lockout_active": bool(lockout and now and lockout > now),
            "loop_failure_count": (self._state.failure_count if self._state else None),
            "loop_trial_budget_used": (self._state.budget_used if self._state else None),
            "loop_command_status": status.command.status if status.command else None,
            "loop_command_reason": status.command.reason if status.command else None,
            "loop_command_id": status.command.command_id if status.command else None,
            "loop_command_reported_priority": status.command.reported_priority if status.command else None,
            "loop_physical_mode_proven": False,
            "loop_trial_assessment": status.assessment.result.value if status.assessment else None,
            "loop_trial_qualification": list(status.assessment.reasons) if status.assessment else None,
            "loop_trial_clearance": (("CLEAR" if status.clearance.clear else "DENY") if status.clearance else None),
            "loop_sbu_trial_authorization": "READY" if self.trial_authorization.ready else "DISABLED",
            "loop_protective_authorization": ("READY" if self.protective_authorization.ready
                                              and self.commissioning.protective_fallback_enabled else "DISABLED"),
            "loop_limits_source": self.limits.source if self.limits else "UNCOMMISSIONED",
            "loop_commissioning_digest": self.commissioning.record_digest,
            "loop_durable_source": (preparation.durable_state.source.value if preparation else "UNAVAILABLE"),
            "loop_event_persistence": bool(preparation and preparation.persistence_available),
            "loop_reserve_verified": False,
        }


__all__ = [
    "BLOCKING_CLEARANCE_REASONS_V1", "BoundedTrialAssessment", "BoundedTrialAuthorization",
    "BoundedTrialClearance", "BoundedTrialSbuExecutor", "CoordinationCommissioning", "CoordinationLimits",
    "CyclePreparation", "InverterCoordinationLoop", "LoopDurableState", "LoopObservation", "LoopPhase",
    "LoopStatus", "ProtectiveUtilityAuthorization", "ProtectiveUtilityExecutor", "SagAssessment",
    "FULL_HISTORY_GAP_REASONS_V1", "TOLERATED_CLEARANCE_REASONS_V1", "TRIAL_HISTORY_ONLY_BASE_REASONS_V1",
    "QualificationSample", "continuous_segment", "evaluate_segment_interlock",
    "TrialAssessmentResult", "base_policy_blocked_only_by_history", "qualify_bounded_trial",
    "sample_from_observation",
    "evaluate_battery_sag", "evaluate_bounded_trial_clearance", "load_coordination_commissioning",
    "parse_coordination_commissioning",
]
