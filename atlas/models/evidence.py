"""Typed, provenance-complete evidence records.

Evidence is a durable review input, not a review decision.  Every record is
bound to one exact subject and one or more immutable source observations (or a
clearly labeled external authority snapshot).  The contract is intentionally
append-only: revocation, expiry, and supersession create new history rather
than rewriting an earlier record.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from types import MappingProxyType
from typing import Any

from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    document_digest,
    json_safe,
    optional_bounded_text,
    redact_text,
    sha256_digest,
    verify_record_digest,
)


EVIDENCE_SCHEMA_VERSION = "1.0"
EVIDENCE_SET_SCHEMA_VERSION = "1.0"
MAX_EVIDENCE_CITATIONS = 128
MAX_EVIDENCE_ASSERTION_BYTES = 48 * 1024
MAX_EVIDENCE_SUMMARY_BYTES = 16 * 1024
MAX_EVIDENCE_SET_RECORDS = 1024
_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,127}$")
_VERSION_RE = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){1,2}$")


class EvidenceIntegrityError(ValueError):
    """A malformed, stale, incomplete, or authority-ambiguous record."""


class EvidenceType(str, Enum):
    """Initial typed evidence classes available to review policy."""

    DETERMINISTIC_OBSERVATION = "deterministic_observation"
    STRUCTURAL_VALIDATION = "structural_validation"
    EXTRACTION_VERIFICATION = "extraction_verification"
    ANALYZER_CORROBORATION = "analyzer_corroboration"
    POLICY_EVALUATION = "policy_evaluation"
    EXTERNAL_VERIFICATION = "external_verification"


class EvidenceSourceKind(str, Enum):
    """Durable source families that can be cited by evidence."""

    CONTENT_IDENTITY = "content_identity"
    FINDING = "finding"
    STRUCTURAL_REPORT = "structural_report"
    EXTRACTION_RECORD = "extraction_record"
    EXTERNAL_AUTHORITY = "external_authority"


class EvidenceStatus(str, Enum):
    """Status owned by evidence persistence, not by review decisions."""

    ACTIVE = "active"
    REVOKED = "revoked"
    EXPIRED = "expired"


_EVIDENCE_TYPES = frozenset(item.value for item in EvidenceType)
_SOURCE_KINDS = frozenset(item.value for item in EvidenceSourceKind)
_STATUSES = frozenset(item.value for item in EvidenceStatus)
_CONFIDENCE_LEVELS = frozenset({"unknown", "low", "medium", "high"})


def _token(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=128)
    if _TOKEN_RE.fullmatch(normalized) is None:
        raise EvidenceIntegrityError(f"{field_name} must be a lowercase evidence token")
    return normalized


def _version(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=32)
    if _VERSION_RE.fullmatch(normalized) is None:
        raise EvidenceIntegrityError(f"{field_name} must be a numeric version")
    return normalized


def _enum_value(value: object, allowed: set[str] | frozenset[str], *, field_name: str) -> str:
    normalized = getattr(value, "value", value)
    if normalized not in allowed:
        raise EvidenceIntegrityError(f"{field_name} has unsupported value {normalized!r}")
    return str(normalized)


def _optional_digest(value: object, *, field_name: str) -> str | None:
    if value is None:
        return None
    try:
        return sha256_digest(value, field_name=field_name)
    except ValueError as exc:
        raise EvidenceIntegrityError(str(exc)) from exc


def _redact_json(value: Any) -> Any:
    if isinstance(value, str):
        if value == "":
            return value
        return redact_text(value, field_name="evidence_assertion", maximum=len(value))
    if isinstance(value, list):
        return [_redact_json(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact_json(item) for key, item in value.items()}
    return value


@dataclass(frozen=True)
class EvidenceCitation:
    """One exact source snapshot cited by an evidence record."""

    source_kind: EvidenceSourceKind | str
    source_ref: str
    source_record_digest: str
    source_schema_version: str
    authority_id: str | None = None
    authority_label: str | None = None
    authority_observed_at: datetime | None = None

    def __post_init__(self) -> None:
        source_kind = _enum_value(self.source_kind, _SOURCE_KINDS, field_name="source_kind")
        object.__setattr__(self, "source_kind", source_kind)
        object.__setattr__(self, "source_ref", bounded_text(self.source_ref, field_name="source_ref", maximum=1024))
        try:
            object.__setattr__(
                self,
                "source_record_digest",
                sha256_digest(self.source_record_digest, field_name="source_record_digest"),
            )
        except ValueError as exc:
            raise EvidenceIntegrityError(str(exc)) from exc
        object.__setattr__(
            self,
            "source_schema_version",
            _version(self.source_schema_version, field_name="source_schema_version"),
        )
        authority_id = optional_bounded_text(self.authority_id, field_name="authority_id", maximum=256)
        authority_label = optional_bounded_text(self.authority_label, field_name="authority_label", maximum=256)
        observed_at = self.authority_observed_at
        if source_kind == EvidenceSourceKind.EXTERNAL_AUTHORITY.value:
            if authority_id is None or authority_label is None or observed_at is None:
                raise EvidenceIntegrityError(
                    "external authority citations require authority_id, authority_label, and authority_observed_at"
                )
            observed_at = aware_utc(observed_at, field_name="authority_observed_at")
        elif authority_id is not None or authority_label is not None or observed_at is not None:
            raise EvidenceIntegrityError("internal source citations cannot carry external authority fields")
        object.__setattr__(self, "authority_id", authority_id)
        object.__setattr__(self, "authority_label", authority_label)
        object.__setattr__(self, "authority_observed_at", observed_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_kind": self.source_kind,
            "source_ref": self.source_ref,
            "source_record_digest": self.source_record_digest,
            "source_schema_version": self.source_schema_version,
            "authority_id": self.authority_id,
            "authority_label": self.authority_label,
            "authority_observed_at": self.authority_observed_at.isoformat() if self.authority_observed_at else None,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "EvidenceCitation":
        if not isinstance(payload, Mapping):
            raise EvidenceIntegrityError("evidence citation must be an object")
        allowed = {
            "source_kind",
            "source_ref",
            "source_record_digest",
            "source_schema_version",
            "authority_id",
            "authority_label",
            "authority_observed_at",
        }
        if set(payload) - allowed:
            raise EvidenceIntegrityError("unknown evidence citation fields")
        try:
            observed_at = payload.get("authority_observed_at")
            return cls(
                source_kind=payload["source_kind"],
                source_ref=payload["source_ref"],
                source_record_digest=payload["source_record_digest"],
                source_schema_version=payload["source_schema_version"],
                authority_id=payload.get("authority_id"),
                authority_label=payload.get("authority_label"),
                authority_observed_at=datetime.fromisoformat(observed_at) if observed_at else None,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise EvidenceIntegrityError("evidence citation is malformed") from exc


@dataclass(frozen=True)
class EvidenceRecord:
    """One immutable, provenance-complete input to a later review decision."""

    subject_kind: str
    subject_ref: str
    evidence_type: EvidenceType | str
    summary: str
    assertion: Any
    confidence: str
    citations: tuple[EvidenceCitation, ...]
    verifier_id: str
    verifier_version: str
    config_digest: str
    policy_digest: str
    provenance_complete: bool = True
    status: EvidenceStatus | str = EvidenceStatus.ACTIVE
    observed_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    recorded_at: datetime | None = None
    expires_at: datetime | None = None
    supersedes_evidence_id: str | None = None
    evidence_id: str | None = None
    schema_version: str = EVIDENCE_SCHEMA_VERSION
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "subject_kind", _token(self.subject_kind, field_name="subject_kind"))
        object.__setattr__(self, "subject_ref", bounded_text(self.subject_ref, field_name="subject_ref", maximum=1024))
        object.__setattr__(self, "evidence_type", _enum_value(self.evidence_type, _EVIDENCE_TYPES, field_name="evidence_type"))
        object.__setattr__(self, "summary", redact_text(self.summary, field_name="summary", maximum=MAX_EVIDENCE_SUMMARY_BYTES))
        normalized_assertion = _redact_json(json_safe(self.assertion, path="evidence.assertion"))
        if len(json.dumps(normalized_assertion, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) > MAX_EVIDENCE_ASSERTION_BYTES:
            raise EvidenceIntegrityError("evidence assertion exceeds its bounded byte limit")
        object.__setattr__(
            self,
            "assertion",
            MappingProxyType(normalized_assertion) if isinstance(normalized_assertion, dict) else normalized_assertion,
        )
        normalized_confidence = _token(self.confidence, field_name="confidence")
        if normalized_confidence not in _CONFIDENCE_LEVELS and not normalized_confidence.startswith("ext."):
            raise EvidenceIntegrityError("confidence must be an initial level or a versioned extension")
        object.__setattr__(self, "confidence", normalized_confidence)
        if not isinstance(self.citations, (tuple, list)) or not self.citations:
            raise EvidenceIntegrityError("evidence requires at least one immutable citation")
        citations: list[EvidenceCitation] = []
        for citation in self.citations:
            if isinstance(citation, Mapping):
                citation = EvidenceCitation.from_dict(citation)
            if not isinstance(citation, EvidenceCitation):
                raise EvidenceIntegrityError("citations must contain EvidenceCitation records")
            citations.append(citation)
        if len(citations) > MAX_EVIDENCE_CITATIONS:
            raise EvidenceIntegrityError("evidence citations exceed the contract item bound")
        citation_keys = [
            (item.source_kind, item.source_ref, item.source_record_digest)
            for item in citations
        ]
        if len(set(citation_keys)) != len(citation_keys):
            raise EvidenceIntegrityError("evidence citations must be unique")
        object.__setattr__(self, "citations", tuple(sorted(citations, key=lambda item: (item.source_kind, item.source_ref, item.source_record_digest))))
        object.__setattr__(self, "verifier_id", _token(self.verifier_id, field_name="verifier_id"))
        object.__setattr__(self, "verifier_version", _version(self.verifier_version, field_name="verifier_version"))
        for field_name in ("config_digest", "policy_digest"):
            try:
                object.__setattr__(self, field_name, sha256_digest(getattr(self, field_name), field_name=field_name))
            except ValueError as exc:
                raise EvidenceIntegrityError(str(exc)) from exc
        if self.provenance_complete is not True:
            raise EvidenceIntegrityError("evidence provenance must be complete before persistence")
        object.__setattr__(self, "status", _enum_value(self.status, _STATUSES, field_name="status"))
        object.__setattr__(self, "observed_at", aware_utc(self.observed_at, field_name="observed_at"))
        recorded_at = self.observed_at if self.recorded_at is None else aware_utc(self.recorded_at, field_name="recorded_at")
        if recorded_at < self.observed_at:
            raise EvidenceIntegrityError("recorded_at cannot precede observed_at")
        object.__setattr__(self, "recorded_at", recorded_at)
        if self.expires_at is not None:
            expires_at = aware_utc(self.expires_at, field_name="expires_at")
            if expires_at <= self.observed_at:
                raise EvidenceIntegrityError("expires_at must follow observed_at")
            object.__setattr__(self, "expires_at", expires_at)
        object.__setattr__(
            self,
            "supersedes_evidence_id",
            _optional_digest(self.supersedes_evidence_id, field_name="supersedes_evidence_id"),
        )
        if self.schema_version != EVIDENCE_SCHEMA_VERSION:
            raise EvidenceIntegrityError(f"unsupported evidence schema {self.schema_version!r}")
        expected_id = document_digest(self._identity_dict())
        if self.evidence_id is None:
            object.__setattr__(self, "evidence_id", expected_id)
        else:
            try:
                supplied_id = sha256_digest(self.evidence_id, field_name="evidence_id")
            except ValueError as exc:
                raise EvidenceIntegrityError(str(exc)) from exc
            if supplied_id != expected_id:
                raise EvidenceIntegrityError("evidence_id does not match the canonical evidence identity")
        object.__setattr__(self, "record_digest", document_digest(self._unsigned_dict()))

    def _identity_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "subject_kind": self.subject_kind,
            "subject_ref": self.subject_ref,
            "evidence_type": self.evidence_type,
            "summary": self.summary,
            "assertion": dict(self.assertion) if isinstance(self.assertion, Mapping) else self.assertion,
            "confidence": self.confidence,
            "citations": [item.to_dict() for item in self.citations],
            "verifier_id": self.verifier_id,
            "verifier_version": self.verifier_version,
            "config_digest": self.config_digest,
            "policy_digest": self.policy_digest,
            "provenance_complete": self.provenance_complete,
            "observed_at": self.observed_at.isoformat(),
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "supersedes_evidence_id": self.supersedes_evidence_id,
        }

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            **self._identity_dict(),
            "status": self.status,
            "recorded_at": self.recorded_at.isoformat() if self.recorded_at else None,
            "evidence_id": self.evidence_id,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}

    def is_expired(self, now: datetime | None = None) -> bool:
        """Return whether this active record is outside its declared validity."""

        if self.expires_at is None:
            return False
        current = aware_utc(now or datetime.now(UTC), field_name="now")
        return current >= self.expires_at

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "EvidenceRecord":
        if not isinstance(payload, Mapping):
            raise EvidenceIntegrityError("evidence record must be an object")
        verify_record_digest(payload)
        allowed = set(cls.__dataclass_fields__) - {"record_digest"}  # type: ignore[attr-defined]
        allowed.add("record_digest")
        if set(payload) - allowed:
            raise EvidenceIntegrityError("unknown evidence record fields")
        try:
            result = cls(
                subject_kind=payload["subject_kind"],
                subject_ref=payload["subject_ref"],
                evidence_type=payload["evidence_type"],
                summary=payload["summary"],
                assertion=payload["assertion"],
                confidence=payload["confidence"],
                citations=tuple(EvidenceCitation.from_dict(item) for item in payload["citations"]),
                verifier_id=payload["verifier_id"],
                verifier_version=payload["verifier_version"],
                config_digest=payload["config_digest"],
                policy_digest=payload["policy_digest"],
                provenance_complete=payload.get("provenance_complete", True),
                status=payload.get("status", EvidenceStatus.ACTIVE.value),
                observed_at=datetime.fromisoformat(payload["observed_at"]),
                recorded_at=datetime.fromisoformat(payload["recorded_at"]) if payload.get("recorded_at") else None,
                expires_at=datetime.fromisoformat(payload["expires_at"]) if payload.get("expires_at") else None,
                supersedes_evidence_id=payload.get("supersedes_evidence_id"),
                evidence_id=payload.get("evidence_id"),
                schema_version=payload.get("schema_version", EVIDENCE_SCHEMA_VERSION),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise EvidenceIntegrityError("evidence record is malformed") from exc
        if result.record_digest != payload["record_digest"]:
            raise EvidenceIntegrityError("record_digest does not match the evidence record")
        return result


def evidence_set_digest(records: Sequence[EvidenceRecord]) -> str:
    """Hash an evidence set in canonical order, including cited source digests."""

    if not isinstance(records, (tuple, list)):
        raise EvidenceIntegrityError("evidence set must be a sequence")
    if not records or len(records) > MAX_EVIDENCE_SET_RECORDS:
        raise EvidenceIntegrityError("evidence set must contain between 1 and 1024 records")
    normalized = []
    for record in records:
        if not isinstance(record, EvidenceRecord):
            raise EvidenceIntegrityError("evidence set contains a non-evidence record")
        normalized.append(record)
    if len({record.evidence_id for record in normalized}) != len(normalized):
        raise EvidenceIntegrityError("evidence set cannot contain duplicate evidence identities")
    digest = hashlib.sha256()
    digest.update(b"atlas-evidence-set/v1\0")
    for record in sorted(normalized, key=lambda item: (item.subject_kind, item.subject_ref, item.evidence_id or "")):
        encoded = json.dumps(record.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.hexdigest()


@dataclass(frozen=True)
class EvidenceSet:
    """Bounded, same-subject evidence view used by later review policy."""

    records: tuple[EvidenceRecord, ...]
    digest: str = field(init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.records, (tuple, list)) or not self.records:
            raise EvidenceIntegrityError("evidence set requires at least one record")
        records = tuple(self.records)
        if any(not isinstance(record, EvidenceRecord) for record in records):
            raise EvidenceIntegrityError("evidence set contains a non-evidence record")
        subjects = {(record.subject_kind, record.subject_ref) for record in records}
        if len(subjects) != 1:
            raise EvidenceIntegrityError("evidence set records must share one exact subject")
        normalized = tuple(sorted(records, key=lambda item: (item.subject_kind, item.subject_ref, item.evidence_id or "")))
        object.__setattr__(self, "records", normalized)
        object.__setattr__(self, "digest", evidence_set_digest(normalized))

    @property
    def evidence_ids(self) -> tuple[str, ...]:
        return tuple(record.evidence_id for record in self.records if record.evidence_id is not None)

    @property
    def subject(self) -> tuple[str, str]:
        first = self.records[0]
        return first.subject_kind, first.subject_ref

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": EVIDENCE_SET_SCHEMA_VERSION,
            "subject_kind": self.subject[0],
            "subject_ref": self.subject[1],
            "evidence_ids": list(self.evidence_ids),
            "digest": self.digest,
        }


__all__ = [
    "EVIDENCE_SCHEMA_VERSION",
    "EVIDENCE_SET_SCHEMA_VERSION",
    "EvidenceCitation",
    "EvidenceIntegrityError",
    "EvidenceRecord",
    "EvidenceSet",
    "EvidenceSourceKind",
    "EvidenceStatus",
    "EvidenceType",
    "evidence_set_digest",
]
