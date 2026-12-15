"""Evidence-bound promotion-decision contracts.

The decision record is deliberately separate from findings and evidence.  It
records who or what made one bounded decision for one subject/policy scope and
binds that decision to the exact evidence-set, policy, command, and lifecycle
version observed at submission time.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
import re
from typing import Any

from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    document_digest,
    nonnegative_integer,
    optional_bounded_text,
    redact_text,
    sha256_digest,
    verify_record_digest,
)


REVIEW_SCHEMA_VERSION = "1.0"
_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,127}$")
_VERSION_RE = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){1,2}$")


class ReviewIntegrityError(ValueError):
    """A malformed, conflicting, or stale promotion decision."""


class ReviewStaleError(ReviewIntegrityError):
    """A guarded review command no longer matches the current decision head."""


class PromotionDecisionKind(str, Enum):
    """Decision values consumed by the later publication gate."""

    APPROVE = "approve"
    REJECT = "reject"
    HOLD = "hold"


class ReviewActorType(str, Enum):
    """Bounded actor classes; plugin/model output is intentionally absent."""

    HUMAN = "human"
    LOCAL_POLICY = "local_policy"
    EXTERNAL_AUTHORITY = "external_authority"


_DECISIONS = frozenset(item.value for item in PromotionDecisionKind)
_ACTOR_TYPES = frozenset(item.value for item in ReviewActorType)


def _token(value: object, *, field_name: str, maximum: int = 128) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=maximum)
    if _TOKEN_RE.fullmatch(normalized) is None:
        raise ReviewIntegrityError(f"{field_name} must be a lowercase review token")
    return normalized


def _version(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=32)
    if _VERSION_RE.fullmatch(normalized) is None:
        raise ReviewIntegrityError(f"{field_name} must be a numeric version")
    return normalized


def _enum_value(value: object, allowed: frozenset[str], *, field_name: str) -> str:
    normalized = getattr(value, "value", value)
    if normalized not in allowed:
        raise ReviewIntegrityError(f"{field_name} has unsupported value {normalized!r}")
    return str(normalized)


def _optional_digest(value: object, *, field_name: str) -> str | None:
    if value is None:
        return None
    try:
        return sha256_digest(value, field_name=field_name)
    except ValueError as exc:
        raise ReviewIntegrityError(str(exc)) from exc


@dataclass(frozen=True)
class PromotionDecision:
    """One immutable decision for one exact subject and policy scope."""

    job_id: str
    subject_kind: str
    subject_ref: str
    policy_scope: str
    evidence_set_digest: str
    policy_id: str
    policy_version: str
    policy_digest: str
    actor_type: ReviewActorType | str
    actor_id: str
    decision: PromotionDecisionKind | str
    reason_code: str
    reason: str
    lifecycle_version: int
    command_id: str
    phase_run_id: str | None = None
    attempt_id: str | None = None
    decided_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    valid_until: datetime | None = None
    supersedes_decision_id: str | None = None
    decision_id: str | None = None
    schema_version: str = REVIEW_SCHEMA_VERSION
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "job_id", bounded_text(self.job_id, field_name="job_id", maximum=256))
        object.__setattr__(self, "subject_kind", _token(self.subject_kind, field_name="subject_kind"))
        object.__setattr__(self, "subject_ref", bounded_text(self.subject_ref, field_name="subject_ref", maximum=1024))
        object.__setattr__(self, "policy_scope", _token(self.policy_scope, field_name="policy_scope"))
        for field_name in ("evidence_set_digest", "policy_digest"):
            try:
                object.__setattr__(self, field_name, sha256_digest(getattr(self, field_name), field_name=field_name))
            except ValueError as exc:
                raise ReviewIntegrityError(str(exc)) from exc
        object.__setattr__(self, "policy_id", _token(self.policy_id, field_name="policy_id"))
        object.__setattr__(self, "policy_version", _version(self.policy_version, field_name="policy_version"))
        object.__setattr__(self, "actor_type", _enum_value(self.actor_type, _ACTOR_TYPES, field_name="actor_type"))
        object.__setattr__(self, "actor_id", redact_text(self.actor_id, field_name="actor_id", maximum=256))
        object.__setattr__(self, "decision", _enum_value(self.decision, _DECISIONS, field_name="decision"))
        object.__setattr__(self, "reason_code", _token(self.reason_code, field_name="reason_code"))
        object.__setattr__(self, "reason", redact_text(self.reason, field_name="reason", maximum=2048))
        try:
            object.__setattr__(self, "lifecycle_version", nonnegative_integer(self.lifecycle_version, field_name="lifecycle_version"))
        except ValueError as exc:
            raise ReviewIntegrityError(str(exc)) from exc
        object.__setattr__(self, "command_id", bounded_text(self.command_id, field_name="command_id", maximum=256))
        for field_name in ("phase_run_id", "attempt_id"):
            object.__setattr__(
                self,
                field_name,
                optional_bounded_text(getattr(self, field_name), field_name=field_name, maximum=256),
            )
        if self.attempt_id is not None and self.phase_run_id is None:
            raise ReviewIntegrityError("attempt_id requires phase_run_id")
        object.__setattr__(self, "decided_at", aware_utc(self.decided_at, field_name="decided_at"))
        if self.valid_until is not None:
            valid_until = aware_utc(self.valid_until, field_name="valid_until")
            if valid_until <= self.decided_at:
                raise ReviewIntegrityError("valid_until must follow decided_at")
            object.__setattr__(self, "valid_until", valid_until)
        object.__setattr__(
            self,
            "supersedes_decision_id",
            _optional_digest(self.supersedes_decision_id, field_name="supersedes_decision_id"),
        )
        if self.schema_version != REVIEW_SCHEMA_VERSION:
            raise ReviewIntegrityError(f"unsupported review schema {self.schema_version!r}")
        expected_id = document_digest(self._identity_dict())
        if self.decision_id is None:
            object.__setattr__(self, "decision_id", expected_id)
        else:
            try:
                supplied_id = sha256_digest(self.decision_id, field_name="decision_id")
            except ValueError as exc:
                raise ReviewIntegrityError(str(exc)) from exc
            if supplied_id != expected_id:
                raise ReviewIntegrityError("decision_id does not match the canonical decision identity")
        object.__setattr__(self, "record_digest", document_digest(self._unsigned_dict()))

    @property
    def publication_allowed(self) -> bool:
        """Whether the decision itself permits a later publication gate."""

        return self.decision == PromotionDecisionKind.APPROVE.value

    @property
    def scope_key(self) -> tuple[str, str, str, str]:
        return (self.subject_kind, self.subject_ref, self.policy_id, self.policy_scope)

    def is_valid(self, now: datetime | None = None) -> bool:
        if self.valid_until is None:
            return True
        current = aware_utc(now or datetime.now(UTC), field_name="now")
        return current < self.valid_until

    def _identity_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "job_id": self.job_id,
            "subject_kind": self.subject_kind,
            "subject_ref": self.subject_ref,
            "policy_scope": self.policy_scope,
            "evidence_set_digest": self.evidence_set_digest,
            "policy_id": self.policy_id,
            "policy_version": self.policy_version,
            "policy_digest": self.policy_digest,
            "actor_type": self.actor_type,
            "actor_id": self.actor_id,
            "decision": self.decision,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "lifecycle_version": self.lifecycle_version,
            "command_id": self.command_id,
            "phase_run_id": self.phase_run_id,
            "attempt_id": self.attempt_id,
            "decided_at": self.decided_at.isoformat(),
            "valid_until": self.valid_until.isoformat() if self.valid_until else None,
            "supersedes_decision_id": self.supersedes_decision_id,
        }

    def _unsigned_dict(self) -> dict[str, Any]:
        return {**self._identity_dict(), "decision_id": self.decision_id}

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "PromotionDecision":
        if not isinstance(payload, Mapping):
            raise ReviewIntegrityError("promotion decision must be an object")
        verify_record_digest(payload)
        allowed = set(cls.__dataclass_fields__) - {"record_digest"}  # type: ignore[attr-defined]
        allowed.add("record_digest")
        if set(payload) - allowed:
            raise ReviewIntegrityError("unknown promotion decision fields")
        try:
            result = cls(
                job_id=payload["job_id"],
                subject_kind=payload["subject_kind"],
                subject_ref=payload["subject_ref"],
                policy_scope=payload["policy_scope"],
                evidence_set_digest=payload["evidence_set_digest"],
                policy_id=payload["policy_id"],
                policy_version=payload["policy_version"],
                policy_digest=payload["policy_digest"],
                actor_type=payload["actor_type"],
                actor_id=payload["actor_id"],
                decision=payload["decision"],
                reason_code=payload["reason_code"],
                reason=payload["reason"],
                lifecycle_version=payload["lifecycle_version"],
                command_id=payload["command_id"],
                phase_run_id=payload.get("phase_run_id"),
                attempt_id=payload.get("attempt_id"),
                decided_at=datetime.fromisoformat(payload["decided_at"]),
                valid_until=datetime.fromisoformat(payload["valid_until"]) if payload.get("valid_until") else None,
                supersedes_decision_id=payload.get("supersedes_decision_id"),
                decision_id=payload.get("decision_id"),
                schema_version=payload.get("schema_version", REVIEW_SCHEMA_VERSION),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ReviewIntegrityError("promotion decision is malformed") from exc
        if result.record_digest != payload["record_digest"]:
            raise ReviewIntegrityError("record_digest does not match the promotion decision")
        return result


__all__ = [
    "PromotionDecision",
    "PromotionDecisionKind",
    "ReviewActorType",
    "ReviewIntegrityError",
    "ReviewStaleError",
    "REVIEW_SCHEMA_VERSION",
]
