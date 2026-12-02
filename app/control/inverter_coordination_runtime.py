"""Runtime wiring for the year-round inverter coordination loop.

Used by run.py and by the end-to-end fake-transport tests, so both exercise
the same construction path. Live SBU actuation is hard-disabled here: the
bounded-trial authorization is constructed with ``enabled=False`` unless a
caller explicitly injects a different authorization (tests only).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, MutableMapping

from app.control.dess_measurement_time import MeasurementTimeApplier, MeasurementTimeContract
from app.control.inverter_coordination_loop import (
    BoundedTrialAuthorization,
    CoordinationCommissioning,
    InverterCoordinationLoop,
    ProtectiveUtilityAuthorization,
    build_forecast_observation,
    build_pv_context,
    load_coordination_commissioning,
)

def manual_override_active(utility_runtime: Any) -> bool:
    """Durable operator override as read this cycle (scripts/inverter_operator.py)."""
    return getattr(utility_runtime, "_operator_override", False) is True


@dataclass
class CoordinationWiring:
    commissioning: CoordinationCommissioning
    measurement_applier: MeasurementTimeApplier
    loop: InverterCoordinationLoop | None
    pv_context_provider: Callable[[], Any] | None
    forecast_provider: Callable[[], Any] | None
    state_observer: Any | None = None


def wire_inverter_coordination(*, utility_runtime: Any | None, utility_authorization: Any | None,
                               config_path: str | None, state: MutableMapping[str, Any],
                               commissioning: CoordinationCommissioning | None = None,
                               trial_authorization: BoundedTrialAuthorization | None = None,
                               clock: Callable[[], datetime] | None = None,
                               charge_controller: Any | None = None,
                               observation_interval_seconds: float = 300.0) -> CoordinationWiring:
    digest = getattr(utility_authorization, "device_identity_digest", None)
    if commissioning is None:
        commissioning = (load_coordination_commissioning(config_path, device_identity_digest=digest)
                         if config_path else CoordinationCommissioning(None))
    contract = None
    if commissioning.limits is not None and commissioning.measurement_time:
        try:
            contract = MeasurementTimeContract(**dict(commissioning.measurement_time))
        except (TypeError, ValueError):
            contract = None
    applier = MeasurementTimeApplier(contract)
    observer = None
    if utility_runtime is not None:
        # Persisted readback history, on the existing poll and database pool.
        from app.control.inverter_state_observations import InverterStateObserver
        observer = InverterStateObserver(
            journal=utility_runtime.journal, transport=utility_runtime.transport, device_digest=digest,
            clock=clock or (lambda: utility_runtime.clock()), interval_seconds=observation_interval_seconds,
            max_age_seconds=observation_interval_seconds + 60.0)
        utility_runtime.state_observer = observer
        from app.control.inverter_state_observations import ChargerCommandGuard
        guard = ChargerCommandGuard(observer=observer, journal=utility_runtime.journal, device_digest=digest)
        utility_runtime.charger_guard = guard
        if charge_controller is not None:
            charge_controller.observed_state_provider = observer.controller_charger_mode
            charge_controller.charger_write_guard = guard
    if utility_runtime is None or commissioning.limits is None:
        return CoordinationWiring(commissioning, applier, None, None, None, observer)
    trial = trial_authorization or BoundedTrialAuthorization(
        enabled=False,  # live SBU actuation stays disabled pending approval and commissioning
        device_identity_digest=digest, commissioning_record_digest=commissioning.record_digest,
        limits_source=commissioning.limits.source)
    protective = ProtectiveUtilityAuthorization(
        enabled=commissioning.protective_fallback_enabled,
        utility_authorization_ready=bool(getattr(utility_authorization, "ready", False)),
        device_identity_digest=digest, commissioning_record_digest=commissioning.record_digest)
    loop = InverterCoordinationLoop(
        journal=utility_runtime.journal, transport=utility_runtime.transport, device_identity_digest=digest,
        commissioning=commissioning, trial_authorization=trial, protective_authorization=protective,
        clock=clock, grid_charge_utility_executor=getattr(utility_runtime, "executor", None))
    loop.state_observer = observer
    utility_runtime.attach_coordination_loop(loop, manual_override_provider=lambda: manual_override_active(utility_runtime))
    return CoordinationWiring(
        commissioning, applier, loop, state_observer=observer,
        pv_context_provider=lambda: build_pv_context(commissioning),
        forecast_provider=lambda: build_forecast_observation(
            state.get("forecast_evidence"), accepted=commissioning.forecast_response_time_accepted,
            now=clock() if clock is not None else None),
    )


def attach_utility_charge_gate(charge_controller: Any, utility_runtime: Any,
                               clock: Callable[[], datetime] | None = None,
                               state: MutableMapping[str, Any] | None = None) -> None:
    """Discretionary Solar + mains requires a verified Utility readback first.

    Year-round: the controller calls this gate for every discretionary grid
    charge; emergency charging bypasses it by design.
    """
    def _today() -> str:
        now = clock() if clock is not None else datetime.now().astimezone()
        return now.date().isoformat()

    async def authorize() -> bool:
        if manual_override_active(utility_runtime):
            # No automatic output write under an explicit override, so the
            # discretionary grid charge that needs one is refused.
            utility_runtime._seasonal_status = "MANUAL_OVERRIDE_BLOCKS_DISCRETIONARY_CHARGE"
            return False
        session_id = getattr(utility_runtime, "_seasonal_session_id", None) or "seasonal-" + _today()
        observer = getattr(utility_runtime, "state_observer", None)
        if observer is not None:
            observer.expect("output", "Utility")   # the seasonal executor may write Utility
        authorized = await utility_runtime.prepare_seasonal_charge(session_id=session_id, seasonal_request=True)
        if authorized is True and observer is not None:
            # Fresh, persisted confirmation that Utility holds before Solar + mains.
            confirmed = await observer.capture("PRE_CHARGE_CHECK")
            if confirmed is None or confirmed.output_priority != "Utility":
                utility_runtime._seasonal_status = "UTILITY_OBSERVATION_UNCONFIRMED"
                return False
        return authorized

    charge_controller.seasonal_utility_authorizer = authorize
    charge_controller.seasonal_session_observer = utility_runtime.mark_seasonal_charger_pending


def make_runtime_observers(*, wiring: CoordinationWiring, telemetry_recorder: Any, winter_diagnostics: Any,
                           utility_runtime: Any | None, state: MutableMapping[str, Any], logger: Any):
    """Read-only telemetry and coordination callbacks for InverterMonitor."""
    import time
    error_logged_at: list[float] = []

    def observe_dess_response(dd: Any, *, received_at: datetime, sun_times: Any = None) -> None:
        # Populate device measurement time only under a commissioned contract.
        wiring.measurement_applier.apply(dd, received_at=received_at)
        telemetry_recorder.observe(dd, received_at=received_at, sun_times=sun_times)
        try:
            winter_diagnostics.observe(dd, received_at=received_at, sun_times=sun_times,
                                       fingerprint=telemetry_recorder.latest_fingerprint)
            if utility_runtime is not None:
                fields = {"seasonal_recovery_status": getattr(utility_runtime, "_seasonal_status", "NOT_REQUESTED")}
                if wiring.loop is None:
                    fields.update(sbu_return_status="BLOCKED", sbu_return_reason="BATTERY_ELIGIBILITY_UNAVAILABLE",
                                  sbu_executor_enabled=False)
                winter_diagnostics.update_coordination_status(**fields)
        except Exception:
            # observe() already records failures; this only guards the monitor loop.
            now_mono = time.monotonic()
            if not error_logged_at or now_mono - error_logged_at[0] >= 300:
                logger.exception("[WINTER_DIAG] evaluation failed; monitoring continues")
                error_logged_at[:] = [now_mono]

    def observe_dess_request_failures(failures: Any, *, failed_at: datetime,
                                      telemetry_available: bool) -> None:
        telemetry_recorder.note_dess_request_failures(
            failures, failed_at=failed_at, telemetry_available=telemetry_available)

    async def observe_post_charge(dd: Any, *, received_at: datetime, evaluated_at: datetime) -> None:
        """Attach post-charge runtime status to the exact already-recorded response."""
        if utility_runtime is not None:
            await utility_runtime.tick(
                winter_diagnostics, dd, received_at=received_at, evaluated_at=evaluated_at,
                fingerprint=telemetry_recorder.latest_fingerprint or "",
                policy_status=state.get("charge_policy_status"))
            return
        winter_diagnostics.observe_coordination(
            dd, received_at=received_at, evaluated_at=evaluated_at,
            fingerprint=telemetry_recorder.latest_fingerprint,
            policy_status=state.get("charge_policy_status"))

    async def observe_pre_control(dd: Any, *, received_at: datetime) -> None:
        """Current-cycle readback, persisted before the charge controller decides."""
        if utility_runtime is not None:
            await utility_runtime.pre_control(dd, received_at=received_at,
                                              policy_status=state.get("charge_policy_status"))

    return observe_dess_response, observe_post_charge, observe_pre_control, observe_dess_request_failures


__all__ = ["CoordinationWiring", "attach_utility_charge_gate", "make_runtime_observers",
           "manual_override_active",
           "wire_inverter_coordination"]
