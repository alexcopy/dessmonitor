"""Persistent inverter state observations (Task 0088 runtime).

Runs inside the existing DESS observation tick; there is no separate poller.
Each persisted observation records the charger-source and output-priority
readbacks, operating mode, battery/PV/load telemetry, readback quality and
timestamp provenance. An observation is appended:

- PERIODIC every ``interval_seconds`` (five minutes in production wiring);
- CHANGE immediately when a readback differs from the last one seen;
- TRIAL_MONITOR on every cycle while an SBU trial is active;
- PRE_WRITE / POST_WRITE around output writes, from a fresh readback;
- READBACK_FAILED when a readback cannot be obtained.

Only an observation that was written and read back counts as persisted. The
controller's observed state is the latest fresh, verified, persisted
observation, never a previously requested command. Missing or stale
observations yield None, which never authorizes SBU.
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from app.control.easun_output_mapping import OutputField, parse_reported

UTILITY, SBU = "Utility", "SBU"
CHARGER, OUTPUT = "charger", "output"


def _utc(value: object) -> datetime | None:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(timezone.utc)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if number == number and number not in (float("inf"), float("-inf")) else None


def _charger_mode(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = "_".join(value.strip().lower().split())
    return {"solar_only": "solar_only", "only_solar": "solar_only", "solar_and_mains": "solar_and_mains",
            "solar_and_utility": "solar_and_mains", "solar_priority": "solar_priority",
            "solar_first": "solar_priority"}.get(normalized)


def _output(value: object) -> str | None:
    try:
        return parse_reported(OutputField.PRIORITY, value) if isinstance(value, str) else None
    except ValueError:
        return None


@dataclass(frozen=True)
class StateObservation:
    observation_id: str
    kind: str
    readback_received_at: datetime
    device_measured_at: datetime | None
    timestamp_provenance: str
    charger_source: str | None
    charger_readback_quality: str
    output_priority: str | None
    output_readback_quality: str
    operating_mode: str | None
    battery_voltage_v: float | None
    battery_charge_a: float | None
    battery_discharge_a: float | None
    pv_power_w: float | None
    load_w: float | None
    change_origin: str
    changed_fields: str | None
    command_id: str | None = None

    @property
    def verified(self) -> bool:
        return (self.charger_readback_quality == "VERIFIED" and self.output_readback_quality == "VERIFIED"
                and self.charger_source is not None and self.output_priority is not None)

    def record(self, device_digest: str) -> dict[str, Any]:
        return {"observation_id": self.observation_id, "device_digest": device_digest, "kind": self.kind,
                "readback_received_at": self.readback_received_at, "device_measured_at": self.device_measured_at,
                "timestamp_provenance": self.timestamp_provenance, "charger_source": self.charger_source,
                "charger_readback_quality": self.charger_readback_quality, "output_priority": self.output_priority,
                "output_readback_quality": self.output_readback_quality, "operating_mode": self.operating_mode,
                "battery_voltage_v": self.battery_voltage_v, "battery_charge_a": self.battery_charge_a,
                "battery_discharge_a": self.battery_discharge_a, "pv_power_w": self.pv_power_w,
                "load_w": self.load_w, "change_origin": self.change_origin,
                "changed_fields": self.changed_fields, "command_id": self.command_id}

    @classmethod
    def from_record(cls, row: dict[str, Any]) -> "StateObservation | None":
        try:
            return cls(**{name: row.get(name) for name in cls.__dataclass_fields__})
        except TypeError:
            return None


@dataclass(frozen=True)
class CycleObservation:
    observation: StateObservation | None
    persisted: bool
    external_changes: tuple[str, ...]


class InverterStateObserver:
    def __init__(self, *, journal: Any, transport: Any, device_digest: str | None,
                 clock: Callable[[], datetime] | None = None, interval_seconds: float = 300.0,
                 max_age_seconds: float = 360.0, current_max_age_seconds: float = 90.0):
        if interval_seconds <= 0 or max_age_seconds < interval_seconds:
            raise ValueError("observation max age must cover the periodic interval")
        self.journal, self.transport, self.device_digest = journal, transport, device_digest
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.interval_seconds, self.max_age_seconds = interval_seconds, max_age_seconds
        self._latest_persisted: StateObservation | None = None
        self._loaded = False
        # Change baseline = last PERSISTED verified readback. It never advances
        # on a failed write, so an unrecorded change keeps being detected.
        self._last_seen: tuple[str | None, str | None] | None = None
        self._expected: dict[str, str] = {}
        self.last_error: str | None = None
        self.current_max_age_seconds = current_max_age_seconds
        self.current: StateObservation | None = None       # this cycle's readback
        self.current_persisted = False
        self.current_external_changes: tuple[str, ...] = ()
        self.current_measurement_fresh = False
        self._current_source_received_at: datetime | None = None
        self._current_measurement_at: datetime | None = None
        # A charger value set externally (phone app) is respected: no
        # discretionary write may revert it until the readback changes again.
        self.external_charger_value: str | None = None
        self._last_periodic_at: datetime | None = None      # cadence of the 5-minute series

    # -- expectations for change classification ------------------------------

    def expect(self, field: str, value: str) -> None:
        """Register a value our own command is about to set (cleared once observed)."""
        self._expected[field] = value

    # -- reads ----------------------------------------------------------------

    def latest_verified(self, now: datetime | None = None, *, max_age_seconds: float | None = None) -> StateObservation | None:
        current = _utc(now) or _utc(self.clock())
        latest = self._latest_persisted
        limit = self.max_age_seconds if max_age_seconds is None else max_age_seconds
        if latest is None or not latest.verified or current is None:
            return None
        age = (current - latest.readback_received_at).total_seconds()
        return latest if 0 <= age <= limit else None

    def current_verified(self, now: datetime | None = None) -> StateObservation | None:
        """This cycle's verified readback (never an old database snapshot)."""
        current = _utc(now) or _utc(self.clock())
        observation = self.current
        if observation is None or not observation.verified or current is None:
            return None
        age = (current - observation.readback_received_at).total_seconds()
        return observation if 0 <= age <= self.current_max_age_seconds else None

    def controller_charger_mode(self) -> str | None:
        """Observed charger source for BatteryChargeController: current-cycle readback only."""
        observation = self.current_verified()
        return observation.charger_source if observation is not None else None

    # -- persistence ----------------------------------------------------------

    async def _with_lock(self, operation: Callable[[], Any]) -> Any:
        if not await self.journal.acquire():
            raise RuntimeError("journal lock unavailable")
        try:
            await self.journal.available()
            return await operation()
        finally:
            await self.journal.release()

    async def _load_latest(self) -> None:
        if self._loaded or self.device_digest is None:
            return
        try:
            row = await self._with_lock(lambda: self.journal.load_latest_state_observation(self.device_digest))
            restored = StateObservation.from_record(row) if row else None
            if restored is not None:
                restored = StateObservation(**{**restored.__dict__,
                                               "readback_received_at": _utc(restored.readback_received_at),
                                               "device_measured_at": _utc(restored.device_measured_at)})
                self._latest_persisted = restored
                if restored.verified:
                    self._last_seen = (restored.charger_source, restored.output_priority)
            self._loaded = True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_error = type(exc).__name__

    async def _persist(self, observation: StateObservation) -> bool:
        if self.device_digest is None:
            self.last_error = "DEVICE_IDENTITY_UNAVAILABLE"
            return False
        record = observation.record(self.device_digest)

        async def op() -> bool:
            await self.journal.append_state_observation(record)
            stored = await self.journal.load_state_observation(observation.observation_id)
            return bool(stored) and all(stored.get(key) == value for key, value in record.items()
                                        if not isinstance(value, datetime)) and all(
                _utc(stored.get(key)) == value for key, value in record.items() if isinstance(value, datetime))
        try:
            confirmed = bool(await self._with_lock(op))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_error = type(exc).__name__
            return False
        if confirmed:
            self._latest_persisted = observation
            self.last_error = None
            if observation.verified:
                self._last_seen = (observation.charger_source, observation.output_priority)
        else:
            self.last_error = "OBSERVATION_NOT_CONFIRMED"
        return confirmed

    # -- construction ---------------------------------------------------------

    def _build(self, kind: str, *, received_at: datetime, charger_value: object, output_value: object,
               data: Any, measured_at: datetime | None, change_origin: str, changed: tuple[str, ...],
               command_id: str | None = None) -> StateObservation:
        charger = _charger_mode(charger_value)
        output = _output(output_value)
        material = "|".join((self.device_digest or "", kind, received_at.isoformat(), str(charger), str(output)))
        return StateObservation(
            observation_id=hashlib.sha256(material.encode("utf-8")).hexdigest(),
            kind=kind, readback_received_at=received_at, device_measured_at=_utc(measured_at),
            timestamp_provenance=("DEVICE_TIME_VERIFIED_UNDER_CONTRACT" if _utc(measured_at) is not None
                                  else "RECEIPT_TIME_ONLY"),
            charger_source=charger, charger_readback_quality="VERIFIED" if charger else "UNAVAILABLE",
            output_priority=output, output_readback_quality="VERIFIED" if output else "UNAVAILABLE",
            operating_mode=getattr(data, "working_state", None) if isinstance(getattr(data, "working_state", None), str) else None,
            battery_voltage_v=_number(getattr(data, "battery_voltage", None)),
            battery_charge_a=_number(getattr(data, "battery_charging_current", None)),
            battery_discharge_a=_number(getattr(data, "battery_discharging_current", None)),
            pv_power_w=_number(getattr(data, "pv_total_power", None)),
            load_w=_number(getattr(data, "output_power", None)),
            change_origin=change_origin, changed_fields=",".join(changed) or None, command_id=command_id)

    def _classify(self, charger: str | None, output: str | None,
                  desired_charger: str | None) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
        if self._last_seen is None or charger is None or output is None:
            return "UNKNOWN" if self._last_seen is None else "NONE", (), ()
        changed, external = [], []
        for field, before, after in ((CHARGER, self._last_seen[0], charger), (OUTPUT, self._last_seen[1], output)):
            if before == after:
                continue
            changed.append(field)
            expected = self._expected.get(field) == after or (field == CHARGER and desired_charger == after)
            if not expected:
                external.append(field)
        if not changed:
            return "NONE", (), ()
        return ("EXTERNAL_UNCOMMANDED" if external else "EXPECTED_COMMAND"), tuple(changed), tuple(external)

    # -- per-cycle and around-write capture -------------------------------------

    async def record_cycle(self, *, data: Any, charger_value: object, output_value: object,
                           received_at: datetime, measured_at: datetime | None,
                           desired_charger: str | None, trial_active: bool,
                           always_persist: bool = False,
                           source_received_at: datetime | None = None) -> CycleObservation:
        """Classify this tick's readbacks and persist when due (or always, pre-control)."""
        await self._load_latest()
        now = _utc(received_at) or _utc(self.clock())
        source_at = _utc(source_received_at) or now
        measured = _utc(measured_at)
        latest_measured = _utc(self._latest_persisted.device_measured_at) if self._latest_persisted else None
        same_source_observation = (source_at is not None and source_at == self._current_source_received_at
                                   and measured == self._current_measurement_at)
        self.current_measurement_fresh = bool(
            measured is not None and (
                (same_source_observation and self.current_measurement_fresh)
                or latest_measured is None or measured > latest_measured))
        self._current_source_received_at = source_at
        self._current_measurement_at = measured
        # Preserve the reported device timestamp even when it is repeated.
        # Freshness is carried separately in current_measurement_fresh; clearing
        # it here would erase the comparison baseline after a command readback.
        measured_at = measured
        charger, output = _charger_mode(charger_value), _output(output_value)
        if charger is None or output is None:
            failed = self._build("READBACK_FAILED", received_at=now, charger_value=charger_value,
                                 output_value=output_value, data=data, measured_at=measured_at,
                                 change_origin="UNKNOWN", changed=())
            await self._persist(failed)
            self.current, self.current_persisted, self.current_external_changes = failed, False, ()
            return CycleObservation(failed, False, ())
        origin, changed, external = self._classify(charger, output, desired_charger)
        latest = self._latest_persisted
        due = (self._last_periodic_at is None
               or (now - self._last_periodic_at).total_seconds() >= self.interval_seconds)
        kind = ("CHANGE" if changed else "TRIAL_MONITOR" if trial_active else "PERIODIC" if due
                else "PRE_CONTROL" if always_persist else "PERIODIC")
        observation = self._build(kind, received_at=now, charger_value=charger_value, output_value=output_value,
                                  data=data, measured_at=measured_at, change_origin=origin, changed=changed)
        persisted = False
        if always_persist or changed or trial_active or due or not (latest and latest.verified):
            persisted = await self._persist(observation)   # advances the baseline only on success
            if persisted and kind == "PERIODIC":
                self._last_periodic_at = now
        if persisted or not changed:
            self._expected.clear()
        if CHARGER in changed and persisted:
            self.external_charger_value = charger if CHARGER in external else None
        self.current, self.current_persisted, self.current_external_changes = observation, persisted, external
        return CycleObservation(observation, persisted, external)

    async def refresh_current(self, *, data: Any, received_at: datetime, measured_at: datetime | None,
                              desired_charger: str | None, trial_active: bool) -> CycleObservation:
        """Pre-control readback on the existing poll: obtained and persisted before decisions."""
        try:
            charger_read = await self.transport.read_charger_setting()
            output_read = await self.transport.read_setting()
            charger_value, output_value = charger_read.value, output_read.value
            received = _utc(output_read.received_at) or _utc(received_at)
        except asyncio.CancelledError:
            raise
        except Exception:
            charger_value = output_value = None
            received = _utc(received_at) or _utc(self.clock())
        # Current-cycle evidence is persisted before any decision (PRE_CONTROL rows);
        # the 5-minute PERIODIC series is unchanged.
        return await self.record_cycle(data=data, charger_value=charger_value, output_value=output_value,
                                       received_at=received, measured_at=measured_at,
                                       desired_charger=desired_charger, trial_active=trial_active,
                                       always_persist=True, source_received_at=received_at)

    async def capture(self, kind: str, *, data: Any = None, command_id: str | None = None,
                      measured_at: datetime | None = None) -> StateObservation | None:
        """Fresh charger and output readback through the existing transport, persisted."""
        await self._load_latest()
        try:
            charger_read = await self.transport.read_charger_setting()
            output_read = await self.transport.read_setting()
            charger_value, output_value = charger_read.value, output_read.value
            received = _utc(output_read.received_at) or _utc(self.clock())
        except asyncio.CancelledError:
            raise
        except Exception:
            charger_value = output_value = None
            received = _utc(self.clock())
        charger, output = _charger_mode(charger_value), _output(output_value)
        origin, changed, _ = self._classify(charger, output, None)
        observation = self._build(kind if charger and output else "READBACK_FAILED", received_at=received,
                                  charger_value=charger_value, output_value=output_value, data=data,
                                  measured_at=measured_at, change_origin=origin if charger and output else "UNKNOWN",
                                  changed=changed, command_id=command_id)
        persisted = await self._persist(observation)
        if observation.verified:
            self.current, self.current_persisted = observation, persisted
        if not persisted or not observation.verified:
            return None
        self._expected.clear()
        return observation


SOLAR_AND_MAINS_MODE, SOLAR_ONLY_MODE = "solar_and_mains", "solar_only"
# Automatic attempts for one post-emergency Solar-only release. Each further
# attempt needs a fresh readback proving the previous one did not apply.
RELEASE_MAX_ATTEMPTS = 3


class ChargerCommandGuard:
    """Durable intent, fresh pre/post readback and uncertainty latch for charger writes.

    Used by BatteryChargeController immediately around ``set_charger_source``.
    Intents and outcomes are append-only runtime events (CHARGER_INTENT and
    CHARGER_OUTCOME). An intent without a verified outcome stays unresolved.
    That blocks any retry or opposing charger command until an operator
    reconciles it against a fresh readback. Emergency charging (Solar + mains
    while the emergency condition holds) keeps precedence, and a precedence
    write is always reported.
    """

    def __init__(self, *, observer: InverterStateObserver, journal: Any, device_digest: str | None):
        self.observer, self.journal, self.device_digest = observer, journal, device_digest
        self.pending: dict[str, Any] | None = None   # in-memory copy of the open intent
        self.current_pending: dict[str, Any] | None = None   # open grid-current intent
        self.last_reason: str | None = None
        self.current_reason: str | None = None
        self.alerts: tuple[str, ...] = ()
        self.durable_alerts: list[str] = []          # also appended as OPERATOR_ALERT events

    async def _alert(self, reason: str, detail: dict[str, Any] | None = None) -> None:
        """Durable operator alert (best effort); always kept in memory for diagnostics."""
        if reason in self.durable_alerts:
            return
        self.durable_alerts.append(reason)
        await self._append("OPERATOR_ALERT", {"reason": reason, **(detail or {}),
                                              "at": (_utc(self.observer.clock()) or datetime.now(timezone.utc)).isoformat()})

    async def _locked(self, operation: Callable[[], Any]) -> Any:
        if not await self.journal.acquire():
            raise RuntimeError("journal lock unavailable")
        try:
            await self.journal.available()
            return await operation()
        finally:
            await self.journal.release()

    async def _append(self, kind: str, payload: dict[str, Any]) -> bool:
        import json
        text = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        event_id = hashlib.sha256((kind + text).encode("utf-8")).hexdigest()

        async def op() -> bool:
            await self.journal.append_runtime_event(event_id, self.device_digest, kind, None, text)
            return await self.journal.confirm_runtime_event(event_id, self.device_digest, kind, text) is True
        try:
            return bool(await self._locked(op))
        except asyncio.CancelledError:
            raise
        except Exception:
            return False

    async def unresolved_intent(self) -> dict[str, Any] | None:
        """The open charger intent, durable or in memory. A store failure counts as unresolved."""
        try:
            intent = await self._locked(lambda: open_charger_intent(self.journal, self.device_digest))
        except asyncio.CancelledError:
            raise
        except Exception:
            # Store unreadable: the in-memory intent (or an unknown one) stays open.
            return self.pending or {"command_id": None, "reason": "CHARGER_JOURNAL_UNAVAILABLE"}
        if intent is None and self.pending is not None and self.pending.get("in_memory_only"):
            return self.pending
        self.pending = intent
        return intent

    async def before_write(self, desired: str, *, emergency: bool, release_escalation: bool) -> tuple[bool, str]:
        alerts: list[str] = []
        attempt = 1
        open_intent = await self.unresolved_intent()
        if open_intent is not None:
            if emergency and desired == SOLAR_AND_MAINS_MODE:
                alerts.append("EMERGENCY_OVERRIDES_UNCERTAIN_CHARGER_COMMAND")
            elif desired == SOLAR_ONLY_MODE and open_intent.get("desired") == SOLAR_ONLY_MODE:
                attempt = int(open_intent.get("attempt", 1)) + 1
                exhausted = attempt > RELEASE_MAX_ATTEMPTS
                # Exhausted: the intent stays open (operator intervention) unless
                # a fresh readback proves the release applied after all.
                verdict = await self._reconcile_release_by_readback(open_intent, close_not_applied=not exhausted)
                if verdict == "APPLIED":
                    return self._refuse("ALREADY_SOLAR_ONLY")
                if exhausted:
                    await self._alert("RELEASE_ATTEMPTS_EXHAUSTED_OPERATOR_INTERVENTION_REQUIRED",
                                      {"command_id": open_intent.get("command_id"), "attempts": attempt - 1})
                    return self._refuse("RELEASE_ATTEMPTS_EXHAUSTED_OPERATOR_INTERVENTION_REQUIRED")
                if verdict != "NOT_APPLIED":
                    await self._alert("RELEASE_UNCERTAIN_OPERATOR_INTERVENTION_REQUIRED",
                                      {"command_id": open_intent.get("command_id")})
                    return self._refuse("UNRESOLVED_CHARGER_COMMAND_RECONCILIATION_REQUIRED")
                alerts.append("RELEASE_RETRY_%d_OF_%d_AFTER_READBACK" % (attempt, RELEASE_MAX_ATTEMPTS))
            else:
                return self._refuse("UNRESOLVED_CHARGER_COMMAND_RECONCILIATION_REQUIRED")
        pre = await self.observer.capture("PRE_WRITE")
        if pre is None:
            if emergency and desired == SOLAR_AND_MAINS_MODE:
                alerts.append("EMERGENCY_WRITE_WITHOUT_PERSISTED_OBSERVATION")
            elif release_escalation and desired == SOLAR_ONLY_MODE:
                current = self.observer.current_verified()
                if current is None:
                    return self._refuse("EMERGENCY_RELEASE_BLOCKED_NO_FRESH_READBACK")
                alerts.append("RELEASE_ESCALATED_WITHOUT_PERSISTED_OBSERVATION")
            else:
                return self._refuse("PRE_WRITE_OBSERVATION_UNAVAILABLE")
        observed = pre.charger_source if pre is not None else (
            self.observer.current_verified().charger_source if self.observer.current_verified() else None)
        if observed == desired:
            return self._refuse("ALREADY_" + desired.upper())
        external = self.observer.external_charger_value
        if (not emergency and observed is not None
                and (external == observed or CHARGER in self.observer.current_external_changes)):
            return self._refuse("EXTERNAL_CHARGER_SETTING_RESPECTED")
        command_id = hashlib.sha256("|".join((self.device_digest or "", desired, str(observed),
                                              (pre.readback_received_at.isoformat() if pre else "")))
                                    .encode("utf-8")).hexdigest()
        intent = {"command_id": command_id, "desired": desired, "previous": observed, "attempt": attempt,
                  "emergency": bool(emergency), "release_escalation": bool(release_escalation)}
        if not await self._append("CHARGER_INTENT", intent):
            if not (emergency or release_escalation):
                return self._refuse("CHARGER_INTENT_NOT_PERSISTED")
            alerts.append("CHARGER_INTENT_HELD_IN_MEMORY_ONLY")
            intent = dict(intent, in_memory_only=True)
        self.pending = intent
        self.observer.expect(CHARGER, desired)
        self.alerts = tuple(alerts)
        self.last_reason = "CHARGER_WRITE_AUTHORIZED"
        return True, ",".join(alerts) or "CHARGER_WRITE_AUTHORIZED"

    def _refuse(self, reason: str) -> tuple[bool, str]:
        self.last_reason = reason
        return False, reason

    async def after_write(self, desired: str, *, error: bool) -> str:
        intent = self.pending
        if intent is None:
            return "NO_INTENT"
        post = await self.observer.capture("POST_WRITE", command_id=intent["command_id"])
        if post is not None and post.charger_source == desired:
            # A fresh readback of the target proves execution, even if the
            # request itself reported an error (acknowledgement lost).
            status = "VERIFIED_BY_READBACK" if error else "VERIFIED"
            if await self._append("CHARGER_OUTCOME", {"command_id": intent["command_id"], "status": status,
                                                      "observed": post.charger_source}):
                self.pending = None
                self.last_reason = "CHARGER_WRITE_VERIFIED"
                return self.last_reason
            self.last_reason = "CHARGER_OUTCOME_NOT_PERSISTED_UNCERTAIN"
            return self.last_reason
        # The command may have executed: keep the intent open (no retry, no opposing command).
        self.last_reason = "CHARGER_COMMAND_UNCERTAIN_RECONCILIATION_REQUIRED"
        await self._alert("CHARGER_COMMAND_UNCERTAIN", {"command_id": intent["command_id"], "desired": desired})
        return self.last_reason

    async def _reconcile_release_by_readback(self, intent: dict[str, Any], *, close_not_applied: bool = True) -> str:
        """APPLIED / NOT_APPLIED / UNKNOWN for an open release intent, from a fresh readback.

        Only a fresh verified readback counts. Each verdict is journaled, so an
        automatic further attempt always follows durable evidence.
        """
        current = await self.observer.capture("PRE_WRITE") or self.observer.current_verified()
        if current is None:
            return "UNKNOWN"
        if current.charger_source == SOLAR_ONLY_MODE:
            await self._append("CHARGER_OUTCOME", {"command_id": intent.get("command_id"),
                                                   "status": "VERIFIED_BY_READBACK", "observed": SOLAR_ONLY_MODE})
            self.pending = None
            return "APPLIED"
        if current.charger_source == intent.get("previous"):
            if not close_not_applied:
                return "NOT_APPLIED"
            await self._append("CHARGER_OUTCOME", {"command_id": intent.get("command_id"),
                                                   "status": "NOT_APPLIED_BY_READBACK",
                                                   "observed": current.charger_source})
            self.pending = None
            return "NOT_APPLIED"
        return "UNKNOWN"

    async def _open_current_intent(self) -> dict[str, Any] | None:
        try:
            intent = await self._locked(lambda: open_intent(self.journal, self.device_digest,
                                                            "GRID_CURRENT_INTENT", "GRID_CURRENT_OUTCOME"))
        except asyncio.CancelledError:
            raise
        except Exception:
            return self.current_pending or {"command_id": None, "reason": "GRID_CURRENT_JOURNAL_UNAVAILABLE"}
        if intent is None and self.current_pending is not None and self.current_pending.get("in_memory_only"):
            return self.current_pending
        self.current_pending = intent
        return intent

    async def _current_readback_matches(self, field: str, key: str) -> bool | None:
        """True/False from a fresh readback mapped via the field's catalogue; None when unavailable."""
        transport = self.observer.transport
        try:
            readback = await transport.read_control_value(field)
            if readback.value == key:
                return True
            items = await transport.read_control_catalogue(field)
        except asyncio.CancelledError:
            raise
        except Exception:
            return None
        matches = [item.get("key") for item in items if item.get("val") == readback.value]
        if len(matches) != 1:
            return None
        return matches[0] == key

    async def before_current_write(self, field: str, key: str, *, emergency: bool) -> tuple[bool, str]:
        """Grid-current assertion: durable intent first; never retry an uncertain write blindly."""
        open_current = await self._open_current_intent()
        if open_current is not None:
            if open_current.get("command_id") is not None:
                matched = await self._current_readback_matches(field, key)
                if matched is True and open_current.get("key") == key:
                    await self._append("GRID_CURRENT_OUTCOME", {"command_id": open_current["command_id"],
                                                                "status": "VERIFIED_BY_READBACK"})
                    self.current_pending = None
                    self.current_reason = "GRID_CURRENT_VERIFIED_BY_READBACK"
                    return False, self.current_reason
            # Possibly executed and not proven: no automatic retry, not even in an
            # emergency (the charger-source write is never blocked by this).
            self.current_reason = "GRID_CURRENT_UNCERTAIN_OPERATOR_RECONCILIATION_REQUIRED"
            await self._alert(self.current_reason, {"command_id": open_current.get("command_id")})
            return False, self.current_reason
        matched = await self._current_readback_matches(field, key)
        if matched is True:
            self.current_reason = "GRID_CURRENT_ALREADY_SET"
            return False, self.current_reason
        command_id = hashlib.sha256("|".join((self.device_digest or "", field, key,
                                              (_utc(self.observer.clock()) or datetime.now(timezone.utc)).isoformat()))
                                    .encode("utf-8")).hexdigest()
        intent = {"command_id": command_id, "field": field, "key": key, "emergency": bool(emergency)}
        if not await self._append("GRID_CURRENT_INTENT", intent):
            if not emergency:
                self.current_reason = "GRID_CURRENT_INTENT_NOT_PERSISTED"
                return False, self.current_reason
            intent = dict(intent, in_memory_only=True)
            await self._alert("GRID_CURRENT_INTENT_HELD_IN_MEMORY_ONLY", {"command_id": command_id})
        self.current_pending = intent
        self.current_reason = "GRID_CURRENT_WRITE_AUTHORIZED"
        return True, self.current_reason

    async def after_current_write(self, field: str, key: str, *, error: bool) -> bool:
        intent = self.current_pending
        if intent is None:
            return False
        matched = None if error else await self._current_readback_matches(field, key)
        if matched is True and await self._append("GRID_CURRENT_OUTCOME", {"command_id": intent["command_id"],
                                                                           "status": "VERIFIED"}):
            self.current_pending = None
            self.current_reason = "GRID_CURRENT_VERIFIED"
            return True
        self.current_reason = "GRID_CURRENT_UNCERTAIN_OPERATOR_RECONCILIATION_REQUIRED"
        await self._alert(self.current_reason, {"command_id": intent["command_id"], "write_error": bool(error)})
        return False


async def _append_event(journal: Any, device_digest: str, kind: str, payload: dict[str, Any]) -> bool:
    import json
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    event_id = hashlib.sha256((kind + text).encode("utf-8")).hexdigest()
    await journal.append_runtime_event(event_id, device_digest, kind, None, text)
    return await journal.confirm_runtime_event(event_id, device_digest, kind, text) is True


async def open_charger_intent(journal: Any, device_digest: str | None) -> dict[str, Any] | None:
    """Latest CHARGER_INTENT without a matching CHARGER_OUTCOME (journal lock held by caller)."""
    return await open_intent(journal, device_digest, "CHARGER_INTENT", "CHARGER_OUTCOME")


async def open_intent(journal: Any, device_digest: str | None, intent_kind: str,
                      outcome_kind: str) -> dict[str, Any] | None:
    import json
    intent_raw = await journal.load_latest_runtime_event(device_digest, intent_kind)
    outcome_raw = await journal.load_latest_runtime_event(device_digest, outcome_kind)
    intent = json.loads(intent_raw) if intent_raw else None
    outcome = json.loads(outcome_raw) if outcome_raw else None
    if intent and not (outcome and outcome.get("command_id") == intent.get("command_id")):
        return intent
    return None


async def load_operator_override(journal: Any, device_digest: str | None) -> bool:
    """Explicit operator override (journal lock held by caller). Unreadable counts as active."""
    import json
    try:
        raw = await journal.load_latest_runtime_event(device_digest, "OPERATOR_OVERRIDE")
        return bool(raw) and json.loads(raw).get("active") is True
    except asyncio.CancelledError:
        raise
    except Exception:
        return True


async def set_operator_override(journal: Any, device_digest: str, *, active: bool, reason: str,
                                at: datetime) -> bool:
    """Operator procedure (CLI): durable override record. Issues no inverter command."""
    if type(active) is not bool or not isinstance(reason, str) or not reason.strip():
        return False
    if not await journal.acquire():
        return False
    try:
        await journal.available()
        return await _append_event(journal, device_digest, "OPERATOR_OVERRIDE",
                                   {"active": active, "reason": reason[:200], "at": at.isoformat()})
    finally:
        await journal.release()


async def operator_reconcile_charger(journal: Any, transport: Any, device_digest: str, *, command_id: str,
                                     note: str) -> tuple[bool, str]:
    """Operator procedure (CLI): close one uncertain charger command against a fresh readback.

    The readback is read-only and recorded with the outcome. Nothing is resent,
    and an observation alone never clears an intent without this explicit step.
    """
    if not isinstance(note, str) or not note.strip():
        return False, "OPERATOR_NOTE_REQUIRED"
    try:
        readback = await transport.read_charger_setting()
    except asyncio.CancelledError:
        raise
    except Exception:
        return False, "FRESH_READBACK_REQUIRED"
    observed = _charger_mode(readback.value)
    if observed is None:
        return False, "FRESH_READBACK_REQUIRED"
    if not await journal.acquire():
        return False, "JOURNAL_LOCK_UNAVAILABLE"
    try:
        await journal.available()
        intent = await open_charger_intent(journal, device_digest)
        if intent is None or intent.get("command_id") != command_id:
            return False, "NO_MATCHING_UNRESOLVED_INTENT"
        ok = await _append_event(journal, device_digest, "CHARGER_OUTCOME", {
            "command_id": command_id, "status": "OPERATOR_RECONCILED", "observed": observed,
            "observed_at": _utc(readback.received_at).isoformat() if _utc(readback.received_at) else None,
            "note": note[:200]})
    finally:
        await journal.release()
    return (True, "RECONCILED_OBSERVED_" + observed.upper()) if ok else (False, "RECONCILIATION_NOT_PERSISTED")


async def operator_reconcile_trial(journal: Any, transport: Any, device_digest: str, *, command_id: str,
                                   note: str) -> tuple[bool, str]:
    """Operator procedure (CLI): confirm an unconfirmed bounded trial against a fresh readback.

    Recorded only when the read-only output readback shows SBU. If it shows
    Utility, the loop already ends the trial itself and nothing is recorded.
    """
    if not isinstance(note, str) or not note.strip():
        return False, "OPERATOR_NOTE_REQUIRED"
    try:
        readback = await transport.read_setting()
    except asyncio.CancelledError:
        raise
    except Exception:
        return False, "FRESH_READBACK_REQUIRED"
    observed = _output(readback.value)
    if observed != SBU:
        return False, "OUTPUT_NOT_SBU_" + str(observed).upper()
    if not await journal.acquire():
        return False, "JOURNAL_LOCK_UNAVAILABLE"
    try:
        await journal.available()
        ok = await _append_event(journal, device_digest, "TRIAL_RECONCILED", {
            "command_id": command_id, "observed": observed, "note": note[:200],
            "observed_at": _utc(readback.received_at).isoformat() if _utc(readback.received_at) else None})
    finally:
        await journal.release()
    return (True, "TRIAL_CONFIRMED_BY_OPERATOR") if ok else (False, "RECONCILIATION_NOT_PERSISTED")


__all__ = ["ChargerCommandGuard", "CycleObservation", "InverterStateObserver", "StateObservation",
           "load_operator_override", "open_charger_intent", "open_intent", "operator_reconcile_charger",
           "operator_reconcile_trial", "set_operator_override"]
