"""Reference-based, versioned checkpoint and resume-decision contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping

from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    document_digest,
    json_safe,
    nonnegative_integer,
    optional_bounded_text,
    redact_text,
    sha256_digest,
    verify_record_digest,
)

CHECKPOINT_SCHEMA_VERSION = "1.0"


class SafePointClass(str, Enum):
    """Strength of a point at which a phase can safely stop or resume."""

    NONE = "none"
    ITEM = "item"
    BATCH = "batch"
    PHASE_BOUNDARY = "phase_boundary"
    TERMINAL = "terminal"


class ResumeDecisionKind(str, Enum):
    """Core-owned decision for a verified checkpoint."""

    RESUME = "resume"
    RETRY_ATTEMPT = "retry_attempt"
    RESTART_PHASE = "restart_phase"
    BLOCK = "block"
    REJECT = "reject"


_SAFE_POINT_RANK = {
    SafePointClass.NONE.value: 0,
    SafePointClass.ITEM.value: 1,
    SafePointClass.BATCH.value: 2,
    SafePointClass.PHASE_BOUNDARY.value: 3,
    SafePointClass.TERMINAL.value: 4,
}


def safe_point_at_least(actual: SafePointClass | str, required: SafePointClass | str) -> bool:
    """Compare safe-point guarantees without treating strings as authority."""

    actual_value = getattr(actual, "value", actual)
    required_value = getattr(required, "value", required)
    if actual_value not in _SAFE_POINT_RANK or required_value not in _SAFE_POINT_RANK:
        raise ValueError("unsupported safe-point class")
    return _SAFE_POINT_RANK[actual_value] >= _SAFE_POINT_RANK[required_value]


def _safe_point(value: SafePointClass | str) -> str:
    normalized = getattr(value, "value", value)
    if normalized not in _SAFE_POINT_RANK:
        raise ValueError("unsupported safe-point class")
    return normalized


def _resume_kind(value: ResumeDecisionKind | str) -> str:
    normalized = getattr(value, "value", value)
    if normalized not in {item.value for item in ResumeDecisionKind}:
        raise ValueError("unsupported resume decision")
    return normalized


@dataclass(frozen=True)
class PhaseCheckpointPolicy:
    """Declared checkpoint and recovery contract for one phase adapter.

    Built-in phases currently use a validated restart-from-phase rule because
    their existing handlers do not accept arbitrary cursor state. A future
    adapter may explicitly advertise ``resume`` after implementing cursor
    reconciliation and output verification.
    """

    checkpoint_granularity: SafePointClass | str = SafePointClass.BATCH
    resume_mode: ResumeDecisionKind | str = ResumeDecisionKind.RESTART_PHASE
    operation: str = "phase-boundary"
    phase_version: str = "1.0"
    operation_version: str = "1.0"
    input_version: str = "runtime-input/1"
    config_version: str = "phase-config/1"
    policy_version: str = "phase-policy/1"
    validation_inputs: tuple[str, ...] = (
        "job_id",
        "phase_run_id",
        "attempt_id",
        "phase",
        "input_digest",
        "config_digest",
        "policy_digest",
        "backend_id",
        "plugin_version",
        "fencing_epoch",
        "schema_version",
    )
    schema_version: str = CHECKPOINT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "checkpoint_granularity", _safe_point(self.checkpoint_granularity))
        object.__setattr__(self, "resume_mode", _resume_kind(self.resume_mode))
        for field_name in (
            "operation",
            "phase_version",
            "operation_version",
            "input_version",
            "config_version",
            "policy_version",
        ):
            object.__setattr__(
                self,
                field_name,
                bounded_text(getattr(self, field_name), field_name=field_name, maximum=256),
            )
        if not isinstance(self.validation_inputs, (tuple, list)) or not self.validation_inputs:
            raise ValueError("validation_inputs must be a non-empty sequence")
        normalized_inputs = tuple(
            bounded_text(item, field_name="validation_input", maximum=128)
            for item in self.validation_inputs
        )
        if len(set(normalized_inputs)) != len(normalized_inputs):
            raise ValueError("validation_inputs must not contain duplicates")
        object.__setattr__(self, "validation_inputs", normalized_inputs)
        if self.schema_version != CHECKPOINT_SCHEMA_VERSION:
            raise ValueError(f"unsupported checkpoint policy schema version {self.schema_version!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "checkpoint_granularity": self.checkpoint_granularity,
            "resume_mode": self.resume_mode,
            "operation": self.operation,
            "phase_version": self.phase_version,
            "operation_version": self.operation_version,
            "input_version": self.input_version,
            "config_version": self.config_version,
            "policy_version": self.policy_version,
            "validation_inputs": list(self.validation_inputs),
            "schema_version": self.schema_version,
            "policy_digest": document_digest(
                {
                    "checkpoint_granularity": self.checkpoint_granularity,
                    "resume_mode": self.resume_mode,
                    "operation": self.operation,
                    "phase_version": self.phase_version,
                    "operation_version": self.operation_version,
                    "input_version": self.input_version,
                    "config_version": self.config_version,
                    "policy_version": self.policy_version,
                    "validation_inputs": list(self.validation_inputs),
                    "schema_version": self.schema_version,
                }
            ),
        }


@dataclass(frozen=True)
class Checkpoint:
    """A safe resume point containing references, cursors, and version bindings.

    The cursor is deliberately JSON-only.  Arbitrary pickled objects and
    filesystem handles cannot cross this boundary.
    """

    checkpoint_id: str
    job_id: str
    phase_run_id: str
    attempt_id: str
    phase: str
    operation: str
    phase_version: str
    operation_version: str
    input_version: str
    config_version: str
    policy_version: str
    input_digest: str
    config_digest: str
    policy_digest: str
    cursor: Mapping[str, Any]
    output_refs: tuple[str, ...]
    safe_point_class: SafePointClass | str
    backend_id: str = "unknown"
    plugin_version: str = "unknown"
    fencing_epoch: int = 0
    predecessor_checkpoint_id: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = CHECKPOINT_SCHEMA_VERSION
    integrity_digest: str = field(init=False)

    def __post_init__(self) -> None:
        for field_name in (
            "checkpoint_id",
            "job_id",
            "phase_run_id",
            "attempt_id",
            "phase",
            "operation",
            "phase_version",
            "operation_version",
            "input_version",
            "config_version",
            "policy_version",
        ):
            object.__setattr__(self, field_name, bounded_text(getattr(self, field_name), field_name=field_name, maximum=256))
        for field_name in ("input_digest", "config_digest", "policy_digest"):
            object.__setattr__(self, field_name, sha256_digest(getattr(self, field_name), field_name=field_name))
        normalized_cursor = json_safe(self.cursor, path="cursor")
        if not isinstance(normalized_cursor, dict):
            raise ValueError("cursor must be a JSON object")
        object.__setattr__(self, "cursor", MappingProxyType(normalized_cursor))
        if not isinstance(self.output_refs, (list, tuple)):
            raise ValueError("output_refs must be an array of bounded references")
        refs = tuple(bounded_text(item, field_name="output_ref", maximum=4096) for item in self.output_refs)
        if len(set(refs)) != len(refs):
            raise ValueError("output_refs must not contain duplicates")
        object.__setattr__(self, "output_refs", refs)
        object.__setattr__(self, "safe_point_class", _safe_point(self.safe_point_class))
        object.__setattr__(self, "backend_id", bounded_text(self.backend_id, field_name="backend_id", maximum=256))
        object.__setattr__(self, "plugin_version", bounded_text(self.plugin_version, field_name="plugin_version", maximum=256))
        object.__setattr__(self, "fencing_epoch", nonnegative_integer(self.fencing_epoch, field_name="fencing_epoch"))
        object.__setattr__(
            self,
            "predecessor_checkpoint_id",
            optional_bounded_text(self.predecessor_checkpoint_id, field_name="predecessor_checkpoint_id"),
        )
        object.__setattr__(self, "created_at", aware_utc(self.created_at, field_name="created_at"))
        if self.schema_version != CHECKPOINT_SCHEMA_VERSION:
            raise ValueError(f"unsupported checkpoint schema version {self.schema_version!r}")
        object.__setattr__(self, "integrity_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "checkpoint_id": self.checkpoint_id,
            "job_id": self.job_id,
            "phase_run_id": self.phase_run_id,
            "attempt_id": self.attempt_id,
            "phase": self.phase,
            "operation": self.operation,
            "phase_version": self.phase_version,
            "operation_version": self.operation_version,
            "input_version": self.input_version,
            "config_version": self.config_version,
            "policy_version": self.policy_version,
            "input_digest": self.input_digest,
            "config_digest": self.config_digest,
            "policy_digest": self.policy_digest,
            "cursor": dict(self.cursor),
            "output_refs": list(self.output_refs),
            "safe_point_class": self.safe_point_class,
            "backend_id": self.backend_id,
            "plugin_version": self.plugin_version,
            "fencing_epoch": self.fencing_epoch,
            "predecessor_checkpoint_id": self.predecessor_checkpoint_id,
            "created_at": self.created_at.isoformat(),
            "schema_version": self.schema_version,
        }

    def to_dict(self) -> dict[str, Any]:
        result = self._unsigned_dict()
        result["integrity_digest"] = self.integrity_digest
        return result

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "Checkpoint":
        verify_record_digest(payload, field_name="integrity_digest")
        cursor = payload.get("cursor")
        if not isinstance(cursor, dict):
            raise ValueError("checkpoint cursor must be an object")
        result = cls(
            checkpoint_id=payload["checkpoint_id"],
            job_id=payload["job_id"],
            phase_run_id=payload["phase_run_id"],
            attempt_id=payload["attempt_id"],
            phase=payload["phase"],
            operation=payload["operation"],
            phase_version=payload["phase_version"],
            operation_version=payload["operation_version"],
            input_version=payload["input_version"],
            config_version=payload["config_version"],
            policy_version=payload["policy_version"],
            input_digest=payload["input_digest"],
            config_digest=payload["config_digest"],
            policy_digest=payload["policy_digest"],
            cursor=cursor,
            output_refs=tuple(payload.get("output_refs", ())),
            safe_point_class=payload["safe_point_class"],
            backend_id=payload.get("backend_id", "unknown"),
            plugin_version=payload.get("plugin_version", "unknown"),
            fencing_epoch=payload.get("fencing_epoch", 0),
            predecessor_checkpoint_id=payload.get("predecessor_checkpoint_id"),
            created_at=datetime.fromisoformat(payload["created_at"]),
            schema_version=payload["schema_version"],
        )
        if result.integrity_digest != payload["integrity_digest"]:
            raise ValueError("integrity_digest does not match the checkpoint")
        return result


@dataclass(frozen=True)
class ResumeDecision:
    """Auditable result of compatibility and staleness evaluation."""

    checkpoint_id: str
    decision: ResumeDecisionKind | str
    reason: str
    evaluated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = CHECKPOINT_SCHEMA_VERSION
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "checkpoint_id", bounded_text(self.checkpoint_id, field_name="checkpoint_id"))
        object.__setattr__(self, "decision", _resume_kind(self.decision))
        object.__setattr__(self, "reason", redact_text(self.reason, field_name="reason", maximum=1024))
        object.__setattr__(self, "evaluated_at", aware_utc(self.evaluated_at, field_name="evaluated_at"))
        if self.schema_version != CHECKPOINT_SCHEMA_VERSION:
            raise ValueError(f"unsupported checkpoint schema version {self.schema_version!r}")
        object.__setattr__(self, "record_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "checkpoint_id": self.checkpoint_id,
            "decision": self.decision,
            "reason": self.reason,
            "evaluated_at": self.evaluated_at.isoformat(),
            "schema_version": self.schema_version,
        }

    def to_dict(self) -> dict[str, Any]:
        result = self._unsigned_dict()
        result["record_digest"] = self.record_digest
        return result

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ResumeDecision":
        verify_record_digest(payload)
        result = cls(
            checkpoint_id=payload["checkpoint_id"],
            decision=payload["decision"],
            reason=payload["reason"],
            evaluated_at=datetime.fromisoformat(payload["evaluated_at"]),
            schema_version=payload["schema_version"],
        )
        if result.record_digest != payload["record_digest"]:
            raise ValueError("record_digest does not match the resume decision")
        return result


__all__ = [
    "CHECKPOINT_SCHEMA_VERSION",
    "Checkpoint",
    "PhaseCheckpointPolicy",
    "ResumeDecision",
    "ResumeDecisionKind",
    "SafePointClass",
    "safe_point_at_least",
]
