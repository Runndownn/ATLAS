"""Versioned progress contracts for current state and sampled history."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    document_digest,
    finite_number,
    json_safe,
    nonnegative_integer,
    optional_bounded_text,
    positive_integer,
    redact_text,
    sha256_digest,
    verify_record_digest,
)

PROGRESS_SCHEMA_VERSION = "1.0"


class ProgressAggregation(str, Enum):
    """Aggregation semantics for a current progress projection."""

    MONOTONIC_MAX = "monotonic_max"
    WEIGHTED_PHASE = "weighted_phase"


def _normalize_aggregation(value: ProgressAggregation | str) -> str:
    normalized = getattr(value, "value", value)
    if normalized not in {item.value for item in ProgressAggregation}:
        raise ValueError("unsupported progress aggregation")
    return normalized


@dataclass(frozen=True)
class ProgressUpdate:
    """One bounded phase report submitted to the progress service.

    ``ProgressUpdate`` is an input contract.  It does not claim a durable
    sequence; the canonical progress repository allocates that sequence when
    it accepts the update.
    """

    percent: float
    processed: int = 0
    total: int | None = None
    message: str = ""
    message_code: str | None = None
    aggregation: ProgressAggregation | str = ProgressAggregation.MONOTONIC_MAX
    history_sample_ref: str | None = None
    resource_counters: Mapping[str, int | float] = field(default_factory=dict)
    reported_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = PROGRESS_SCHEMA_VERSION
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "percent", finite_number(self.percent, field_name="percent", minimum=0.0))
        if self.percent > 100.0:
            raise ValueError("percent must not exceed 100")
        object.__setattr__(self, "processed", nonnegative_integer(self.processed, field_name="processed"))
        if self.total is not None:
            object.__setattr__(self, "total", nonnegative_integer(self.total, field_name="total"))
        if self.total is not None and self.processed > self.total:
            raise ValueError("processed must not exceed total")
        object.__setattr__(self, "message", redact_text(self.message, field_name="message", maximum=512) if self.message else "")
        object.__setattr__(self, "message_code", optional_bounded_text(self.message_code, field_name="message_code", maximum=128))
        object.__setattr__(self, "aggregation", _normalize_aggregation(self.aggregation))
        object.__setattr__(self, "history_sample_ref", optional_bounded_text(self.history_sample_ref, field_name="history_sample_ref"))
        counters = json_safe(self.resource_counters, path="resource_counters")
        if not isinstance(counters, dict):
            raise ValueError("resource_counters must be a JSON object")
        for key, value in counters.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise ValueError(f"resource_counters.{key} must be a non-negative number")
        object.__setattr__(self, "resource_counters", MappingProxyType(counters))
        object.__setattr__(self, "reported_at", aware_utc(self.reported_at, field_name="reported_at"))
        if self.schema_version != PROGRESS_SCHEMA_VERSION:
            raise ValueError(f"unsupported progress schema version {self.schema_version!r}")
        object.__setattr__(self, "record_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "percent": self.percent,
            "processed": self.processed,
            "total": self.total,
            "message": self.message,
            "message_code": self.message_code,
            "aggregation": self.aggregation,
            "history_sample_ref": self.history_sample_ref,
            "resource_counters": dict(self.resource_counters),
            "reported_at": self.reported_at.isoformat(),
            "schema_version": self.schema_version,
        }

    def to_dict(self) -> dict[str, Any]:
        result = self._unsigned_dict()
        result["record_digest"] = self.record_digest
        return result

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ProgressUpdate":
        verify_record_digest(payload)
        result = cls(
            percent=payload["percent"],
            processed=payload["processed"],
            total=payload["total"],
            message=payload.get("message", ""),
            message_code=payload.get("message_code"),
            aggregation=payload.get("aggregation", ProgressAggregation.MONOTONIC_MAX.value),
            history_sample_ref=payload.get("history_sample_ref"),
            resource_counters=payload.get("resource_counters", {}),
            reported_at=datetime.fromisoformat(payload["reported_at"]),
            schema_version=payload["schema_version"],
        )
        if result.record_digest != payload["record_digest"]:
            raise ValueError("record_digest does not match the progress update")
        return result


@dataclass(frozen=True)
class ProgressSnapshot:
    """The exact current progress projection for one phase attempt."""

    job_id: str
    phase_run_id: str
    attempt_id: str
    sequence: int
    percent: float
    processed: int
    total: int | None = None
    retry_generation: int = 0
    message: str = ""
    message_code: str | None = None
    aggregation: ProgressAggregation | str = ProgressAggregation.MONOTONIC_MAX
    history_sample_ref: str | None = None
    resource_counters: Mapping[str, int | float] = field(default_factory=dict)
    observed_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = PROGRESS_SCHEMA_VERSION
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        for field_name in ("job_id", "phase_run_id", "attempt_id"):
            object.__setattr__(self, field_name, bounded_text(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "sequence", nonnegative_integer(self.sequence, field_name="sequence"))
        object.__setattr__(self, "retry_generation", nonnegative_integer(self.retry_generation, field_name="retry_generation"))
        object.__setattr__(self, "percent", finite_number(self.percent, field_name="percent", minimum=0.0))
        if self.percent > 100.0:
            raise ValueError("percent must not exceed 100")
        object.__setattr__(self, "processed", nonnegative_integer(self.processed, field_name="processed"))
        if self.total is not None:
            object.__setattr__(self, "total", nonnegative_integer(self.total, field_name="total"))
        if self.total is not None and self.processed > self.total:
            raise ValueError("processed must not exceed total")
        object.__setattr__(self, "message", redact_text(self.message, field_name="message", maximum=512) if self.message else "")
        object.__setattr__(self, "message_code", optional_bounded_text(self.message_code, field_name="message_code", maximum=128))
        object.__setattr__(self, "aggregation", _normalize_aggregation(self.aggregation))
        object.__setattr__(self, "history_sample_ref", optional_bounded_text(self.history_sample_ref, field_name="history_sample_ref"))
        counters = json_safe(self.resource_counters, path="resource_counters")
        if not isinstance(counters, dict):
            raise ValueError("resource_counters must be a JSON object")
        for key, value in counters.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise ValueError(f"resource_counters.{key} must be a non-negative number")
        object.__setattr__(self, "resource_counters", MappingProxyType(counters))
        object.__setattr__(self, "observed_at", aware_utc(self.observed_at, field_name="observed_at"))
        if self.schema_version != PROGRESS_SCHEMA_VERSION:
            raise ValueError(f"unsupported progress schema version {self.schema_version!r}")
        object.__setattr__(self, "record_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "phase_run_id": self.phase_run_id,
            "attempt_id": self.attempt_id,
            "sequence": self.sequence,
            "retry_generation": self.retry_generation,
            "percent": self.percent,
            "processed": self.processed,
            "total": self.total,
            "message": self.message,
            "message_code": self.message_code,
            "aggregation": self.aggregation,
            "history_sample_ref": self.history_sample_ref,
            "resource_counters": dict(self.resource_counters),
            "observed_at": self.observed_at.isoformat(),
            "schema_version": self.schema_version,
        }

    def to_dict(self) -> dict[str, Any]:
        result = self._unsigned_dict()
        result["record_digest"] = self.record_digest
        return result

    def validate_monotonic_successor(self, previous: "ProgressSnapshot") -> None:
        """Reject a backward update within the same execution attempt."""

        if not isinstance(previous, ProgressSnapshot):
            raise TypeError("previous must be a ProgressSnapshot")
        if (self.job_id, self.phase_run_id, self.attempt_id) != (
            previous.job_id,
            previous.phase_run_id,
            previous.attempt_id,
        ):
            raise ValueError("progress successor must remain within one job, phase run, and attempt")
        if self.sequence <= previous.sequence:
            raise ValueError("progress sequence must increase strictly")
        if self.percent < previous.percent:
            raise ValueError("progress percent must not move backward within an attempt")
        if self.retry_generation != previous.retry_generation:
            raise ValueError("progress successor must remain within one retry generation")
        if self.aggregation != previous.aggregation:
            raise ValueError("progress aggregation must remain stable within an attempt")
        if self.processed < previous.processed:
            raise ValueError("processed count must not move backward within an attempt")
        if previous.total is not None and self.total is None:
            raise ValueError("known progress total must not become unknown")
        if previous.total is not None and self.total is not None and self.total < previous.total:
            raise ValueError("progress total must not shrink within an attempt")

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ProgressSnapshot":
        verify_record_digest(payload)
        result = cls(
            job_id=payload["job_id"],
            phase_run_id=payload["phase_run_id"],
            attempt_id=payload["attempt_id"],
            sequence=payload["sequence"],
            retry_generation=payload.get("retry_generation", 0),
            percent=payload["percent"],
            processed=payload["processed"],
            total=payload["total"],
            message=payload.get("message", ""),
            message_code=payload.get("message_code"),
            aggregation=payload.get("aggregation", ProgressAggregation.MONOTONIC_MAX.value),
            history_sample_ref=payload.get("history_sample_ref"),
            resource_counters=payload.get("resource_counters", {}),
            observed_at=datetime.fromisoformat(payload["observed_at"]),
            schema_version=payload["schema_version"],
        )
        if result.record_digest != payload["record_digest"]:
            raise ValueError("record_digest does not match the progress snapshot")
        return result


@dataclass(frozen=True)
class ProgressHistorySample:
    """A sampled history reference that never replaces current progress."""

    sample_id: str
    job_id: str
    phase_run_id: str
    attempt_id: str
    source_sequence: int
    snapshot_digest: str
    sampled_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    event_id: str | None = None
    schema_version: str = PROGRESS_SCHEMA_VERSION
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        for field_name in ("sample_id", "job_id", "phase_run_id", "attempt_id"):
            object.__setattr__(self, field_name, bounded_text(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "source_sequence", positive_integer(self.source_sequence, field_name="source_sequence"))
        object.__setattr__(self, "snapshot_digest", sha256_digest(self.snapshot_digest, field_name="snapshot_digest"))
        object.__setattr__(self, "sampled_at", aware_utc(self.sampled_at, field_name="sampled_at"))
        object.__setattr__(self, "event_id", optional_bounded_text(self.event_id, field_name="event_id"))
        if self.schema_version != PROGRESS_SCHEMA_VERSION:
            raise ValueError(f"unsupported progress schema version {self.schema_version!r}")
        object.__setattr__(self, "record_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "job_id": self.job_id,
            "phase_run_id": self.phase_run_id,
            "attempt_id": self.attempt_id,
            "source_sequence": self.source_sequence,
            "snapshot_digest": self.snapshot_digest,
            "sampled_at": self.sampled_at.isoformat(),
            "event_id": self.event_id,
            "schema_version": self.schema_version,
        }

    def to_dict(self) -> dict[str, Any]:
        result = self._unsigned_dict()
        result["record_digest"] = self.record_digest
        return result

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ProgressHistorySample":
        verify_record_digest(payload)
        result = cls(
            sample_id=payload["sample_id"],
            job_id=payload["job_id"],
            phase_run_id=payload["phase_run_id"],
            attempt_id=payload["attempt_id"],
            source_sequence=payload["source_sequence"],
            snapshot_digest=payload["snapshot_digest"],
            sampled_at=datetime.fromisoformat(payload["sampled_at"]),
            event_id=payload.get("event_id"),
            schema_version=payload["schema_version"],
        )
        if result.record_digest != payload["record_digest"]:
            raise ValueError("record_digest does not match the progress history sample")
        return result


__all__ = [
    "PROGRESS_SCHEMA_VERSION",
    "ProgressAggregation",
    "ProgressHistorySample",
    "ProgressSnapshot",
    "ProgressUpdate",
]
