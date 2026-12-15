"""Versioned retention policy, planning, and cleanup evidence contracts.

Retention records are intentionally separate from lifecycle authority.  A
retention plan may recommend or authorize cleanup, but it cannot rewrite
jobs, attempts, findings, publications, or other authoritative history.
"""

from __future__ import annotations

import ntpath
import posixpath
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum
from typing import Any

from atlas.models.contracts import aware_utc, bounded_text, document_digest, json_safe


RETENTION_SCHEMA_VERSION = "1.0"
RETENTION_POLICY_VERSION = "1.0"
_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._:@+-]{0,255}$")
_VERSION_RE = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){1,2}$")


class RetentionPolicyError(ValueError):
    """A malformed policy or an unsafe retention decision."""


class RetentionClass(str, Enum):
    AUTHORITATIVE_HISTORY = "authoritative_history"
    REPLAY_CRITICAL = "replay_critical"
    PUBLICATION = "publication"
    WORKSPACE = "workspace"
    CACHE = "cache"
    PLUGIN_OUTPUT = "plugin_output"
    DIAGNOSTIC = "diagnostic"
    TELEMETRY = "telemetry"
    UNKNOWN = "unknown"


class RetentionHoldKind(str, Enum):
    LEGAL = "legal"
    INCIDENT = "incident"
    REPLAY = "replay"
    PUBLICATION = "publication"
    OPERATOR = "operator"


class RetentionObjectStatus(str, Enum):
    ACTIVE = "active"
    DELETING = "deleting"
    DELETED = "deleted"
    BLOCKED = "blocked"


class RetentionPlanItemStatus(str, Enum):
    PENDING = "pending"
    IN_FLIGHT = "in_flight"
    DELETED = "deleted"
    ALREADY_ABSENT = "already_absent"
    RETAINED = "retained"
    BLOCKED = "blocked"
    FAILED = "failed"
    UNKNOWN = "unknown"


class CleanupAttemptStatus(str, Enum):
    IN_FLIGHT = "in_flight"
    DELETED = "deleted"
    ALREADY_ABSENT = "already_absent"
    BLOCKED = "blocked"
    FAILED = "failed"
    UNKNOWN = "unknown"


class TombstoneStatus(str, Enum):
    REQUESTED = "requested"
    DELETED = "deleted"
    ALREADY_ABSENT = "already_absent"
    BLOCKED = "blocked"
    FAILED = "failed"
    UNKNOWN = "unknown"


_RETENTION_CLASSES = frozenset(item.value for item in RetentionClass)
_HOLD_KINDS = frozenset(item.value for item in RetentionHoldKind)
_OBJECT_STATUSES = frozenset(item.value for item in RetentionObjectStatus)
_ITEM_STATUSES = frozenset(item.value for item in RetentionPlanItemStatus)
_ATTEMPT_STATUSES = frozenset(item.value for item in CleanupAttemptStatus)
_TOMBSTONE_STATUSES = frozenset(item.value for item in TombstoneStatus)


def _enum_value(value: object, allowed: frozenset[str], *, field_name: str) -> str:
    normalized = getattr(value, "value", value)
    if normalized not in allowed:
        raise RetentionPolicyError(f"{field_name} has unsupported value {normalized!r}")
    return str(normalized)


def _token(value: object, *, field_name: str, maximum: int = 256) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=maximum)
    if _TOKEN_RE.fullmatch(normalized) is None:
        raise RetentionPolicyError(f"{field_name} must be a bounded retention token")
    return normalized


def _version(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=32)
    if _VERSION_RE.fullmatch(normalized) is None:
        raise RetentionPolicyError(f"{field_name} must be a numeric version")
    return normalized


def _text(value: object, *, field_name: str, maximum: int = 1024) -> str:
    return bounded_text(value, field_name=field_name, maximum=maximum)


def _nonnegative(value: object, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise RetentionPolicyError(f"{field_name} must be a non-negative integer")
    return value


def _positive(value: object, *, field_name: str) -> int:
    normalized = _nonnegative(value, field_name=field_name)
    if normalized == 0:
        raise RetentionPolicyError(f"{field_name} must be positive")
    return normalized


def _timestamp(value: datetime, *, field_name: str) -> datetime:
    try:
        return aware_utc(value, field_name=field_name)
    except (TypeError, ValueError) as exc:
        raise RetentionPolicyError(str(exc)) from exc


def _optional_timestamp(value: datetime | None, *, field_name: str) -> datetime | None:
    return None if value is None else _timestamp(value, field_name=field_name)


def _safe_provider_key(value: object) -> str:
    normalized = _text(value, field_name="provider_key", maximum=4096).replace("\\", "/")
    if (
        not normalized
        or normalized.startswith("/")
        or ntpath.isabs(normalized)
        or ntpath.splitdrive(normalized)[0]
        or "\x00" in normalized
    ):
        raise RetentionPolicyError("provider_key must be a relative provider-owned identity")
    parts = normalized.split("/")
    if any(not part or part in {".", ".."} for part in parts):
        raise RetentionPolicyError("provider_key must not contain traversal or empty components")
    if posixpath.normpath(normalized) != normalized:
        raise RetentionPolicyError("provider_key must be normalized")
    return normalized


def _digest_matches(value: str, expected: str, *, field_name: str) -> str:
    if value and value != expected:
        raise RetentionPolicyError(f"{field_name} does not match its retained record")
    return expected


@dataclass(frozen=True)
class RetentionClassRule:
    """Explicit age and preservation semantics for one retention class."""

    retention_class: RetentionClass | str
    minimum_age_seconds: int
    preserve_required: bool
    backup_required: bool = False
    replay_required: bool = False
    schema_version: str = RETENTION_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "retention_class", _enum_value(self.retention_class, _RETENTION_CLASSES, field_name="retention_class"))
        object.__setattr__(self, "minimum_age_seconds", _nonnegative(self.minimum_age_seconds, field_name="minimum_age_seconds"))
        for field_name in ("preserve_required", "backup_required", "replay_required"):
            if not isinstance(getattr(self, field_name), bool):
                raise RetentionPolicyError(f"{field_name} must be boolean")
        if self.retention_class == RetentionClass.UNKNOWN.value and not self.preserve_required:
            raise RetentionPolicyError("unknown retention class must always be preserved")
        if self.schema_version != RETENTION_SCHEMA_VERSION:
            raise RetentionPolicyError(f"unsupported retention rule schema {self.schema_version!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "retention_class": self.retention_class,
            "minimum_age_seconds": self.minimum_age_seconds,
            "preserve_required": self.preserve_required,
            "backup_required": self.backup_required,
            "replay_required": self.replay_required,
            "schema_version": self.schema_version,
        }


@dataclass(frozen=True)
class RetentionPolicy:
    """Versioned policy snapshot required before consequential cleanup."""

    policy_version: str
    rules: tuple[RetentionClassRule, ...]
    deletion_enabled: bool = False
    schema_version: str = RETENTION_POLICY_VERSION
    policy_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "policy_version", _version(self.policy_version, field_name="policy_version"))
        if not isinstance(self.rules, (tuple, list)) or not self.rules:
            raise RetentionPolicyError("retention policy requires explicit class rules")
        normalized = tuple(self.rules)
        if any(not isinstance(rule, RetentionClassRule) for rule in normalized):
            raise RetentionPolicyError("retention policy rules must be typed records")
        if set(rule.retention_class for rule in normalized) != _RETENTION_CLASSES:
            raise RetentionPolicyError("retention policy must resolve every retention class, including unknown")
        if len(normalized) != len({rule.retention_class for rule in normalized}):
            raise RetentionPolicyError("retention policy must contain one rule per retention class")
        if not isinstance(self.deletion_enabled, bool):
            raise RetentionPolicyError("deletion_enabled must be boolean")
        if self.schema_version != RETENTION_POLICY_VERSION:
            raise RetentionPolicyError(f"unsupported retention policy schema {self.schema_version!r}")
        object.__setattr__(self, "rules", tuple(sorted(normalized, key=lambda rule: rule.retention_class)))
        object.__setattr__(self, "policy_digest", document_digest(self._unsigned_dict()))

    @classmethod
    def default(cls, *, deletion_enabled: bool = False) -> "RetentionPolicy":
        day = 24 * 60 * 60
        return cls(
            policy_version=RETENTION_POLICY_VERSION,
            deletion_enabled=deletion_enabled,
            rules=(
                RetentionClassRule(RetentionClass.AUTHORITATIVE_HISTORY, 0, True, backup_required=True),
                RetentionClassRule(RetentionClass.REPLAY_CRITICAL, 0, True, backup_required=True, replay_required=True),
                RetentionClassRule(RetentionClass.PUBLICATION, 0, True, backup_required=True),
                RetentionClassRule(RetentionClass.WORKSPACE, 7 * day, False),
                RetentionClassRule(RetentionClass.CACHE, 7 * day, False),
                RetentionClassRule(RetentionClass.PLUGIN_OUTPUT, 30 * day, False),
                RetentionClassRule(RetentionClass.DIAGNOSTIC, 30 * day, False),
                RetentionClassRule(RetentionClass.TELEMETRY, 30 * day, False),
                RetentionClassRule(RetentionClass.UNKNOWN, 0, True),
            ),
        )

    def rule_for(self, retention_class: RetentionClass | str) -> RetentionClassRule:
        normalized = _enum_value(retention_class, _RETENTION_CLASSES, field_name="retention_class")
        return next(rule for rule in self.rules if rule.retention_class == normalized)

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "policy_version": self.policy_version,
            "deletion_enabled": self.deletion_enabled,
            "rules": [rule.to_dict() for rule in self.rules],
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "policy_digest": self.policy_digest}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "RetentionPolicy":
        if not isinstance(payload, Mapping):
            raise RetentionPolicyError("retention policy must be an object")
        rules = tuple(RetentionClassRule(**item) for item in payload["rules"])
        result = cls(
            policy_version=payload["policy_version"],
            rules=rules,
            deletion_enabled=payload.get("deletion_enabled", False),
            schema_version=payload.get("schema_version", RETENTION_POLICY_VERSION),
        )
        supplied = payload.get("policy_digest")
        if supplied is not None and supplied != result.policy_digest:
            raise RetentionPolicyError("retention policy digest does not match its contents")
        return result


@dataclass(frozen=True)
class RetentionObject:
    """One managed object identity and its current reference evidence."""

    object_id: str
    object_kind: str
    provider: str
    provider_key: str
    retention_class: RetentionClass | str
    size_bytes: int
    created_at: datetime
    last_referenced_at: datetime | None = None
    reference_count: int = 0
    lease_count: int = 0
    lifecycle_state: str = "terminal"
    ownership_state: str = "managed"
    backup_state: str = "not_required"
    status: RetentionObjectStatus | str = RetentionObjectStatus.ACTIVE
    managed_root_id: str | None = None
    schema_version: str = RETENTION_SCHEMA_VERSION
    record_digest: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "object_id", _token(self.object_id, field_name="object_id"))
        object.__setattr__(self, "object_kind", _token(self.object_kind, field_name="object_kind"))
        object.__setattr__(self, "provider", _token(self.provider, field_name="provider"))
        object.__setattr__(self, "provider_key", _safe_provider_key(self.provider_key))
        object.__setattr__(self, "retention_class", _enum_value(self.retention_class, _RETENTION_CLASSES, field_name="retention_class"))
        object.__setattr__(self, "size_bytes", _nonnegative(self.size_bytes, field_name="size_bytes"))
        object.__setattr__(self, "created_at", _timestamp(self.created_at, field_name="created_at"))
        object.__setattr__(self, "last_referenced_at", _optional_timestamp(self.last_referenced_at, field_name="last_referenced_at"))
        for field_name in ("reference_count", "lease_count"):
            object.__setattr__(self, field_name, _nonnegative(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "lifecycle_state", _token(self.lifecycle_state, field_name="lifecycle_state", maximum=64))
        object.__setattr__(self, "ownership_state", _token(self.ownership_state, field_name="ownership_state", maximum=64))
        object.__setattr__(self, "backup_state", _token(self.backup_state, field_name="backup_state", maximum=64))
        object.__setattr__(self, "status", _enum_value(self.status, frozenset(_OBJECT_STATUSES), field_name="status"))
        if self.managed_root_id is not None:
            object.__setattr__(self, "managed_root_id", _token(self.managed_root_id, field_name="managed_root_id"))
        if self.schema_version != RETENTION_SCHEMA_VERSION:
            raise RetentionPolicyError(f"unsupported retention object schema {self.schema_version!r}")
        expected = document_digest(self._unsigned_dict())
        object.__setattr__(self, "record_digest", _digest_matches(self.record_digest, expected, field_name="record_digest"))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "object_id": self.object_id,
            "object_kind": self.object_kind,
            "provider": self.provider,
            "provider_key": self.provider_key,
            "retention_class": self.retention_class,
            "size_bytes": self.size_bytes,
            "created_at": self.created_at.isoformat(),
            "last_referenced_at": self.last_referenced_at.isoformat() if self.last_referenced_at else None,
            "reference_count": self.reference_count,
            "lease_count": self.lease_count,
            "lifecycle_state": self.lifecycle_state,
            "ownership_state": self.ownership_state,
            "backup_state": self.backup_state,
            "status": self.status,
            "managed_root_id": self.managed_root_id,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}

    def with_status(self, status: RetentionObjectStatus | str) -> "RetentionObject":
        return replace(self, status=status, record_digest="")


@dataclass(frozen=True)
class RetentionHold:
    hold_id: str
    object_id: str
    kind: RetentionHoldKind | str
    reason: str
    actor: str
    created_at: datetime
    released_at: datetime | None = None
    schema_version: str = RETENTION_SCHEMA_VERSION
    record_digest: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "hold_id", _token(self.hold_id, field_name="hold_id"))
        object.__setattr__(self, "object_id", _token(self.object_id, field_name="object_id"))
        object.__setattr__(self, "kind", _enum_value(self.kind, _HOLD_KINDS, field_name="hold_kind"))
        object.__setattr__(self, "reason", _text(self.reason, field_name="hold_reason", maximum=2048))
        object.__setattr__(self, "actor", _token(self.actor, field_name="hold_actor"))
        object.__setattr__(self, "created_at", _timestamp(self.created_at, field_name="hold_created_at"))
        object.__setattr__(self, "released_at", _optional_timestamp(self.released_at, field_name="hold_released_at"))
        if self.released_at is not None and self.released_at < self.created_at:
            raise RetentionPolicyError("released_at cannot precede created_at")
        if self.schema_version != RETENTION_SCHEMA_VERSION:
            raise RetentionPolicyError(f"unsupported retention hold schema {self.schema_version!r}")
        expected = document_digest(self._unsigned_dict())
        object.__setattr__(self, "record_digest", _digest_matches(self.record_digest, expected, field_name="record_digest"))

    @property
    def active(self) -> bool:
        return self.released_at is None

    def release(self, *, released_at: datetime) -> "RetentionHold":
        return replace(self, released_at=released_at, record_digest="")

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "hold_id": self.hold_id,
            "object_id": self.object_id,
            "kind": self.kind,
            "reason": self.reason,
            "actor": self.actor,
            "created_at": self.created_at.isoformat(),
            "released_at": self.released_at.isoformat() if self.released_at else None,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}


@dataclass(frozen=True)
class RetentionEligibility:
    object_id: str
    eligible: bool
    reason_code: str
    reason: str
    policy_digest: str
    observed_at: datetime
    eligible_at: datetime | None
    hold_ids: tuple[str, ...]
    precondition_digest: str
    schema_version: str = RETENTION_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "object_id", _token(self.object_id, field_name="object_id"))
        if not isinstance(self.eligible, bool):
            raise RetentionPolicyError("eligibility must be boolean")
        object.__setattr__(self, "reason_code", _token(self.reason_code, field_name="reason_code"))
        object.__setattr__(self, "reason", _text(self.reason, field_name="reason", maximum=2048))
        object.__setattr__(self, "policy_digest", _token(self.policy_digest, field_name="policy_digest", maximum=64))
        object.__setattr__(self, "observed_at", _timestamp(self.observed_at, field_name="observed_at"))
        object.__setattr__(self, "eligible_at", _optional_timestamp(self.eligible_at, field_name="eligible_at"))
        object.__setattr__(self, "hold_ids", tuple(sorted(_token(item, field_name="hold_id") for item in self.hold_ids)))
        object.__setattr__(self, "precondition_digest", _token(self.precondition_digest, field_name="precondition_digest", maximum=64))
        if self.schema_version != RETENTION_SCHEMA_VERSION:
            raise RetentionPolicyError(f"unsupported eligibility schema {self.schema_version!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "object_id": self.object_id,
            "eligible": self.eligible,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "policy_digest": self.policy_digest,
            "observed_at": self.observed_at.isoformat(),
            "eligible_at": self.eligible_at.isoformat() if self.eligible_at else None,
            "hold_ids": list(self.hold_ids),
            "precondition_digest": self.precondition_digest,
        }


@dataclass(frozen=True)
class RetentionPlanItem:
    item_id: str
    plan_id: str
    object_id: str
    decision: str
    reason_code: str
    reason: str
    object_digest: str
    hold_digest: str
    precondition_digest: str
    size_bytes: int
    execution_status: RetentionPlanItemStatus | str = RetentionPlanItemStatus.PENDING
    last_attempt_id: str | None = None
    tombstone_id: str | None = None
    schema_version: str = RETENTION_SCHEMA_VERSION
    record_digest: str = ""

    def __post_init__(self) -> None:
        for field_name in ("item_id", "plan_id", "object_id"):
            object.__setattr__(self, field_name, _token(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "decision", _token(self.decision, field_name="decision"))
        object.__setattr__(self, "reason_code", _token(self.reason_code, field_name="reason_code"))
        object.__setattr__(self, "reason", _text(self.reason, field_name="reason", maximum=2048))
        for field_name in ("object_digest", "hold_digest", "precondition_digest"):
            object.__setattr__(self, field_name, _token(getattr(self, field_name), field_name=field_name, maximum=64))
        object.__setattr__(self, "size_bytes", _nonnegative(self.size_bytes, field_name="size_bytes"))
        object.__setattr__(self, "execution_status", _enum_value(self.execution_status, _ITEM_STATUSES, field_name="execution_status"))
        for field_name in ("last_attempt_id", "tombstone_id"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _token(value, field_name=field_name))
        if self.schema_version != RETENTION_SCHEMA_VERSION:
            raise RetentionPolicyError(f"unsupported plan-item schema {self.schema_version!r}")
        expected = document_digest(self._unsigned_dict())
        object.__setattr__(self, "record_digest", _digest_matches(self.record_digest, expected, field_name="record_digest"))

    def evolve(self, **changes: Any) -> "RetentionPlanItem":
        return replace(self, **changes, record_digest="")

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "item_id": self.item_id,
            "plan_id": self.plan_id,
            "object_id": self.object_id,
            "decision": self.decision,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "object_digest": self.object_digest,
            "hold_digest": self.hold_digest,
            "precondition_digest": self.precondition_digest,
            "size_bytes": self.size_bytes,
            "execution_status": self.execution_status,
            "last_attempt_id": self.last_attempt_id,
            "tombstone_id": self.tombstone_id,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}


@dataclass(frozen=True)
class RetentionPlan:
    plan_id: str
    policy_version: str
    policy_digest: str
    policy_document: Mapping[str, Any]
    created_at: datetime
    actor: str
    reason: str
    status: str = "planned"
    item_count: int = 0
    eligible_count: int = 0
    eligible_bytes: int = 0
    precondition_digest: str = ""
    confirmed_at: datetime | None = None
    confirmed_by: str | None = None
    schema_version: str = RETENTION_SCHEMA_VERSION
    record_digest: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "plan_id", _token(self.plan_id, field_name="plan_id"))
        object.__setattr__(self, "policy_version", _version(self.policy_version, field_name="policy_version"))
        object.__setattr__(self, "policy_digest", _token(self.policy_digest, field_name="policy_digest", maximum=64))
        normalized_document = json_safe(dict(self.policy_document), path="policy_document")
        if not isinstance(normalized_document, dict):
            raise RetentionPolicyError("policy_document must be an object")
        object.__setattr__(self, "policy_document", normalized_document)
        object.__setattr__(self, "created_at", _timestamp(self.created_at, field_name="created_at"))
        object.__setattr__(self, "actor", _token(self.actor, field_name="actor"))
        object.__setattr__(self, "reason", _text(self.reason, field_name="plan_reason", maximum=2048))
        object.__setattr__(self, "status", _token(self.status, field_name="plan_status", maximum=64))
        for field_name in ("item_count", "eligible_count", "eligible_bytes"):
            object.__setattr__(self, field_name, _nonnegative(getattr(self, field_name), field_name=field_name))
        if self.eligible_count > self.item_count:
            raise RetentionPolicyError("eligible_count cannot exceed item_count")
        object.__setattr__(self, "precondition_digest", _token(self.precondition_digest, field_name="precondition_digest", maximum=64))
        object.__setattr__(self, "confirmed_at", _optional_timestamp(self.confirmed_at, field_name="confirmed_at"))
        if self.confirmed_by is not None:
            object.__setattr__(self, "confirmed_by", _token(self.confirmed_by, field_name="confirmed_by"))
        if self.status == "confirmed" and (self.confirmed_at is None or self.confirmed_by is None):
            raise RetentionPolicyError("confirmed plans require confirmer evidence")
        if self.schema_version != RETENTION_SCHEMA_VERSION:
            raise RetentionPolicyError(f"unsupported retention plan schema {self.schema_version!r}")
        expected = document_digest(self._unsigned_dict())
        object.__setattr__(self, "record_digest", _digest_matches(self.record_digest, expected, field_name="record_digest"))

    def evolve(self, **changes: Any) -> "RetentionPlan":
        return replace(self, **changes, record_digest="")

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "plan_id": self.plan_id,
            "policy_version": self.policy_version,
            "policy_digest": self.policy_digest,
            "policy_document": self.policy_document,
            "created_at": self.created_at.isoformat(),
            "actor": self.actor,
            "reason": self.reason,
            "status": self.status,
            "item_count": self.item_count,
            "eligible_count": self.eligible_count,
            "eligible_bytes": self.eligible_bytes,
            "precondition_digest": self.precondition_digest,
            "confirmed_at": self.confirmed_at.isoformat() if self.confirmed_at else None,
            "confirmed_by": self.confirmed_by,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}


@dataclass(frozen=True)
class CleanupAttempt:
    attempt_id: str
    plan_id: str
    item_id: str
    object_id: str
    attempt_number: int
    status: CleanupAttemptStatus | str
    started_at: datetime
    finished_at: datetime | None = None
    provider_status: str | None = None
    error_code: str | None = None
    error_reason: str | None = None
    precondition_digest: str = ""
    tombstone_id: str | None = None
    schema_version: str = RETENTION_SCHEMA_VERSION
    record_digest: str = ""

    def __post_init__(self) -> None:
        for field_name in ("attempt_id", "plan_id", "item_id", "object_id"):
            object.__setattr__(self, field_name, _token(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "attempt_number", _positive(self.attempt_number, field_name="attempt_number"))
        object.__setattr__(self, "status", _enum_value(self.status, _ATTEMPT_STATUSES, field_name="attempt_status"))
        object.__setattr__(self, "started_at", _timestamp(self.started_at, field_name="attempt_started_at"))
        object.__setattr__(self, "finished_at", _optional_timestamp(self.finished_at, field_name="attempt_finished_at"))
        if self.finished_at is not None and self.finished_at < self.started_at:
            raise RetentionPolicyError("attempt finished_at cannot precede started_at")
        for field_name in ("provider_status", "error_code", "error_reason"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _text(value, field_name=field_name, maximum=2048 if field_name == "error_reason" else 256))
        object.__setattr__(self, "precondition_digest", _token(self.precondition_digest, field_name="precondition_digest", maximum=64))
        if self.tombstone_id is not None:
            object.__setattr__(self, "tombstone_id", _token(self.tombstone_id, field_name="tombstone_id"))
        if self.schema_version != RETENTION_SCHEMA_VERSION:
            raise RetentionPolicyError(f"unsupported cleanup attempt schema {self.schema_version!r}")
        expected = document_digest(self._unsigned_dict())
        object.__setattr__(self, "record_digest", _digest_matches(self.record_digest, expected, field_name="record_digest"))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "attempt_id": self.attempt_id,
            "plan_id": self.plan_id,
            "item_id": self.item_id,
            "object_id": self.object_id,
            "attempt_number": self.attempt_number,
            "status": self.status,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "provider_status": self.provider_status,
            "error_code": self.error_code,
            "error_reason": self.error_reason,
            "precondition_digest": self.precondition_digest,
            "tombstone_id": self.tombstone_id,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}

    def evolve(self, **changes: Any) -> "CleanupAttempt":
        return replace(self, **changes, record_digest="")


@dataclass(frozen=True)
class RetentionTombstone:
    tombstone_id: str
    plan_id: str
    item_id: str
    attempt_id: str
    object_id: str
    provider: str
    provider_key: str
    status: TombstoneStatus | str
    bytes_deleted: int
    observed_at: datetime
    reason: str
    precondition_digest: str
    schema_version: str = RETENTION_SCHEMA_VERSION
    record_digest: str = ""

    def __post_init__(self) -> None:
        for field_name in ("tombstone_id", "plan_id", "item_id", "attempt_id", "object_id", "provider"):
            object.__setattr__(self, field_name, _token(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "provider_key", _safe_provider_key(self.provider_key))
        object.__setattr__(self, "status", _enum_value(self.status, _TOMBSTONE_STATUSES, field_name="tombstone_status"))
        object.__setattr__(self, "bytes_deleted", _nonnegative(self.bytes_deleted, field_name="bytes_deleted"))
        object.__setattr__(self, "observed_at", _timestamp(self.observed_at, field_name="observed_at"))
        object.__setattr__(self, "reason", _text(self.reason, field_name="tombstone_reason", maximum=2048))
        object.__setattr__(self, "precondition_digest", _token(self.precondition_digest, field_name="precondition_digest", maximum=64))
        if self.schema_version != RETENTION_SCHEMA_VERSION:
            raise RetentionPolicyError(f"unsupported tombstone schema {self.schema_version!r}")
        expected = document_digest(self._unsigned_dict())
        object.__setattr__(self, "record_digest", _digest_matches(self.record_digest, expected, field_name="record_digest"))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "tombstone_id": self.tombstone_id,
            "plan_id": self.plan_id,
            "item_id": self.item_id,
            "attempt_id": self.attempt_id,
            "object_id": self.object_id,
            "provider": self.provider,
            "provider_key": self.provider_key,
            "status": self.status,
            "bytes_deleted": self.bytes_deleted,
            "observed_at": self.observed_at.isoformat(),
            "reason": self.reason,
            "precondition_digest": self.precondition_digest,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}


__all__ = [
    "CleanupAttempt",
    "CleanupAttemptStatus",
    "RETENTION_POLICY_VERSION",
    "RETENTION_SCHEMA_VERSION",
    "RetentionClass",
    "RetentionClassRule",
    "RetentionEligibility",
    "RetentionHold",
    "RetentionHoldKind",
    "RetentionObject",
    "RetentionObjectStatus",
    "RetentionPlan",
    "RetentionPlanItem",
    "RetentionPlanItemStatus",
    "RetentionPolicy",
    "RetentionPolicyError",
    "RetentionTombstone",
    "TombstoneStatus",
]
