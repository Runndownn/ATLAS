"""Durable, non-authoritative analysis-finding contracts.

Analyzer output is an observation.  This module gives that observation a
durable identity and binds it to the exact content, analyzer, policy, phase
attempt, and schema that produced it.  It deliberately contains no approval,
publication, or lifecycle operation; those authorities belong to later review
contracts.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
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


FINDING_SCHEMA_VERSION = "1.0"
MAX_FINDING_RELATIONSHIPS = 256
MAX_FINDING_VALUE_BYTES = 48 * 1024
_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,127}$")
_VERSION_RE = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){1,2}$")
_CONTENT_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_EXTENSION_RELATION_RE = re.compile(
    r"^ext\.[a-z0-9][a-z0-9._:-]{0,63}\.v[0-9]+\.[a-z0-9][a-z0-9._:-]{0,63}$"
)


class FindingStatus(str, Enum):
    """Lifecycle of an observation, separate from review or publication."""

    OBSERVED = "observed"
    UNVERIFIED = "unverified"
    SUPERSEDED = "superseded"
    INVALIDATED = "invalidated"


class FindingSubjectKind(str, Enum):
    """Kinds of subject identities accepted by the initial finding schema."""

    CONTENT = "content"
    DERIVED_ARTIFACT = "derived_artifact"
    OCCURRENCE = "occurrence"
    EXTERNAL = "external"


class FindingAuthority(str, Enum):
    """Authority marker for persisted analyzer observations."""

    NONE = "none"


class FindingIntegrityError(ValueError):
    """A malformed, conflicting, or authority-ambiguous finding."""


INITIAL_RELATIONSHIP_VOCABULARY = frozenset(
    {
        "associated_with",
        "contradicts",
        "corroborates",
        "derived_from",
        "qualifies",
        "references",
        "same_as",
        "supports",
        "supersedes",
    }
)


def _token(value: object, *, field_name: str, maximum: int = 128) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=maximum)
    if _TOKEN_RE.fullmatch(normalized) is None:
        raise FindingIntegrityError(f"{field_name} must be a lowercase finding token")
    return normalized


def _version(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=32)
    if _VERSION_RE.fullmatch(normalized) is None:
        raise FindingIntegrityError(f"{field_name} must be a numeric version")
    return normalized


def _canonical_content_ref(value: object) -> str:
    normalized = bounded_text(value, field_name="input_content_ref", maximum=71)
    if _CONTENT_ID_RE.fullmatch(normalized) is None:
        raise FindingIntegrityError("input_content_ref must be a canonical verified content identity")
    return normalized


def _enum_value(value: object, enum_type: type[Enum], *, field_name: str) -> str:
    normalized = getattr(value, "value", value)
    allowed = {member.value for member in enum_type}
    if normalized not in allowed:
        raise FindingIntegrityError(f"{field_name} has unsupported value {normalized!r}")
    return str(normalized)


def _relationship(value: object) -> str:
    normalized = _token(value, field_name="relationship")
    if normalized not in INITIAL_RELATIONSHIP_VOCABULARY and _EXTENSION_RELATION_RE.fullmatch(normalized) is None:
        raise FindingIntegrityError(
            "relationship is not in the versioned initial vocabulary or extension namespace"
        )
    return normalized


def _redact_json(value: Any) -> Any:
    """Redact common secret assignments in analyzer-provided JSON values."""

    if isinstance(value, str):
        return value if value == "" else redact_text(value, field_name="finding_value", maximum=len(value))
    if isinstance(value, list):
        return [_redact_json(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact_json(item) for key, item in value.items()}
    return value


@dataclass(frozen=True)
class FindingRelationship:
    """A typed edge to another bounded evidence identity."""

    relation: str
    target_ref: str
    target_kind: str = "finding"

    def __post_init__(self) -> None:
        object.__setattr__(self, "relation", _relationship(self.relation))
        object.__setattr__(
            self,
            "target_ref",
            bounded_text(self.target_ref, field_name="target_ref", maximum=1024),
        )
        object.__setattr__(self, "target_kind", _token(self.target_kind, field_name="target_kind"))

    def to_dict(self) -> dict[str, str]:
        return {
            "relation": self.relation,
            "target_ref": self.target_ref,
            "target_kind": self.target_kind,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "FindingRelationship":
        if not isinstance(payload, Mapping):
            raise FindingIntegrityError("finding relationship must be an object")
        unknown = set(payload) - {"relation", "target_ref", "target_kind"}
        if unknown:
            raise FindingIntegrityError("unknown finding relationship fields")
        return cls(
            relation=payload["relation"],
            target_ref=payload["target_ref"],
            target_kind=payload.get("target_kind", "finding"),
        )


@dataclass(frozen=True)
class AnalysisFinding:
    """One immutable normalized analyzer observation.

    ``authority`` is intentionally fixed to ``none``.  A finding may be
    reviewed later, but it can never represent an approval or publication
    decision merely because it was persisted.
    """

    job_id: str
    phase_run_id: str
    attempt_id: str
    input_content_ref: str
    subject_kind: FindingSubjectKind | str
    subject_ref: str
    predicate: str
    value: Any
    observation: str
    analyzer_id: str
    analyzer_version: str
    output_schema_version: str
    config_digest: str
    policy_digest: str
    registry_digest: str
    source_ref: str
    source_occurrence_id: str | None = None
    severity: str = "info"
    confidence: str = "unknown"
    evidence_type: str = "direct_observation"
    status: FindingStatus | str = FindingStatus.OBSERVED
    authority: FindingAuthority | str = FindingAuthority.NONE
    legacy: bool = False
    relationships: tuple[FindingRelationship, ...] = ()
    observed_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    recorded_at: datetime | None = None
    supersedes_finding_id: str | None = None
    finding_id: str | None = None
    schema_version: str = FINDING_SCHEMA_VERSION
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        for field_name in ("job_id", "phase_run_id", "attempt_id", "source_ref"):
            object.__setattr__(
                self,
                field_name,
                bounded_text(getattr(self, field_name), field_name=field_name, maximum=1024),
            )
        object.__setattr__(self, "input_content_ref", _canonical_content_ref(self.input_content_ref))
        subject_kind = _enum_value(self.subject_kind, FindingSubjectKind, field_name="subject_kind")
        object.__setattr__(self, "subject_kind", subject_kind)
        object.__setattr__(self, "subject_ref", bounded_text(self.subject_ref, field_name="subject_ref", maximum=1024))
        object.__setattr__(self, "predicate", _token(self.predicate, field_name="predicate"))
        normalized_value = _redact_json(json_safe(self.value, path="finding.value"))
        if len(str(normalized_value).encode("utf-8")) > MAX_FINDING_VALUE_BYTES:
            raise FindingIntegrityError("finding value exceeds its bounded byte limit")
        object.__setattr__(self, "value", MappingProxyType(normalized_value) if isinstance(normalized_value, dict) else normalized_value)
        object.__setattr__(
            self,
            "observation",
            redact_text(self.observation, field_name="observation", maximum=16 * 1024),
        )
        for field_name in ("analyzer_id",):
            object.__setattr__(self, field_name, _token(getattr(self, field_name), field_name=field_name))
        for field_name in ("analyzer_version", "output_schema_version"):
            object.__setattr__(self, field_name, _version(getattr(self, field_name), field_name=field_name))
        for field_name in ("config_digest", "policy_digest", "registry_digest"):
            object.__setattr__(self, field_name, sha256_digest(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "source_occurrence_id", optional_bounded_text(self.source_occurrence_id, field_name="source_occurrence_id", maximum=256))
        for field_name in ("severity", "confidence", "evidence_type"):
            object.__setattr__(self, field_name, _token(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "status", _enum_value(self.status, FindingStatus, field_name="status"))
        authority = _enum_value(self.authority, FindingAuthority, field_name="authority")
        object.__setattr__(self, "authority", authority)
        if not isinstance(self.legacy, bool):
            raise FindingIntegrityError("legacy must be a boolean")
        if self.legacy and self.status != FindingStatus.UNVERIFIED.value:
            raise FindingIntegrityError("legacy findings must remain explicitly unverified")
        if not isinstance(self.relationships, (tuple, list)):
            raise FindingIntegrityError("relationships must be a collection")
        relationships: list[FindingRelationship] = []
        for relationship in self.relationships:
            if isinstance(relationship, Mapping):
                relationship = FindingRelationship.from_dict(relationship)
            if not isinstance(relationship, FindingRelationship):
                raise FindingIntegrityError("relationships must contain FindingRelationship records")
            relationships.append(relationship)
        if len(relationships) > MAX_FINDING_RELATIONSHIPS:
            raise FindingIntegrityError("finding relationships exceed the contract item bound")
        if len({(item.relation, item.target_kind, item.target_ref) for item in relationships}) != len(relationships):
            raise FindingIntegrityError("finding relationships must be unique and deterministically ordered")
        object.__setattr__(
            self,
            "relationships",
            tuple(sorted(relationships, key=lambda item: (item.relation, item.target_kind, item.target_ref))),
        )
        object.__setattr__(self, "observed_at", aware_utc(self.observed_at, field_name="observed_at"))
        recorded_at = self.observed_at if self.recorded_at is None else aware_utc(self.recorded_at, field_name="recorded_at")
        if recorded_at < self.observed_at:
            raise FindingIntegrityError("recorded_at cannot precede observed_at")
        object.__setattr__(self, "recorded_at", recorded_at)
        object.__setattr__(self, "supersedes_finding_id", optional_bounded_text(self.supersedes_finding_id, field_name="supersedes_finding_id", maximum=128))
        if self.schema_version != FINDING_SCHEMA_VERSION:
            raise FindingIntegrityError(f"unsupported finding schema {self.schema_version!r}")
        expected_id = document_digest(self._identity_dict())
        if self.finding_id is None:
            object.__setattr__(self, "finding_id", expected_id)
        elif sha256_digest(self.finding_id, field_name="finding_id") != expected_id:
            raise FindingIntegrityError("finding_id does not match the canonical finding identity")
        expected_record = document_digest(self._unsigned_dict())
        object.__setattr__(self, "record_digest", expected_record)

    def _identity_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "job_id": self.job_id,
            "phase_run_id": self.phase_run_id,
            "attempt_id": self.attempt_id,
            "input_content_ref": self.input_content_ref,
            "subject_kind": self.subject_kind,
            "subject_ref": self.subject_ref,
            "predicate": self.predicate,
            "value": dict(self.value) if isinstance(self.value, Mapping) else self.value,
            "observation": self.observation,
            "analyzer_id": self.analyzer_id,
            "analyzer_version": self.analyzer_version,
            "output_schema_version": self.output_schema_version,
            "config_digest": self.config_digest,
            "policy_digest": self.policy_digest,
            "registry_digest": self.registry_digest,
            "source_ref": self.source_ref,
            "source_occurrence_id": self.source_occurrence_id,
            "severity": self.severity,
            "confidence": self.confidence,
            "evidence_type": self.evidence_type,
            "legacy": self.legacy,
            "supersedes_finding_id": self.supersedes_finding_id,
            "relationships": [item.to_dict() for item in self.relationships],
        }

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            **self._identity_dict(),
            "status": self.status,
            "authority": self.authority,
            "observed_at": self.observed_at.isoformat(),
            "recorded_at": self.recorded_at.isoformat() if self.recorded_at else None,
            "supersedes_finding_id": self.supersedes_finding_id,
            "finding_id": self.finding_id,
        }

    @property
    def identity_digest(self) -> str:
        """Return the stable duplicate-identity digest."""

        return self.finding_id or document_digest(self._identity_dict())

    def to_dict(self) -> dict[str, Any]:
        result = self._unsigned_dict()
        result["record_digest"] = self.record_digest
        return result

    @classmethod
    def from_plugin_finding(
        cls,
        finding: Any,
        *,
        job_id: str,
        phase_run_id: str,
        attempt_id: str,
        input_content_ref: str,
        config_digest: str,
        policy_digest: str,
        registry_digest: str,
        source_occurrence_id: str | None = None,
        observed_at: datetime | None = None,
    ) -> "AnalysisFinding":
        """Bind an untrusted plugin finding to the current execution identity."""

        if finding is None:
            raise FindingIntegrityError("plugin finding is required")
        source_relationships = getattr(finding, "relationships", ())
        relationships_list: list[FindingRelationship] = []
        for item in source_relationships:
            if isinstance(item, Mapping):
                relation = item.get("relation")
                target_ref = item.get("target_ref")
            else:
                relation = getattr(item, "relation", None)
                target_ref = getattr(item, "target_ref", None)
            relationships_list.append(FindingRelationship(relation=relation, target_ref=target_ref))
        relationships = tuple(relationships_list)
        value = {
            "structured_data": dict(getattr(finding, "structured_data", {})),
            "plugin_finding_id": getattr(finding, "finding_id", None),
        }
        plugin_id = bounded_text(getattr(finding, "plugin_id", ""), field_name="plugin_id", maximum=128)
        return cls(
            job_id=job_id,
            phase_run_id=phase_run_id,
            attempt_id=attempt_id,
            input_content_ref=input_content_ref,
            subject_kind=FindingSubjectKind.CONTENT,
            subject_ref=input_content_ref,
            predicate=getattr(finding, "category", "legacy.result"),
            value=value,
            observation=getattr(finding, "observation", "unavailable analyzer observation"),
            analyzer_id=plugin_id,
            analyzer_version=getattr(finding, "plugin_version", "0.1.0"),
            output_schema_version=getattr(finding, "output_schema_version", "1.0"),
            config_digest=config_digest,
            policy_digest=policy_digest,
            registry_digest=registry_digest,
            source_ref=getattr(finding, "source_ref", input_content_ref),
            source_occurrence_id=source_occurrence_id,
            severity=getattr(finding, "severity", "info"),
            confidence=getattr(finding, "confidence", "unknown"),
            evidence_type=getattr(finding, "evidence_type", "direct_observation"),
            status=FindingStatus.UNVERIFIED if plugin_id.startswith("legacy.") else FindingStatus.OBSERVED,
            authority=FindingAuthority.NONE,
            legacy=plugin_id.startswith("legacy."),
            relationships=relationships,
            observed_at=observed_at or getattr(finding, "observed_at", None) or datetime.now(UTC),
        )

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "AnalysisFinding":
        if not isinstance(payload, Mapping):
            raise FindingIntegrityError("analysis finding must be an object")
        verify_record_digest(payload)
        allowed = set(cls.__dataclass_fields__) - {"record_digest"}  # type: ignore[attr-defined]
        allowed.add("record_digest")
        unknown = set(payload) - allowed
        if unknown:
            raise FindingIntegrityError("unknown analysis finding fields")
        result = cls(
            job_id=payload["job_id"],
            phase_run_id=payload["phase_run_id"],
            attempt_id=payload["attempt_id"],
            input_content_ref=payload["input_content_ref"],
            subject_kind=payload["subject_kind"],
            subject_ref=payload["subject_ref"],
            predicate=payload["predicate"],
            value=payload["value"],
            observation=payload["observation"],
            analyzer_id=payload["analyzer_id"],
            analyzer_version=payload["analyzer_version"],
            output_schema_version=payload["output_schema_version"],
            config_digest=payload["config_digest"],
            policy_digest=payload["policy_digest"],
            registry_digest=payload["registry_digest"],
            source_ref=payload["source_ref"],
            source_occurrence_id=payload.get("source_occurrence_id"),
            severity=payload.get("severity", "info"),
            confidence=payload.get("confidence", "unknown"),
            evidence_type=payload.get("evidence_type", "direct_observation"),
            status=payload.get("status", FindingStatus.OBSERVED.value),
            authority=payload.get("authority", FindingAuthority.NONE.value),
            legacy=payload.get("legacy", False),
            relationships=payload.get("relationships", ()),
            observed_at=datetime.fromisoformat(payload["observed_at"]),
            recorded_at=datetime.fromisoformat(payload["recorded_at"]) if payload.get("recorded_at") else None,
            supersedes_finding_id=payload.get("supersedes_finding_id"),
            finding_id=payload.get("finding_id"),
            schema_version=payload.get("schema_version", FINDING_SCHEMA_VERSION),
        )
        if result.record_digest != payload["record_digest"]:
            raise FindingIntegrityError("record_digest does not match the analysis finding")
        return result


@dataclass(frozen=True)
class AnalysisFindingPage:
    """Bounded deterministic finding query result."""

    findings: tuple[AnalysisFinding, ...]
    total: int
    offset: int
    limit: int

    def __post_init__(self) -> None:
        if isinstance(self.total, bool) or not isinstance(self.total, int) or self.total < 0:
            raise ValueError("total must be a non-negative integer")
        if isinstance(self.offset, bool) or not isinstance(self.offset, int) or self.offset < 0:
            raise ValueError("offset must be a non-negative integer")
        if isinstance(self.limit, bool) or not isinstance(self.limit, int) or not 0 < self.limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        if len(self.findings) > self.limit or len(self.findings) > self.total:
            raise ValueError("page contents exceed declared bounds")
        if any(not isinstance(item, AnalysisFinding) for item in self.findings):
            raise ValueError("findings must contain AnalysisFinding records")

    @property
    def next_offset(self) -> int | None:
        candidate = self.offset + len(self.findings)
        return candidate if candidate < self.total else None


__all__ = [
    "AnalysisFinding",
    "AnalysisFindingPage",
    "FindingAuthority",
    "FindingIntegrityError",
    "FindingRelationship",
    "FindingStatus",
    "FindingSubjectKind",
    "FINDING_SCHEMA_VERSION",
    "INITIAL_RELATIONSHIP_VOCABULARY",
    "MAX_FINDING_RELATIONSHIPS",
]
