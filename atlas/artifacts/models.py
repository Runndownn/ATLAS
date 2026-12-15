"""Versioned source, intake, content-identity, and provenance contracts.

These records intentionally do not contain content identity.  A source root
is registered authority, a generation is one bounded observation of that root,
and an occurrence is one source-relative location observed in that generation.
Content identity is represented separately from both source location and blob
retention; an occurrence-to-content link records the exact read evidence.
"""

from __future__ import annotations

import hashlib
import json
import ntpath
import posixpath
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from atlas.artifacts.structural_inspection import (
    BudgetSnapshot,
    MemberDecision,
    StructuralReport as _InspectionStructuralReport,
)
from atlas.models.contracts import document_digest, json_safe
from atlas.models.states import BlobIntegrity, RetentionMode
from atlas.safety.source_access import (
    MAX_PATH_LENGTH as _MAX_PATH_LENGTH,
    SourceAccessPolicy,
    normalize_local_locator,
    normalize_relative_path,
)

ARTIFACT_SCHEMA_VERSION = "1.0"
CONTENT_SCHEMA_VERSION = "1.0"
DERIVATION_SCHEMA_VERSION = "1.0"
BLOB_SCHEMA_VERSION = "1.0"
STRUCTURAL_REPORT_SCHEMA_VERSION = "1.0"
EXTRACTION_SCHEMA_VERSION = "1.0"
MAX_STRUCTURAL_WARNINGS = 512
_MAX_ID_LENGTH = 256
_MAX_REASON_LENGTH = 256
_MAX_SPECIAL_KIND_LENGTH = 64
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


class SourceProvider(str, Enum):
    """Providers with an implemented locator contract."""

    LOCAL_FILESYSTEM = "local_filesystem"


class IntakeGenerationState(str, Enum):
    """Durable observation-generation states."""

    BUILDING = "building"
    ACCEPTED = "accepted"
    FAILED = "failed"
    BLOCKED = "blocked"


class ArtifactEntryType(str, Enum):
    """Observed filesystem entry classes; content is intentionally absent."""

    FILE = "file"
    DIRECTORY = "directory"
    SYMLINK = "symlink"
    SPECIAL = "special"


class LinkStatus(str, Enum):
    """Bounded link observations without granting traversal authority."""

    NONE = "none"
    RESOLVED = "resolved"
    NOT_FOLLOWED = "not_followed"
    DANGLING = "dangling"
    LOOP = "loop"


class ObservationDecision(str, Enum):
    """Whether an occurrence is usable, intentionally excluded, or errored."""

    INCLUDED = "included"
    EXCLUDED = "excluded"
    ERROR = "error"


class ContentIntegrityStatus(str, Enum):
    """Durable identity integrity state; incidents are never overwritten."""

    VERIFIED = "verified"
    CONFLICT = "conflict"
    INVALIDATED = "invalidated"


class ContentCaptureStatus(str, Enum):
    """Outcome of one occurrence read attempt."""

    VERIFIED = "verified"
    FAILED = "failed"
    CONFLICT = "conflict"


class ContentMutationResult(str, Enum):
    """Whether the occurrence stayed stable across one content read."""

    UNCHANGED = "unchanged"
    CHANGED = "changed"
    MISSING = "missing"
    UNREADABLE = "unreadable"
    NOT_CHECKED = "not_checked"


class BlobStatus(str, Enum):
    """Durable provider-object lifecycle states."""

    STAGING = "STAGING"
    COMMITTED = "COMMITTED"
    ORPHANED = "ORPHANED"
    CORRUPT = "CORRUPT"
    MISSING = "MISSING"
    DELETING = "DELETING"
    DELETED = "DELETED"


class ContentIntegrityError(ValueError):
    """A malformed or conflicting durable content record was observed."""


class BlobIntegrityError(ValueError):
    """A malformed or contradictory managed-byte record was observed."""


class DerivationIntegrityError(ValueError):
    """A malformed, conflicting, or orphaned derivation edge was observed."""


class DerivationDisposition(str, Enum):
    """Durable outcome of one approved member materialization attempt."""

    VERIFIED = "verified"
    FAILED = "failed"
    PARTIAL = "partial"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    CLEANUP_PENDING = "cleanup_pending"


class StructuralAcceptance(str, Enum):
    """Core-owned disposition of a structural inspection."""

    ACCEPTED = "accepted"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


class StructuralReportIntegrityError(ValueError):
    """A malformed, unbound, or contradictory structural report."""


class ExtractionStatus(str, Enum):
    """Terminal or explicitly in-progress extraction disposition."""

    PLANNED = "planned"
    RUNNING = "running"
    COMPLETE = "complete"
    PARTIAL = "partial"
    CANCELLED = "cancelled"
    BLOCKED = "blocked"
    FAILED = "failed"


class ExtractionCleanupStatus(str, Enum):
    """Workspace cleanup evidence retained with an extraction attempt."""

    NOT_REQUIRED = "not_required"
    PENDING = "pending"
    COMPLETE = "complete"
    FAILED = "failed"
    UNKNOWN = "unknown"


class ExtractionIntegrityError(ValueError):
    """A malformed, contradictory, or unbound extraction record."""


def _bounded_text(value: str, *, field_name: str, maximum: int) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum or "\x00" in value:
        raise ValueError(f"{field_name} must be a bounded non-empty string")
    return value


def _digest(value: str, *, field_name: str) -> str:
    normalized = _bounded_text(value, field_name=field_name, maximum=128)
    if any(character.isspace() for character in normalized):
        raise ValueError(f"{field_name} must not contain whitespace")
    return normalized


def canonical_content_id(digest: str) -> str:
    """Validate and return the only supported canonical content identifier."""

    value = _bounded_text(digest, field_name="content_id", maximum=71)
    if not value.startswith("sha256:") or not _SHA256_HEX.fullmatch(value[7:]):
        raise ValueError("content_id must be exactly sha256:<64 lowercase hex characters>")
    return value


def _sha256_digest(value: str, *, field_name: str = "digest") -> str:
    normalized = _bounded_text(value, field_name=field_name, maximum=64)
    if not _SHA256_HEX.fullmatch(normalized):
        raise ValueError(f"{field_name} must be exactly 64 lowercase hexadecimal characters")
    return normalized


def _optional_secondary_digest(value: str | None, *, field_name: str = "secondary_digest") -> str | None:
    if value is None:
        return None
    normalized = _bounded_text(value, field_name=field_name, maximum=128)
    if not re.fullmatch(r"[0-9a-f]{64}", normalized):
        raise ValueError(f"{field_name} must be 64 lowercase hexadecimal characters")
    return normalized


def _nonnegative(value: int, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be a non-negative integer")
    return value


def _positive(value: int, *, field_name: str) -> int:
    normalized = _nonnegative(value, field_name=field_name)
    if normalized == 0:
        raise ValueError(f"{field_name} must be positive")
    return normalized


def _aware_utc(value: datetime, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


@dataclass(frozen=True)
class SourceRoot:
    """Stable registered source authority, separate from observed entries."""

    source_root_id: str
    provider_type: SourceProvider | str
    normalized_locator: str
    allowed_root_policy: SourceAccessPolicy = field(default_factory=SourceAccessPolicy)
    registered_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = ARTIFACT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_root_id", _bounded_text(self.source_root_id, field_name="source_root_id", maximum=_MAX_ID_LENGTH))
        provider = getattr(self.provider_type, "value", self.provider_type)
        if provider != SourceProvider.LOCAL_FILESYSTEM.value:
            raise ValueError("only the local_filesystem provider contract is supported")
        object.__setattr__(self, "provider_type", provider)
        object.__setattr__(self, "normalized_locator", normalize_local_locator(self.normalized_locator))
        if not isinstance(self.allowed_root_policy, SourceAccessPolicy):
            raise ValueError("allowed_root_policy must be a SourceAccessPolicy")
        object.__setattr__(self, "registered_at", _aware_utc(self.registered_at, field_name="registered_at"))
        if self.schema_version != ARTIFACT_SCHEMA_VERSION:
            raise ValueError(f"unsupported artifact schema version {self.schema_version!r}")

    @property
    def policy_digest(self) -> str:
        return self.allowed_root_policy.digest

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "authority": "intake_service",
            "source_root_id": self.source_root_id,
            "provider_type": self.provider_type,
            "normalized_locator": self.normalized_locator,
            "allowed_root_policy": self.allowed_root_policy.to_dict(),
            "policy_digest": self.policy_digest,
            "registered_at": self.registered_at.isoformat(),
        }


@dataclass(frozen=True)
class IntakeGeneration:
    """One bounded observation of one registered source root."""

    generation_id: str
    source_root_id: str
    traversal_policy_digest: str
    state: IntakeGenerationState | str = IntakeGenerationState.BUILDING
    manifest_digest: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    completed_at: datetime | None = None
    supersedes_generation_id: str | None = None
    observed_entry_count: int = 0
    included_entry_count: int = 0
    excluded_entry_count: int = 0
    error_count: int = 0
    total_bytes: int = 0
    failure_reason: str | None = None
    schema_version: str = ARTIFACT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        for field_name in ("generation_id", "source_root_id"):
            object.__setattr__(self, field_name, _bounded_text(getattr(self, field_name), field_name=field_name, maximum=_MAX_ID_LENGTH))
        object.__setattr__(self, "traversal_policy_digest", _digest(self.traversal_policy_digest, field_name="traversal_policy_digest"))
        state = getattr(self.state, "value", self.state)
        if state not in {item.value for item in IntakeGenerationState}:
            raise ValueError("unsupported intake generation state")
        object.__setattr__(self, "state", state)
        if self.manifest_digest is not None:
            object.__setattr__(self, "manifest_digest", _digest(self.manifest_digest, field_name="manifest_digest"))
        if self.supersedes_generation_id is not None:
            object.__setattr__(self, "supersedes_generation_id", _bounded_text(self.supersedes_generation_id, field_name="supersedes_generation_id", maximum=_MAX_ID_LENGTH))
            if self.supersedes_generation_id == self.generation_id:
                raise ValueError("an intake generation cannot supersede itself")
        if self.failure_reason is not None:
            object.__setattr__(self, "failure_reason", _bounded_text(self.failure_reason, field_name="failure_reason", maximum=_MAX_REASON_LENGTH))
        for field_name in ("observed_entry_count", "included_entry_count", "excluded_entry_count", "error_count", "total_bytes"):
            object.__setattr__(self, field_name, _nonnegative(getattr(self, field_name), field_name=field_name))
        if self.included_entry_count + self.excluded_entry_count + self.error_count > self.observed_entry_count:
            raise ValueError("generation outcome counts exceed observed_entry_count")
        object.__setattr__(self, "created_at", _aware_utc(self.created_at, field_name="created_at"))
        if self.completed_at is not None:
            object.__setattr__(self, "completed_at", _aware_utc(self.completed_at, field_name="completed_at"))
        if state == IntakeGenerationState.BUILDING.value:
            if self.completed_at is not None or self.manifest_digest is not None or self.failure_reason is not None:
                raise ValueError("building generation cannot have completion, manifest, or failure fields")
        elif state == IntakeGenerationState.ACCEPTED.value:
            if self.completed_at is None or self.manifest_digest is None or self.failure_reason is not None:
                raise ValueError("accepted generation requires completed_at and manifest_digest only")
        elif state in {IntakeGenerationState.FAILED.value, IntakeGenerationState.BLOCKED.value}:
            if self.completed_at is None or self.failure_reason is None or self.manifest_digest is not None:
                raise ValueError("failed or blocked generation requires a failure reason and no manifest")
        if self.schema_version != ARTIFACT_SCHEMA_VERSION:
            raise ValueError(f"unsupported artifact schema version {self.schema_version!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "authority": "intake_service",
            "generation_id": self.generation_id,
            "source_root_id": self.source_root_id,
            "state": self.state,
            "traversal_policy_digest": self.traversal_policy_digest,
            "manifest_digest": self.manifest_digest,
            "created_at": self.created_at.isoformat(),
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
            "supersedes_generation_id": self.supersedes_generation_id,
            "observed_entry_count": self.observed_entry_count,
            "included_entry_count": self.included_entry_count,
            "excluded_entry_count": self.excluded_entry_count,
            "error_count": self.error_count,
            "total_bytes": self.total_bytes,
            "failure_reason": self.failure_reason,
        }


@dataclass(frozen=True)
class ArtifactOccurrence:
    """One immutable source-relative observation, never a content identity."""

    occurrence_id: str
    generation_id: str
    source_root_id: str
    relative_path: str
    path_key: str
    entry_type: ArtifactEntryType | str
    observation_sequence: int
    decision: ObservationDecision | str = ObservationDecision.INCLUDED
    size_bytes: int | None = None
    mode_bits: int | None = None
    observed_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    modified_time_ns: int | None = None
    device_id: int | None = None
    inode: int | None = None
    link_status: LinkStatus | str = LinkStatus.NONE
    special_kind: str | None = None
    exclusion_reason: str | None = None
    error_reason: str | None = None
    schema_version: str = ARTIFACT_SCHEMA_VERSION

    @classmethod
    def from_relative_path(
        cls,
        *,
        occurrence_id: str,
        generation_id: str,
        source_root_id: str,
        relative_path: str,
        case_sensitive: bool,
        entry_type: ArtifactEntryType | str,
        observation_sequence: int,
        **kwargs: Any,
    ) -> "ArtifactOccurrence":
        normalized, path_key = normalize_relative_path(relative_path, case_sensitive=case_sensitive)
        return cls(
            occurrence_id=occurrence_id,
            generation_id=generation_id,
            source_root_id=source_root_id,
            relative_path=normalized,
            path_key=path_key,
            entry_type=entry_type,
            observation_sequence=observation_sequence,
            **kwargs,
        )

    def __post_init__(self) -> None:
        for field_name in ("occurrence_id", "generation_id", "source_root_id"):
            object.__setattr__(self, field_name, _bounded_text(getattr(self, field_name), field_name=field_name, maximum=_MAX_ID_LENGTH))
        normalized, _ = normalize_relative_path(self.relative_path)
        if normalized != self.relative_path:
            raise ValueError("relative_path must already be canonically normalized")
        object.__setattr__(self, "path_key", _bounded_text(self.path_key, field_name="path_key", maximum=_MAX_PATH_LENGTH))
        entry_type = getattr(self.entry_type, "value", self.entry_type)
        if entry_type not in {item.value for item in ArtifactEntryType}:
            raise ValueError("unsupported artifact entry type")
        object.__setattr__(self, "entry_type", entry_type)
        decision = getattr(self.decision, "value", self.decision)
        if decision not in {item.value for item in ObservationDecision}:
            raise ValueError("unsupported occurrence decision")
        object.__setattr__(self, "decision", decision)
        object.__setattr__(self, "observation_sequence", _positive(self.observation_sequence, field_name="observation_sequence"))
        object.__setattr__(self, "observed_at", _aware_utc(self.observed_at, field_name="observed_at"))
        for field_name in ("size_bytes", "modified_time_ns", "device_id", "inode"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _nonnegative(value, field_name=field_name))
        if (self.device_id is None) != (self.inode is None):
            raise ValueError("device_id and inode must be supplied together")
        if self.mode_bits is not None and (isinstance(self.mode_bits, bool) or not isinstance(self.mode_bits, int) or not 0 <= self.mode_bits <= 0o177777):
            raise ValueError("mode_bits is outside the portable mode bound")
        link_status = getattr(self.link_status, "value", self.link_status)
        if link_status not in {item.value for item in LinkStatus}:
            raise ValueError("unsupported link status")
        object.__setattr__(self, "link_status", link_status)
        if entry_type == ArtifactEntryType.SYMLINK.value and link_status == LinkStatus.NONE.value:
            raise ValueError("symlink observations require a non-none link status")
        if entry_type != ArtifactEntryType.SYMLINK.value and link_status != LinkStatus.NONE.value:
            raise ValueError("non-symlink observations cannot carry link status")
        if self.special_kind is not None:
            object.__setattr__(self, "special_kind", _bounded_text(self.special_kind, field_name="special_kind", maximum=_MAX_SPECIAL_KIND_LENGTH))
        if entry_type == ArtifactEntryType.SPECIAL.value and self.special_kind is None:
            raise ValueError("special observations require special_kind")
        if entry_type != ArtifactEntryType.SPECIAL.value and self.special_kind is not None:
            raise ValueError("only special observations may carry special_kind")
        for field_name in ("exclusion_reason", "error_reason"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _bounded_text(value, field_name=field_name, maximum=_MAX_REASON_LENGTH))
        if decision == ObservationDecision.INCLUDED.value and (self.exclusion_reason is not None or self.error_reason is not None):
            raise ValueError("included observations cannot carry exclusion or error reasons")
        if decision == ObservationDecision.EXCLUDED.value and self.exclusion_reason is None:
            raise ValueError("excluded observations require exclusion_reason")
        if decision == ObservationDecision.ERROR.value and self.error_reason is None:
            raise ValueError("error observations require error_reason")
        if self.schema_version != ARTIFACT_SCHEMA_VERSION:
            raise ValueError(f"unsupported artifact schema version {self.schema_version!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "authority": "intake_service",
            "occurrence_id": self.occurrence_id,
            "generation_id": self.generation_id,
            "source_root_id": self.source_root_id,
            "relative_path": self.relative_path,
            "path_key": self.path_key,
            "entry_type": self.entry_type,
            "observation_sequence": self.observation_sequence,
            "decision": self.decision,
            "size_bytes": self.size_bytes,
            "mode_bits": self.mode_bits,
            "observed_at": self.observed_at.isoformat(),
            "modified_time_ns": self.modified_time_ns,
            "device_id": self.device_id,
            "inode": self.inode,
            "link_status": self.link_status,
            "special_kind": self.special_kind,
            "exclusion_reason": self.exclusion_reason,
            "error_reason": self.error_reason,
        }


@dataclass(frozen=True)
class ContentIdentity:
    """Canonical byte identity, deliberately separate from blob retention."""

    content_id: str
    algorithm: str
    digest: str
    size_bytes: int
    first_verified_at: datetime
    last_verified_at: datetime
    secondary_algorithm: str | None = None
    secondary_digest: str | None = None
    verification_count: int = 1
    integrity_status: ContentIntegrityStatus | str = ContentIntegrityStatus.VERIFIED
    blob_retained: bool = False
    replayable: bool = False
    schema_version: str = CONTENT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "content_id", canonical_content_id(self.content_id))
        algorithm = _bounded_text(self.algorithm, field_name="algorithm", maximum=32)
        if algorithm != "sha256":
            raise ValueError("only sha256 is supported as the canonical identity algorithm")
        object.__setattr__(self, "algorithm", algorithm)
        digest = _sha256_digest(self.digest)
        object.__setattr__(self, "digest", digest)
        if self.content_id != f"{algorithm}:{digest}":
            raise ValueError("content_id must match algorithm and digest")
        object.__setattr__(self, "size_bytes", _nonnegative(self.size_bytes, field_name="size_bytes"))
        first = _aware_utc(self.first_verified_at, field_name="first_verified_at")
        last = _aware_utc(self.last_verified_at, field_name="last_verified_at")
        if last < first:
            raise ValueError("last_verified_at cannot precede first_verified_at")
        object.__setattr__(self, "first_verified_at", first)
        object.__setattr__(self, "last_verified_at", last)
        if self.secondary_algorithm is not None:
            secondary_algorithm = _bounded_text(self.secondary_algorithm, field_name="secondary_algorithm", maximum=32)
            if secondary_algorithm != "blake3":
                raise ValueError("unsupported secondary hash algorithm")
            object.__setattr__(self, "secondary_algorithm", secondary_algorithm)
            if self.secondary_digest is None:
                raise ValueError("secondary_digest is required with secondary_algorithm")
        elif self.secondary_digest is not None:
            raise ValueError("secondary_algorithm is required with secondary_digest")
        object.__setattr__(self, "secondary_digest", _optional_secondary_digest(self.secondary_digest))
        object.__setattr__(self, "verification_count", _positive(self.verification_count, field_name="verification_count"))
        status = getattr(self.integrity_status, "value", self.integrity_status)
        if status not in {item.value for item in ContentIntegrityStatus}:
            raise ValueError("unsupported content integrity status")
        object.__setattr__(self, "integrity_status", status)
        if not isinstance(self.blob_retained, bool) or not isinstance(self.replayable, bool):
            raise ValueError("blob_retained and replayable must be booleans")
        if self.replayable and not self.blob_retained:
            raise ValueError("replayable content must have a retained blob")
        if self.schema_version != CONTENT_SCHEMA_VERSION:
            raise ValueError(f"unsupported content schema version {self.schema_version!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "authority": "content_identity_service",
            "content_id": self.content_id,
            "algorithm": self.algorithm,
            "digest": self.digest,
            "size_bytes": self.size_bytes,
            "first_verified_at": self.first_verified_at.isoformat(),
            "last_verified_at": self.last_verified_at.isoformat(),
            "secondary_algorithm": self.secondary_algorithm,
            "secondary_digest": self.secondary_digest,
            "verification_count": self.verification_count,
            "integrity_status": self.integrity_status,
            "blob_retained": self.blob_retained,
            "replayable": self.replayable,
        }


@dataclass(frozen=True)
class OccurrenceContentLink:
    """Immutable evidence linking one occurrence read attempt to content."""

    link_id: str
    occurrence_id: str
    attempt_id: str
    read_started_at: datetime
    algorithm_version: str
    config_digest: str
    mutation_result: ContentMutationResult | str
    capture_status: ContentCaptureStatus | str
    content_id: str | None = None
    error_reason: str | None = None
    read_completed_at: datetime | None = None
    start_size_bytes: int | None = None
    end_size_bytes: int | None = None
    start_modified_time_ns: int | None = None
    end_modified_time_ns: int | None = None
    start_device_id: int | None = None
    start_inode: int | None = None
    end_device_id: int | None = None
    end_inode: int | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = CONTENT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        for field_name in ("link_id", "occurrence_id", "attempt_id"):
            object.__setattr__(self, field_name, _bounded_text(getattr(self, field_name), field_name=field_name, maximum=_MAX_ID_LENGTH))
        object.__setattr__(self, "read_started_at", _aware_utc(self.read_started_at, field_name="read_started_at"))
        if self.read_completed_at is not None:
            completed = _aware_utc(self.read_completed_at, field_name="read_completed_at")
            if completed < self.read_started_at:
                raise ValueError("read_completed_at cannot precede read_started_at")
            object.__setattr__(self, "read_completed_at", completed)
        object.__setattr__(self, "algorithm_version", _bounded_text(self.algorithm_version, field_name="algorithm_version", maximum=64))
        object.__setattr__(self, "config_digest", _digest(self.config_digest, field_name="config_digest"))
        mutation = getattr(self.mutation_result, "value", self.mutation_result)
        status = getattr(self.capture_status, "value", self.capture_status)
        if mutation not in {item.value for item in ContentMutationResult}:
            raise ValueError("unsupported content mutation result")
        if status not in {item.value for item in ContentCaptureStatus}:
            raise ValueError("unsupported content capture status")
        object.__setattr__(self, "mutation_result", mutation)
        object.__setattr__(self, "capture_status", status)
        if self.content_id is not None:
            object.__setattr__(self, "content_id", canonical_content_id(self.content_id))
        if self.error_reason is not None:
            object.__setattr__(self, "error_reason", _bounded_text(self.error_reason, field_name="error_reason", maximum=_MAX_REASON_LENGTH))
        if status == ContentCaptureStatus.VERIFIED.value:
            if (
                self.content_id is None
                or mutation != ContentMutationResult.UNCHANGED.value
                or self.read_completed_at is None
                or self.error_reason is not None
            ):
                raise ValueError("verified content links require stable content and completed read evidence")
        else:
            if self.content_id is not None:
                raise ValueError("failed or conflicting reads cannot claim a content identity")
            if self.error_reason is None:
                raise ValueError("failed or conflicting reads require an error reason")
        for field_name in (
            "start_size_bytes",
            "end_size_bytes",
            "start_modified_time_ns",
            "end_modified_time_ns",
            "start_device_id",
            "start_inode",
            "end_device_id",
            "end_inode",
        ):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _nonnegative(value, field_name=field_name))
        if (self.start_device_id is None) != (self.start_inode is None):
            raise ValueError("start_device_id and start_inode must be supplied together")
        if (self.end_device_id is None) != (self.end_inode is None):
            raise ValueError("end_device_id and end_inode must be supplied together")
        object.__setattr__(self, "created_at", _aware_utc(self.created_at, field_name="created_at"))
        if self.schema_version != CONTENT_SCHEMA_VERSION:
            raise ValueError(f"unsupported content schema version {self.schema_version!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "authority": "content_identity_service",
            "link_id": self.link_id,
            "occurrence_id": self.occurrence_id,
            "attempt_id": self.attempt_id,
            "content_id": self.content_id,
            "error_reason": self.error_reason,
            "read_started_at": self.read_started_at.isoformat(),
            "read_completed_at": self.read_completed_at.isoformat() if self.read_completed_at else None,
            "start_size_bytes": self.start_size_bytes,
            "end_size_bytes": self.end_size_bytes,
            "start_modified_time_ns": self.start_modified_time_ns,
            "end_modified_time_ns": self.end_modified_time_ns,
            "start_device_id": self.start_device_id,
            "start_inode": self.start_inode,
            "end_device_id": self.end_device_id,
            "end_inode": self.end_inode,
            "mutation_result": self.mutation_result,
            "capture_status": self.capture_status,
            "algorithm_version": self.algorithm_version,
            "config_digest": self.config_digest,
            "created_at": self.created_at.isoformat(),
        }


@dataclass(frozen=True)
class OccurrenceContentLinkPage:
    """Bounded, deterministic page of verified occurrence/content links."""

    links: tuple[OccurrenceContentLink, ...]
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
        if len(self.links) > self.limit or self.total < len(self.links):
            raise ValueError("page contents exceed its declared bounds")
        if any(not isinstance(link, OccurrenceContentLink) for link in self.links):
            raise ValueError("links must contain OccurrenceContentLink records")

    @property
    def next_offset(self) -> int | None:
        candidate = self.offset + len(self.links)
        return candidate if candidate < self.total else None


@dataclass(frozen=True)
class BlobRecord:
    """Provider metadata for retained bytes, separate from ``ContentIdentity``."""

    blob_id: str
    content_id: str
    provider: str
    provider_key: str
    status: BlobStatus | str
    integrity: BlobIntegrity | str
    size_bytes: int
    retention_mode: RetentionMode | str
    source_occurrence_id: str | None = None
    capture_attempt_id: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    verified_at: datetime | None = None
    reference_count: int = 0
    lease_count: int = 0
    schema_version: str = BLOB_SCHEMA_VERSION
    record_digest: str = ""

    def __post_init__(self) -> None:
        for field_name in ("blob_id", "provider", "provider_key"):
            object.__setattr__(self, field_name, _bounded_text(getattr(self, field_name), field_name=field_name, maximum=_MAX_PATH_LENGTH))
        object.__setattr__(self, "content_id", canonical_content_id(self.content_id))
        object.__setattr__(self, "size_bytes", _nonnegative(self.size_bytes, field_name="size_bytes"))
        status = getattr(self.status, "value", self.status)
        integrity = getattr(self.integrity, "value", self.integrity)
        retention = getattr(self.retention_mode, "value", self.retention_mode)
        if status not in {item.value for item in BlobStatus}:
            raise BlobIntegrityError("unsupported blob status")
        if integrity not in {item.value for item in BlobIntegrity}:
            raise BlobIntegrityError("unsupported blob integrity state")
        if retention not in {item.value for item in RetentionMode}:
            raise BlobIntegrityError("unsupported blob retention mode")
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "integrity", integrity)
        object.__setattr__(self, "retention_mode", retention)
        for field_name in ("source_occurrence_id", "capture_attempt_id"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _bounded_text(value, field_name=field_name, maximum=_MAX_ID_LENGTH))
        object.__setattr__(self, "created_at", _aware_utc(self.created_at, field_name="created_at"))
        object.__setattr__(self, "updated_at", _aware_utc(self.updated_at, field_name="updated_at"))
        if self.updated_at < self.created_at:
            raise BlobIntegrityError("updated_at cannot precede created_at")
        if self.verified_at is not None:
            object.__setattr__(self, "verified_at", _aware_utc(self.verified_at, field_name="verified_at"))
        for field_name in ("reference_count", "lease_count"):
            object.__setattr__(self, field_name, _nonnegative(getattr(self, field_name), field_name=field_name))
        if status == BlobStatus.COMMITTED.value:
            if integrity != BlobIntegrity.VERIFIED.value or self.verified_at is None:
                raise BlobIntegrityError("committed blobs require verified integrity and verification time")
            if retention == RetentionMode.IDENTITY_ONLY.value:
                raise BlobIntegrityError("identity-only retention cannot claim a committed blob")
            if self.source_occurrence_id is None and self.capture_attempt_id is None:
                raise BlobIntegrityError("committed blobs require capture provenance")
        if status == BlobStatus.CORRUPT.value and integrity != BlobIntegrity.CORRUPT.value:
            raise BlobIntegrityError("corrupt blobs require corrupt integrity")
        if status in {BlobStatus.MISSING.value, BlobStatus.DELETED.value} and integrity != BlobIntegrity.ABSENT.value:
            raise BlobIntegrityError("missing or deleted blobs require absent integrity")
        if self.schema_version != BLOB_SCHEMA_VERSION:
            raise BlobIntegrityError(f"unsupported blob schema version {self.schema_version!r}")
        expected_digest = document_digest(self._unsigned_dict())
        if self.record_digest:
            supplied = _sha256_digest(self.record_digest, field_name="record_digest")
            if supplied != expected_digest:
                raise BlobIntegrityError("record_digest does not match blob evidence")
        else:
            object.__setattr__(self, "record_digest", expected_digest)

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "blob_id": self.blob_id,
            "content_id": self.content_id,
            "provider": self.provider,
            "provider_key": self.provider_key,
            "status": self.status,
            "integrity": self.integrity,
            "size_bytes": self.size_bytes,
            "retention_mode": self.retention_mode,
            "source_occurrence_id": self.source_occurrence_id,
            "capture_attempt_id": self.capture_attempt_id,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "verified_at": self.verified_at.isoformat() if self.verified_at else None,
            "reference_count": self.reference_count,
            "lease_count": self.lease_count,
            "schema_version": self.schema_version,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest, "authority": "content_store"}

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "BlobRecord":
        if not isinstance(payload, dict):
            raise BlobIntegrityError("blob record must be an object")
        return cls(
            blob_id=payload["blob_id"],
            content_id=payload["content_id"],
            provider=payload["provider"],
            provider_key=payload["provider_key"],
            status=payload["status"],
            integrity=payload["integrity"],
            size_bytes=payload["size_bytes"],
            retention_mode=payload["retention_mode"],
            source_occurrence_id=payload.get("source_occurrence_id"),
            capture_attempt_id=payload.get("capture_attempt_id"),
            created_at=datetime.fromisoformat(payload["created_at"]),
            updated_at=datetime.fromisoformat(payload["updated_at"]),
            verified_at=datetime.fromisoformat(payload["verified_at"]) if payload.get("verified_at") else None,
            reference_count=payload.get("reference_count", 0),
            lease_count=payload.get("lease_count", 0),
            schema_version=payload.get("schema_version", BLOB_SCHEMA_VERSION),
            record_digest=payload.get("record_digest", ""),
        )


def _derivation_path(value: str, *, field_name: str) -> str:
    """Normalize a workspace/member-relative path without granting escape."""

    normalized = _bounded_text(value, field_name=field_name, maximum=_MAX_PATH_LENGTH).replace("\\", "/")
    if normalized.startswith("/") or ntpath.isabs(normalized) or ntpath.splitdrive(normalized)[0]:
        raise ValueError(f"{field_name} must be relative")
    normalized = posixpath.normpath(normalized)
    if normalized in {".", ".."} or normalized.startswith("../"):
        raise ValueError(f"{field_name} must remain within its owner")
    return normalized


@dataclass(frozen=True)
class DerivationRecord:
    """Immutable parent-to-child materialization lineage evidence."""

    derivation_id: str
    parent_content_id: str
    structural_report_id: str
    occurrence_id: str
    attempt_id: str
    phase_run_id: str
    job_id: str
    workspace_id: str
    size_bytes: int
    disposition: DerivationDisposition | str
    member_decision_id: str | None = None
    member_path: str | None = None
    output_relative_path: str | None = None
    child_content_id: str | None = None
    error_reason: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = DERIVATION_SCHEMA_VERSION
    record_digest: str = ""

    def __post_init__(self) -> None:
        for field_name in (
            "derivation_id",
            "structural_report_id",
            "occurrence_id",
            "attempt_id",
            "phase_run_id",
            "job_id",
            "workspace_id",
        ):
            object.__setattr__(self, field_name, _bounded_text(getattr(self, field_name), field_name=field_name, maximum=_MAX_ID_LENGTH))
        object.__setattr__(self, "parent_content_id", canonical_content_id(self.parent_content_id))
        object.__setattr__(self, "size_bytes", _nonnegative(self.size_bytes, field_name="size_bytes"))
        disposition = getattr(self.disposition, "value", self.disposition)
        if disposition not in {item.value for item in DerivationDisposition}:
            raise DerivationIntegrityError("unsupported derivation disposition")
        object.__setattr__(self, "disposition", disposition)
        if self.member_decision_id is not None:
            object.__setattr__(self, "member_decision_id", _bounded_text(self.member_decision_id, field_name="member_decision_id", maximum=_MAX_ID_LENGTH))
        for field_name in ("member_path", "output_relative_path"):
            value = getattr(self, field_name)
            if value is not None:
                try:
                    object.__setattr__(self, field_name, _derivation_path(value, field_name=field_name))
                except ValueError as exc:
                    raise DerivationIntegrityError(str(exc)) from exc
        if self.child_content_id is not None:
            object.__setattr__(self, "child_content_id", canonical_content_id(self.child_content_id))
        if self.error_reason is not None:
            object.__setattr__(self, "error_reason", _bounded_text(self.error_reason, field_name="error_reason", maximum=_MAX_REASON_LENGTH))
        if disposition == DerivationDisposition.VERIFIED.value:
            if (
                self.member_decision_id is None
                or self.member_path is None
                or self.output_relative_path is None
                or self.child_content_id is None
                or self.error_reason is not None
            ):
                raise DerivationIntegrityError("verified derivations require member, output, and child identity evidence")
        elif self.error_reason is None:
            raise DerivationIntegrityError("non-verified derivations require an error reason")
        object.__setattr__(self, "created_at", _aware_utc(self.created_at, field_name="created_at"))
        if self.schema_version != DERIVATION_SCHEMA_VERSION:
            raise DerivationIntegrityError(f"unsupported derivation schema version {self.schema_version!r}")
        expected_digest = document_digest(self._unsigned_dict())
        if self.record_digest:
            supplied = _sha256_digest(self.record_digest, field_name="record_digest")
            if supplied != expected_digest:
                raise DerivationIntegrityError("record_digest does not match derivation evidence")
        else:
            object.__setattr__(self, "record_digest", expected_digest)

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "derivation_id": self.derivation_id,
            "parent_content_id": self.parent_content_id,
            "structural_report_id": self.structural_report_id,
            "occurrence_id": self.occurrence_id,
            "attempt_id": self.attempt_id,
            "phase_run_id": self.phase_run_id,
            "job_id": self.job_id,
            "workspace_id": self.workspace_id,
            "size_bytes": self.size_bytes,
            "disposition": self.disposition,
            "member_decision_id": self.member_decision_id,
            "member_path": self.member_path,
            "output_relative_path": self.output_relative_path,
            "child_content_id": self.child_content_id,
            "error_reason": self.error_reason,
            "created_at": self.created_at.isoformat(),
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "DerivationRecord":
        if not isinstance(payload, dict):
            raise DerivationIntegrityError("derivation record must be an object")
        return cls(
            derivation_id=payload["derivation_id"],
            parent_content_id=payload["parent_content_id"],
            structural_report_id=payload["structural_report_id"],
            occurrence_id=payload["occurrence_id"],
            attempt_id=payload["attempt_id"],
            phase_run_id=payload["phase_run_id"],
            job_id=payload["job_id"],
            workspace_id=payload["workspace_id"],
            size_bytes=payload["size_bytes"],
            disposition=payload["disposition"],
            member_decision_id=payload.get("member_decision_id"),
            member_path=payload.get("member_path"),
            output_relative_path=payload.get("output_relative_path"),
            child_content_id=payload.get("child_content_id"),
            error_reason=payload.get("error_reason"),
            created_at=datetime.fromisoformat(payload["created_at"]),
            schema_version=payload.get("schema_version", DERIVATION_SCHEMA_VERSION),
            record_digest=payload.get("record_digest", ""),
        )

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}


def _structural_manifest_digest(decisions: tuple[MemberDecision, ...]) -> str:
    """Digest a member stream without imposing the contract-document limit."""

    digest = hashlib.sha256()
    digest.update(b"atlas-structural-member-manifest/v1\0")
    for decision in decisions:
        encoded = json.dumps(
            decision.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.hexdigest()


@dataclass(frozen=True)
class StructuralReport(_InspectionStructuralReport):
    """Immutable exact-byte structural evidence owned by the core.

    ``atlas.safety.archive_safety`` produces an in-memory inspection result.
    This durable record extends that result with the content, inspector, and
    policy bindings that make it safe to reuse across phase boundaries.  A
    report may be returned without members loaded by the repository; the
    member manifest digest and ``member_count`` remain authoritative and the
    bounded member-page API is used for traversal.
    """

    parent_content_id: str | None = None
    inspector_name: str = "atlas.archive_safety"
    inspector_version: str = "1.0"
    operation_version: str = "structural-discovery.v1"
    config_digest: str | None = None
    policy_digest: str | None = None
    member_manifest_digest: str = ""
    confidence: str = "unknown"
    acceptance_decision: StructuralAcceptance | str = StructuralAcceptance.UNKNOWN
    cacheable: bool = False
    deterministic: bool = True
    capability_version: str = "1.0"
    reuse_key: str = ""
    supersedes_report_id: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    record_digest: str = ""
    member_count_total: int | None = None
    members_loaded: bool = True

    def __post_init__(self) -> None:
        super().__post_init__()
        legacy = self.parent_content_id is None and self.config_digest is None and self.policy_digest is None
        if len(self.warnings) > MAX_STRUCTURAL_WARNINGS or sum(len(item) for item in self.warnings) > 32 * 1024:
            raise StructuralReportIntegrityError("structural warnings exceed the bounded report limit")
        if self.parent_content_id is not None:
            try:
                object.__setattr__(self, "parent_content_id", canonical_content_id(self.parent_content_id))
            except ValueError as exc:
                raise StructuralReportIntegrityError(str(exc)) from exc
        for field_name in ("inspector_name", "inspector_version", "operation_version"):
            try:
                object.__setattr__(self, field_name, _bounded_text(getattr(self, field_name), field_name=field_name, maximum=128))
            except ValueError as exc:
                raise StructuralReportIntegrityError(str(exc)) from exc
        for field_name in ("config_digest", "policy_digest"):
            value = getattr(self, field_name)
            if value is not None:
                try:
                    object.__setattr__(self, field_name, _sha256_digest(value, field_name=field_name))
                except ValueError as exc:
                    raise StructuralReportIntegrityError(str(exc)) from exc
        if not isinstance(self.members_loaded, bool):
            raise StructuralReportIntegrityError("members_loaded must be boolean")
        if self.member_count_total is None:
            object.__setattr__(self, "member_count_total", len(self.decisions))
        else:
            try:
                object.__setattr__(self, "member_count_total", _nonnegative(self.member_count_total, field_name="member_count_total"))
            except ValueError as exc:
                raise StructuralReportIntegrityError(str(exc)) from exc
        if self.members_loaded and self.member_count_total != len(self.decisions):
            raise StructuralReportIntegrityError("loaded member count does not match the manifest")
        if not self.members_loaded and self.decisions:
            raise StructuralReportIntegrityError("unloaded reports cannot carry a partial member list")
        manifest_digest = _structural_manifest_digest(self.decisions)
        if self.member_manifest_digest:
            try:
                supplied_manifest = _sha256_digest(self.member_manifest_digest, field_name="member_manifest_digest")
            except ValueError as exc:
                raise StructuralReportIntegrityError(str(exc)) from exc
            if self.members_loaded and supplied_manifest != manifest_digest:
                raise StructuralReportIntegrityError("member_manifest_digest does not match member evidence")
            object.__setattr__(self, "member_manifest_digest", supplied_manifest)
        elif self.members_loaded:
            object.__setattr__(self, "member_manifest_digest", manifest_digest)
        else:
            raise StructuralReportIntegrityError("unloaded reports require a member_manifest_digest")

        acceptance = getattr(self.acceptance_decision, "value", self.acceptance_decision)
        if acceptance not in {item.value for item in StructuralAcceptance}:
            raise StructuralReportIntegrityError("unsupported structural acceptance decision")
        object.__setattr__(self, "acceptance_decision", acceptance)
        if self.confidence not in {"high", "medium", "low", "unknown"}:
            raise StructuralReportIntegrityError("unsupported structural confidence")
        if not isinstance(self.cacheable, bool):
            raise StructuralReportIntegrityError("cacheable must be boolean")
        if not isinstance(self.deterministic, bool):
            raise StructuralReportIntegrityError("deterministic must be boolean")
        try:
            object.__setattr__(self, "capability_version", _bounded_text(self.capability_version, field_name="capability_version", maximum=128))
        except ValueError as exc:
            raise StructuralReportIntegrityError(str(exc)) from exc
        object.__setattr__(self, "created_at", _aware_utc(self.created_at, field_name="created_at"))
        if self.supersedes_report_id is not None:
            object.__setattr__(self, "supersedes_report_id", _bounded_text(self.supersedes_report_id, field_name="supersedes_report_id", maximum=128))

        if not legacy:
            if self.parent_content_id is None or self.config_digest is None or self.policy_digest is None:
                raise StructuralReportIntegrityError("durable reports require content, configuration, and policy bindings")
            expected_acceptance = (
                StructuralAcceptance.ACCEPTED.value
                if self.safe and self.complete and not self.unknown and not self.partial
                else StructuralAcceptance.UNKNOWN.value
                if self.unknown or self.partial or not self.complete
                else StructuralAcceptance.REJECTED.value
            )
            if acceptance != expected_acceptance:
                raise StructuralReportIntegrityError("acceptance decision contradicts structural outcome")
            expected_cacheable = self.complete and not self.unknown and not self.partial and self.deterministic
            if self.cacheable != expected_cacheable:
                raise StructuralReportIntegrityError("cacheable state contradicts structural completeness")
            if self.safe and acceptance != StructuralAcceptance.ACCEPTED.value:
                raise StructuralReportIntegrityError("safe structural evidence must be accepted")

            expected_reuse = document_digest(self._reuse_payload())
            if self.reuse_key:
                try:
                    supplied_reuse = _sha256_digest(self.reuse_key, field_name="reuse_key")
                except ValueError as exc:
                    raise StructuralReportIntegrityError(str(exc)) from exc
                if supplied_reuse != expected_reuse:
                    raise StructuralReportIntegrityError("reuse_key does not match report bindings")
            else:
                object.__setattr__(self, "reuse_key", expected_reuse)
            expected_report = document_digest(self._identity_payload())
            if self.report_id != expected_report:
                raise StructuralReportIntegrityError("report_id does not match immutable report evidence")
            expected_record = document_digest(self._record_payload())
            if self.record_digest:
                try:
                    supplied_record = _sha256_digest(self.record_digest, field_name="record_digest")
                except ValueError as exc:
                    raise StructuralReportIntegrityError(str(exc)) from exc
                if supplied_record != expected_record:
                    raise StructuralReportIntegrityError("record_digest does not match structural report evidence")
            else:
                object.__setattr__(self, "record_digest", expected_record)

    @property
    def member_count(self) -> int:
        """Return the authoritative total, even when members are paged."""

        return int(self.member_count_total or 0)

    def _member_payload(self) -> list[dict[str, Any]]:
        return [item.to_dict() for item in self.decisions]

    def _reuse_payload(self) -> dict[str, Any]:
        return {
            "parent_content_id": self.parent_content_id,
            "inspector_name": self.inspector_name,
            "inspector_version": self.inspector_version,
            "operation_version": self.operation_version,
            "config_digest": self.config_digest,
            "policy_digest": self.policy_digest,
            "schema_version": self.schema_version,
            "member_manifest_digest": self.member_manifest_digest,
            "member_count": self.member_count,
            "safe": self.safe,
            "complete": self.complete,
            "unknown": self.unknown,
            "partial": self.partial,
            "acceptance_decision": self.acceptance_decision,
            "deterministic": self.deterministic,
            "capability_version": self.capability_version,
        }

    def _identity_payload(self) -> dict[str, Any]:
        return {**self._reuse_payload(), "root_name": self.root_name, "budget": self.budget.to_dict(), "warnings": list(self.warnings), "error": self.error}

    def _record_payload(self) -> dict[str, Any]:
        return {
            **self._identity_payload(),
            "created_at": self.created_at.isoformat(),
            "supersedes_report_id": self.supersedes_report_id,
            "reuse_key": self.reuse_key,
        }

    @classmethod
    def build(
        cls,
        *,
        parent_content_id: str,
        root_name: str,
        safe: bool,
        complete: bool,
        unknown: bool,
        partial: bool,
        decisions: tuple[MemberDecision, ...],
        budget: BudgetSnapshot,
        inspector_name: str,
        inspector_version: str,
        operation_version: str,
        config_digest: str,
        policy_digest: str,
        deterministic: bool = True,
        capability_version: str = "1.0",
        warnings: tuple[str, ...] = (),
        error: str | None = None,
        supersedes_report_id: str | None = None,
        created_at: datetime | None = None,
    ) -> "StructuralReport":
        acceptance = (
            StructuralAcceptance.ACCEPTED
            if safe and complete and not unknown and not partial
            else StructuralAcceptance.UNKNOWN
            if unknown or partial or not complete
            else StructuralAcceptance.REJECTED
        )
        confidence = "high" if complete and not unknown and not partial else "low" if partial else "unknown"
        member_manifest_digest = _structural_manifest_digest(tuple(decisions))
        reuse_payload = {
            "parent_content_id": parent_content_id,
            "inspector_name": inspector_name,
            "inspector_version": inspector_version,
            "operation_version": operation_version,
            "config_digest": config_digest,
            "policy_digest": policy_digest,
            "schema_version": STRUCTURAL_REPORT_SCHEMA_VERSION,
            "member_manifest_digest": member_manifest_digest,
            "member_count": len(decisions),
            "safe": safe,
            "complete": complete,
            "unknown": unknown,
            "partial": partial,
            "acceptance_decision": acceptance.value,
            "deterministic": deterministic,
            "capability_version": capability_version,
        }
        reuse_key = document_digest(reuse_payload)
        identity_payload = {
            **reuse_payload,
            "root_name": root_name,
            "budget": budget.to_dict(),
            "warnings": list(warnings),
            "error": error,
        }
        return cls(
            report_id=document_digest(identity_payload),
            root_name=root_name,
            safe=safe,
            complete=complete,
            unknown=unknown,
            partial=partial,
            decisions=tuple(decisions),
            budget=budget,
            warnings=warnings,
            error=error,
            schema_version=STRUCTURAL_REPORT_SCHEMA_VERSION,
            parent_content_id=parent_content_id,
            inspector_name=inspector_name,
            inspector_version=inspector_version,
            operation_version=operation_version,
            config_digest=config_digest,
            policy_digest=policy_digest,
            member_manifest_digest=member_manifest_digest,
            confidence=confidence,
            acceptance_decision=acceptance,
            cacheable=complete and not unknown and not partial and deterministic,
            deterministic=deterministic,
            capability_version=capability_version,
            reuse_key=reuse_key,
            supersedes_report_id=supersedes_report_id,
            created_at=created_at or datetime.now(UTC),
        )

    @classmethod
    def from_inspection(
        cls,
        inspection: _InspectionStructuralReport,
        *,
        parent_content_id: str,
        inspector_name: str = "atlas.archive_safety",
        inspector_version: str = "1.0",
        operation_version: str = "structural-discovery.v1",
        config_digest: str,
        policy_digest: str,
        deterministic: bool = True,
        capability_version: str = "1.0",
        supersedes_report_id: str | None = None,
    ) -> "StructuralReport":
        if not isinstance(inspection, _InspectionStructuralReport):
            raise StructuralReportIntegrityError("inspection must be a structural inspection result")
        return cls.build(
            parent_content_id=parent_content_id,
            root_name=inspection.root_name,
            safe=inspection.safe,
            complete=inspection.complete,
            unknown=inspection.unknown,
            partial=inspection.partial,
            decisions=inspection.decisions,
            budget=inspection.budget,
            inspector_name=inspector_name,
            inspector_version=inspector_version,
            operation_version=operation_version,
            config_digest=config_digest,
            policy_digest=policy_digest,
            deterministic=deterministic,
            capability_version=capability_version,
            warnings=inspection.warnings,
            error=inspection.error,
            supersedes_report_id=supersedes_report_id,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_id": self.report_id,
            "parent_content_id": self.parent_content_id,
            "root_name": self.root_name,
            "safe": self.safe,
            "complete": self.complete,
            "unknown": self.unknown,
            "partial": self.partial,
            "member_count": self.member_count,
            "nested_archive_count": self.nested_archive_count,
            "decisions": self._member_payload() if self.members_loaded else [],
            "members_loaded": self.members_loaded,
            "budget": self.budget.to_dict(),
            "warnings": list(self.warnings),
            "error": self.error,
            "schema_version": self.schema_version,
            "inspector_name": self.inspector_name,
            "inspector_version": self.inspector_version,
            "operation_version": self.operation_version,
            "config_digest": self.config_digest,
            "policy_digest": self.policy_digest,
            "member_manifest_digest": self.member_manifest_digest,
            "confidence": self.confidence,
            "acceptance_decision": self.acceptance_decision,
            "cacheable": self.cacheable,
            "deterministic": self.deterministic,
            "capability_version": self.capability_version,
            "reuse_key": self.reuse_key,
            "supersedes_report_id": self.supersedes_report_id,
            "created_at": self.created_at.isoformat(),
            "record_digest": self.record_digest,
            "authority": "structural_inspection_core",
        }

    def to_telemetry_dict(self, *, redact_member_names: bool = True) -> dict[str, Any]:
        payload = self.to_dict()
        if redact_member_names and payload["decisions"]:
            payload["decisions"] = [
                {**item, "raw_name": "<REDACTED>", "canonical_name": "<REDACTED>" if item["canonical_name"] else None}
                for item in payload["decisions"]
            ]
        return payload

    def header(self) -> "StructuralReport":
        """Return a bounded report projection without loading member rows."""

        if not self.members_loaded:
            return self
        return StructuralReport(
            report_id=self.report_id,
            parent_content_id=self.parent_content_id,
            root_name=self.root_name,
            safe=self.safe,
            complete=self.complete,
            unknown=self.unknown,
            partial=self.partial,
            decisions=(),
            budget=self.budget,
            warnings=self.warnings,
            error=self.error,
            schema_version=self.schema_version,
            inspector_name=self.inspector_name,
            inspector_version=self.inspector_version,
            operation_version=self.operation_version,
            config_digest=self.config_digest,
            policy_digest=self.policy_digest,
            member_manifest_digest=self.member_manifest_digest,
            confidence=self.confidence,
            acceptance_decision=self.acceptance_decision,
            cacheable=self.cacheable,
            deterministic=self.deterministic,
            capability_version=self.capability_version,
            reuse_key=self.reuse_key,
            supersedes_report_id=self.supersedes_report_id,
            created_at=self.created_at,
            record_digest=self.record_digest,
            member_count_total=self.member_count,
            members_loaded=False,
        )

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "StructuralReport":
        if not isinstance(payload, dict):
            raise StructuralReportIntegrityError("structural report must be an object")
        decisions = tuple(MemberDecision.from_dict(item) for item in payload.get("decisions", ()))
        budget = BudgetSnapshot.from_dict(payload["budget"])
        if "parent_content_id" not in payload:
            # Compatibility for pre-durable in-memory phase records.  Such a
            # record is never accepted by the structures repository.
            return cls(
                report_id=payload["report_id"],
                root_name=payload["root_name"],
                safe=payload["safe"],
                complete=payload["complete"],
                unknown=payload["unknown"],
                partial=payload["partial"],
                decisions=decisions,
                budget=budget,
                warnings=tuple(payload.get("warnings", ())),
                error=payload.get("error"),
                schema_version=payload.get("schema_version", STRUCTURAL_REPORT_SCHEMA_VERSION),
            )
        return cls(
            report_id=payload["report_id"],
            parent_content_id=payload.get("parent_content_id"),
            root_name=payload["root_name"],
            safe=payload["safe"],
            complete=payload["complete"],
            unknown=payload["unknown"],
            partial=payload["partial"],
            decisions=decisions,
            budget=budget,
            warnings=tuple(payload.get("warnings", ())),
            error=payload.get("error"),
            schema_version=payload.get("schema_version", STRUCTURAL_REPORT_SCHEMA_VERSION),
            inspector_name=payload.get("inspector_name", "atlas.archive_safety"),
            inspector_version=payload.get("inspector_version", "1.0"),
            operation_version=payload.get("operation_version", "structural-discovery.v1"),
            config_digest=payload.get("config_digest"),
            policy_digest=payload.get("policy_digest"),
            member_manifest_digest=payload.get("member_manifest_digest", ""),
            confidence=payload.get("confidence", "unknown"),
            acceptance_decision=payload.get("acceptance_decision", StructuralAcceptance.UNKNOWN.value),
            cacheable=payload.get("cacheable", False),
            deterministic=payload.get("deterministic", True),
            capability_version=payload.get("capability_version", "1.0"),
            reuse_key=payload.get("reuse_key", ""),
            supersedes_report_id=payload.get("supersedes_report_id"),
            created_at=datetime.fromisoformat(payload.get("created_at", datetime.now(UTC).isoformat())),
            record_digest=payload.get("record_digest", ""),
            member_count_total=payload.get("member_count"),
            members_loaded=payload.get("members_loaded", True),
        )


@dataclass(frozen=True)
class StructuralMemberPage:
    """Bounded page of normalized member decisions."""

    members: tuple[MemberDecision, ...]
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
        if len(self.members) > self.limit or self.total < len(self.members):
            raise ValueError("member page exceeds its declared bounds")
        if any(not isinstance(member, MemberDecision) for member in self.members):
            raise ValueError("members must contain MemberDecision records")

    @property
    def next_offset(self) -> int | None:
        candidate = self.offset + len(self.members)
        return candidate if candidate < self.total else None


def _bounded_json_object(value: object, *, field_name: str) -> dict[str, Any]:
    normalized = json_safe(value, path=field_name)
    if not isinstance(normalized, dict):
        raise ExtractionIntegrityError(f"{field_name} must be a JSON object")
    encoded = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(encoded) > 64 * 1024:
        raise ExtractionIntegrityError(f"{field_name} exceeds the bounded JSON limit")
    return normalized


@dataclass(frozen=True)
class ExtractionOutput:
    """One immutable output-manifest row for an extraction attempt."""

    output_id: str
    extraction_id: str
    ordinal: int
    output_relative_path: str
    size_bytes: int
    sha256: str | None
    member_decision_id: str | None = None
    member_path: str | None = None
    child_content_id: str | None = None
    derivation_id: str | None = None
    status: str = "verified"
    error_reason: str | None = None

    def __post_init__(self) -> None:
        for field_name in ("output_id", "extraction_id"):
            object.__setattr__(self, field_name, _bounded_text(getattr(self, field_name), field_name=field_name, maximum=256))
        object.__setattr__(self, "ordinal", _nonnegative(self.ordinal, field_name="ordinal"))
        try:
            object.__setattr__(self, "output_relative_path", _derivation_path(self.output_relative_path, field_name="output_relative_path"))
        except ValueError as exc:
            raise ExtractionIntegrityError(str(exc)) from exc
        object.__setattr__(self, "size_bytes", _nonnegative(self.size_bytes, field_name="size_bytes"))
        if self.sha256 is not None:
            try:
                object.__setattr__(self, "sha256", _sha256_digest(self.sha256, field_name="sha256"))
            except ValueError as exc:
                raise ExtractionIntegrityError(str(exc)) from exc
        for field_name in ("member_decision_id", "derivation_id"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _bounded_text(value, field_name=field_name, maximum=256))
        if self.member_path is not None:
            try:
                object.__setattr__(self, "member_path", _derivation_path(self.member_path, field_name="member_path"))
            except ValueError as exc:
                raise ExtractionIntegrityError(str(exc)) from exc
        if self.child_content_id is not None:
            try:
                object.__setattr__(self, "child_content_id", canonical_content_id(self.child_content_id))
            except ValueError as exc:
                raise ExtractionIntegrityError(str(exc)) from exc
        if self.status not in {"verified", "partial", "cancelled", "blocked", "failed"}:
            raise ExtractionIntegrityError("unsupported extraction output status")
        if self.status == "verified":
            if self.sha256 is None or self.child_content_id != f"sha256:{self.sha256}" or self.derivation_id is None or self.error_reason is not None:
                raise ExtractionIntegrityError("verified outputs require child identity, hash, derivation, and no error")
        elif self.error_reason is None or self.derivation_id is None:
            raise ExtractionIntegrityError("non-verified outputs require a derivation and error reason")
        if self.error_reason is not None:
            object.__setattr__(self, "error_reason", _bounded_text(self.error_reason, field_name="error_reason", maximum=512))

    def to_dict(self) -> dict[str, Any]:
        return {
            "output_id": self.output_id,
            "extraction_id": self.extraction_id,
            "ordinal": self.ordinal,
            "output_relative_path": self.output_relative_path,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "member_decision_id": self.member_decision_id,
            "member_path": self.member_path,
            "child_content_id": self.child_content_id,
            "derivation_id": self.derivation_id,
            "status": self.status,
            "error_reason": self.error_reason,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ExtractionOutput":
        if not isinstance(payload, dict):
            raise ExtractionIntegrityError("extraction output must be an object")
        try:
            return cls(**{key: payload[key] for key in cls.__dataclass_fields__ if key in payload})
        except (KeyError, TypeError, ValueError) as exc:
            raise ExtractionIntegrityError("extraction output is malformed") from exc


@dataclass(frozen=True)
class ExtractionOutputPage:
    """Bounded, deterministic page of extraction output-manifest rows."""

    outputs: tuple[ExtractionOutput, ...]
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
        if len(self.outputs) > self.limit or self.total < len(self.outputs):
            raise ValueError("output page exceeds its declared bounds")
        if any(not isinstance(output, ExtractionOutput) for output in self.outputs):
            raise ValueError("outputs must contain ExtractionOutput records")

    @property
    def next_offset(self) -> int | None:
        candidate = self.offset + len(self.outputs)
        return candidate if candidate < self.total else None


def extraction_output_manifest_digest(outputs: tuple[ExtractionOutput, ...] | list[ExtractionOutput]) -> str:
    """Digest normalized extraction outputs without loading a JSON document."""

    digest = hashlib.sha256()
    digest.update(b"atlas-extraction-output-manifest/v1\0")
    for output in outputs:
        encoded = json.dumps(
            output.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.hexdigest()


@dataclass(frozen=True)
class ExtractionRecord:
    """Immutable attempt-level extraction outcome and output manifest binding."""

    extraction_id: str
    structural_report_id: str | None
    plan_digest: str
    parent_content_id: str | None
    occurrence_id: str | None
    attempt_id: str
    phase_run_id: str
    job_id: str
    workspace_id: str | None
    status: ExtractionStatus | str
    cleanup_status: ExtractionCleanupStatus | str
    planned_members: int
    members_seen: int
    files_written: int
    bytes_written: int
    output_count: int
    output_manifest_digest: str
    budget_start: dict[str, Any]
    budget_end: dict[str, Any]
    error_code: str | None = None
    error: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    completed_at: datetime | None = None
    schema_version: str = EXTRACTION_SCHEMA_VERSION
    record_digest: str = ""

    def __post_init__(self) -> None:
        for field_name in ("extraction_id", "attempt_id", "phase_run_id", "job_id"):
            object.__setattr__(self, field_name, _bounded_text(getattr(self, field_name), field_name=field_name, maximum=256))
        for field_name in ("structural_report_id", "occurrence_id", "workspace_id"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _bounded_text(value, field_name=field_name, maximum=256))
        object.__setattr__(self, "plan_digest", _sha256_digest(self.plan_digest, field_name="plan_digest"))
        if self.parent_content_id is not None:
            object.__setattr__(self, "parent_content_id", canonical_content_id(self.parent_content_id))
        normalized_status = getattr(self.status, "value", self.status)
        normalized_cleanup = getattr(self.cleanup_status, "value", self.cleanup_status)
        if normalized_status not in {item.value for item in ExtractionStatus}:
            raise ExtractionIntegrityError("unsupported extraction status")
        if normalized_cleanup not in {item.value for item in ExtractionCleanupStatus}:
            raise ExtractionIntegrityError("unsupported extraction cleanup status")
        object.__setattr__(self, "status", normalized_status)
        object.__setattr__(self, "cleanup_status", normalized_cleanup)
        for field_name in ("planned_members", "members_seen", "files_written", "bytes_written", "output_count"):
            try:
                object.__setattr__(self, field_name, _nonnegative(getattr(self, field_name), field_name=field_name))
            except ValueError as exc:
                raise ExtractionIntegrityError(str(exc)) from exc
        if self.files_written > self.output_count:
            raise ExtractionIntegrityError("files_written cannot exceed output_count")
        object.__setattr__(self, "output_manifest_digest", _sha256_digest(self.output_manifest_digest, field_name="output_manifest_digest"))
        object.__setattr__(self, "budget_start", _bounded_json_object(self.budget_start, field_name="budget_start"))
        object.__setattr__(self, "budget_end", _bounded_json_object(self.budget_end, field_name="budget_end"))
        for field_name in ("error_code", "error"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _bounded_text(value, field_name=field_name, maximum=512))
        object.__setattr__(self, "created_at", _aware_utc(self.created_at, field_name="created_at"))
        if self.completed_at is not None:
            completed = _aware_utc(self.completed_at, field_name="completed_at")
            if completed < self.created_at:
                raise ExtractionIntegrityError("completed_at cannot precede created_at")
            object.__setattr__(self, "completed_at", completed)
        if self.schema_version != EXTRACTION_SCHEMA_VERSION:
            raise ExtractionIntegrityError(f"unsupported extraction schema version {self.schema_version!r}")
        if normalized_status == ExtractionStatus.COMPLETE.value:
            if (
                self.error is not None
                or self.error_code is not None
                or self.completed_at is None
                or normalized_cleanup not in {ExtractionCleanupStatus.COMPLETE.value, ExtractionCleanupStatus.NOT_REQUIRED.value}
                or self.structural_report_id is None
                or self.parent_content_id is None
                or self.workspace_id is None
            ):
                raise ExtractionIntegrityError("complete extraction records require terminal cleanup and no error")
        elif normalized_status in {ExtractionStatus.PARTIAL.value, ExtractionStatus.CANCELLED.value, ExtractionStatus.BLOCKED.value, ExtractionStatus.FAILED.value} and self.error is None:
            raise ExtractionIntegrityError("non-success extraction records require an error")
        expected_digest = document_digest(self._unsigned_dict())
        if self.record_digest:
            supplied = _sha256_digest(self.record_digest, field_name="record_digest")
            if supplied != expected_digest:
                raise ExtractionIntegrityError("record_digest does not match extraction evidence")
        else:
            object.__setattr__(self, "record_digest", expected_digest)

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "extraction_id": self.extraction_id,
            "structural_report_id": self.structural_report_id,
            "plan_digest": self.plan_digest,
            "parent_content_id": self.parent_content_id,
            "occurrence_id": self.occurrence_id,
            "attempt_id": self.attempt_id,
            "phase_run_id": self.phase_run_id,
            "job_id": self.job_id,
            "workspace_id": self.workspace_id,
            "status": self.status,
            "cleanup_status": self.cleanup_status,
            "planned_members": self.planned_members,
            "members_seen": self.members_seen,
            "files_written": self.files_written,
            "bytes_written": self.bytes_written,
            "output_count": self.output_count,
            "output_manifest_digest": self.output_manifest_digest,
            "budget_start": self.budget_start,
            "budget_end": self.budget_end,
            "error_code": self.error_code,
            "error": self.error,
            "created_at": self.created_at.isoformat(),
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
            "schema_version": self.schema_version,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ExtractionRecord":
        if not isinstance(payload, dict):
            raise ExtractionIntegrityError("extraction record must be an object")
        try:
            values = dict(payload)
            values["created_at"] = datetime.fromisoformat(values["created_at"])
            if values.get("completed_at") is not None:
                values["completed_at"] = datetime.fromisoformat(values["completed_at"])
            return cls(**values)
        except (KeyError, TypeError, ValueError) as exc:
            raise ExtractionIntegrityError("extraction record is malformed") from exc


def artifact_schema_document() -> dict[str, Any]:
    """Return a bounded JSON-ready schema/authority publication."""

    return {
        "schema_version": ARTIFACT_SCHEMA_VERSION,
        "authority": "intake_service",
        "records": {
            "source_root": {
                "purpose": "registered source authority",
                "provider_types": [SourceProvider.LOCAL_FILESYSTEM.value],
                "content_identity_fields": [],
            },
            "intake_generation": {
                "purpose": "one immutable observation generation",
                "states": [item.value for item in IntakeGenerationState],
                "content_identity_fields": [],
            },
            "artifact_occurrence": {
                "purpose": "one source-relative observed location",
                "entry_types": [item.value for item in ArtifactEntryType],
                "content_identity_fields": [],
            },
            "content_identity": {
                "purpose": "canonical byte identity, not blob retention",
                "canonical_algorithms": ["sha256"],
                "content_identity_fields": ["algorithm", "digest", "size_bytes", "integrity_status"],
                "retention_fields": ["blob_retained", "replayable"],
            },
            "occurrence_content_link": {
                "purpose": "one immutable occurrence read-attempt evidence record",
                "content_identity_fields": ["content_id"],
                "read_evidence_fields": ["read_started_at", "read_completed_at", "mutation_result", "capture_status"],
            },
            "blob_record": {
                "purpose": "provider-managed retained bytes, never identity existence",
                "content_identity_fields": ["content_id"],
                "provider_fields": ["provider", "provider_key", "status", "integrity", "size_bytes"],
                "retention_fields": ["retention_mode", "reference_count", "lease_count"],
                "provenance_fields": ["source_occurrence_id", "capture_attempt_id", "verified_at"],
            },
            "derivation_record": {
                "purpose": "immutable parent-content to verified child materialization lineage",
                "content_identity_fields": ["parent_content_id", "child_content_id"],
                "execution_fields": ["structural_report_id", "member_decision_id", "attempt_id", "workspace_id", "disposition"],
            },
            "structural_report": {
                "purpose": "immutable exact-byte structural inspection evidence",
                "content_identity_fields": ["parent_content_id", "member_manifest_digest"],
                "binding_fields": ["inspector_name", "inspector_version", "operation_version", "config_digest", "policy_digest"],
                "acceptance_fields": ["safe", "complete", "unknown", "partial", "acceptance_decision", "cacheable"],
            },
            "extraction_record": {
                "purpose": "immutable attempt-level materialization outcome and output manifest binding",
                "content_identity_fields": ["parent_content_id", "output_manifest_digest"],
                "execution_fields": ["structural_report_id", "plan_digest", "attempt_id", "workspace_id", "status", "cleanup_status"],
            },
        },
        "relationships": {
            "occurrence_generation": "many-to-one required",
            "occurrence_source_root": "many-to-one required and must match generation source_root_id",
            "generation_supersession": "explicit optional self-reference; history is retained",
            "occurrence_content": "many occurrences may link to one content identity; each occurrence/read attempt has at most one link",
            "content_derivation": "one materialization attempt records one retained edge per approved member; verified edges require a child content identity",
        },
    }


__all__ = [
    "ARTIFACT_SCHEMA_VERSION",
    "BLOB_SCHEMA_VERSION",
    "CONTENT_SCHEMA_VERSION",
    "DERIVATION_SCHEMA_VERSION",
    "EXTRACTION_SCHEMA_VERSION",
    "MAX_STRUCTURAL_WARNINGS",
    "STRUCTURAL_REPORT_SCHEMA_VERSION",
    "ArtifactEntryType",
    "ArtifactOccurrence",
    "BlobIntegrity",
    "BlobIntegrityError",
    "BlobRecord",
    "BlobStatus",
    "ContentCaptureStatus",
    "ContentIntegrityStatus",
    "ContentIdentity",
    "ContentIntegrityError",
    "ContentMutationResult",
    "DerivationDisposition",
    "DerivationIntegrityError",
    "DerivationRecord",
    "StructuralAcceptance",
    "StructuralMemberPage",
    "StructuralReport",
    "StructuralReportIntegrityError",
    "ExtractionCleanupStatus",
    "ExtractionIntegrityError",
    "ExtractionOutput",
    "ExtractionOutputPage",
    "extraction_output_manifest_digest",
    "ExtractionRecord",
    "ExtractionStatus",
    "IntakeGeneration",
    "IntakeGenerationState",
    "LinkStatus",
    "ObservationDecision",
    "SourceAccessPolicy",
    "SourceProvider",
    "SourceRoot",
    "RetentionMode",
    "artifact_schema_document",
    "canonical_content_id",
    "OccurrenceContentLink",
    "OccurrenceContentLinkPage",
    "normalize_local_locator",
    "normalize_relative_path",
]
