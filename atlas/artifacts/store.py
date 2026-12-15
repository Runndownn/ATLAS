"""Provider-neutral managed-byte contracts.

``ContentIdentity`` remains the byte-observation authority.  This module
describes the optional provider that retains bytes after that observation; it
does not provide an identity-existence shortcut and it does not make a blob
replayable until the provider returns a verified observation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any, BinaryIO, Protocol

from atlas.artifacts.models import (
    BlobIntegrity,
    BlobRecord,
    BlobStatus,
    ContentIdentity,
    RetentionMode,
    canonical_content_id,
)
from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    document_digest,
    nonnegative_integer,
    positive_integer,
    sha256_digest,
)


CONTENT_STORE_SCHEMA_VERSION = "1.0"


class ContentStoreError(RuntimeError):
    """Base error for provider operations and contract violations."""


class BlobUnavailableError(ContentStoreError):
    """A verified managed-byte open was requested but is not available."""


class BlobCommitError(ContentStoreError):
    """A staged write could not be verified and committed safely."""


class QuotaError(ContentStoreError):
    """A durable quota policy or reservation cannot be honored safely."""


class QuotaExceededError(QuotaError):
    """A bounded quota rejected a new managed-byte reservation."""


class BlobObservationKind(str, Enum):
    """Explicit provider observation classes exposed by ``stat``/``verify``."""

    ABSENT = BlobIntegrity.ABSENT.value
    CORRUPT = BlobIntegrity.CORRUPT.value
    UNKNOWN = BlobIntegrity.UNKNOWN.value
    VERIFIED = BlobIntegrity.VERIFIED.value


class ReconciliationAction(str, Enum):
    """Safe next actions a later reconciler may select from an observation."""

    NONE = "none"
    VERIFY = "verify"
    QUARANTINE = "quarantine"
    MARK_MISSING = "mark_missing"
    MARK_CORRUPT = "mark_corrupt"
    IMPORT_RECORD = "import_record"
    PRESERVE = "preserve"
    RETRY = "retry"


class QuotaScope(str, Enum):
    """Independent capacity scopes checked before a managed-byte write."""

    PROVIDER = "provider"
    JOB = "job"
    GLOBAL = "global"


class QuotaReservationState(str, Enum):
    """Durable reservation lifecycle states."""

    RESERVED = "reserved"
    COMMITTED = "committed"
    RELEASED = "released"
    EXPIRED = "expired"
    DEDUPLICATED = "deduplicated"


@dataclass(frozen=True)
class QuotaLimit:
    """One bounded quota authority, identified without exposing filesystem paths."""

    scope: QuotaScope | str
    scope_id: str
    limit_bytes: int

    def __post_init__(self) -> None:
        scope = getattr(self.scope, "value", self.scope)
        if scope not in {item.value for item in QuotaScope}:
            raise ValueError("unsupported quota scope")
        object.__setattr__(self, "scope", scope)
        object.__setattr__(self, "scope_id", bounded_text(self.scope_id, field_name="scope_id", maximum=256))
        object.__setattr__(self, "limit_bytes", positive_integer(self.limit_bytes, field_name="limit_bytes"))

    def to_dict(self) -> dict[str, object]:
        return {"scope": self.scope, "scope_id": self.scope_id, "limit_bytes": self.limit_bytes}


@dataclass(frozen=True)
class QuotaDecision:
    """Atomic capacity decision returned before a provider write."""

    allowed: bool
    reason: str
    requested_bytes: int
    reservation_id: str | None = None
    deduplicated: bool = False
    available_by_scope: tuple[tuple[str, str, int], ...] = ()
    expires_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.allowed, bool) or not isinstance(self.deduplicated, bool):
            raise ValueError("quota decision booleans are invalid")
        object.__setattr__(self, "reason", bounded_text(self.reason, field_name="reason", maximum=256))
        object.__setattr__(self, "requested_bytes", nonnegative_integer(self.requested_bytes, field_name="requested_bytes"))
        if self.reservation_id is not None:
            object.__setattr__(self, "reservation_id", bounded_text(self.reservation_id, field_name="reservation_id", maximum=256))
        if self.expires_at is not None:
            object.__setattr__(self, "expires_at", aware_utc(self.expires_at, field_name="expires_at"))
        normalized = []
        for scope, scope_id, available in self.available_by_scope:
            normalized.append((str(scope), bounded_text(scope_id, field_name="scope_id", maximum=256), nonnegative_integer(available, field_name="available_bytes")))
        object.__setattr__(self, "available_by_scope", tuple(normalized))


class ReplayabilityReason(str, Enum):
    """Stable operator-facing reason for the current managed-byte state."""

    CAPTURED_VERIFIED = "managed_bytes_verified"
    IDENTITY_ONLY = "identity_only_no_managed_bytes"
    IDENTITY_NOT_FOUND = "identity_not_found"
    IDENTITY_NOT_VERIFIED = "identity_not_verified"
    MANAGED_BYTES_MISSING = "managed_bytes_missing"
    MANAGED_BYTES_CORRUPT = "managed_bytes_corrupt"
    MANAGED_BYTES_UNKNOWN = "managed_bytes_unknown"
    QUOTA_EXCEEDED = "quota_exceeded"
    CAPTURE_FAILED = "capture_failed"


@dataclass(frozen=True)
class ReplayabilityStatus:
    """Restart-safe managed-byte/replayability projection."""

    content_id: str
    identity_verified: bool
    blob_retained: bool
    replayable_from_managed_bytes: bool
    retention_mode: str
    provider: str | None
    blob_status: str | None
    blob_integrity: str | None
    reason: ReplayabilityReason | str
    reference_count: int = 0
    lease_count: int = 0
    observed_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = CONTENT_STORE_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "content_id", canonical_content_id(self.content_id))
        for field_name in ("retention_mode", "reason"):
            value = getattr(self, field_name)
            if isinstance(value, Enum):
                value = value.value
            object.__setattr__(self, field_name, bounded_text(value, field_name=field_name, maximum=128))
        if self.provider is not None:
            object.__setattr__(self, "provider", bounded_text(self.provider, field_name="provider", maximum=128))
        if self.blob_status is not None:
            object.__setattr__(self, "blob_status", bounded_text(self.blob_status, field_name="blob_status", maximum=64))
        if self.blob_integrity is not None:
            object.__setattr__(self, "blob_integrity", bounded_text(self.blob_integrity, field_name="blob_integrity", maximum=64))
        if not isinstance(self.identity_verified, bool) or not isinstance(self.blob_retained, bool) or not isinstance(self.replayable_from_managed_bytes, bool):
            raise ValueError("replayability booleans are invalid")
        object.__setattr__(self, "reference_count", nonnegative_integer(self.reference_count, field_name="reference_count"))
        object.__setattr__(self, "lease_count", nonnegative_integer(self.lease_count, field_name="lease_count"))
        object.__setattr__(self, "observed_at", aware_utc(self.observed_at, field_name="observed_at"))
        if self.replayable_from_managed_bytes and not self.blob_retained:
            raise ValueError("replayability requires retained managed bytes")
        if self.schema_version != CONTENT_STORE_SCHEMA_VERSION:
            raise ValueError(f"unsupported content-store schema version {self.schema_version!r}")

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "content_id": self.content_id,
            "identity_verified": self.identity_verified,
            "blob_retained": self.blob_retained,
            "replayable_from_managed_bytes": self.replayable_from_managed_bytes,
            "retention_mode": self.retention_mode,
            "provider": self.provider,
            "blob_status": self.blob_status,
            "blob_integrity": self.blob_integrity,
            "reason": self.reason,
            "reference_count": self.reference_count,
            "lease_count": self.lease_count,
            "observed_at": self.observed_at.isoformat(),
        }


@dataclass(frozen=True)
class ContentCaptureResult:
    """Separate identity/capture outcome returned by ``ContentCaptureService``."""

    identity: ContentIdentity
    blob: BlobRecord | None
    replayability: ReplayabilityStatus
    quota: QuotaDecision | None = None
    error: str | None = None
    schema_version: str = CONTENT_STORE_SCHEMA_VERSION

    @property
    def successful(self) -> bool:
        return self.blob is not None and self.error is None and self.replayability.replayable_from_managed_bytes

    def __post_init__(self) -> None:
        if self.identity.content_id != self.replayability.content_id:
            raise ValueError("capture result identity and replayability do not match")
        if self.blob is not None and self.blob.content_id != self.identity.content_id:
            raise ValueError("capture result identity and blob do not match")
        if self.error is not None:
            object.__setattr__(self, "error", bounded_text(self.error, field_name="error", maximum=512))
        if self.schema_version != CONTENT_STORE_SCHEMA_VERSION:
            raise ValueError(f"unsupported content-store schema version {self.schema_version!r}")


def _retention(value: RetentionMode | str) -> str:
    normalized = getattr(value, "value", value)
    if normalized not in {item.value for item in RetentionMode}:
        raise ValueError("unsupported retention mode")
    return normalized


@dataclass(frozen=True)
class BlobPutRequest:
    """Bounded provenance and policy input for one staged provider write."""

    content_id: str
    expected_size: int
    retention_mode: RetentionMode | str
    provider_hint: str = "local"
    source_occurrence_id: str | None = None
    capture_attempt_id: str | None = None
    request_id: str = ""
    schema_version: str = CONTENT_STORE_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "content_id", canonical_content_id(self.content_id))
        object.__setattr__(self, "expected_size", nonnegative_integer(self.expected_size, field_name="expected_size"))
        mode = _retention(self.retention_mode)
        object.__setattr__(self, "retention_mode", mode)
        object.__setattr__(self, "provider_hint", bounded_text(self.provider_hint, field_name="provider_hint", maximum=128))
        for field_name in ("source_occurrence_id", "capture_attempt_id"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, bounded_text(value, field_name=field_name, maximum=256))
        if mode == RetentionMode.IDENTITY_ONLY.value:
            raise ValueError("identity-only policy must not issue a managed-byte put request")
        if self.request_id:
            object.__setattr__(self, "request_id", bounded_text(self.request_id, field_name="request_id", maximum=256))
        if self.schema_version != CONTENT_STORE_SCHEMA_VERSION:
            raise ValueError(f"unsupported content-store schema version {self.schema_version!r}")

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "content_id": self.content_id,
            "expected_size": self.expected_size,
            "retention_mode": self.retention_mode,
            "provider_hint": self.provider_hint,
            "source_occurrence_id": self.source_occurrence_id,
            "capture_attempt_id": self.capture_attempt_id,
            "request_id": self.request_id,
        }


@dataclass(frozen=True)
class BlobStage:
    """Provider-owned staging identity; it carries no caller file handle."""

    stage_id: str
    content_id: str
    provider: str
    provider_key: str
    expected_size: int
    retention_mode: RetentionMode | str
    capture_attempt_id: str | None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    expires_at: datetime | None = None
    stage_digest: str = ""
    schema_version: str = CONTENT_STORE_SCHEMA_VERSION
    source_occurrence_id: str | None = None

    def __post_init__(self) -> None:
        for field_name in ("stage_id", "provider", "provider_key"):
            object.__setattr__(self, field_name, bounded_text(getattr(self, field_name), field_name=field_name, maximum=4096))
        object.__setattr__(self, "content_id", canonical_content_id(self.content_id))
        object.__setattr__(self, "expected_size", nonnegative_integer(self.expected_size, field_name="expected_size"))
        object.__setattr__(self, "retention_mode", _retention(self.retention_mode))
        if self.capture_attempt_id is not None:
            object.__setattr__(self, "capture_attempt_id", bounded_text(self.capture_attempt_id, field_name="capture_attempt_id", maximum=256))
        if self.source_occurrence_id is not None:
            object.__setattr__(self, "source_occurrence_id", bounded_text(self.source_occurrence_id, field_name="source_occurrence_id", maximum=256))
        object.__setattr__(self, "created_at", aware_utc(self.created_at, field_name="created_at"))
        if self.expires_at is not None:
            object.__setattr__(self, "expires_at", aware_utc(self.expires_at, field_name="expires_at"))
            if self.expires_at < self.created_at:
                raise ValueError("expires_at cannot precede created_at")
        expected_digest = document_digest(self._unsigned_dict())
        if self.stage_digest:
            supplied = sha256_digest(self.stage_digest, field_name="stage_digest")
            if supplied != expected_digest:
                raise ContentStoreError("stage_digest does not match staging evidence")
        else:
            object.__setattr__(self, "stage_digest", expected_digest)
        if self.schema_version != CONTENT_STORE_SCHEMA_VERSION:
            raise ValueError(f"unsupported content-store schema version {self.schema_version!r}")

    def _unsigned_dict(self) -> dict[str, object]:
        return {
            "stage_id": self.stage_id,
            "content_id": self.content_id,
            "provider": self.provider,
            "provider_key": self.provider_key,
            "expected_size": self.expected_size,
            "retention_mode": self.retention_mode,
            "capture_attempt_id": self.capture_attempt_id,
            "source_occurrence_id": self.source_occurrence_id,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "schema_version": self.schema_version,
        }

    def to_dict(self) -> dict[str, object]:
        return {**self._unsigned_dict(), "stage_digest": self.stage_digest}


@dataclass(frozen=True)
class BlobWriteReceipt:
    """Evidence produced by streaming a staged source before commit."""

    stage_id: str
    content_id: str
    provider: str
    provider_key: str
    bytes_written: int
    observed_digest: str
    completed_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    verified: bool = True
    schema_version: str = CONTENT_STORE_SCHEMA_VERSION

    def __post_init__(self) -> None:
        for field_name in ("stage_id", "provider", "provider_key"):
            object.__setattr__(self, field_name, bounded_text(getattr(self, field_name), field_name=field_name, maximum=4096))
        object.__setattr__(self, "content_id", canonical_content_id(self.content_id))
        object.__setattr__(self, "bytes_written", nonnegative_integer(self.bytes_written, field_name="bytes_written"))
        object.__setattr__(self, "observed_digest", sha256_digest(self.observed_digest, field_name="observed_digest"))
        object.__setattr__(self, "completed_at", aware_utc(self.completed_at, field_name="completed_at"))
        if not isinstance(self.verified, bool):
            raise ValueError("verified must be boolean")
        if self.verified and self.content_id != f"sha256:{self.observed_digest}":
            raise BlobCommitError("verified write receipt does not match the requested content identity")
        if self.schema_version != CONTENT_STORE_SCHEMA_VERSION:
            raise ValueError(f"unsupported content-store schema version {self.schema_version!r}")


@dataclass(frozen=True)
class BlobObservation:
    """Explicit provider state; never a projection of identity-row existence."""

    content_id: str
    provider: str
    availability: BlobObservationKind | str
    status: BlobStatus | str | None = None
    size_bytes: int | None = None
    record: BlobRecord | None = None
    reason: str | None = None
    observed_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = CONTENT_STORE_SCHEMA_VERSION
    scan_cursor: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "content_id", canonical_content_id(self.content_id))
        object.__setattr__(self, "provider", bounded_text(self.provider, field_name="provider", maximum=128))
        availability = getattr(self.availability, "value", self.availability)
        if availability not in {item.value for item in BlobObservationKind}:
            raise ValueError("unsupported blob observation state")
        object.__setattr__(self, "availability", availability)
        if self.status is not None:
            status = getattr(self.status, "value", self.status)
            if status not in {item.value for item in BlobStatus}:
                raise ValueError("unsupported blob observation status")
            object.__setattr__(self, "status", status)
        if self.size_bytes is not None:
            object.__setattr__(self, "size_bytes", nonnegative_integer(self.size_bytes, field_name="size_bytes"))
        if self.record is not None:
            if self.record.content_id != self.content_id or self.record.provider != self.provider:
                raise ValueError("blob observation record does not match its provider/content identity")
        if availability == BlobObservationKind.VERIFIED.value:
            if self.record is None or self.record.integrity != BlobIntegrity.VERIFIED.value:
                raise ValueError("verified observations require a verified blob record")
        if self.reason is not None:
            object.__setattr__(self, "reason", bounded_text(self.reason, field_name="reason", maximum=512))
        object.__setattr__(self, "observed_at", aware_utc(self.observed_at, field_name="observed_at"))
        if self.scan_cursor is not None:
            object.__setattr__(self, "scan_cursor", bounded_text(self.scan_cursor, field_name="scan_cursor", maximum=4096))
        if self.schema_version != CONTENT_STORE_SCHEMA_VERSION:
            raise ValueError(f"unsupported content-store schema version {self.schema_version!r}")

    def to_dict(self) -> dict[str, object]:
        """Return a redacted observation; provider keys stay out of reports."""

        return {
            "schema_version": self.schema_version,
            "content_id": self.content_id,
            "provider": self.provider,
            "availability": self.availability,
            "status": self.status,
            "size_bytes": self.size_bytes,
            "reason": self.reason,
            "observed_at": self.observed_at.isoformat(),
            "scan_cursor": self.scan_cursor,
        }


@dataclass(frozen=True)
class BlobLease:
    """Reference/lease metadata that keeps a managed blob from unsafe cleanup."""

    lease_id: str
    content_id: str
    owner_id: str
    expires_at: datetime
    schema_version: str = CONTENT_STORE_SCHEMA_VERSION

    def __post_init__(self) -> None:
        for field_name in ("lease_id", "owner_id"):
            object.__setattr__(self, field_name, bounded_text(getattr(self, field_name), field_name=field_name, maximum=256))
        object.__setattr__(self, "content_id", canonical_content_id(self.content_id))
        object.__setattr__(self, "expires_at", aware_utc(self.expires_at, field_name="expires_at"))
        if self.schema_version != CONTENT_STORE_SCHEMA_VERSION:
            raise ValueError(f"unsupported content-store schema version {self.schema_version!r}")


@dataclass(frozen=True)
class ContentStoreCapabilities:
    """Facts a provider advertises; callers must not infer unsupported safety."""

    provider: str
    supports_staging: bool = True
    supports_verified_open: bool = True
    supports_leases: bool = True
    supports_tombstone: bool = True
    supports_reconciliation: bool = True
    max_blob_bytes: int | None = None
    schema_version: str = CONTENT_STORE_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "provider", bounded_text(self.provider, field_name="provider", maximum=128))
        for field_name in (
            "supports_staging",
            "supports_verified_open",
            "supports_leases",
            "supports_tombstone",
            "supports_reconciliation",
        ):
            if not isinstance(getattr(self, field_name), bool):
                raise ValueError(f"{field_name} must be boolean")
        if self.max_blob_bytes is not None:
            object.__setattr__(self, "max_blob_bytes", positive_integer(self.max_blob_bytes, field_name="max_blob_bytes"))
        if self.schema_version != CONTENT_STORE_SCHEMA_VERSION:
            raise ValueError(f"unsupported content-store schema version {self.schema_version!r}")


class ContentStore(Protocol):
    """Optional managed-byte authority; identity persistence remains separate."""

    @property
    def capabilities(self) -> ContentStoreCapabilities:
        """Return provider facts, including whether verified opens are supported."""
        ...

    async def stage_put(self, request: BlobPutRequest) -> BlobStage:
        """Allocate an exclusive provider staging location."""
        ...

    async def write_stage(self, stage: BlobStage, source: BinaryIO) -> BlobWriteReceipt:
        """Stream bytes into staging and return measured hash/size evidence."""
        ...

    async def commit_stage(self, receipt: BlobWriteReceipt) -> BlobRecord:
        """Verify receipt and publish without replacing an existing object."""
        ...

    async def open_verified(self, content_id: str) -> BinaryIO:
        """Open only a provider object whose current bytes are verified."""
        ...

    async def stat(self, content_id: str) -> BlobObservation:
        """Return explicit absent/corrupt/unknown/verified provider state."""
        ...

    async def verify(self, content_id: str) -> BlobObservation:
        """Re-hash or otherwise verify provider bytes before reuse."""
        ...

    async def acquire_lease(self, content_id: str, *, owner_id: str, ttl_seconds: int) -> BlobLease:
        """Acquire a bounded reference lease for a verified blob."""
        ...

    async def release_lease(self, lease: BlobLease) -> None:
        """Release one previously acquired lease idempotently."""
        ...

    async def tombstone(self, content_id: str, *, reason: str) -> BlobRecord:
        """Record a policy-approved delete intent without silent physical deletion."""
        ...

    async def reconcile(self, *, cursor: str | None = None, limit: int = 100) -> tuple[BlobObservation, ...]:
        """Return a bounded provider scan for the later reconciliation service."""
        ...


class ContentCaptureService:
    """Coordinate verified identity reads, provider capture, and DB status.

    The provider remains the byte authority and the StateStore remains the
    provenance/quota authority.  A provider commit is never enough by itself
    to mark an identity replayable; the database transaction must persist the
    blob record and finalize its reservation first.
    """

    def __init__(self, state_store: Any, provider: ContentStore) -> None:
        self._state_store = state_store
        self._provider = provider

    @staticmethod
    def _limits(
        policy: Any,
        *,
        provider: str,
        job_id: str | None,
        job_quota_bytes: int | None,
        global_quota_bytes: int | None,
    ) -> tuple[QuotaLimit, ...]:
        limits: list[QuotaLimit] = []
        if getattr(policy, "quota_bytes", None) is not None:
            limits.append(QuotaLimit(QuotaScope.PROVIDER, provider, int(policy.quota_bytes)))
        if job_id is not None and job_quota_bytes is not None:
            limits.append(QuotaLimit(QuotaScope.JOB, job_id, job_quota_bytes))
        if global_quota_bytes is not None:
            limits.append(QuotaLimit(QuotaScope.GLOBAL, "atlas", global_quota_bytes))
        return tuple(limits)

    async def _status(
        self,
        identity: ContentIdentity,
        *,
        blob: BlobRecord | None,
        retention_mode: str,
        reason: str | None = None,
        observed_at: datetime | None = None,
    ) -> ReplayabilityStatus:
        from atlas.status.projection import project_content_status

        return project_content_status(
            identity,
            blob,
            retention_mode=retention_mode,
            provider=self._provider.capabilities.provider,
            reason=reason,
            observed_at=observed_at,
        )

    async def capture_verified(
        self,
        identity: ContentIdentity,
        source: BinaryIO,
        *,
        retention_policy: Any,
        source_occurrence_id: str,
        capture_attempt_id: str,
        job_id: str | None = None,
        job_quota_bytes: int | None = None,
        global_quota_bytes: int | None = None,
    ) -> ContentCaptureResult:
        """Capture bytes already proven stable by the identity reader."""

        from atlas.config.phases import ContentRetentionPolicy

        if not isinstance(retention_policy, ContentRetentionPolicy):
            raise TypeError("retention_policy must be a ContentRetentionPolicy")
        policy = retention_policy
        if policy.provider != self._provider.capabilities.provider:
            raise ValueError("retention policy provider does not match the configured content provider")
        if policy.mode == RetentionMode.IDENTITY_ONLY.value:
            async with self._state_store.transaction() as transaction:
                await self._state_store.content.update_managed_status(
                    identity.content_id,
                    blob_retained=False,
                    replayable=False,
                    transaction=transaction,
                )
            status = await self._status(identity, blob=None, retention_mode=policy.mode)
            return ContentCaptureResult(identity, None, status)

        if not self._provider.capabilities.supports_staging:
            reason = ReplayabilityReason.CAPTURE_FAILED.value
            async with self._state_store.transaction() as transaction:
                await self._state_store.content.update_managed_status(
                    identity.content_id,
                    blob_retained=False,
                    replayable=False,
                    transaction=transaction,
                )
            status = await self._status(identity, blob=None, retention_mode=policy.mode, reason=reason)
            return ContentCaptureResult(identity, None, status, error="provider_staging_unsupported")

        limits = self._limits(
            policy,
            provider=self._provider.capabilities.provider,
            job_id=job_id,
            job_quota_bytes=job_quota_bytes,
            global_quota_bytes=global_quota_bytes,
        )
        quota: QuotaDecision | None = None
        async with self._state_store.transaction() as transaction:
            quota = await self._state_store.blobs.reserve(
                identity.content_id,
                self._provider.capabilities.provider,
                identity.size_bytes,
                limits=limits,
                transaction=transaction,
            )

        if not quota.allowed:
            reason = ReplayabilityReason.QUOTA_EXCEEDED.value
            async with self._state_store.transaction() as transaction:
                await self._state_store.content.update_managed_status(
                    identity.content_id,
                    blob_retained=False,
                    replayable=False,
                    transaction=transaction,
                )
            status = await self._status(identity, blob=None, retention_mode=policy.mode, reason=reason)
            return ContentCaptureResult(identity, None, status, quota=quota, error=reason)

        if quota.deduplicated:
            blob = await self._state_store.blobs.get(identity.content_id, provider=self._provider.capabilities.provider)
            if blob is not None:
                async with self._state_store.transaction() as transaction:
                    await self._state_store.content.update_managed_status(
                        identity.content_id,
                        blob_retained=True,
                        replayable=True,
                        transaction=transaction,
                    )
                status = await self._status(identity, blob=blob, retention_mode=policy.mode)
                return ContentCaptureResult(identity, blob, status, quota=quota)

        reservation_id = quota.reservation_id
        try:
            request = BlobPutRequest(
                content_id=identity.content_id,
                expected_size=identity.size_bytes,
                retention_mode=policy.mode,
                provider_hint=self._provider.capabilities.provider,
                source_occurrence_id=source_occurrence_id,
                capture_attempt_id=capture_attempt_id,
            )
            stage = await self._provider.stage_put(request)
            receipt = await self._provider.write_stage(stage, source)
            blob = await self._provider.commit_stage(receipt)
        except (ContentStoreError, OSError, ValueError) as exc:
            if reservation_id is not None:
                async with self._state_store.transaction() as transaction:
                    await self._state_store.blobs.finalize_reservation(
                        reservation_id,
                        committed=False,
                        transaction=transaction,
                    )
                    await self._state_store.content.update_managed_status(
                        identity.content_id,
                        blob_retained=False,
                        replayable=False,
                        transaction=transaction,
                    )
            reason = ReplayabilityReason.CAPTURE_FAILED.value
            status = await self._status(identity, blob=None, retention_mode=policy.mode, reason=reason)
            return ContentCaptureResult(identity, None, status, quota=quota, error=f"{type(exc).__name__}:{exc}")

        try:
            async with self._state_store.transaction() as transaction:
                persisted_blob = await self._state_store.blobs.upsert(blob, transaction=transaction)
                await self._state_store.content.update_managed_status(
                    identity.content_id,
                    blob_retained=True,
                    replayable=True,
                    transaction=transaction,
                )
                if reservation_id is not None:
                    await self._state_store.blobs.finalize_reservation(
                        reservation_id,
                        committed=True,
                        actual_size=persisted_blob.size_bytes,
                        transaction=transaction,
                    )
        except Exception as exc:
            # The immutable provider object is retained.  The rolled-back DB
            # reservation and absent blob row are intentionally left for the
            # later reconciliation boundary instead of claiming replayability.
            status = await self._status(identity, blob=None, retention_mode=policy.mode, reason=ReplayabilityReason.CAPTURE_FAILED.value)
            return ContentCaptureResult(identity, None, status, quota=quota, error=f"{type(exc).__name__}:{exc}")

        status = await self._status(identity, blob=persisted_blob, retention_mode=policy.mode)
        return ContentCaptureResult(identity, persisted_blob, status, quota=quota)

    async def refresh_replayability(
        self,
        content_id: str,
        *,
        retention_mode: RetentionMode | str = RetentionMode.IDENTITY_ONLY,
    ) -> ReplayabilityStatus:
        """Re-verify provider bytes and atomically project restart state."""

        canonical = canonical_content_id(content_id)
        observation = await self._provider.verify(canonical)
        async with self._state_store.transaction() as transaction:
            persisted = await self._state_store.blobs.observe(observation, transaction=transaction)
            identity = await self._state_store.content.get_identity(canonical)
            if identity is not None:
                retained = observation.availability == BlobObservationKind.VERIFIED.value and persisted is not None
                await self._state_store.content.update_managed_status(
                    canonical,
                    blob_retained=retained,
                    replayable=retained,
                    transaction=transaction,
                )
        identity = await self._state_store.content.get_identity(canonical)
        if identity is None:
            return ReplayabilityStatus(
                canonical,
                False,
                False,
                False,
                getattr(retention_mode, "value", retention_mode),
                self._provider.capabilities.provider,
                observation.status,
                None,
                ReplayabilityReason.IDENTITY_NOT_FOUND,
                observed_at=observation.observed_at,
            )
        return await self._status(
            identity,
            blob=persisted,
            retention_mode=getattr(retention_mode, "value", retention_mode),
            reason=(None if observation.availability == BlobObservationKind.VERIFIED.value else observation.reason),
            observed_at=observation.observed_at,
        )


__all__ = [
    "BlobCommitError",
    "BlobLease",
    "BlobObservation",
    "BlobObservationKind",
    "BlobPutRequest",
    "BlobStage",
    "BlobUnavailableError",
    "BlobWriteReceipt",
    "CONTENT_STORE_SCHEMA_VERSION",
    "ContentStore",
    "ContentStoreCapabilities",
    "ContentStoreError",
    "ContentCaptureResult",
    "ContentCaptureService",
    "QuotaDecision",
    "QuotaError",
    "QuotaExceededError",
    "QuotaLimit",
    "QuotaReservationState",
    "QuotaScope",
    "ReplayabilityReason",
    "ReplayabilityStatus",
    "ReconciliationAction",
]
