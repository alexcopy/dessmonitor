"""Measurement-time provenance for DESS observations (Task 0088, B1).

DESS ``Timestamp``/``gts`` semantics are not established by any repository
evidence. A device measurement time is therefore produced only under an
explicitly commissioned ``MeasurementTimeContract``. Without a contract the
result is always unverified. Receipt time is never substituted for
measurement time.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass(frozen=True)
class MeasurementTimeContract:
    """Commissioned interpretation of ``DeviceData.timestamp``."""

    format: str
    timezone: str
    max_latency_seconds: float
    contract_reference: str

    def __post_init__(self) -> None:
        if not isinstance(self.format, str) or "%" not in self.format:
            raise ValueError("measurement-time format must be a strptime pattern")
        if not isinstance(self.timezone, str) or not self.timezone:
            raise ValueError("measurement-time timezone is required")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("measurement-time timezone is not resolvable") from exc
        value = self.max_latency_seconds
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or value <= 0:
            raise ValueError("max_latency_seconds must be positive")
        if not isinstance(self.contract_reference, str) or not self.contract_reference:
            raise ValueError("contract_reference is required")


@dataclass(frozen=True)
class MeasurementTimeResult:
    verified: bool
    observed_at: datetime | None
    reason: str
    contract_reference: str | None = None

    def __post_init__(self) -> None:
        if self.verified and (self.observed_at is None or self.observed_at.tzinfo is None):
            raise ValueError("a verified measurement time must be timezone-aware")
        if not self.verified and self.observed_at is not None:
            raise ValueError("an unverified result carries no measurement time")


def parse_measurement_time(raw: object, contract: MeasurementTimeContract | None, *,
                           received_at: datetime) -> MeasurementTimeResult:
    """Return a verified measurement time or a specific reason; never guess."""
    if not isinstance(received_at, datetime) or received_at.tzinfo is None:
        raise ValueError("received_at must be timezone-aware")
    if contract is None:
        return MeasurementTimeResult(False, None, "CONTRACT_UNCONFIGURED")
    if not isinstance(raw, str) or not raw.strip():
        return MeasurementTimeResult(False, None, "TIMESTAMP_MISSING", contract.contract_reference)
    try:
        naive = datetime.strptime(raw.strip(), contract.format)
    except ValueError:
        return MeasurementTimeResult(False, None, "TIMESTAMP_FORMAT_MISMATCH", contract.contract_reference)
    if naive.tzinfo is not None:
        return MeasurementTimeResult(False, None, "TIMESTAMP_ZONE_AMBIGUOUS", contract.contract_reference)
    observed = naive.replace(tzinfo=ZoneInfo(contract.timezone)).astimezone(timezone.utc)
    latency = (received_at.astimezone(timezone.utc) - observed).total_seconds()
    if latency < 0:
        return MeasurementTimeResult(False, None, "TIMESTAMP_IN_FUTURE", contract.contract_reference)
    if latency > contract.max_latency_seconds:
        return MeasurementTimeResult(False, None, "TRANSPORT_LATENCY_EXCEEDED", contract.contract_reference)
    return MeasurementTimeResult(True, observed, "VERIFIED_UNDER_CONTRACT", contract.contract_reference)


class MeasurementTimeApplier:
    """Populate ``device_observed_at`` only from a verified, strictly newer value."""

    def __init__(self, contract: MeasurementTimeContract | None):
        self.contract = contract
        self._last: datetime | None = None

    def apply(self, data: object, *, received_at: datetime) -> MeasurementTimeResult:
        result = parse_measurement_time(getattr(data, "timestamp", None), self.contract,
                                        received_at=received_at)
        if result.verified and self._last is not None and result.observed_at <= self._last:
            result = MeasurementTimeResult(False, None, "TIMESTAMP_DUPLICATE_OR_NON_MONOTONIC",
                                           result.contract_reference)
        if result.verified:
            self._last = result.observed_at
        try:
            setattr(data, "device_observed_at", result.observed_at.isoformat() if result.verified else None)
            setattr(data, "measurement_time_result", result)
        except AttributeError:
            pass
        return result


def verified_measurement_time(data: object) -> datetime | None:
    """Return a measurement time only when this module verified it."""
    result = getattr(data, "measurement_time_result", None)
    if type(result) is not MeasurementTimeResult or not result.verified:
        return None
    stamp = getattr(data, "device_observed_at", None)
    if stamp != result.observed_at.isoformat():
        return None
    return result.observed_at


__all__ = ["MeasurementTimeApplier", "MeasurementTimeContract", "MeasurementTimeResult",
           "parse_measurement_time", "verified_measurement_time"]
