"""Deterministic retry, deadline, timeout, and recovery scheduling policy.

The policy in this module is deliberately side-effect free.  It turns a
durable operation observation into one bounded decision.  Persistence and
lifecycle mutation are owned by the recovery repository/coordinator layers;
callers must not sleep, retry, or create a successor from an exception alone.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any

from atlas.errors import AtlasError, AtlasErrorCategory
from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    document_digest,
    finite_number,
    positive_integer,
    sha256_digest,
    verify_record_digest,
)
from atlas.recovery.semantics import (
    OperationSemanticsRegistry,
    RecoveryDisposition,
)


RETRY_POLICY_SCHEMA_VERSION = "1.0"
_VERSION_RE = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){1,2}$")
_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,127}$")
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


class RetryDisposition(str, Enum):
    """The action that a coordinator may take after a failed observation."""

    RETRY = "retry"
    TERMINAL = "terminal"
    BLOCKED = "blocked"
    RECONCILIATION_REQUIRED = "reconciliation_required"
    EXHAUSTED = "exhausted"
    CANCELLED = "cancelled"
    PAUSED = "paused"


class RetryScheduleState(str, Enum):
    """Durable state of a retry schedule, independent of attempt state."""

    SCHEDULED = "scheduled"
    CLAIMED = "claimed"
    CANCELLED = "cancelled"
    COMPLETED = "completed"
    EXHAUSTED = "exhausted"


def _token(value: object, *, field_name: str, maximum: int = 128) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=maximum)
    if _TOKEN_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be a lowercase ATLAS token")
    return normalized


def _version(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=32)
    if _VERSION_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be a numeric version")
    return normalized


def _digest(value: object, *, field_name: str) -> str:
    normalized = sha256_digest(value, field_name=field_name)
    if _SHA256_HEX.fullmatch(normalized) is None:  # pragma: no cover - sha256_digest already enforces this
        raise ValueError(f"{field_name} must be a SHA-256 digest")
    return normalized


def _timestamp(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _parse_timestamp(value: object, *, field_name: str, required: bool = True) -> datetime | None:
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be an ISO-8601 timestamp")
    return aware_utc(datetime.fromisoformat(value), field_name=field_name)


def _nonnegative_float(value: object, *, field_name: str) -> float:
    return finite_number(value, field_name=field_name, minimum=0.0)


@dataclass(frozen=True)
class RetryPolicy:
    """Immutable bounded retry policy whose digest is part of durable state.

    ``max_attempts`` counts the initial attempt.  ``retry_budget`` counts
    retries after that initial attempt.  A retry is admitted only when both
    limits, the total deadline, and the operation semantics permit it.
    """

    policy_id: str = "atlas.retry.default"
    policy_version: str = "1.0.0"
    max_attempts: int = 3
    total_deadline_seconds: float = 3600.0
    attempt_timeout_seconds: float = 300.0
    backoff_initial_seconds: float = 1.0
    backoff_multiplier: float = 2.0
    backoff_max_seconds: float = 300.0
    jitter_ratio: float = 0.1
    retry_budget: int = 2
    retry_budget_seconds: float | None = None
    dependency_circuit_threshold: int = 3
    dependency_circuit_window_seconds: float = 60.0
    schema_version: str = RETRY_POLICY_SCHEMA_VERSION
    policy_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "policy_id", _token(self.policy_id, field_name="policy_id"))
        object.__setattr__(self, "policy_version", _version(self.policy_version, field_name="policy_version"))
        object.__setattr__(self, "max_attempts", positive_integer(self.max_attempts, field_name="max_attempts"))
        object.__setattr__(self, "retry_budget", positive_integer(self.retry_budget, field_name="retry_budget") if self.retry_budget else 0)
        if isinstance(self.retry_budget, bool) or not isinstance(self.retry_budget, int) or self.retry_budget < 0:
            raise ValueError("retry_budget must be a non-negative integer")
        for field_name in (
            "total_deadline_seconds",
            "attempt_timeout_seconds",
            "backoff_initial_seconds",
            "backoff_max_seconds",
            "dependency_circuit_window_seconds",
        ):
            object.__setattr__(self, field_name, _nonnegative_float(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "backoff_multiplier", finite_number(self.backoff_multiplier, field_name="backoff_multiplier", minimum=1.0))
        object.__setattr__(self, "jitter_ratio", finite_number(self.jitter_ratio, field_name="jitter_ratio", minimum=0.0))
        if self.jitter_ratio > 1.0:
            raise ValueError("jitter_ratio must be between 0 and 1")
        if self.total_deadline_seconds <= 0:
            raise ValueError("total_deadline_seconds must be positive")
        if self.attempt_timeout_seconds <= 0:
            raise ValueError("attempt_timeout_seconds must be positive")
        if self.backoff_initial_seconds <= 0 or self.backoff_max_seconds <= 0:
            raise ValueError("backoff bounds must be positive")
        if self.backoff_initial_seconds > self.backoff_max_seconds:
            raise ValueError("backoff_initial_seconds cannot exceed backoff_max_seconds")
        if isinstance(self.dependency_circuit_threshold, bool) or not isinstance(self.dependency_circuit_threshold, int) or self.dependency_circuit_threshold < 0:
            raise ValueError("dependency_circuit_threshold must be a non-negative integer")
        if self.dependency_circuit_threshold and self.dependency_circuit_window_seconds <= 0:
            raise ValueError("dependency_circuit_window_seconds must be positive when the circuit is enabled")
        if self.retry_budget_seconds is not None:
            object.__setattr__(self, "retry_budget_seconds", _nonnegative_float(self.retry_budget_seconds, field_name="retry_budget_seconds"))
            if self.retry_budget_seconds <= 0:
                raise ValueError("retry_budget_seconds must be positive when supplied")
        if self.schema_version != RETRY_POLICY_SCHEMA_VERSION:
            raise ValueError(f"unsupported retry policy schema {self.schema_version!r}")
        object.__setattr__(self, "policy_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "policy_id": self.policy_id,
            "policy_version": self.policy_version,
            "max_attempts": self.max_attempts,
            "total_deadline_seconds": self.total_deadline_seconds,
            "attempt_timeout_seconds": self.attempt_timeout_seconds,
            "backoff_initial_seconds": self.backoff_initial_seconds,
            "backoff_multiplier": self.backoff_multiplier,
            "backoff_max_seconds": self.backoff_max_seconds,
            "jitter_ratio": self.jitter_ratio,
            "retry_budget": self.retry_budget,
            "retry_budget_seconds": self.retry_budget_seconds,
            "dependency_circuit_threshold": self.dependency_circuit_threshold,
            "dependency_circuit_window_seconds": self.dependency_circuit_window_seconds,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "policy_digest": self.policy_digest}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "RetryPolicy":
        if not isinstance(payload, Mapping):
            raise ValueError("retry policy must be an object")
        verify_record_digest({"record_digest": payload.get("policy_digest"), **{key: value for key, value in payload.items() if key != "policy_digest"}}, field_name="record_digest")
        allowed = set(cls.__dataclass_fields__) - {"policy_digest"}  # type: ignore[attr-defined]
        allowed.add("policy_digest")
        if set(payload) - allowed:
            raise ValueError("unknown retry policy fields")
        result = cls(
            policy_id=payload["policy_id"],
            policy_version=payload["policy_version"],
            max_attempts=payload["max_attempts"],
            total_deadline_seconds=payload["total_deadline_seconds"],
            attempt_timeout_seconds=payload["attempt_timeout_seconds"],
            backoff_initial_seconds=payload["backoff_initial_seconds"],
            backoff_multiplier=payload["backoff_multiplier"],
            backoff_max_seconds=payload["backoff_max_seconds"],
            jitter_ratio=payload["jitter_ratio"],
            retry_budget=payload["retry_budget"],
            retry_budget_seconds=payload.get("retry_budget_seconds"),
            dependency_circuit_threshold=payload["dependency_circuit_threshold"],
            dependency_circuit_window_seconds=payload["dependency_circuit_window_seconds"],
            schema_version=payload.get("schema_version", RETRY_POLICY_SCHEMA_VERSION),
        )
        if result.policy_digest != payload.get("policy_digest"):
            raise ValueError("retry policy digest does not match its canonical content")
        return result


@dataclass(frozen=True)
class RetryDecision:
    """Explainable, tamper-evident result of one policy evaluation."""

    operation_id: str
    attempt_number: int
    retry_count: int
    disposition: RetryDisposition | str
    reason_code: str
    reason: str
    error_code: str
    error_category: str
    policy_id: str
    policy_version: str
    policy_digest: str
    semantics_id: str | None
    semantics_version: str | None
    semantics_digest: str | None
    evaluated_at: datetime
    deadline_at: datetime
    attempt_deadline_at: datetime
    delay_seconds: float = 0.0
    next_eligible_at: datetime | None = None
    retry_budget_remaining: int = 0
    retry_budget_seconds_remaining: float | None = None
    dependency_failure_count: int = 0
    checkpoint_ref: str | None = None
    idempotency_key: str | None = None
    decision_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "operation_id", _token(self.operation_id, field_name="operation_id"))
        if isinstance(self.attempt_number, bool) or not isinstance(self.attempt_number, int) or self.attempt_number < 1:
            raise ValueError("attempt_number must be a positive integer")
        if isinstance(self.retry_count, bool) or not isinstance(self.retry_count, int) or self.retry_count < 0:
            raise ValueError("retry_count must be a non-negative integer")
        disposition = getattr(self.disposition, "value", self.disposition)
        if disposition not in {item.value for item in RetryDisposition}:
            raise ValueError("unsupported retry disposition")
        object.__setattr__(self, "disposition", str(disposition))
        object.__setattr__(self, "reason_code", _token(self.reason_code, field_name="reason_code"))
        object.__setattr__(self, "error_code", _token(self.error_code, field_name="error_code"))
        object.__setattr__(self, "error_category", _token(self.error_category, field_name="error_category"))
        object.__setattr__(self, "policy_id", _token(self.policy_id, field_name="policy_id"))
        object.__setattr__(self, "policy_version", _version(self.policy_version, field_name="policy_version"))
        object.__setattr__(self, "policy_digest", _digest(self.policy_digest, field_name="policy_digest"))
        object.__setattr__(self, "evaluated_at", aware_utc(self.evaluated_at, field_name="evaluated_at"))
        object.__setattr__(self, "deadline_at", aware_utc(self.deadline_at, field_name="deadline_at"))
        object.__setattr__(self, "attempt_deadline_at", aware_utc(self.attempt_deadline_at, field_name="attempt_deadline_at"))
        object.__setattr__(self, "delay_seconds", _nonnegative_float(self.delay_seconds, field_name="delay_seconds"))
        if self.next_eligible_at is not None:
            object.__setattr__(self, "next_eligible_at", aware_utc(self.next_eligible_at, field_name="next_eligible_at"))
        if self.next_eligible_at is None and self.disposition == RetryDisposition.RETRY.value:
            raise ValueError("retry decisions require next_eligible_at")
        if self.retry_budget_seconds_remaining is not None:
            object.__setattr__(self, "retry_budget_seconds_remaining", _nonnegative_float(self.retry_budget_seconds_remaining, field_name="retry_budget_seconds_remaining"))
        if isinstance(self.dependency_failure_count, bool) or not isinstance(self.dependency_failure_count, int) or self.dependency_failure_count < 0:
            raise ValueError("dependency_failure_count must be a non-negative integer")
        if self.checkpoint_ref is not None:
            object.__setattr__(self, "checkpoint_ref", bounded_text(self.checkpoint_ref, field_name="checkpoint_ref", maximum=128))
        if self.idempotency_key is not None:
            object.__setattr__(self, "idempotency_key", bounded_text(self.idempotency_key, field_name="idempotency_key", maximum=128))
        if self.semantics_id is not None:
            object.__setattr__(self, "semantics_id", _token(self.semantics_id, field_name="semantics_id"))
            object.__setattr__(self, "semantics_version", _version(self.semantics_version, field_name="semantics_version"))
            object.__setattr__(self, "semantics_digest", _digest(self.semantics_digest, field_name="semantics_digest"))
        object.__setattr__(self, "reason", bounded_text(self.reason, field_name="reason", maximum=1024))
        if isinstance(self.retry_budget_remaining, bool) or not isinstance(self.retry_budget_remaining, int) or self.retry_budget_remaining < 0:
            raise ValueError("retry_budget_remaining must be a non-negative integer")
        object.__setattr__(self, "decision_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "attempt_number": self.attempt_number,
            "retry_count": self.retry_count,
            "disposition": self.disposition,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "error_code": self.error_code,
            "error_category": self.error_category,
            "policy_id": self.policy_id,
            "policy_version": self.policy_version,
            "policy_digest": self.policy_digest,
            "semantics_id": self.semantics_id,
            "semantics_version": self.semantics_version,
            "semantics_digest": self.semantics_digest,
            "evaluated_at": self.evaluated_at.isoformat(),
            "deadline_at": self.deadline_at.isoformat(),
            "attempt_deadline_at": self.attempt_deadline_at.isoformat(),
            "delay_seconds": self.delay_seconds,
            "next_eligible_at": _timestamp(self.next_eligible_at),
            "retry_budget_remaining": self.retry_budget_remaining,
            "retry_budget_seconds_remaining": self.retry_budget_seconds_remaining,
            "dependency_failure_count": self.dependency_failure_count,
            "checkpoint_ref": self.checkpoint_ref,
            "idempotency_key": self.idempotency_key,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "decision_digest": self.decision_digest}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "RetryDecision":
        if not isinstance(payload, Mapping):
            raise ValueError("retry decision must be an object")
        verify_record_digest({"record_digest": payload.get("decision_digest"), **{key: value for key, value in payload.items() if key != "decision_digest"}}, field_name="record_digest")
        result = cls(
            operation_id=payload["operation_id"],
            attempt_number=payload["attempt_number"],
            retry_count=payload["retry_count"],
            disposition=payload["disposition"],
            reason_code=payload["reason_code"],
            reason=payload["reason"],
            error_code=payload["error_code"],
            error_category=payload["error_category"],
            policy_id=payload["policy_id"],
            policy_version=payload["policy_version"],
            policy_digest=payload["policy_digest"],
            semantics_id=payload.get("semantics_id"),
            semantics_version=payload.get("semantics_version"),
            semantics_digest=payload.get("semantics_digest"),
            evaluated_at=_parse_timestamp(payload["evaluated_at"], field_name="evaluated_at"),  # type: ignore[arg-type]
            deadline_at=_parse_timestamp(payload["deadline_at"], field_name="deadline_at"),  # type: ignore[arg-type]
            attempt_deadline_at=_parse_timestamp(payload["attempt_deadline_at"], field_name="attempt_deadline_at"),  # type: ignore[arg-type]
            delay_seconds=payload.get("delay_seconds", 0.0),
            next_eligible_at=_parse_timestamp(payload.get("next_eligible_at"), field_name="next_eligible_at", required=False),
            retry_budget_remaining=payload.get("retry_budget_remaining", 0),
            retry_budget_seconds_remaining=payload.get("retry_budget_seconds_remaining"),
            dependency_failure_count=payload.get("dependency_failure_count", 0),
            checkpoint_ref=payload.get("checkpoint_ref"),
            idempotency_key=payload.get("idempotency_key"),
        )
        if result.decision_digest != payload.get("decision_digest"):
            raise ValueError("retry decision digest does not match its canonical content")
        return result


@dataclass(frozen=True)
class RetrySchedule:
    """Durable successor-attempt schedule and its immutable decision proof."""

    schedule_id: str
    job_id: str
    phase_run_id: str
    predecessor_attempt_id: str
    successor_attempt_id: str | None
    operation_id: str
    attempt_number: int
    idempotency_key: str
    checkpoint_ref: str | None
    reason_code: str
    error_code: str
    error_digest: str
    policy_id: str
    policy_version: str
    policy_digest: str
    semantics_id: str | None
    semantics_version: str | None
    semantics_digest: str | None
    next_eligible_at: datetime
    deadline_at: datetime
    attempt_deadline_at: datetime
    delay_seconds: float
    state: RetryScheduleState | str = RetryScheduleState.SCHEDULED
    claimed_by: str | None = None
    claimed_at: datetime | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    decision_digest: str = ""
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        for field_name in ("schedule_id", "job_id", "phase_run_id", "predecessor_attempt_id", "operation_id"):
            object.__setattr__(self, field_name, bounded_text(getattr(self, field_name), field_name=field_name, maximum=256))
        if self.successor_attempt_id is not None:
            object.__setattr__(self, "successor_attempt_id", bounded_text(self.successor_attempt_id, field_name="successor_attempt_id", maximum=256))
        object.__setattr__(self, "attempt_number", positive_integer(self.attempt_number, field_name="attempt_number"))
        object.__setattr__(self, "idempotency_key", bounded_text(self.idempotency_key, field_name="idempotency_key", maximum=128))
        for field_name in ("reason_code", "error_code", "policy_id"):
            object.__setattr__(self, field_name, _token(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "error_digest", _digest(self.error_digest, field_name="error_digest"))
        object.__setattr__(self, "policy_version", _version(self.policy_version, field_name="policy_version"))
        object.__setattr__(self, "policy_digest", _digest(self.policy_digest, field_name="policy_digest"))
        for field_name in ("next_eligible_at", "deadline_at", "attempt_deadline_at", "created_at", "updated_at"):
            object.__setattr__(self, field_name, aware_utc(getattr(self, field_name), field_name=field_name))
        if self.claimed_at is not None:
            object.__setattr__(self, "claimed_at", aware_utc(self.claimed_at, field_name="claimed_at"))
        object.__setattr__(self, "delay_seconds", _nonnegative_float(self.delay_seconds, field_name="delay_seconds"))
        state = getattr(self.state, "value", self.state)
        if state not in {item.value for item in RetryScheduleState}:
            raise ValueError("unsupported retry schedule state")
        object.__setattr__(self, "state", str(state))
        if self.claimed_by is not None:
            object.__setattr__(self, "claimed_by", bounded_text(self.claimed_by, field_name="claimed_by", maximum=256))
        if self.checkpoint_ref is not None:
            object.__setattr__(self, "checkpoint_ref", bounded_text(self.checkpoint_ref, field_name="checkpoint_ref", maximum=128))
        if self.semantics_id is not None:
            object.__setattr__(self, "semantics_id", _token(self.semantics_id, field_name="semantics_id"))
            object.__setattr__(self, "semantics_version", _version(self.semantics_version, field_name="semantics_version"))
            object.__setattr__(self, "semantics_digest", _digest(self.semantics_digest, field_name="semantics_digest"))
        object.__setattr__(self, "decision_digest", _digest(self.decision_digest, field_name="decision_digest"))
        object.__setattr__(self, "record_digest", document_digest(self._unsigned_dict()))

    @classmethod
    def from_decision(
        cls,
        decision: RetryDecision,
        *,
        job_id: str,
        phase_run_id: str,
        predecessor_attempt_id: str,
        successor_attempt_id: str | None = None,
        schedule_id: str | None = None,
        error_digest: str | None = None,
        created_at: datetime | None = None,
    ) -> "RetrySchedule":
        if decision.disposition != RetryDisposition.RETRY.value:
            raise ValueError("only retry decisions can create retry schedules")
        if decision.next_eligible_at is None or decision.idempotency_key is None:
            raise ValueError("retry decision is missing schedule identity")
        identity = f"{job_id}|{phase_run_id}|{predecessor_attempt_id}|{decision.attempt_number}|{decision.policy_digest}|{decision.idempotency_key}"
        derived_schedule_id = schedule_id or f"retry-{hashlib.sha256(identity.encode('utf-8')).hexdigest()}"
        timestamp = created_at or decision.evaluated_at
        return cls(
            schedule_id=derived_schedule_id,
            job_id=job_id,
            phase_run_id=phase_run_id,
            predecessor_attempt_id=predecessor_attempt_id,
            successor_attempt_id=successor_attempt_id,
            operation_id=decision.operation_id,
            attempt_number=decision.attempt_number,
            idempotency_key=decision.idempotency_key,
            checkpoint_ref=decision.checkpoint_ref,
            reason_code=decision.reason_code,
            error_code=decision.error_code,
            error_digest=error_digest or decision.policy_digest,
            policy_id=decision.policy_id,
            policy_version=decision.policy_version,
            policy_digest=decision.policy_digest,
            semantics_id=decision.semantics_id,
            semantics_version=decision.semantics_version,
            semantics_digest=decision.semantics_digest,
            next_eligible_at=decision.next_eligible_at,
            deadline_at=decision.deadline_at,
            attempt_deadline_at=decision.attempt_deadline_at,
            delay_seconds=decision.delay_seconds,
            created_at=timestamp,
            updated_at=timestamp,
            decision_digest=decision.decision_digest,
        )

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schedule_id": self.schedule_id,
            "job_id": self.job_id,
            "phase_run_id": self.phase_run_id,
            "predecessor_attempt_id": self.predecessor_attempt_id,
            "successor_attempt_id": self.successor_attempt_id,
            "operation_id": self.operation_id,
            "attempt_number": self.attempt_number,
            "idempotency_key": self.idempotency_key,
            "checkpoint_ref": self.checkpoint_ref,
            "reason_code": self.reason_code,
            "error_code": self.error_code,
            "error_digest": self.error_digest,
            "policy_id": self.policy_id,
            "policy_version": self.policy_version,
            "policy_digest": self.policy_digest,
            "semantics_id": self.semantics_id,
            "semantics_version": self.semantics_version,
            "semantics_digest": self.semantics_digest,
            "next_eligible_at": self.next_eligible_at.isoformat(),
            "deadline_at": self.deadline_at.isoformat(),
            "attempt_deadline_at": self.attempt_deadline_at.isoformat(),
            "delay_seconds": self.delay_seconds,
            "state": self.state,
            "claimed_by": self.claimed_by,
            "claimed_at": _timestamp(self.claimed_at),
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "decision_digest": self.decision_digest,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "RetrySchedule":
        if not isinstance(payload, Mapping):
            raise ValueError("retry schedule must be an object")
        verify_record_digest(payload)
        allowed = set(cls.__dataclass_fields__) - {"record_digest"}  # type: ignore[attr-defined]
        allowed.add("record_digest")
        if set(payload) - allowed:
            raise ValueError("unknown retry schedule fields")
        result = cls(
            schedule_id=payload["schedule_id"],
            job_id=payload["job_id"],
            phase_run_id=payload["phase_run_id"],
            predecessor_attempt_id=payload["predecessor_attempt_id"],
            successor_attempt_id=payload.get("successor_attempt_id"),
            operation_id=payload["operation_id"],
            attempt_number=payload["attempt_number"],
            idempotency_key=payload["idempotency_key"],
            checkpoint_ref=payload.get("checkpoint_ref"),
            reason_code=payload["reason_code"],
            error_code=payload["error_code"],
            error_digest=payload["error_digest"],
            policy_id=payload["policy_id"],
            policy_version=payload["policy_version"],
            policy_digest=payload["policy_digest"],
            semantics_id=payload.get("semantics_id"),
            semantics_version=payload.get("semantics_version"),
            semantics_digest=payload.get("semantics_digest"),
            next_eligible_at=_parse_timestamp(payload["next_eligible_at"], field_name="next_eligible_at"),  # type: ignore[arg-type]
            deadline_at=_parse_timestamp(payload["deadline_at"], field_name="deadline_at"),  # type: ignore[arg-type]
            attempt_deadline_at=_parse_timestamp(payload["attempt_deadline_at"], field_name="attempt_deadline_at"),  # type: ignore[arg-type]
            delay_seconds=payload["delay_seconds"],
            state=payload.get("state", RetryScheduleState.SCHEDULED.value),
            claimed_by=payload.get("claimed_by"),
            claimed_at=_parse_timestamp(payload.get("claimed_at"), field_name="claimed_at", required=False),
            created_at=_parse_timestamp(payload["created_at"], field_name="created_at"),  # type: ignore[arg-type]
            updated_at=_parse_timestamp(payload["updated_at"], field_name="updated_at"),  # type: ignore[arg-type]
            decision_digest=payload["decision_digest"],
        )
        if result.record_digest != payload.get("record_digest"):
            raise ValueError("retry schedule record_digest does not match its canonical content")
        return result


class RetryPolicyResolver:
    """Resolve bounded retry decisions without reading mutable process state."""

    def __init__(self, semantics_registry: OperationSemanticsRegistry | None = None) -> None:
        self._semantics = semantics_registry or OperationSemanticsRegistry.builtins()

    @property
    def semantics_registry(self) -> OperationSemanticsRegistry:
        return self._semantics

    def decide(
        self,
        *,
        operation_id: str,
        error: AtlasError | BaseException,
        attempt_number: int,
        started_at: datetime,
        now: datetime,
        policy: RetryPolicy | None = None,
        attempt_started_at: datetime | None = None,
        idempotency_key: str | None = None,
        checkpoint_ref: str | None = None,
        cancellation_requested: bool = False,
        pause_requested: bool = False,
        dependency_failure_count: int = 0,
        dependency_failure_window_seconds: float | None = None,
        retry_spent_seconds: float = 0.0,
    ) -> RetryDecision:
        """Return one deterministic decision for the supplied durable facts."""

        selected = policy or RetryPolicy()
        operation_id = _token(operation_id, field_name="operation_id")
        if isinstance(attempt_number, bool) or not isinstance(attempt_number, int) or attempt_number < 1:
            raise ValueError("attempt_number must be a positive integer")
        if isinstance(dependency_failure_count, bool) or not isinstance(dependency_failure_count, int) or dependency_failure_count < 0:
            raise ValueError("dependency_failure_count must be a non-negative integer")
        if dependency_failure_window_seconds is not None:
            dependency_failure_window_seconds = _nonnegative_float(
                dependency_failure_window_seconds,
                field_name="dependency_failure_window_seconds",
            )
        retry_spent_seconds = _nonnegative_float(retry_spent_seconds, field_name="retry_spent_seconds")
        start = aware_utc(started_at, field_name="started_at")
        evaluated = aware_utc(now, field_name="now")
        if evaluated < start:
            observed = self._observed_error(operation_id, error)
            return self._decision(
                operation_id=operation_id,
                attempt_number=attempt_number,
                disposition=RetryDisposition.BLOCKED,
                reason_code="clock.regression",
                reason="durable wall clock moved before the operation start; recovery is blocked until reconciled",
                observed=observed,
                policy=selected,
                evaluated_at=evaluated,
                deadline_at=start + timedelta(seconds=selected.total_deadline_seconds),
                attempt_deadline_at=start + timedelta(seconds=selected.attempt_timeout_seconds),
                dependency_failure_count=dependency_failure_count,
                checkpoint_ref=checkpoint_ref,
                idempotency_key=idempotency_key,
            )

        deadline_at = start + timedelta(seconds=selected.total_deadline_seconds)
        attempt_start = aware_utc(attempt_started_at, field_name="attempt_started_at") if attempt_started_at is not None else start
        if attempt_start < start:
            attempt_start = start
        attempt_deadline_at = min(
            attempt_start + timedelta(seconds=selected.attempt_timeout_seconds),
            deadline_at,
        )
        observed = self._observed_error(operation_id, error)
        registered = self._semantics.current(operation_id)
        base = dict(
            operation_id=operation_id,
            attempt_number=attempt_number,
            observed=observed,
            policy=selected,
            evaluated_at=evaluated,
            deadline_at=deadline_at,
            attempt_deadline_at=attempt_deadline_at,
            dependency_failure_count=dependency_failure_count,
            checkpoint_ref=checkpoint_ref,
            idempotency_key=idempotency_key,
            semantics_id=registered.semantics_id if registered else None,
            semantics_version=registered.semantics_version if registered else None,
            semantics_digest=registered.semantics_digest if registered else None,
        )

        # Operator controls dominate every automatic recovery outcome.  The
        # caller must persist/acknowledge the control through ControlService;
        # this decision merely prevents an unsafe retry sleep.
        if cancellation_requested:
            return self._decision(**base, disposition=RetryDisposition.CANCELLED, reason_code="control.cancel_requested", reason="cancellation takes precedence over retry")
        if pause_requested:
            return self._decision(**base, disposition=RetryDisposition.PAUSED, reason_code="control.pause_requested", reason="pause takes precedence over retry")

        semantics = self._semantics.classify(operation_id, observed)
        if semantics.disposition == RecoveryDisposition.RECONCILIATION_REQUIRED.value:
            return self._decision(**base, disposition=RetryDisposition.RECONCILIATION_REQUIRED, reason_code=semantics.reason_code, reason=semantics.reason)
        if semantics.disposition == RecoveryDisposition.BLOCKED.value:
            return self._decision(**base, disposition=RetryDisposition.BLOCKED, reason_code=semantics.reason_code, reason=semantics.reason)
        if semantics.disposition == RecoveryDisposition.TERMINAL.value:
            return self._decision(**base, disposition=RetryDisposition.TERMINAL, reason_code=semantics.reason_code, reason=semantics.reason)

        if evaluated >= deadline_at:
            return self._decision(**base, disposition=RetryDisposition.EXHAUSTED, reason_code="deadline.exceeded", reason="the total operation deadline has elapsed")
        if attempt_number >= selected.max_attempts:
            return self._decision(**base, disposition=RetryDisposition.EXHAUSTED, reason_code="retry.max_attempts", reason="the maximum attempt count has been reached")
        retry_count = attempt_number - 1
        retry_budget_remaining = max(0, min(selected.max_attempts - attempt_number, selected.retry_budget - retry_count))
        if retry_budget_remaining <= 0:
            return self._decision(**base, disposition=RetryDisposition.EXHAUSTED, reason_code="retry.budget_exhausted", reason="the retry attempt budget has been exhausted", retry_budget_remaining=0)
        if selected.retry_budget_seconds is not None:
            remaining_seconds = max(0.0, selected.retry_budget_seconds - retry_spent_seconds)
            if remaining_seconds <= 0:
                return self._decision(**base, disposition=RetryDisposition.EXHAUSTED, reason_code="retry.time_budget_exhausted", reason="the retry time budget has been exhausted", retry_budget_remaining=retry_budget_remaining, retry_budget_seconds_remaining=0.0)
        else:
            remaining_seconds = None

        if observed.category == AtlasErrorCategory.DEPENDENCY.value and selected.dependency_circuit_threshold:
            window = dependency_failure_window_seconds
            if window is not None and window > selected.dependency_circuit_window_seconds:
                dependency_failure_count = 0
            if dependency_failure_count >= selected.dependency_circuit_threshold:
                return self._decision(**base, disposition=RetryDisposition.BLOCKED, reason_code="dependency.circuit_open", reason="dependency failures exceeded the configured circuit threshold", dependency_failure_count=dependency_failure_count, retry_budget_remaining=retry_budget_remaining, retry_budget_seconds_remaining=remaining_seconds)

        delay = self.backoff_seconds(
            policy=selected,
            operation_id=operation_id,
            attempt_number=attempt_number,
            idempotency_key=idempotency_key,
        )
        if remaining_seconds is not None:
            delay = min(delay, remaining_seconds)
        remaining_deadline = max(0.0, (deadline_at - evaluated).total_seconds())
        if delay >= remaining_deadline:
            return self._decision(**base, disposition=RetryDisposition.EXHAUSTED, reason_code="deadline.backoff_exceeds", reason="the bounded backoff would consume the remaining total deadline", retry_budget_remaining=retry_budget_remaining, retry_budget_seconds_remaining=remaining_seconds)
        return self._decision(
            **base,
            disposition=RetryDisposition.RETRY,
            reason_code=semantics.reason_code,
            reason="the operation semantics permit a bounded retry",
            delay_seconds=delay,
            next_eligible_at=evaluated + timedelta(seconds=delay),
            retry_budget_remaining=retry_budget_remaining,
            retry_budget_seconds_remaining=remaining_seconds,
        )

    resolve = decide

    @staticmethod
    def backoff_seconds(*, policy: RetryPolicy, operation_id: str, attempt_number: int, idempotency_key: str | None = None) -> float:
        """Compute deterministic jitter from immutable policy and operation identity."""

        if attempt_number < 1:
            raise ValueError("attempt_number must be positive")
        exponent = max(0, attempt_number - 1)
        if policy.backoff_multiplier == 1.0:
            base = policy.backoff_initial_seconds
        else:
            cap_exponent = math.log(policy.backoff_max_seconds / policy.backoff_initial_seconds) / math.log(policy.backoff_multiplier)
            base = (
                policy.backoff_max_seconds
                if exponent >= cap_exponent
                else policy.backoff_initial_seconds * (policy.backoff_multiplier**exponent)
            )
        material = f"{policy.policy_digest}|{operation_id}|{idempotency_key or ''}|{attempt_number}".encode("utf-8")
        fraction = int.from_bytes(hashlib.sha256(material).digest()[:8], "big") / float(2**64 - 1)
        signed = (fraction * 2.0) - 1.0
        bounded = base * (1.0 + (signed * policy.jitter_ratio))
        return min(policy.backoff_max_seconds, max(0.0, bounded))

    def _observed_error(self, operation_id: str, error: AtlasError | BaseException) -> AtlasError:
        if isinstance(error, AtlasError):
            return error
        semantics = self._semantics.current(operation_id)
        return AtlasError.from_exception(
            error,
            operation_id=operation_id,
            operation_semantics_id=semantics.semantics_id if semantics else "legacy.unknown",
            operation_semantics_version=semantics.semantics_version if semantics else "1.0.0",
            operation_semantics_digest=semantics.semantics_digest if semantics else "",
        )

    @staticmethod
    def _decision(
        *,
        operation_id: str,
        attempt_number: int,
        observed: AtlasError,
        policy: RetryPolicy,
        evaluated_at: datetime,
        deadline_at: datetime,
        attempt_deadline_at: datetime,
        disposition: RetryDisposition,
        reason_code: str,
        reason: str,
        dependency_failure_count: int = 0,
        checkpoint_ref: str | None = None,
        idempotency_key: str | None = None,
        delay_seconds: float = 0.0,
        next_eligible_at: datetime | None = None,
        retry_budget_remaining: int = 0,
        retry_budget_seconds_remaining: float | None = None,
        semantics_id: str | None = None,
        semantics_version: str | None = None,
        semantics_digest: str | None = None,
    ) -> RetryDecision:
        semantics_id = semantics_id or (observed.operation_semantics_id or None)
        semantics_version = semantics_version or (observed.operation_semantics_version if semantics_id else None)
        semantics_digest = semantics_digest or (observed.operation_semantics_digest if semantics_id else None)
        return RetryDecision(
            operation_id=operation_id,
            attempt_number=attempt_number,
            retry_count=attempt_number - 1,
            disposition=disposition,
            reason_code=reason_code,
            reason=reason,
            error_code=observed.code,
            error_category=observed.category,
            policy_id=policy.policy_id,
            policy_version=policy.policy_version,
            policy_digest=policy.policy_digest,
            semantics_id=semantics_id,
            semantics_version=semantics_version,
            semantics_digest=semantics_digest,
            evaluated_at=evaluated_at,
            deadline_at=deadline_at,
            attempt_deadline_at=attempt_deadline_at,
            delay_seconds=delay_seconds,
            next_eligible_at=next_eligible_at,
            retry_budget_remaining=retry_budget_remaining,
            retry_budget_seconds_remaining=retry_budget_seconds_remaining,
            dependency_failure_count=dependency_failure_count,
            checkpoint_ref=checkpoint_ref,
            idempotency_key=idempotency_key,
        )


__all__ = [
    "RETRY_POLICY_SCHEMA_VERSION",
    "RetryDecision",
    "RetryDisposition",
    "RetryPolicy",
    "RetryPolicyResolver",
    "RetrySchedule",
    "RetryScheduleState",
]
