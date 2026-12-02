"""Runtime adapter for the existing, audited Utility-hold executor."""

from __future__ import annotations

import asyncio
import hashlib
import os
from datetime import datetime, timezone
from typing import Any

from app.control.easun_live_output_transport import LiveDessTransport
from app.control.easun_output_mapping import OutputField, parse_reported
from app.control.easun_utility_hold import (
    SbuReturnAuthorization, SbuReturnExecutor, SeasonalUtilityExecutor,
    UtilityHoldAuthorization, UtilityHoldCoordinator,
)
from app.control.grid_charge_output_coordination import SettingObservation
from app.control.grid_output_interlock import ChargerObservation, ChargerProvenance
from app.service.battery_charge_controller import charger_mode


def _true(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def build_authorization(api: Any) -> UtilityHoldAuthorization:
    identity_values = tuple(getattr(api, name, None) for name in ("pn", "dev_code", "dev_addr", "sn"))
    identity = "|".join(str(value) for value in identity_values)
    digest = (hashlib.sha256(identity.encode("utf-8")).hexdigest()
              if all(value not in (None, "") and not isinstance(value, bool) for value in identity_values)
              else None)
    voltage = os.getenv("DESS_UTILITY_HOLD_VOLTAGE_CLASS")
    return UtilityHoldAuthorization(
        enabled=_true("DESS_UTILITY_HOLD_ENABLED"),
        voltage_class=int(voltage) if voltage and voltage.isdigit() else None,
        model_verified=_true("DESS_UTILITY_HOLD_MODEL_VERIFIED"),
        firmware_verified=_true("DESS_UTILITY_HOLD_FIRMWARE_VERIFIED"),
        catalogue_verified=_true("DESS_UTILITY_HOLD_CATALOGUE_VERIFIED"),
        backup_behavior_verified=_true("DESS_UTILITY_HOLD_BACKUP_VERIFIED"),
        rollback_acknowledged=_true("DESS_UTILITY_HOLD_ROLLBACK_ACKNOWLEDGED"),
        device_identity_digest=digest,
    )


class RuntimeUtilityHold:
    """Read settings once per inverter observation and execute at most one hold."""

    def __init__(self, api: Any, journal: Any, authorization: UtilityHoldAuthorization):
        self.clock = lambda: datetime.now(timezone.utc)
        self.transport = LiveDessTransport(api, enabled=authorization.ready)
        # Readback receipts use this runtime's clock (real by default; injected in tests).
        self.transport._clock = lambda: self.clock()
        self.executor = UtilityHoldCoordinator(journal, self.transport, authorization)
        self.seasonal_executor = SeasonalUtilityExecutor(journal, self.transport, authorization)
        self.journal = journal
        identity = getattr(self.executor.authorization, "device_identity_digest", None)
        self.sbu_authorization = SbuReturnAuthorization(
            # Task 0086 eligibility is unavailable; no environment override
            # can enable the runtime SBU path in this implementation.
            enabled=False,
            device_identity_digest=identity,
        )
        self.sbu_executor = SbuReturnExecutor(journal, self.transport, self.sbu_authorization)
        self.coordination_loop = None
        self.manual_override_provider = None
        self.state_observer = None          # persisted inverter state observations
        self.charger_guard = None
        self._operator_override = False
        self._cycle_external_changes: tuple[str, ...] = ()
        self._pre_control_external: tuple[str, ...] = ()

    async def refresh_operator_override(self) -> bool:
        """Durable operator override (set with scripts/inverter_operator.py); unreadable = active."""
        from app.control.inverter_state_observations import load_operator_override
        digest = getattr(self.executor.authorization, "device_identity_digest", None)
        try:
            if not await self.journal.acquire():
                self._operator_override = True
                return True
            try:
                await self.journal.available()
                self._operator_override = await load_operator_override(self.journal, digest)
            finally:
                await self.journal.release()
        except asyncio.CancelledError:
            raise
        except Exception:
            self._operator_override = True
        return self._operator_override

    async def pre_control(self, data: Any, *, received_at: Any, policy_status: object = None) -> None:
        """Obtain and persist this cycle's readbacks before the charge controller decides."""
        self._pre_control_external = ()
        await self.refresh_operator_override()
        observer = self.state_observer
        if observer is None:
            return
        from app.control.dess_measurement_time import verified_measurement_time
        state = getattr(self.coordination_loop, "_state", None)
        result = await observer.refresh_current(
            data=data, received_at=received_at, measured_at=verified_measurement_time(data),
            desired_charger=(policy_status.get("desired_charger_mode") if isinstance(policy_status, dict) else None),
            trial_active=bool(state is not None and state.trial_deadline is not None))
        self._pre_control_external = result.external_changes

    async def _record_observation(self, data: Any, *, charger_value: object, output_value: object,
                                  received_at: Any, policy_status: object) -> None:
        """Append this tick's readbacks to inverter_state_observations (same poll, no new loop)."""
        self._cycle_external_changes = ()
        observer = self.state_observer
        if observer is None:
            return
        from app.control.dess_measurement_time import verified_measurement_time
        phase = getattr(getattr(self.coordination_loop, "_state", None), "phase", None)
        try:
            result = await observer.record_cycle(
                data=data, charger_value=charger_value, output_value=output_value,
                received_at=received_at or self.clock(), measured_at=verified_measurement_time(data),
                desired_charger=(policy_status.get("desired_charger_mode") if isinstance(policy_status, dict) else None),
                trial_active=phase in ("SBU_ACTIVE", "TRIAL_SETTING_CONFIRMED", "TRIAL_WRITE_PENDING",
                                       "TRIAL_UNCONFIRMED", "FALLBACK_PENDING"),
                source_received_at=received_at)
            self._cycle_external_changes = tuple(dict.fromkeys(self._pre_control_external + result.external_changes))
        except asyncio.CancelledError:
            raise
        except Exception:
            self._cycle_external_changes = ()

    def _observation_status(self) -> dict[str, Any]:
        observer = self.state_observer
        if observer is None:
            return {"state_observation": "DISABLED"}
        latest = observer.latest_verified()
        stored = getattr(observer, "_latest_persisted", None)
        return {
            "state_observation": "FRESH_VERIFIED" if latest is not None else "MISSING_OR_STALE",
            "state_observation_at": stored.readback_received_at.isoformat() if stored else None,
            "state_observation_kind": stored.kind if stored else None,
            "state_observation_charger": stored.charger_source if stored else None,
            "state_observation_output": stored.output_priority if stored else None,
            "state_observation_timestamp_provenance": stored.timestamp_provenance if stored else None,
            "state_observation_change_origin": stored.change_origin if stored else None,
            "state_observation_external_changes": list(self._cycle_external_changes),
            "state_observation_error": observer.last_error,
        }

    def attach_coordination_loop(self, loop: Any, *, manual_override_provider: Any = None) -> None:
        """Connect the year-round coordination loop to this observation tick."""
        self.coordination_loop = loop
        self.manual_override_provider = manual_override_provider
        loop.manual_override_provider = manual_override_provider   # live re-check at write time

    async def attempt_sbu_return(self) -> Any:
        """Expose the runtime decision while Task 0086 eligibility is absent."""
        from app.control.easun_utility_hold import UtilityHoldResult
        self._sbu_status = "BATTERY_ELIGIBILITY_UNAVAILABLE"
        return UtilityHoldResult("REFUSED", self._sbu_status)

    async def prepare_seasonal_charge(self, *, session_id: str, seasonal_request: bool = True) -> bool:
        """Persist intent, then establish and read back Utility before charging."""
        if not session_id or seasonal_request is not True:
            self._seasonal_status = "SEASONAL_REQUEST_UNVERIFIED"
            return False
        if (session_id == getattr(self, "_seasonal_session_id", None)
                and getattr(self, "_seasonal_status", "") in {
                    "REPORTED_SETTING_ONLY", "UTILITY_ALREADY_REPORTED",
                    "CHARGER_PENDING", "RESTART_RECONCILED_CHARGER_PENDING",
                    "CHARGER_READBACK_VERIFIED", "RESTART_RECONCILED_CHARGING",
                }):
            try:
                if not await self.journal.acquire():
                    self._seasonal_status = "RECOVERY_JOURNAL_LOCK_UNAVAILABLE"
                    return False
                try:
                    await self.journal.available()
                    row = await self.journal.load_recovery_session(self.executor.authorization.device_identity_digest)
                    if (not row or row.get("state_version") != 1 or row.get("session_id") != session_id
                            or row.get("phase") not in {"UTILITY_VERIFIED", "CHARGER_PENDING", "CHARGING"}):
                        self._seasonal_status = "RECOVERY_SESSION_" + str(row.get("phase") if row else "INVALID")
                        return False
                finally:
                    await self.journal.release()
            except Exception:
                self._seasonal_status = "RECOVERY_PERSISTENCE_UNAVAILABLE"
                return False
            result = await self.seasonal_executor.establish_utility(
                session_id=session_id, seasonal_request=True)
            if result.status != "VERIFIED":
                self._seasonal_status = result.reason
                return False
            return True
        # Existing state row is authoritative across restarts. A terminal or
        # uncertain phase is never silently turned into a new session.
        try:
            if not await self.journal.acquire():
                self._seasonal_status = "RECOVERY_JOURNAL_LOCK_UNAVAILABLE"
                return False
            try:
                await self.journal.available()
                row = await self.journal.load_recovery_session(self.executor.authorization.device_identity_digest)
                if row:
                    phase = row.get("phase")
                    if (row.get("state_version") != 1 or row.get("session_id") != session_id
                            or phase not in {"UTILITY_PENDING", "UTILITY_VERIFIED", "CHARGER_PENDING", "CHARGING"}):
                        self._seasonal_status = "RECOVERY_SESSION_" + str(phase or "INVALID")
                        return False
                await self.journal.save_recovery_session(
                    self.executor.authorization.device_identity_digest, session_id,
                    "UTILITY_PENDING", '{"schema_version":1}')
            finally:
                await self.journal.release()
            result = await self.seasonal_executor.establish_utility(
                session_id=session_id, seasonal_request=True)
            self._seasonal_status = result.reason
            if result.status != "VERIFIED":
                await self._persist_seasonal_phase(session_id, "UNKNOWN" if result.status == "UNKNOWN" else "BLOCKED")
                return False
            await self._persist_seasonal_phase(session_id, "UTILITY_VERIFIED")
            self._seasonal_session_id = session_id
            self._seasonal_status = "UTILITY_ALREADY_REPORTED" if result.reason == "UTILITY_ALREADY_REPORTED" else result.reason
            return True
        except asyncio.CancelledError:
            raise
        except Exception:
            self._seasonal_status = "RECOVERY_PERSISTENCE_UNAVAILABLE"
            return False

    async def _persist_seasonal_phase(self, session_id: str, phase: str) -> None:
        if not await self.journal.acquire():
            raise RuntimeError("recovery journal lock unavailable")
        try:
            await self.journal.available()
            await self.journal.save_recovery_session(
                self.executor.authorization.device_identity_digest, session_id,
                phase, '{"schema_version":1}')
        finally:
            await self.journal.release()

    async def mark_seasonal_charger_pending(self) -> None:
        session_id = getattr(self, "_seasonal_session_id", None)
        if not session_id:
            raise RuntimeError("seasonal session unavailable")
        await self._persist_seasonal_phase(session_id, "CHARGER_PENDING")
        self._seasonal_status = "CHARGER_PENDING"

    async def reconcile_seasonal_session(self) -> tuple[str | None, str]:
        """Read durable state at startup; never replay a pending command."""
        if not await self.journal.acquire():
            return None, "RECOVERY_JOURNAL_LOCK_UNAVAILABLE"
        try:
            await self.journal.available()
            row = await self.journal.load_recovery_session(self.executor.authorization.device_identity_digest)
            if row is None:
                return None, "NO_RECOVERY_SESSION"
            phase = row.get("phase")
            session_id = row.get("session_id")
            if phase in {"UTILITY_VERIFIED", "CHARGER_PENDING", "CHARGING"} and isinstance(session_id, str) and session_id:
                self._seasonal_session_id = session_id
                self._seasonal_status = "RESTART_RECONCILED_" + phase
                return session_id, self._seasonal_status
            return None, "RECOVERY_SESSION_" + str(phase or "INVALID")
        except Exception:
            return None, "RECOVERY_PERSISTENCE_UNAVAILABLE"
        finally:
            await self.journal.release()

    async def tick(self, diagnostics: Any, data: Any, *, received_at: datetime,
                   evaluated_at: datetime, fingerprint: str, policy_status: object = None) -> Any | None:
        try:
            # Keep the signed API client single-flight; these are three reads
            # for one observation, not an independent polling loop.
            catalogue = await self.transport.read_catalogue()
            charger_read = await self.transport.read_charger_setting()
            priority_read = await self.transport.read_setting()
            catalogue_verified = self._catalogue_verified(catalogue.catalogue)
            charger = ChargerObservation(
                mode=charger_mode(charger_read.value),
                observed_at=charger_read.received_at,
                provenance=ChargerProvenance.DEVICE_READBACK,
            )
            try:
                reported = parse_reported(OutputField.PRIORITY, priority_read.value)
            except ValueError:
                reported = None
            priority = SettingObservation(
                value=reported,
                observed_at=priority_read.received_at,
                catalogue_verified=catalogue_verified,
                readback_verified=reported is not None,
            )
            await self._record_observation(data, charger_value=charger_read.value, output_value=priority_read.value,
                                           received_at=priority_read.received_at, policy_status=policy_status)
            loop = self.coordination_loop
            self._loop_fingerprint = fingerprint
            preparation = None
            if loop is not None:
                # Durable state and event-write proof precede the interlock evaluation.
                preparation = await loop.prepare_cycle(charger=charger, output=priority,
                                                       policy_status=policy_status, fingerprint=fingerprint)
            decision_at = self.clock()
            diagnostics.observe_coordination(
                data, received_at=received_at, evaluated_at=decision_at,
                fingerprint=fingerprint, policy_status=policy_status,
                charger_observation=charger, priority_observation=priority,
                durable_state=preparation.durable_state if preparation is not None else None,
                persistence_available=bool(preparation is not None and preparation.persistence_available),
            )
            session_id = getattr(self, "_seasonal_session_id", None)
            if session_id and charger.mode == "solar_and_mains" and reported == "Utility":
                if getattr(self, "_seasonal_status", "") != "CHARGER_READBACK_VERIFIED":
                    await self._persist_seasonal_phase(session_id, "CHARGING")
                    self._seasonal_status = "CHARGER_READBACK_VERIFIED"
            elif (session_id and charger.mode == "solar_only"
                  and getattr(self, "_seasonal_status", "") == "CHARGER_READBACK_VERIFIED"
                  and isinstance(policy_status, dict) and policy_status.get("state") == "idle"):
                await self._persist_seasonal_phase(session_id, "COMPLETE")
                self._seasonal_status = "RECOVERY_COMPLETE"
            # No Task 0086 runtime eligibility implementation is available.
            # The SBU executor is intentionally never called from this adapter.
            coordination = {
                "sbu_return_status": "BLOCKED",
                "sbu_return_reason": "BATTERY_ELIGIBILITY_UNAVAILABLE",
                "sbu_executor_enabled": False,
                "seasonal_utility_authorization": "READY" if self.executor.authorization.ready is True else "UNAVAILABLE",
                "seasonal_recovery_status": getattr(self, "_seasonal_status", "NOT_REQUESTED"),
            }
            if loop is not None:
                coordination.update({
                    "sbu_return_status": "LOOP_CONTROLLED",
                    "sbu_return_reason": "BOUNDED_TRIAL_PATH_ONLY",
                    "sbu_executor_enabled": bool(loop.trial_authorization.ready),
                })
            if hasattr(diagnostics, "update_coordination_status"):
                diagnostics.update_coordination_status(**coordination)
            # An explicit operator override also suspends the existing Utility hold.
            hold_result = (await diagnostics.execute_utility_hold(self.executor, manual_override=True)
                           if self._manual_override_active() else
                           await diagnostics.execute_utility_hold(self.executor))
            if getattr(hold_result, "hardware_write_attempted", False) and self.state_observer is not None:
                # Refresh, persist and verify the readback immediately after the write.
                self.state_observer.expect("output", "Utility")
                try:
                    await self.state_observer.capture("POST_WRITE", data=data, command_id=hold_result.command_id)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
            if loop is not None:
                await self._loop_step(loop, diagnostics, data, received_at=received_at, charger=charger,
                                      priority=priority, policy_status=policy_status,
                                      preparation=preparation, hold_result=hold_result)
            if hasattr(diagnostics, "update_coordination_status"):
                diagnostics.update_coordination_status(**self._observation_status())
            return hold_result
        except asyncio.CancelledError:
            raise
        except Exception:
            # Diagnostics must show the failed readback; the charger tick is already complete.
            unknown_charger = ChargerObservation(provenance=ChargerProvenance.UNKNOWN)
            unknown_priority = SettingObservation()
            await self._record_observation(data, charger_value=None, output_value=None,
                                           received_at=self.clock(), policy_status=policy_status)
            loop = self.coordination_loop
            preparation = None
            if loop is not None:
                try:
                    preparation = await loop.prepare_cycle(charger=unknown_charger, output=unknown_priority,
                                                           policy_status=policy_status, fingerprint=fingerprint)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    preparation = None
            diagnostics.observe_coordination(
                data, received_at=received_at, evaluated_at=evaluated_at,
                fingerprint=fingerprint, policy_status=policy_status,
                charger_observation=unknown_charger,
                priority_observation=unknown_priority,
                durable_state=preparation.durable_state if preparation is not None else None,
                persistence_available=bool(preparation is not None and preparation.persistence_available),
            )
            if loop is not None and preparation is not None:
                # The loop still reports FAULT_HOLD and alerts; it writes nothing
                # without verified readbacks.
                self._loop_fingerprint = None
                await self._loop_step(loop, diagnostics, data, received_at=received_at, charger=unknown_charger,
                                      priority=unknown_priority, policy_status=policy_status,
                                      preparation=preparation, hold_result=None)
            if hasattr(diagnostics, "update_coordination_status"):
                diagnostics.update_coordination_status(**self._observation_status())
            return None

    @staticmethod
    def _grid_evidence(data: Any) -> bool | None:
        """Fresh AC-input presence from this response; None when not reported."""
        value = getattr(data, "ac_input_voltage", None)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
            return None
        return value > 0

    def _manual_override_active(self) -> bool:
        if self.manual_override_provider is None:
            return False
        try:
            return self.manual_override_provider() is True
        except Exception:
            return True  # an unreadable override is treated as present

    async def _loop_step(self, loop: Any, diagnostics: Any, data: Any, *, received_at: datetime,
                         charger: Any, priority: Any, policy_status: object, preparation: Any,
                         hold_result: Any) -> None:
        from app.control.dess_measurement_time import verified_measurement_time
        from app.control.inverter_coordination_loop import LoopObservation
        policy = policy_status if isinstance(policy_status, dict) else {}
        manual = self._manual_override_active()
        decision = getattr(diagnostics, "last_coordination_decision", None)
        measured_at = verified_measurement_time(data)
        observer = self.state_observer
        if observer is not None and observer.current_measurement_fresh is not True:
            measured_at = None
        obs = LoopObservation(
            now=self.clock(), received_at=received_at, measured_at=measured_at,
            battery_voltage=getattr(data, "battery_voltage", None),
            discharge_current_a=getattr(data, "battery_discharging_current", None),
            load_w=getattr(data, "output_power", None), pv_w=getattr(data, "pv_total_power", None),
            working_mode=getattr(data, "working_state", None), charger=charger, output=priority,
            policy_state=policy.get("state") if isinstance(policy.get("state"), str) else None,
            desired_charger_mode=policy.get("desired_charger_mode"),
            emergency_active=policy.get("emergency_active") is True, manual_override=manual,
            fingerprint=getattr(self, "_loop_fingerprint", None),
            external_changes=self._cycle_external_changes,
            grid_available=self._grid_evidence(data))
        try:
            status = await loop.step(obs, interlock=getattr(decision, "interlock", None), preparation=preparation,
                                     other_write_this_cycle=bool(getattr(hold_result, "hardware_write_attempted", False)),
                                     interlock_inputs=getattr(diagnostics, "last_interlock_inputs", None))
            fields = loop.status_fields(obs, status, preparation)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            fields = {"loop_phase": "FAULT_HOLD", "loop_transition_reason": "LOOP_EVALUATION_FAILED",
                      "loop_reasons": ["LOOP_EVALUATION_FAILED", type(exc).__name__]}
        if hasattr(diagnostics, "update_coordination_status"):
            diagnostics.update_coordination_status(**fields)

    @staticmethod
    def _catalogue_verified(catalogue: object) -> bool:
        if not isinstance(catalogue, dict) or catalogue.get("id") != OutputField.PRIORITY.value:
            return False
        items = catalogue.get("item")
        if not isinstance(items, list):
            return False
        pairs = [(item.get("val"), item.get("key")) for item in items
                 if isinstance(item, dict)]
        return len(pairs) == 3 and len(set(pairs)) == 3 and dict(pairs) == {
            "Utility": "0", "Solar": "1", "SBU": "2"}


__all__ = ["RuntimeUtilityHold", "build_authorization"]
