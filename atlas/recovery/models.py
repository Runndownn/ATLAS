"""Durable startup-recovery decision contracts.

Recovery decisions are facts about what the runtime observed at startup.  They
are intentionally separate from lifecycle mutation and from the action that a
later coordinator may take.  That separation is what lets a repeated startup
return the same selected disposition without creating a second successor or
claiming an effect twice.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any, Mapping

from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    document_digest,
    optional_bounded_text,
    redact_text,
    sha256_digest,
    verify_record_digest,
)


RECOVERY_DECISION_SCHEMA_VERSION = "1.0"
_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,127}$")


class RecoveryDisposition(str, Enum):
    """Durable startup disposition selected before any recovery action."""

    RESUME = "resume"
    RETRY = "retry"
    RECONCILIATION_REQUIRED = "reconciliation_required"
    BLOCKED = "blocked"
    PAUSED = "paused"
    CANCELLED = "cancelled"


class RecoveryEffectBoundary(str, Enum):
    """The furthest effect boundary that recovery must account for."""

    NONE = "none"
    CHECKPOINT = "checkpoint"
    WORKSPACE = "workspace"
    IDEMPOTENCY = "idempotency"
    OUTBOX = "outbox"
    PUBLICATION = "publication"
    UNKNOWN = "unknown"


def _token(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=128)
    if _TOKEN_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be a lowercase ATLAS token")
    return normalized


@dataclass(frozen=True)
class RecoveryDecision:
    """One immutable, auditable startup decision for one attempt."""

    decision_id: str
    job_id: str
    phase_run_id: str
    attempt_id: str
    phase: str
    phase_state: str
    attempt_state: str
    operation_id: str
    operation_semantics_id: str
    operation_semantics_version: str
    operation_semantics_digest: str
    policy_id: str
    policy_version: str
    policy_digest: str
    disposition: RecoveryDisposition | str
    reason_code: str
    reason: str
    evidence_refs: tuple[str, ...] = ()
    effect_boundary: RecoveryEffectBoundary | str = RecoveryEffectBoundary.NONE
    next_action: str = "operator review required"
    checkpoint_ref: str | None = None
    startup_generation: str = "unknown"
    evaluated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = RECOVERY_DECISION_SCHEMA_VERSION
    decision_digest: str = field(init=False)

    def __post_init__(self) -> None:
        for field_name in (
            "decision_id",
            "job_id",
            "phase_run_id",
            "attempt_id",
            "phase",
            "phase_state",
            "attempt_state",
        ):
            object.__setattr__(
                self,
                field_name,
                bounded_text(getattr(self, field_name), field_name=field_name, maximum=256),
            )
        for field_name in (
            "operation_id",
            "operation_semantics_id",
            "policy_id",
            "reason_code",
        ):
            object.__setattr__(self, field_name, _token(getattr(self, field_name), field_name=field_name))
        for field_name in ("operation_semantics_version", "policy_version"):
            object.__setattr__(
                self,
                field_name,
                bounded_text(getattr(self, field_name), field_name=field_name, maximum=32),
            )
        for field_name in ("operation_semantics_digest", "policy_digest"):
            object.__setattr__(
                self,
                field_name,
                sha256_digest(getattr(self, field_name), field_name=field_name),
            )
        disposition = getattr(self.disposition, "value", self.disposition)
        if disposition not in {item.value for item in RecoveryDisposition}:
            raise ValueError("unsupported recovery disposition")
        object.__setattr__(self, "disposition", str(disposition))
        boundary = getattr(self.effect_boundary, "value", self.effect_boundary)
        if boundary not in {item.value for item in RecoveryEffectBoundary}:
            raise ValueError("unsupported recovery effect boundary")
        object.__setattr__(self, "effect_boundary", str(boundary))
        object.__setattr__(self, "reason", redact_text(self.reason, field_name="reason", maximum=2048))
        object.__setattr__(self, "next_action", redact_text(self.next_action, field_name="next_action", maximum=2048))
        if not isinstance(self.evidence_refs, (tuple, list)) or len(self.evidence_refs) > 128:
            raise ValueError("evidence_refs must be a bounded sequence")
        refs = tuple(
            bounded_text(item, field_name="evidence_ref", maximum=512)
            for item in self.evidence_refs
        )
        if len(set(refs)) != len(refs):
            raise ValueError("evidence_refs must not contain duplicates")
        object.__setattr__(self, "evidence_refs", refs)
        object.__setattr__(
            self,
            "checkpoint_ref",
            optional_bounded_text(self.checkpoint_ref, field_name="checkpoint_ref", maximum=256),
        )
        object.__setattr__(
            self,
            "startup_generation",
            bounded_text(self.startup_generation, field_name="startup_generation", maximum=128),
        )
        object.__setattr__(self, "evaluated_at", aware_utc(self.evaluated_at, field_name="evaluated_at"))
        if self.schema_version != RECOVERY_DECISION_SCHEMA_VERSION:
            raise ValueError(f"unsupported recovery decision schema {self.schema_version!r}")
        object.__setattr__(self, "decision_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "job_id": self.job_id,
            "phase_run_id": self.phase_run_id,
            "attempt_id": self.attempt_id,
            "phase": self.phase,
            "phase_state": self.phase_state,
            "attempt_state": self.attempt_state,
            "operation_id": self.operation_id,
            "operation_semantics_id": self.operation_semantics_id,
            "operation_semantics_version": self.operation_semantics_version,
            "operation_semantics_digest": self.operation_semantics_digest,
            "policy_id": self.policy_id,
            "policy_version": self.policy_version,
            "policy_digest": self.policy_digest,
            "disposition": self.disposition,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "evidence_refs": list(self.evidence_refs),
            "effect_boundary": self.effect_boundary,
            "next_action": self.next_action,
            "checkpoint_ref": self.checkpoint_ref,
            "startup_generation": self.startup_generation,
            "evaluated_at": self.evaluated_at.isoformat(),
            "schema_version": self.schema_version,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "decision_digest": self.decision_digest}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "RecoveryDecision":
        if not isinstance(payload, Mapping):
            raise ValueError("recovery decision must be an object")
        verify_record_digest(payload, field_name="decision_digest")
        allowed = set(cls.__dataclass_fields__) - {"decision_digest"}  # type: ignore[attr-defined]
        allowed.add("decision_digest")
        if set(payload) - allowed:
            raise ValueError("unknown recovery decision fields")
        result = cls(
            decision_id=payload["decision_id"],
            job_id=payload["job_id"],
            phase_run_id=payload["phase_run_id"],
            attempt_id=payload["attempt_id"],
            phase=payload["phase"],
            phase_state=payload["phase_state"],
            attempt_state=payload["attempt_state"],
            operation_id=payload["operation_id"],
            operation_semantics_id=payload["operation_semantics_id"],
            operation_semantics_version=payload["operation_semantics_version"],
            operation_semantics_digest=payload["operation_semantics_digest"],
            policy_id=payload["policy_id"],
            policy_version=payload["policy_version"],
            policy_digest=payload["policy_digest"],
            disposition=payload["disposition"],
            reason_code=payload["reason_code"],
            reason=payload["reason"],
            evidence_refs=tuple(payload.get("evidence_refs", ())),
            effect_boundary=payload.get("effect_boundary", RecoveryEffectBoundary.NONE.value),
            next_action=payload.get("next_action", "operator review required"),
            checkpoint_ref=payload.get("checkpoint_ref"),
            startup_generation=payload.get("startup_generation", "unknown"),
            evaluated_at=datetime.fromisoformat(payload["evaluated_at"]),
            schema_version=payload.get("schema_version", RECOVERY_DECISION_SCHEMA_VERSION),
        )
        if result.decision_digest != payload.get("decision_digest"):
            raise ValueError("recovery decision digest does not match its canonical content")
        return result


__all__ = [
    "RECOVERY_DECISION_SCHEMA_VERSION",
    "RecoveryDecision",
    "RecoveryDisposition",
    "RecoveryEffectBoundary",
]
