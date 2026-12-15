"""Durable, evidence-bound publication request and effect contracts.

Publication records describe an intent, an attempt to realize that intent, and
the independently verified destination effect.  They intentionally contain
destination identities rather than destination filesystem paths or secrets;
the configured adapter owns the destination root and path-safety policy.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    document_digest,
    nonnegative_integer,
    redact_text,
    sha256_digest,
    verify_record_digest,
)


PUBLICATION_SCHEMA_VERSION = "1.0"
_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,127}$")
_CONTENT_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


class PublicationIntegrityError(ValueError):
    """A malformed, conflicting, or unverifiable publication record."""


class PublicationAttemptStatus(str, Enum):
    """Durable states of one side-effect attempt."""

    PLANNED = "planned"
    STAGED = "staged"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNKNOWN = "unknown"
    RECONCILIATION_REQUIRED = "reconciliation_required"


class PublicationCommitMode(str, Enum):
    """Destination commit semantics observed by independent verification."""

    NO_REPLACE = "no_replace"
    EXPECTED_REPLACE = "expected_replace"
    EXISTING_VERIFIED = "existing_verified"


_ATTEMPT_STATUSES = frozenset(item.value for item in PublicationAttemptStatus)
_COMMIT_MODES = frozenset(item.value for item in PublicationCommitMode)


def _token(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=128)
    if _TOKEN_RE.fullmatch(normalized) is None:
        raise PublicationIntegrityError(f"{field_name} must be a lowercase publication token")
    return normalized


def _digest(value: object, *, field_name: str) -> str:
    try:
        return sha256_digest(value, field_name=field_name)
    except ValueError as exc:
        raise PublicationIntegrityError(str(exc)) from exc


def _content_id(value: object) -> str:
    normalized = bounded_text(value, field_name="content_id", maximum=71)
    if _CONTENT_ID_RE.fullmatch(normalized) is None:
        raise PublicationIntegrityError("content_id must be exactly sha256:<64 lowercase hex characters>")
    return normalized


def _optional_digest(value: object, *, field_name: str) -> str | None:
    if value is None:
        return None
    return _digest(value, field_name=field_name)


def _status(value: object) -> str:
    normalized = getattr(value, "value", value)
    if normalized not in _ATTEMPT_STATUSES:
        raise PublicationIntegrityError(f"unsupported publication attempt status {normalized!r}")
    return str(normalized)


def _optional_timestamp(value: object, *, field_name: str) -> datetime | None:
    if value is None:
        return None
    try:
        return aware_utc(value, field_name=field_name)
    except ValueError as exc:
        raise PublicationIntegrityError(str(exc)) from exc


@dataclass(frozen=True)
class PublicationRequest:
    """Immutable intent to publish one exact content identity once."""

    request_id: str
    job_id: str
    subject_kind: str
    subject_ref: str
    policy_scope: str
    decision_id: str
    evidence_set_digest: str
    evidence_ids: tuple[str, ...]
    content_id: str
    content_size_bytes: int
    adapter_id: str
    destination_id: str
    target_relative_path: str
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = PUBLICATION_SCHEMA_VERSION
    idempotency_key: str | None = None
    request_digest: str | None = None
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        for field_name in ("request_id", "job_id"):
            object.__setattr__(self, field_name, bounded_text(getattr(self, field_name), field_name=field_name, maximum=256))
        for field_name in ("subject_kind", "policy_scope", "adapter_id", "destination_id"):
            object.__setattr__(self, field_name, _token(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "subject_ref", bounded_text(self.subject_ref, field_name="subject_ref", maximum=1024))
        object.__setattr__(self, "decision_id", _digest(self.decision_id, field_name="decision_id"))
        object.__setattr__(self, "evidence_set_digest", _digest(self.evidence_set_digest, field_name="evidence_set_digest"))
        if not isinstance(self.evidence_ids, (tuple, list)) or not self.evidence_ids:
            raise PublicationIntegrityError("publication request requires at least one evidence identity")
        normalized_evidence_ids: list[str] = []
        for evidence_id in self.evidence_ids:
            normalized_evidence_ids.append(_digest(evidence_id, field_name="evidence_id"))
        if len(set(normalized_evidence_ids)) != len(normalized_evidence_ids):
            raise PublicationIntegrityError("publication request evidence identities must be unique")
        object.__setattr__(self, "evidence_ids", tuple(sorted(normalized_evidence_ids)))
        object.__setattr__(self, "content_id", _content_id(self.content_id))
        try:
            object.__setattr__(
                self,
                "content_size_bytes",
                nonnegative_integer(self.content_size_bytes, field_name="content_size_bytes"),
            )
        except ValueError as exc:
            raise PublicationIntegrityError(str(exc)) from exc
        object.__setattr__(self, "target_relative_path", bounded_text(self.target_relative_path, field_name="target_relative_path", maximum=4096))
        try:
            object.__setattr__(self, "created_at", aware_utc(self.created_at, field_name="created_at"))
        except ValueError as exc:
            raise PublicationIntegrityError(str(exc)) from exc
        if self.schema_version != PUBLICATION_SCHEMA_VERSION:
            raise PublicationIntegrityError(f"unsupported publication schema {self.schema_version!r}")

        expected_key = document_digest(self._idempotency_dict())
        if self.idempotency_key is None:
            object.__setattr__(self, "idempotency_key", expected_key)
        elif _digest(self.idempotency_key, field_name="idempotency_key") != expected_key:
            raise PublicationIntegrityError("idempotency_key does not match publication identity")

        expected_request_digest = document_digest(self._request_identity_dict())
        if self.request_digest is None:
            object.__setattr__(self, "request_digest", expected_request_digest)
        elif _digest(self.request_digest, field_name="request_digest") != expected_request_digest:
            raise PublicationIntegrityError("request_digest does not match publication request identity")
        object.__setattr__(self, "record_digest", document_digest(self._unsigned_dict()))

    def _idempotency_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "job_id": self.job_id,
            "subject_kind": self.subject_kind,
            "subject_ref": self.subject_ref,
            "policy_scope": self.policy_scope,
            "decision_id": self.decision_id,
            "evidence_set_digest": self.evidence_set_digest,
            "evidence_ids": list(self.evidence_ids),
            "content_id": self.content_id,
            "content_size_bytes": self.content_size_bytes,
            "adapter_id": self.adapter_id,
            "destination_id": self.destination_id,
            "target_relative_path": self.target_relative_path,
        }

    def _request_identity_dict(self) -> dict[str, Any]:
        return {
            **self._idempotency_dict(),
            "request_id": self.request_id,
            "created_at": self.created_at.isoformat(),
        }

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            **self._request_identity_dict(),
            "idempotency_key": self.idempotency_key,
            "request_digest": self.request_digest,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "PublicationRequest":
        if not isinstance(payload, Mapping):
            raise PublicationIntegrityError("publication request must be an object")
        verify_record_digest(payload)
        allowed = set(cls.__dataclass_fields__) - {"record_digest"}  # type: ignore[attr-defined]
        allowed.add("record_digest")
        if set(payload) - allowed:
            raise PublicationIntegrityError("unknown publication request fields")
        try:
            result = cls(
                request_id=payload["request_id"],
                job_id=payload["job_id"],
                subject_kind=payload["subject_kind"],
                subject_ref=payload["subject_ref"],
                policy_scope=payload["policy_scope"],
                decision_id=payload["decision_id"],
                evidence_set_digest=payload["evidence_set_digest"],
                evidence_ids=tuple(payload["evidence_ids"]),
                content_id=payload["content_id"],
                content_size_bytes=payload["content_size_bytes"],
                adapter_id=payload["adapter_id"],
                destination_id=payload["destination_id"],
                target_relative_path=payload["target_relative_path"],
                created_at=datetime.fromisoformat(payload["created_at"]),
                schema_version=payload.get("schema_version", PUBLICATION_SCHEMA_VERSION),
                idempotency_key=payload.get("idempotency_key"),
                request_digest=payload.get("request_digest"),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise PublicationIntegrityError("publication request is malformed") from exc
        if result.record_digest != payload["record_digest"]:
            raise PublicationIntegrityError("record_digest does not match the publication request")
        return result


@dataclass(frozen=True)
class PublicationAttempt:
    """One staged/committed attempt, with explicit unknown-outcome states."""

    attempt_id: str
    request_id: str
    request_digest: str
    idempotency_key: str
    adapter_id: str
    destination_id: str
    target_relative_path: str
    attempt_number: int
    status: PublicationAttemptStatus | str = PublicationAttemptStatus.PLANNED
    stage_ref: str | None = None
    stage_digest: str | None = None
    commit_mode: PublicationCommitMode | str | None = None
    publication_id: str | None = None
    destination_identity_digest: str | None = None
    verified_content_id: str | None = None
    verified_size_bytes: int | None = None
    error_code: str | None = None
    error_reason: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    ended_at: datetime | None = None
    state_version: int = 0
    schema_version: str = PUBLICATION_SCHEMA_VERSION
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        for field_name in ("attempt_id", "request_id"):
            object.__setattr__(self, field_name, bounded_text(getattr(self, field_name), field_name=field_name, maximum=256))
        for field_name in ("request_digest", "idempotency_key"):
            object.__setattr__(self, field_name, _digest(getattr(self, field_name), field_name=field_name))
        for field_name in ("adapter_id", "destination_id"):
            object.__setattr__(self, field_name, _token(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "target_relative_path", bounded_text(self.target_relative_path, field_name="target_relative_path", maximum=4096))
        try:
            object.__setattr__(self, "attempt_number", nonnegative_integer(self.attempt_number, field_name="attempt_number"))
            if self.attempt_number < 1:
                raise ValueError("attempt_number must be positive")
        except ValueError as exc:
            raise PublicationIntegrityError("attempt_number must be a positive integer") from exc
        normalized_status = _status(self.status)
        object.__setattr__(self, "status", normalized_status)
        for field_name in ("stage_ref", "stage_digest", "publication_id", "destination_identity_digest"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, bounded_text(value, field_name=field_name, maximum=4096 if field_name == "stage_ref" else 64))
        if self.stage_digest is not None:
            object.__setattr__(self, "stage_digest", _digest(self.stage_digest, field_name="stage_digest"))
        for field_name in ("publication_id", "destination_identity_digest"):
            if getattr(self, field_name) is not None:
                object.__setattr__(self, field_name, _digest(getattr(self, field_name), field_name=field_name))
        if self.verified_content_id is not None:
            try:
                object.__setattr__(self, "verified_content_id", _content_id(self.verified_content_id))
            except ValueError as exc:
                raise PublicationIntegrityError(str(exc)) from exc
        if self.verified_size_bytes is not None:
            try:
                object.__setattr__(self, "verified_size_bytes", nonnegative_integer(self.verified_size_bytes, field_name="verified_size_bytes"))
            except ValueError as exc:
                raise PublicationIntegrityError(str(exc)) from exc
        if self.commit_mode is not None:
            normalized_mode = getattr(self.commit_mode, "value", self.commit_mode)
            if normalized_mode not in _COMMIT_MODES:
                raise PublicationIntegrityError("unsupported publication commit mode")
            object.__setattr__(self, "commit_mode", normalized_mode)
        for field_name in ("error_code", "error_reason"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(
                    self,
                    field_name,
                    _token(value, field_name=field_name) if field_name == "error_code" else redact_text(value, field_name=field_name, maximum=512),
                )
        try:
            object.__setattr__(self, "created_at", aware_utc(self.created_at, field_name="created_at"))
            object.__setattr__(self, "updated_at", aware_utc(self.updated_at, field_name="updated_at"))
            object.__setattr__(self, "ended_at", _optional_timestamp(self.ended_at, field_name="ended_at"))
            object.__setattr__(self, "state_version", nonnegative_integer(self.state_version, field_name="state_version"))
        except ValueError as exc:
            raise PublicationIntegrityError(str(exc)) from exc
        if self.updated_at < self.created_at:
            raise PublicationIntegrityError("updated_at cannot precede created_at")
        if self.ended_at is not None and self.ended_at < self.created_at:
            raise PublicationIntegrityError("ended_at cannot precede created_at")
        if self.schema_version != PUBLICATION_SCHEMA_VERSION:
            raise PublicationIntegrityError(f"unsupported publication schema {self.schema_version!r}")

        if normalized_status == PublicationAttemptStatus.PLANNED.value:
            if any(value is not None for value in (self.stage_ref, self.stage_digest, self.commit_mode, self.publication_id, self.error_code, self.error_reason, self.ended_at)):
                raise PublicationIntegrityError("planned attempts cannot carry staged, outcome, or error fields")
        elif normalized_status == PublicationAttemptStatus.STAGED.value:
            if self.stage_ref is None or self.stage_digest is None or self.ended_at is not None or self.error_code is not None or self.error_reason is not None:
                raise PublicationIntegrityError("staged attempts require stage evidence and no terminal outcome")
        elif normalized_status == PublicationAttemptStatus.SUCCEEDED.value:
            if any(value is None for value in (self.publication_id, self.destination_identity_digest, self.verified_content_id, self.verified_size_bytes, self.commit_mode, self.ended_at)):
                raise PublicationIntegrityError("successful attempts require verified publication evidence")
            if self.error_code is not None or self.error_reason is not None:
                raise PublicationIntegrityError("successful attempts cannot carry errors")
        else:
            if self.error_code is None or self.error_reason is None or self.ended_at is None:
                raise PublicationIntegrityError("failed or unresolved attempts require bounded outcome evidence")
            if self.publication_id is not None:
                raise PublicationIntegrityError("failed or unresolved attempts cannot claim a publication")
        object.__setattr__(self, "record_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "attempt_id": self.attempt_id,
            "request_id": self.request_id,
            "request_digest": self.request_digest,
            "idempotency_key": self.idempotency_key,
            "adapter_id": self.adapter_id,
            "destination_id": self.destination_id,
            "target_relative_path": self.target_relative_path,
            "attempt_number": self.attempt_number,
            "status": self.status,
            "stage_ref": self.stage_ref,
            "stage_digest": self.stage_digest,
            "commit_mode": self.commit_mode,
            "publication_id": self.publication_id,
            "destination_identity_digest": self.destination_identity_digest,
            "verified_content_id": self.verified_content_id,
            "verified_size_bytes": self.verified_size_bytes,
            "error_code": self.error_code,
            "error_reason": self.error_reason,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "ended_at": self.ended_at.isoformat() if self.ended_at else None,
            "state_version": self.state_version,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "PublicationAttempt":
        if not isinstance(payload, Mapping):
            raise PublicationIntegrityError("publication attempt must be an object")
        verify_record_digest(payload)
        allowed = set(cls.__dataclass_fields__) - {"record_digest"}  # type: ignore[attr-defined]
        allowed.add("record_digest")
        if set(payload) - allowed:
            raise PublicationIntegrityError("unknown publication attempt fields")
        try:
            result = cls(
                attempt_id=payload["attempt_id"],
                request_id=payload["request_id"],
                request_digest=payload["request_digest"],
                idempotency_key=payload["idempotency_key"],
                adapter_id=payload["adapter_id"],
                destination_id=payload["destination_id"],
                target_relative_path=payload["target_relative_path"],
                attempt_number=payload["attempt_number"],
                status=payload["status"],
                stage_ref=payload.get("stage_ref"),
                stage_digest=payload.get("stage_digest"),
                commit_mode=payload.get("commit_mode"),
                publication_id=payload.get("publication_id"),
                destination_identity_digest=payload.get("destination_identity_digest"),
                verified_content_id=payload.get("verified_content_id"),
                verified_size_bytes=payload.get("verified_size_bytes"),
                error_code=payload.get("error_code"),
                error_reason=payload.get("error_reason"),
                created_at=datetime.fromisoformat(payload["created_at"]),
                updated_at=datetime.fromisoformat(payload["updated_at"]),
                ended_at=datetime.fromisoformat(payload["ended_at"]) if payload.get("ended_at") else None,
                state_version=payload["state_version"],
                schema_version=payload.get("schema_version", PUBLICATION_SCHEMA_VERSION),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise PublicationIntegrityError("publication attempt is malformed") from exc
        if result.record_digest != payload["record_digest"]:
            raise PublicationIntegrityError("record_digest does not match the publication attempt")
        return result


@dataclass(frozen=True)
class DestinationPublication:
    """Independently verified destination effect and complete decision binding."""

    request_id: str
    attempt_id: str
    request_digest: str
    decision_id: str
    evidence_set_digest: str
    idempotency_key: str
    adapter_id: str
    destination_id: str
    target_relative_path: str
    content_id: str
    content_size_bytes: int
    commit_mode: PublicationCommitMode | str
    destination_identity_digest: str
    destination_device: int
    destination_inode: int
    destination_size_bytes: int
    destination_mtime_ns: int
    destination_mode: int
    verified_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    publication_id: str | None = None
    schema_version: str = PUBLICATION_SCHEMA_VERSION
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        for field_name in ("request_id", "attempt_id"):
            object.__setattr__(self, field_name, bounded_text(getattr(self, field_name), field_name=field_name, maximum=256))
        for field_name in ("request_digest", "decision_id", "evidence_set_digest", "idempotency_key", "destination_identity_digest"):
            object.__setattr__(self, field_name, _digest(getattr(self, field_name), field_name=field_name))
        for field_name in ("adapter_id", "destination_id"):
            object.__setattr__(self, field_name, _token(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "target_relative_path", bounded_text(self.target_relative_path, field_name="target_relative_path", maximum=4096))
        try:
            object.__setattr__(self, "content_id", _content_id(self.content_id))
            object.__setattr__(self, "content_size_bytes", nonnegative_integer(self.content_size_bytes, field_name="content_size_bytes"))
            object.__setattr__(self, "destination_device", nonnegative_integer(self.destination_device, field_name="destination_device"))
            object.__setattr__(self, "destination_inode", nonnegative_integer(self.destination_inode, field_name="destination_inode"))
            object.__setattr__(self, "destination_size_bytes", nonnegative_integer(self.destination_size_bytes, field_name="destination_size_bytes"))
            object.__setattr__(self, "destination_mtime_ns", nonnegative_integer(self.destination_mtime_ns, field_name="destination_mtime_ns"))
            object.__setattr__(self, "destination_mode", nonnegative_integer(self.destination_mode, field_name="destination_mode"))
            object.__setattr__(self, "verified_at", aware_utc(self.verified_at, field_name="verified_at"))
        except ValueError as exc:
            raise PublicationIntegrityError(str(exc)) from exc
        normalized_mode = getattr(self.commit_mode, "value", self.commit_mode)
        if normalized_mode not in _COMMIT_MODES:
            raise PublicationIntegrityError("unsupported publication commit mode")
        object.__setattr__(self, "commit_mode", normalized_mode)
        if self.destination_size_bytes != self.content_size_bytes:
            raise PublicationIntegrityError("verified destination size does not match content identity size")
        if self.schema_version != PUBLICATION_SCHEMA_VERSION:
            raise PublicationIntegrityError(f"unsupported publication schema {self.schema_version!r}")
        identity = self._identity_dict()
        expected_id = document_digest(identity)
        if self.publication_id is None:
            object.__setattr__(self, "publication_id", expected_id)
        elif _digest(self.publication_id, field_name="publication_id") != expected_id:
            raise PublicationIntegrityError("publication_id does not match the verified effect identity")
        object.__setattr__(self, "record_digest", document_digest(self._unsigned_dict()))

    def _identity_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "idempotency_key": self.idempotency_key,
            "adapter_id": self.adapter_id,
            "destination_id": self.destination_id,
            "target_relative_path": self.target_relative_path,
            "content_id": self.content_id,
            "content_size_bytes": self.content_size_bytes,
            "commit_mode": self.commit_mode,
            "destination_identity_digest": self.destination_identity_digest,
        }

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            **self._identity_dict(),
            "request_id": self.request_id,
            "attempt_id": self.attempt_id,
            "request_digest": self.request_digest,
            "decision_id": self.decision_id,
            "evidence_set_digest": self.evidence_set_digest,
            "destination_device": self.destination_device,
            "destination_inode": self.destination_inode,
            "destination_size_bytes": self.destination_size_bytes,
            "destination_mtime_ns": self.destination_mtime_ns,
            "destination_mode": self.destination_mode,
            "verified_at": self.verified_at.isoformat(),
            "publication_id": self.publication_id,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "DestinationPublication":
        if not isinstance(payload, Mapping):
            raise PublicationIntegrityError("destination publication must be an object")
        verify_record_digest(payload)
        allowed = set(cls.__dataclass_fields__) - {"record_digest"}  # type: ignore[attr-defined]
        allowed.add("record_digest")
        if set(payload) - allowed:
            raise PublicationIntegrityError("unknown destination publication fields")
        try:
            result = cls(
                request_id=payload["request_id"],
                attempt_id=payload["attempt_id"],
                request_digest=payload["request_digest"],
                decision_id=payload["decision_id"],
                evidence_set_digest=payload["evidence_set_digest"],
                idempotency_key=payload["idempotency_key"],
                adapter_id=payload["adapter_id"],
                destination_id=payload["destination_id"],
                target_relative_path=payload["target_relative_path"],
                content_id=payload["content_id"],
                content_size_bytes=payload["content_size_bytes"],
                commit_mode=payload["commit_mode"],
                destination_identity_digest=payload["destination_identity_digest"],
                destination_device=payload["destination_device"],
                destination_inode=payload["destination_inode"],
                destination_size_bytes=payload["destination_size_bytes"],
                destination_mtime_ns=payload["destination_mtime_ns"],
                destination_mode=payload["destination_mode"],
                verified_at=datetime.fromisoformat(payload["verified_at"]),
                publication_id=payload.get("publication_id"),
                schema_version=payload.get("schema_version", PUBLICATION_SCHEMA_VERSION),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise PublicationIntegrityError("destination publication is malformed") from exc
        if result.record_digest != payload["record_digest"]:
            raise PublicationIntegrityError("record_digest does not match the destination publication")
        return result


__all__ = [
    "DestinationPublication",
    "PublicationAttempt",
    "PublicationAttemptStatus",
    "PublicationCommitMode",
    "PublicationIntegrityError",
    "PublicationRequest",
    "PUBLICATION_SCHEMA_VERSION",
]
