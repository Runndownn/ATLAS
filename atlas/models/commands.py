"""Versioned command contracts for every operator/control surface."""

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

COMMAND_SCHEMA_VERSION = "1.0"


class CommandAction(str, Enum):
    """Commands admitted by the local lifecycle control plane."""

    SUBMIT = "submit"
    PAUSE = "pause"
    RESUME = "resume"
    CANCEL = "cancel"
    RETRY = "retry"
    RECONCILE = "reconcile"
    REVIEW = "review"


class CommandState(str, Enum):
    """Durable command disposition."""

    PENDING = "pending"
    APPLIED = "applied"
    REJECTED = "rejected"
    CONFLICT = "conflict"


class CommandConflictError(ValueError):
    """Raised when an idempotency key is reused with a different request."""


class CommandTargetScope(str, Enum):
    """Target scope for a command; submission has no existing job target."""

    SUBMISSION = "submission"
    JOB = "job"
    PHASE = "phase"
    ATTEMPT = "attempt"


def _command_state(value: CommandState | str) -> str:
    normalized = getattr(value, "value", value)
    if normalized not in {item.value for item in CommandState}:
        raise ValueError("unsupported command state")
    return normalized


@dataclass(frozen=True)
class CommandTarget:
    """Validated target identity with no raw path or content fields."""

    job_id: str | None = None
    scope: CommandTargetScope | str = CommandTargetScope.SUBMISSION
    phase_run_id: str | None = None
    attempt_id: str | None = None
    schema_version: str = COMMAND_SCHEMA_VERSION
    target_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "job_id", optional_bounded_text(self.job_id, field_name="job_id"))
        scope = getattr(self.scope, "value", self.scope)
        if scope not in {item.value for item in CommandTargetScope}:
            raise ValueError("unsupported command target scope")
        object.__setattr__(self, "scope", scope)
        object.__setattr__(self, "phase_run_id", optional_bounded_text(self.phase_run_id, field_name="phase_run_id"))
        object.__setattr__(self, "attempt_id", optional_bounded_text(self.attempt_id, field_name="attempt_id"))
        if scope == CommandTargetScope.SUBMISSION.value and any(
            value is not None for value in (self.job_id, self.phase_run_id, self.attempt_id)
        ):
            raise ValueError("submission target cannot contain job, phase, or attempt identity")
        if scope == CommandTargetScope.JOB.value and (
            self.job_id is None or self.phase_run_id is not None or self.attempt_id is not None
        ):
            raise ValueError("job target requires only job_id")
        if scope == CommandTargetScope.PHASE.value and (
            self.job_id is None or self.phase_run_id is None or self.attempt_id is not None
        ):
            raise ValueError("phase target requires job_id and phase_run_id")
        if scope == CommandTargetScope.ATTEMPT.value and (
            self.job_id is None or self.phase_run_id is None or self.attempt_id is None
        ):
            raise ValueError("attempt target requires job, phase, and attempt identity")
        if self.schema_version != COMMAND_SCHEMA_VERSION:
            raise ValueError(f"unsupported command schema version {self.schema_version!r}")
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
        return {**self._unsigned_dict(), "target_digest": self.target_digest}

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "CommandTarget":
        supplied = payload.get("target_digest")
        unsigned = {key: value for key, value in payload.items() if key != "target_digest"}
        if not isinstance(supplied, str) or supplied != document_digest(unsigned):
            raise ValueError("target_digest does not match the serialized command target")
        result = cls(
            job_id=payload.get("job_id"),
            scope=payload["scope"],
            phase_run_id=payload.get("phase_run_id"),
            attempt_id=payload.get("attempt_id"),
            schema_version=payload["schema_version"],
        )
        if result.target_digest != supplied:
            raise ValueError("target_digest does not match the normalized command target")
        return result

    def to_control_target(self):
        """Adapt a job/phase/attempt target to the legacy safe-point contract."""

        if self.scope == CommandTargetScope.SUBMISSION.value:
            raise ValueError("submission target cannot become a control target")
        from atlas.models.controls import ControlTarget

        return ControlTarget(
            job_id=self.job_id or "",
            scope=self.scope,
            phase_run_id=self.phase_run_id,
            attempt_id=self.attempt_id,
        )


@dataclass(frozen=True)
class CommandRequest:
    """Immutable command admission record and owner-settled result."""

    command_id: str
    action: CommandAction | str
    target: CommandTarget
    actor: str
    correlation_id: str
    idempotency_key: str
    reason: str
    expected_state: str | None = None
    expected_version: int | None = None
    payload_digest: str | None = None
    requested_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    state: CommandState | str = CommandState.PENDING
    decided_by: str | None = None
    decision_reason: str | None = None
    result_code: str | None = None
    result_ref: str | None = None
    result_digest: str | None = None
    decided_at: datetime | None = None
    schema_version: str = COMMAND_SCHEMA_VERSION
    request_digest: str = field(init=False)
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        for field_name in ("command_id", "actor", "correlation_id", "idempotency_key"):
            object.__setattr__(self, field_name, bounded_text(getattr(self, field_name), field_name=field_name))
        action = getattr(self.action, "value", self.action)
        if action not in {item.value for item in CommandAction}:
            raise ValueError("unsupported command action")
        object.__setattr__(self, "action", action)
        if not isinstance(self.target, CommandTarget):
            raise TypeError("target must be a CommandTarget")
        object.__setattr__(self, "reason", redact_text(self.reason, field_name="reason", maximum=1024))
        object.__setattr__(self, "expected_state", optional_bounded_text(self.expected_state, field_name="expected_state"))
        if self.expected_version is not None:
            object.__setattr__(self, "expected_version", nonnegative_integer(self.expected_version, field_name="expected_version"))
        if (self.expected_state is None) != (self.expected_version is None):
            raise ValueError("expected state and version must be supplied together")
        if self.payload_digest is not None:
            object.__setattr__(self, "payload_digest", _digest_text(self.payload_digest, "payload_digest"))
        for field_name in ("result_code", "result_ref"):
            object.__setattr__(
                self,
                field_name,
                optional_bounded_text(getattr(self, field_name), field_name=field_name),
            )
        if self.result_digest is not None:
            object.__setattr__(self, "result_digest", _digest_text(self.result_digest, "result_digest"))
        object.__setattr__(self, "requested_at", aware_utc(self.requested_at, field_name="requested_at"))
        object.__setattr__(self, "state", _command_state(self.state))
        object.__setattr__(self, "decided_by", optional_bounded_text(self.decided_by, field_name="decided_by"))
        object.__setattr__(
            self,
            "decision_reason",
            redact_text(self.decision_reason, field_name="decision_reason", maximum=1024)
            if self.decision_reason is not None
            else None,
        )
        object.__setattr__(
            self,
            "decided_at",
            aware_utc(self.decided_at, field_name="decided_at") if self.decided_at is not None else None,
        )
        if self.schema_version != COMMAND_SCHEMA_VERSION:
            raise ValueError(f"unsupported command schema version {self.schema_version!r}")
        if self.state == CommandState.PENDING.value:
            if any(
                value is not None
                for value in (self.decided_by, self.decision_reason, self.result_code, self.result_ref, self.result_digest, self.decided_at)
            ):
                raise ValueError("pending command cannot contain settlement fields")
        elif self.decided_by is None or self.decision_reason is None or self.decided_at is None:
            raise ValueError("settled command requires decision actor, reason, and time")
        object.__setattr__(self, "request_digest", document_digest(self._request_identity_dict()))
        object.__setattr__(self, "record_digest", document_digest(self._unsigned_dict()))

    @property
    def pending(self) -> bool:
        return self.state == CommandState.PENDING.value

    def _request_identity_dict(self) -> dict[str, Any]:
        return {
            "command_id": self.command_id,
            "action": self.action,
            "target": self.target.to_dict(),
            "actor": self.actor,
            "correlation_id": self.correlation_id,
            "idempotency_key": self.idempotency_key,
            "reason": self.reason,
            "expected_state": self.expected_state,
            "expected_version": self.expected_version,
            "payload_digest": self.payload_digest,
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
            "result_code": self.result_code,
            "result_ref": self.result_ref,
            "result_digest": self.result_digest,
            "decided_at": self.decided_at.isoformat() if self.decided_at is not None else None,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}

    def settle(
        self,
        state: CommandState | str,
        *,
        decided_by: str,
        reason: str,
        result_code: str | None = None,
        result_ref: str | None = None,
        result_digest: str | None = None,
        decided_at: datetime | None = None,
    ) -> "CommandRequest":
        normalized = _command_state(state)
        if self.state != CommandState.PENDING.value:
            raise ValueError("only a pending command can be settled")
        if normalized == CommandState.PENDING.value:
            raise ValueError("settlement must leave pending state")
        return CommandRequest(
            command_id=self.command_id,
            action=self.action,
            target=self.target,
            actor=self.actor,
            correlation_id=self.correlation_id,
            idempotency_key=self.idempotency_key,
            reason=self.reason,
            expected_state=self.expected_state,
            expected_version=self.expected_version,
            payload_digest=self.payload_digest,
            requested_at=self.requested_at,
            state=normalized,
            decided_by=decided_by,
            decision_reason=reason,
            result_code=result_code,
            result_ref=result_ref,
            result_digest=result_digest,
            decided_at=decided_at or datetime.now(UTC),
            schema_version=self.schema_version,
        )

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "CommandRequest":
        verify_record_digest(payload)
        target_payload = payload.get("target")
        if not isinstance(target_payload, dict):
            raise ValueError("command target must be an object")
        result = cls(
            command_id=payload["command_id"],
            action=payload["action"],
            target=CommandTarget.from_dict(target_payload),
            actor=payload["actor"],
            correlation_id=payload["correlation_id"],
            idempotency_key=payload["idempotency_key"],
            reason=payload["reason"],
            expected_state=payload.get("expected_state"),
            expected_version=payload.get("expected_version"),
            payload_digest=payload.get("payload_digest"),
            requested_at=datetime.fromisoformat(payload["requested_at"]),
            state=payload["state"],
            decided_by=payload.get("decided_by"),
            decision_reason=payload.get("decision_reason"),
            result_code=payload.get("result_code"),
            result_ref=payload.get("result_ref"),
            result_digest=payload.get("result_digest"),
            decided_at=datetime.fromisoformat(payload["decided_at"]) if payload.get("decided_at") else None,
            schema_version=payload["schema_version"],
        )
        if result.request_digest != payload.get("request_digest"):
            raise ValueError("request_digest does not match the command")
        if result.record_digest != payload["record_digest"]:
            raise ValueError("record_digest does not match the command")
        return result


def _digest_text(value: str, field_name: str) -> str:
    if not isinstance(value, str) or len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise ValueError(f"{field_name} must be a lowercase SHA-256 digest")
    return value


__all__ = [
    "COMMAND_SCHEMA_VERSION",
    "CommandAction",
    "CommandConflictError",
    "CommandRequest",
    "CommandState",
    "CommandTarget",
    "CommandTargetScope",
]
