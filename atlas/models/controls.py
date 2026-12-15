"""Versioned operator-control request and acknowledgement contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    document_digest,
    nonnegative_integer,
    optional_bounded_text,
    redact_text,
    verify_record_digest,
)
from atlas.models.states import ControlRequestState

CONTROL_SCHEMA_VERSION = "1.0"


class ControlAction(str, Enum):
    """Actions accepted by the lifecycle control plane."""

    PAUSE = "pause"
    RESUME = "resume"
    CANCEL = "cancel"


class ControlTargetScope(str, Enum):
    """The narrowest lifecycle entity a request addresses."""

    JOB = "job"
    PHASE = "phase"
    ATTEMPT = "attempt"


def _control_state(value: ControlRequestState | str) -> str:
    normalized = getattr(value, "value", value)
    if normalized not in {item.value for item in ControlRequestState}:
        raise ValueError("unsupported control request state")
    return normalized


@dataclass(frozen=True)
class ControlTarget:
    """A scope-bound target; foreign-entity checks belong to the core owner."""

    job_id: str
    scope: ControlTargetScope | str = ControlTargetScope.JOB
    phase_run_id: str | None = None
    attempt_id: str | None = None
    schema_version: str = CONTROL_SCHEMA_VERSION
    target_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "job_id", bounded_text(self.job_id, field_name="job_id"))
        scope = getattr(self.scope, "value", self.scope)
        if scope not in {item.value for item in ControlTargetScope}:
            raise ValueError("unsupported control target scope")
        object.__setattr__(self, "scope", scope)
        object.__setattr__(self, "phase_run_id", optional_bounded_text(self.phase_run_id, field_name="phase_run_id"))
        object.__setattr__(self, "attempt_id", optional_bounded_text(self.attempt_id, field_name="attempt_id"))
        if scope == ControlTargetScope.JOB.value and (self.phase_run_id is not None or self.attempt_id is not None):
            raise ValueError("job-scoped target cannot include phase or attempt identity")
        if scope == ControlTargetScope.PHASE.value and self.phase_run_id is None:
            raise ValueError("phase-scoped target requires phase_run_id")
        if scope == ControlTargetScope.PHASE.value and self.attempt_id is not None:
            raise ValueError("phase-scoped target cannot include attempt identity")
        if scope == ControlTargetScope.ATTEMPT.value and (self.phase_run_id is None or self.attempt_id is None):
            raise ValueError("attempt-scoped target requires phase_run_id and attempt_id")
        if self.schema_version != CONTROL_SCHEMA_VERSION:
            raise ValueError(f"unsupported control schema version {self.schema_version!r}")
        object.__setattr__(self, "target_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "scope": self.scope,
            "phase_run_id": self.phase_run_id,
            "attempt_id": self.attempt_id,
            "schema_version": self.schema_version,
        }

    def to_dict(self) -> dict[str, Any]:
        result = self._unsigned_dict()
        result["target_digest"] = self.target_digest
        return result

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ControlTarget":
        supplied = payload.get("target_digest")
        if not isinstance(supplied, str) or supplied != document_digest({key: value for key, value in payload.items() if key != "target_digest"}):
            raise ValueError("target_digest does not match the serialized target")
        result = cls(
            job_id=payload["job_id"],
            scope=payload["scope"],
            phase_run_id=payload.get("phase_run_id"),
            attempt_id=payload.get("attempt_id"),
            schema_version=payload["schema_version"],
        )
        if result.target_digest != supplied:
            raise ValueError("target_digest does not match the normalized target")
        return result


@dataclass(frozen=True)
class ControlRequest:
    """An immutable request plus its core-owned acknowledgement snapshot.

    ``PENDING`` is the canonical requested state in the existing lifecycle
    state machine.  Acknowledgement produces a new record rather than
    mutating the submitted request, so idempotency identity and audit history
    remain explicit.
    """

    request_id: str
    action: ControlAction | str
    target: ControlTarget
    actor: str
    correlation_id: str
    idempotency_key: str
    reason: str
    expected_state: str | None = None
    expected_version: int | None = None
    requested_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    state: ControlRequestState | str = ControlRequestState.PENDING
    decided_by: str | None = None
    decision_reason: str | None = None
    decided_at: datetime | None = None
    checkpoint_ref: str | None = None
    schema_version: str = CONTROL_SCHEMA_VERSION
    request_digest: str = field(init=False)
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        for field_name in ("request_id", "actor", "correlation_id", "idempotency_key"):
            object.__setattr__(self, field_name, bounded_text(getattr(self, field_name), field_name=field_name))
        action = getattr(self.action, "value", self.action)
        if action not in {item.value for item in ControlAction}:
            raise ValueError("unsupported control action")
        object.__setattr__(self, "action", action)
        if not isinstance(self.target, ControlTarget):
            raise ValueError("target must be a ControlTarget")
        object.__setattr__(self, "reason", redact_text(self.reason, field_name="reason", maximum=1024))
        object.__setattr__(self, "expected_state", optional_bounded_text(self.expected_state, field_name="expected_state"))
        if self.expected_version is not None:
            object.__setattr__(self, "expected_version", nonnegative_integer(self.expected_version, field_name="expected_version"))
        if (self.expected_state is None) != (self.expected_version is None):
            raise ValueError("expected state and version must be supplied together")
        object.__setattr__(self, "requested_at", aware_utc(self.requested_at, field_name="requested_at"))
        object.__setattr__(self, "state", _control_state(self.state))
        object.__setattr__(self, "decided_by", optional_bounded_text(self.decided_by, field_name="decided_by"))
        if self.decision_reason is not None:
            object.__setattr__(self, "decision_reason", redact_text(self.decision_reason, field_name="decision_reason", maximum=1024))
        object.__setattr__(self, "decided_at", aware_utc(self.decided_at, field_name="decided_at") if self.decided_at is not None else None)
        object.__setattr__(self, "checkpoint_ref", optional_bounded_text(self.checkpoint_ref, field_name="checkpoint_ref"))
        if self.schema_version != CONTROL_SCHEMA_VERSION:
            raise ValueError(f"unsupported control schema version {self.schema_version!r}")
        if self.state == ControlRequestState.PENDING.value:
            if any(value is not None for value in (self.decided_by, self.decision_reason, self.decided_at, self.checkpoint_ref)):
                raise ValueError("pending control request cannot contain acknowledgement fields")
        elif self.decided_by is None or self.decision_reason is None or self.decided_at is None:
            raise ValueError("acknowledged control request requires decision actor, reason, and time")
        object.__setattr__(self, "request_digest", document_digest(self._request_identity_dict()))
        object.__setattr__(self, "record_digest", document_digest(self._unsigned_dict()))

    @property
    def requested(self) -> bool:
        """Whether this record is awaiting the core owner's decision."""

        return self.state == ControlRequestState.PENDING.value

    def _request_identity_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "action": self.action,
            "target": self.target.to_dict(),
            "actor": self.actor,
            "correlation_id": self.correlation_id,
            "idempotency_key": self.idempotency_key,
            "reason": self.reason,
            "expected_state": self.expected_state,
            "expected_version": self.expected_version,
            "requested_at": self.requested_at.isoformat(),
            "schema_version": self.schema_version,
        }

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            **self._request_identity_dict(),
            "request_digest": self.request_digest,
            "state": self.state,
            "decided_by": self.decided_by,
            "decision_reason": self.decision_reason,
            "decided_at": self.decided_at.isoformat() if self.decided_at is not None else None,
            "checkpoint_ref": self.checkpoint_ref,
        }

    def to_dict(self) -> dict[str, Any]:
        result = self._unsigned_dict()
        result["request_digest"] = self.request_digest
        result["record_digest"] = self.record_digest
        return result

    def acknowledge(
        self,
        state: ControlRequestState | str,
        *,
        decided_by: str,
        reason: str,
        decided_at: datetime | None = None,
        checkpoint_ref: str | None = None,
    ) -> "ControlRequest":
        """Return an applied/rejected/superseded acknowledgement snapshot."""

        normalized = _control_state(state)
        if self.state != ControlRequestState.PENDING.value:
            raise ValueError("only a pending control request can be acknowledged")
        if normalized == ControlRequestState.PENDING.value:
            raise ValueError("acknowledgement must move out of pending state")
        return ControlRequest(
            request_id=self.request_id,
            action=self.action,
            target=self.target,
            actor=self.actor,
            correlation_id=self.correlation_id,
            idempotency_key=self.idempotency_key,
            reason=self.reason,
            expected_state=self.expected_state,
            expected_version=self.expected_version,
            requested_at=self.requested_at,
            state=normalized,
            decided_by=decided_by,
            decision_reason=reason,
            decided_at=decided_at or datetime.now(UTC),
            checkpoint_ref=checkpoint_ref,
            schema_version=self.schema_version,
        )

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ControlRequest":
        verify_record_digest(payload)
        target_payload = payload.get("target")
        if not isinstance(target_payload, dict):
            raise ValueError("control request target must be an object")
        result = cls(
            request_id=payload["request_id"],
            action=payload["action"],
            target=ControlTarget.from_dict(target_payload),
            actor=payload["actor"],
            correlation_id=payload["correlation_id"],
            idempotency_key=payload["idempotency_key"],
            reason=payload["reason"],
            expected_state=payload.get("expected_state"),
            expected_version=payload.get("expected_version"),
            requested_at=datetime.fromisoformat(payload["requested_at"]),
            state=payload["state"],
            decided_by=payload.get("decided_by"),
            decision_reason=payload.get("decision_reason"),
            decided_at=datetime.fromisoformat(payload["decided_at"]) if payload.get("decided_at") else None,
            checkpoint_ref=payload.get("checkpoint_ref"),
            schema_version=payload["schema_version"],
        )
        if result.request_digest != payload.get("request_digest"):
            raise ValueError("request_digest does not match the control request")
        if result.record_digest != payload["record_digest"]:
            raise ValueError("record_digest does not match the control request")
        return result


__all__ = [
    "CONTROL_SCHEMA_VERSION",
    "ControlAction",
    "ControlRequest",
    "ControlRequestState",
    "ControlTarget",
    "ControlTargetScope",
]
