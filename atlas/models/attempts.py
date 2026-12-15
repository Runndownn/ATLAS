"""Immutable identity records for phase runs, attempts, and outcomes."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from atlas.models.contracts import sha256_digest
from atlas.recovery.semantics import (
    DEFAULT_OPERATION_SEMANTICS_DIGEST,
    DEFAULT_OPERATION_SEMANTICS_ID,
    DEFAULT_OPERATION_SEMANTICS_VERSION,
)
from atlas.models.states import AttemptState, PhaseState

_MAX_ID_LENGTH = 256
_MAX_DIGEST_LENGTH = 128


def _bounded(value: str, *, field_name: str, maximum: int = _MAX_ID_LENGTH) -> str:
    normalized = str(value)
    if not normalized or len(normalized) > maximum or "\x00" in normalized:
        raise ValueError(f"{field_name} must be a bounded non-empty string")
    return normalized


def _digest(value: str, *, field_name: str) -> str:
    normalized = _bounded(value, field_name=field_name, maximum=_MAX_DIGEST_LENGTH)
    if any(character.isspace() for character in normalized):
        raise ValueError(f"{field_name} must not contain whitespace")
    return normalized


def _semantics_id(value: str, *, field_name: str) -> str:
    normalized = _bounded(value, field_name=field_name)
    if any(character.isspace() for character in normalized):
        raise ValueError(f"{field_name} must not contain whitespace")
    return normalized


def _semantics_version(value: str) -> str:
    normalized = _bounded(value, field_name="operation_semantics_version", maximum=32)
    if any(character.isspace() for character in normalized):
        raise ValueError("operation_semantics_version must not contain whitespace")
    return normalized


def _validate_version(value: int, field_name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be a non-negative integer")


@dataclass(frozen=True)
class PhaseRunRecord:
    """One durable execution of one canonical phase slot."""

    phase_run_id: str
    job_id: str
    phase: str
    ordinal: int
    input_digest: str
    config_digest: str
    policy_digest: str
    state: PhaseState | str = PhaseState.PENDING
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    started_at: datetime | None = None
    ended_at: datetime | None = None
    error_class: str | None = None
    checkpoint_ref: str | None = None
    result_digest: str | None = None
    predecessor_phase_run_id: str | None = None
    predecessor_job_id: str | None = None
    successor_phase_run_id: str | None = None
    successor_job_id: str | None = None
    state_version: int = 0
    fencing_epoch: int = 0
    operation_semantics_id: str = DEFAULT_OPERATION_SEMANTICS_ID
    operation_semantics_version: str = DEFAULT_OPERATION_SEMANTICS_VERSION
    operation_semantics_digest: str = DEFAULT_OPERATION_SEMANTICS_DIGEST

    def __post_init__(self) -> None:
        object.__setattr__(self, "phase_run_id", _bounded(self.phase_run_id, field_name="phase_run_id"))
        object.__setattr__(self, "job_id", _bounded(self.job_id, field_name="job_id"))
        object.__setattr__(self, "phase", _bounded(self.phase, field_name="phase"))
        if isinstance(self.ordinal, bool) or not isinstance(self.ordinal, int) or self.ordinal < 0:
            raise ValueError("phase-run ordinal must be a non-negative integer")
        object.__setattr__(self, "input_digest", _digest(self.input_digest, field_name="input_digest"))
        object.__setattr__(self, "config_digest", _digest(self.config_digest, field_name="config_digest"))
        object.__setattr__(self, "policy_digest", _digest(self.policy_digest, field_name="policy_digest"))
        object.__setattr__(self, "state", getattr(self.state, "value", self.state))
        if self.state not in {item.value for item in PhaseState}:
            raise ValueError("phase-run state is not supported")
        for field_name in ("error_class", "checkpoint_ref", "result_digest"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _bounded(value, field_name=field_name, maximum=_MAX_DIGEST_LENGTH))
        for field_name in ("predecessor_phase_run_id", "predecessor_job_id", "successor_phase_run_id", "successor_job_id"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _bounded(value, field_name=field_name))
        if (self.predecessor_phase_run_id is None) != (self.predecessor_job_id is None):
            raise ValueError("predecessor phase-run and job IDs must be supplied together")
        if (self.successor_phase_run_id is None) != (self.successor_job_id is None):
            raise ValueError("successor phase-run and job IDs must be supplied together")
        _validate_version(self.state_version, "state_version")
        _validate_version(self.fencing_epoch, "fencing_epoch")
        object.__setattr__(self, "operation_semantics_id", _semantics_id(self.operation_semantics_id, field_name="operation_semantics_id"))
        object.__setattr__(self, "operation_semantics_version", _semantics_version(self.operation_semantics_version))
        object.__setattr__(self, "operation_semantics_digest", sha256_digest(self.operation_semantics_digest, field_name="operation_semantics_digest"))


@dataclass(frozen=True)
class AttemptRecord:
    """Immutable execution identity; outcome evidence is appended separately."""

    attempt_id: str
    phase_run_id: str
    job_id: str
    ordinal: int
    backend_id: str
    fencing_token: str
    input_digest: str
    config_digest: str
    policy_digest: str
    state: AttemptState | str = AttemptState.READY
    plugin_id: str | None = None
    plugin_version: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    started_at: datetime | None = None
    ended_at: datetime | None = None
    predecessor_attempt_id: str | None = None
    predecessor_phase_run_id: str | None = None
    predecessor_job_id: str | None = None
    successor_attempt_id: str | None = None
    successor_phase_run_id: str | None = None
    successor_job_id: str | None = None
    state_version: int = 0
    fencing_epoch: int = 0
    operation_semantics_id: str = DEFAULT_OPERATION_SEMANTICS_ID
    operation_semantics_version: str = DEFAULT_OPERATION_SEMANTICS_VERSION
    operation_semantics_digest: str = DEFAULT_OPERATION_SEMANTICS_DIGEST

    def __post_init__(self) -> None:
        for field_name in ("attempt_id", "phase_run_id", "job_id", "backend_id", "fencing_token"):
            object.__setattr__(self, field_name, _bounded(getattr(self, field_name), field_name=field_name))
        if isinstance(self.ordinal, bool) or not isinstance(self.ordinal, int) or self.ordinal < 1:
            raise ValueError("attempt ordinal must be a positive integer")
        for field_name in ("input_digest", "config_digest", "policy_digest"):
            object.__setattr__(self, field_name, _digest(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "state", getattr(self.state, "value", self.state))
        if self.state not in {item.value for item in AttemptState}:
            raise ValueError("attempt state is not supported")
        for field_name in ("plugin_id", "plugin_version"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _bounded(value, field_name=field_name))
        for field_name in (
            "predecessor_attempt_id",
            "predecessor_phase_run_id",
            "predecessor_job_id",
            "successor_attempt_id",
            "successor_phase_run_id",
            "successor_job_id",
        ):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _bounded(value, field_name=field_name))
        if (self.predecessor_attempt_id is None) != (self.predecessor_phase_run_id is None) or (self.predecessor_attempt_id is None) != (self.predecessor_job_id is None):
            raise ValueError("predecessor attempt, phase-run, and job IDs must be supplied together")
        if (self.successor_attempt_id is None) != (self.successor_phase_run_id is None) or (self.successor_attempt_id is None) != (self.successor_job_id is None):
            raise ValueError("successor attempt, phase-run, and job IDs must be supplied together")
        _validate_version(self.state_version, "state_version")
        _validate_version(self.fencing_epoch, "fencing_epoch")
        object.__setattr__(self, "operation_semantics_id", _semantics_id(self.operation_semantics_id, field_name="operation_semantics_id"))
        object.__setattr__(self, "operation_semantics_version", _semantics_version(self.operation_semantics_version))
        object.__setattr__(self, "operation_semantics_digest", sha256_digest(self.operation_semantics_digest, field_name="operation_semantics_digest"))


@dataclass(frozen=True)
class AttemptOutcomeRecord:
    """Append-only result/checkpoint evidence for one attempt."""

    outcome_id: str
    attempt_id: str
    phase_run_id: str
    job_id: str
    sequence: int
    state: AttemptState | str
    recorded_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    outcome_class: str | None = None
    error_class: str | None = None
    error_digest: str | None = None
    checkpoint_ref: str | None = None
    work_digest: str | None = None
    result_digest: str | None = None
    evidence_digest: str | None = None

    def __post_init__(self) -> None:
        for field_name in ("outcome_id", "attempt_id", "phase_run_id", "job_id"):
            object.__setattr__(self, field_name, _bounded(getattr(self, field_name), field_name=field_name))
        if isinstance(self.sequence, bool) or not isinstance(self.sequence, int) or self.sequence < 1:
            raise ValueError("outcome sequence must be a positive integer")
        object.__setattr__(self, "state", getattr(self.state, "value", self.state))
        if self.state not in {item.value for item in AttemptState}:
            raise ValueError("outcome state is not supported")
        for field_name in (
            "outcome_class",
            "error_class",
            "error_digest",
            "checkpoint_ref",
            "work_digest",
            "result_digest",
            "evidence_digest",
        ):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _bounded(value, field_name=field_name, maximum=_MAX_DIGEST_LENGTH))


def record_dict(record: PhaseRunRecord | AttemptRecord | AttemptOutcomeRecord) -> dict[str, Any]:
    """Return a backend-neutral serialization without mutable identity."""

    result: dict[str, Any] = {}
    for field_name in record.__dataclass_fields__:
        value = getattr(record, field_name)
        result[field_name] = value.isoformat() if isinstance(value, datetime) else value
    return result


__all__ = ["AttemptOutcomeRecord", "AttemptRecord", "PhaseRunRecord", "record_dict"]
