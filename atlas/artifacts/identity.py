"""Race-aware streaming content identity from accepted occurrences."""

from __future__ import annotations

import hashlib
import os
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Awaitable, Callable
from uuid import NAMESPACE_URL, uuid5

from atlas.artifacts import (
    ArtifactOccurrence,
    BlobRecord,
    ContentCaptureStatus,
    ContentIdentity,
    ContentMutationResult,
    OccurrenceContentLink,
    OccurrenceContentLinkPage,
    SourceRoot,
    canonical_content_id,
)
from atlas.artifacts.store import ContentCaptureResult, ContentCaptureService, ContentStore
from atlas.config.phases import ContentRetentionPolicy
from atlas.models.contracts import document_digest
from atlas.models.states import RetentionMode
from atlas.persistence.base import StateStore
from atlas.resources import ResourceBudgetHandle
from atlas.safety.source_access import SourceAccessError, SourceAccessService, SourceAccessStatusCode


class ContentReadCode(str, Enum):
    """Stable bounded failure categories for one content read attempt."""

    SOURCE_MISSING = "source_missing"
    SOURCE_CHANGED = "source_changed"
    SOURCE_UNREADABLE = "source_unreadable"
    READ_LIMIT = "read_limit"
    READ_INDETERMINATE = "read_indeterminate"


class ContentIdentityResolution(str, Enum):
    """Whether a successful read created or recognized a durable identity."""

    NEW = "new"
    KNOWN = "known"
    STALE = "stale"
    NOT_CREATED = "not_created"


class ContentReuseDecision(str, Enum):
    """Fail-closed reasons for the advisory content-reuse signal."""

    ELIGIBLE = "eligible"
    IDENTITY_NOT_FOUND = "identity_not_found"
    SIZE_MISMATCH = "size_mismatch"
    INTEGRITY_NOT_VERIFIED = "integrity_not_verified"
    REPLAY_NOT_AVAILABLE = "replay_not_available"
    EXACT_KEY_REQUIRED = "exact_key_required"
    NO_COMPATIBLE_CAPTURE = "no_compatible_capture"


@dataclass(frozen=True)
class StreamingHashPolicy:
    """Bounded streaming controls for one accepted occurrence read."""

    chunk_size: int = 1024 * 1024
    max_bytes: int | None = None
    max_duration_seconds: float = 300.0

    def __post_init__(self) -> None:
        if isinstance(self.chunk_size, bool) or not isinstance(self.chunk_size, int) or not 0 < self.chunk_size <= 8 * 1024 * 1024:
            raise ValueError("chunk_size must be between 1 byte and 8 MiB")
        if self.max_bytes is not None and (
            isinstance(self.max_bytes, bool) or not isinstance(self.max_bytes, int) or self.max_bytes < 0
        ):
            raise ValueError("max_bytes must be a non-negative integer or None")
        if (
            isinstance(self.max_duration_seconds, bool)
            or not isinstance(self.max_duration_seconds, (int, float))
            or self.max_duration_seconds <= 0
        ):
            raise ValueError("max_duration_seconds must be positive")


@dataclass(frozen=True)
class ContentReadOutcome:
    """Durable outcome of one accepted-occurrence read attempt."""

    link: OccurrenceContentLink
    identity: ContentIdentity | None
    bytes_read: int
    elapsed_seconds: float
    identity_status: ContentIdentityResolution | str = ContentIdentityResolution.NOT_CREATED
    blob: BlobRecord | None = None
    capture_error: str | None = None
    capture_result: ContentCaptureResult | None = None

    @property
    def successful(self) -> bool:
        return self.identity is not None and self.link.capture_status == ContentCaptureStatus.VERIFIED.value


@dataclass(frozen=True)
class ContentLookupResult:
    """Persistent duplicate lookup plus a bounded, non-mutating reuse decision."""

    requested_content_id: str
    identity: ContentIdentity | None
    occurrence_page: OccurrenceContentLinkPage
    compatible_page: OccurrenceContentLinkPage | None
    reuse_eligible: bool
    reuse_reason: ContentReuseDecision | str

    @property
    def total_occurrences(self) -> int:
        return self.occurrence_page.total

    @property
    def next_offset(self) -> int | None:
        return self.occurrence_page.next_offset

    @property
    def compatible_occurrence_count(self) -> int:
        return 0 if self.compatible_page is None else self.compatible_page.total

    @property
    def compatible_link_ids(self) -> tuple[str, ...]:
        if self.compatible_page is None:
            return ()
        return tuple(link.link_id for link in self.compatible_page.links)


ProgressCallback = Callable[[int, int | None], Awaitable[None]]


def _link_id(occurrence_id: str, attempt_id: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"atlas:content-link:{occurrence_id}:{attempt_id}"))


def _stat_value(value: int | None) -> int | None:
    return value if value is not None and value >= 0 else None


def _same_read_identity(before: os.stat_result, after: os.stat_result) -> bool:
    return (
        before.st_dev == after.st_dev
        and before.st_ino == after.st_ino
        and before.st_mode == after.st_mode
        and before.st_size == after.st_size
        and before.st_mtime_ns == after.st_mtime_ns
    )


def _metadata(stat_result: os.stat_result | None, *, prefix: str) -> dict[str, int | None]:
    if stat_result is None:
        return {
            f"{prefix}_size_bytes": None,
            f"{prefix}_modified_time_ns": None,
            f"{prefix}_device_id": None,
            f"{prefix}_inode": None,
        }
    return {
        f"{prefix}_size_bytes": _stat_value(stat_result.st_size),
        f"{prefix}_modified_time_ns": _stat_value(stat_result.st_mtime_ns),
        f"{prefix}_device_id": _stat_value(stat_result.st_dev),
        f"{prefix}_inode": _stat_value(stat_result.st_ino),
    }


class ContentIdentityService:
    """Hash accepted regular-file occurrences without unsafe path rebinding."""

    algorithm_version = "sha256-stream-v1"

    def __init__(
        self,
        store: StateStore,
        *,
        source_access: SourceAccessService | None = None,
        content_store: ContentStore | None = None,
        retention_policy: ContentRetentionPolicy | None = None,
    ) -> None:
        self._store = store
        self._source_access = source_access or SourceAccessService()
        self._content_store = content_store
        if retention_policy is not None and not isinstance(retention_policy, ContentRetentionPolicy):
            raise TypeError("retention_policy must be a ContentRetentionPolicy")
        if content_store is not None:
            self._capture_service: ContentCaptureService | None = ContentCaptureService(store, content_store)
            self._retention_policy = retention_policy or ContentRetentionPolicy(
                mode=RetentionMode.PREFERRED,
                provider=content_store.capabilities.provider,
            )
        else:
            self._capture_service = None
            self._retention_policy = retention_policy

    async def lookup_content(
        self,
        *,
        content_id: str | None = None,
        digest: str | None = None,
        limit: int = 100,
        offset: int = 0,
        algorithm_version: str | None = None,
        config_digest: str | None = None,
        size_bytes: int | None = None,
        require_replayable: bool = False,
    ) -> ContentLookupResult:
        """Look up durable content evidence without authorizing processing reuse.

        A matching capture key is only an advisory candidate. The later result
        reuse service remains responsible for operation-specific result keys and
        current-attempt provenance; this method never skips a phase or mutates
        state.
        """

        if (content_id is None) == (digest is None):
            raise ValueError("exactly one of content_id or digest must be supplied")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        if size_bytes is not None and (isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or size_bytes < 0):
            raise ValueError("size_bytes must be a non-negative integer or None")
        if not isinstance(require_replayable, bool):
            raise ValueError("require_replayable must be a boolean")
        if (algorithm_version is None) != (config_digest is None):
            raise ValueError("algorithm_version and config_digest must be supplied together")
        if algorithm_version is not None and (
            not isinstance(algorithm_version, str)
            or not algorithm_version
            or len(algorithm_version) > 64
            or any(character.isspace() for character in algorithm_version)
        ):
            raise ValueError("algorithm_version must be a bounded non-empty token")
        if config_digest is not None and (
            not isinstance(config_digest, str)
            or not config_digest
            or len(config_digest) > 128
            or any(character.isspace() for character in config_digest)
        ):
            raise ValueError("config_digest must be a bounded non-empty token")
        requested_content_id = canonical_content_id(content_id) if content_id is not None else canonical_content_id(f"sha256:{digest}")
        identity = await self._store.content.get_identity(requested_content_id)
        if identity is None:
            empty_page = OccurrenceContentLinkPage(links=(), total=0, offset=offset, limit=limit)
            return ContentLookupResult(
                requested_content_id=requested_content_id,
                identity=None,
                occurrence_page=empty_page,
                compatible_page=None,
                reuse_eligible=False,
                reuse_reason=ContentReuseDecision.IDENTITY_NOT_FOUND,
            )

        if size_bytes is not None and identity.size_bytes != size_bytes:
            empty_page = OccurrenceContentLinkPage(links=(), total=0, offset=offset, limit=limit)
            return ContentLookupResult(
                requested_content_id=requested_content_id,
                identity=identity,
                occurrence_page=empty_page,
                compatible_page=None,
                reuse_eligible=False,
                reuse_reason=ContentReuseDecision.SIZE_MISMATCH,
            )

        occurrence_page = await self._store.content.list_occurrence_links_by_content(
            requested_content_id,
            limit=limit,
            offset=offset,
        )
        compatible_page: OccurrenceContentLinkPage | None = None
        if algorithm_version is not None and config_digest is not None:
            compatible_page = await self._store.content.list_occurrence_links_by_content(
                requested_content_id,
                limit=limit,
                offset=0,
                algorithm_version=algorithm_version,
                config_digest=config_digest,
            )

        if identity.integrity_status != "verified":
            reason = ContentReuseDecision.INTEGRITY_NOT_VERIFIED
            eligible = False
        elif require_replayable and not identity.replayable:
            reason = ContentReuseDecision.REPLAY_NOT_AVAILABLE
            eligible = False
        elif compatible_page is None:
            reason = ContentReuseDecision.EXACT_KEY_REQUIRED
            eligible = False
        elif compatible_page.total == 0:
            reason = ContentReuseDecision.NO_COMPATIBLE_CAPTURE
            eligible = False
        else:
            reason = ContentReuseDecision.ELIGIBLE
            eligible = True
        return ContentLookupResult(
            requested_content_id=requested_content_id,
            identity=identity,
            occurrence_page=occurrence_page,
            compatible_page=compatible_page,
            reuse_eligible=eligible,
            reuse_reason=reason,
        )

    async def hash_occurrence(
        self,
        source_root: SourceRoot,
        occurrence: ArtifactOccurrence,
        *,
        attempt_id: str,
        config_digest: str,
        policy: StreamingHashPolicy | None = None,
        progress: ProgressCallback | None = None,
        retention_policy: ContentRetentionPolicy | None = None,
        job_id: str | None = None,
        job_quota_bytes: int | None = None,
        global_quota_bytes: int | None = None,
        budget_handle: ResourceBudgetHandle | None = None,
        budget_idempotency_key: str | None = None,
    ) -> ContentReadOutcome:
        """Hash through the identity authority and, when supplied, a budget handle."""

        if budget_handle is None:
            return await self._hash_occurrence_unbudgeted(
                source_root,
                occurrence,
                attempt_id=attempt_id,
                config_digest=config_digest,
                policy=policy,
                progress=progress,
                retention_policy=retention_policy,
                job_id=job_id,
                job_quota_bytes=job_quota_bytes,
                global_quota_bytes=global_quota_bytes,
            )
        hash_policy = policy or StreamingHashPolicy()
        reservation_key = budget_idempotency_key or f"hash:{document_digest({'attempt_id': attempt_id, 'occurrence_id': occurrence.occurrence_id})}"
        decision = await budget_handle.reserve(
            {
                "bytes_read": float(hash_policy.max_bytes if hash_policy.max_bytes is not None else occurrence.size_bytes),
                "wall_seconds": float(hash_policy.max_duration_seconds),
            },
            idempotency_key=reservation_key,
            ttl_seconds=max(1, min(7 * 24 * 60 * 60, int(hash_policy.max_duration_seconds) + 60)),
        )
        if not decision.allowed or decision.reservation_id is None:
            raise RuntimeError(f"hash resource budget rejected: {decision.code}")
        try:
            outcome = await self._hash_occurrence_unbudgeted(
                source_root,
                occurrence,
                attempt_id=attempt_id,
                config_digest=config_digest,
                policy=hash_policy,
                progress=progress,
                retention_policy=retention_policy,
                job_id=job_id,
                job_quota_bytes=job_quota_bytes,
                global_quota_bytes=global_quota_bytes,
            )
            await budget_handle.commit(
                decision.reservation_id,
                {"bytes_read": float(outcome.bytes_read), "wall_seconds": float(outcome.elapsed_seconds)},
            )
            return outcome
        except BaseException:
            await budget_handle.release(decision.reservation_id)
            raise

    async def _hash_occurrence_unbudgeted(
        self,
        source_root: SourceRoot,
        occurrence: ArtifactOccurrence,
        *,
        attempt_id: str,
        config_digest: str,
        policy: StreamingHashPolicy | None = None,
        progress: ProgressCallback | None = None,
        retention_policy: ContentRetentionPolicy | None = None,
        job_id: str | None = None,
        job_quota_bytes: int | None = None,
        global_quota_bytes: int | None = None,
    ) -> ContentReadOutcome:
        """Read one accepted file once and persist only a verified identity/link."""

        if occurrence.entry_type != "file":
            return await self._failure(
                occurrence,
                attempt_id=attempt_id,
                config_digest=config_digest,
                code=ContentReadCode.READ_INDETERMINATE,
                mutation=ContentMutationResult.NOT_CHECKED,
                reason="occurrence_is_not_a_regular_file",
                bytes_read=0,
                started_at=datetime.now(UTC),
                elapsed_seconds=0.0,
            )
        hash_policy = policy or StreamingHashPolicy()
        started_at = datetime.now(UTC)
        started_clock = time.monotonic()
        capture_buffer = (
            tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b")
            if self._content_store is not None
            else None
        )
        try:
            handle = self._source_access.open_occurrence(source_root, occurrence)
        except SourceAccessError as exc:
            if exc.code is SourceAccessStatusCode.SOURCE_NOT_FOUND:
                code = ContentReadCode.SOURCE_MISSING
                mutation = ContentMutationResult.MISSING
            elif exc.code is SourceAccessStatusCode.CAPABILITY_UNSUPPORTED:
                code = ContentReadCode.READ_INDETERMINATE
                mutation = ContentMutationResult.NOT_CHECKED
            elif exc.code in {
                SourceAccessStatusCode.OCCURRENCE_IDENTITY_MISMATCH,
                SourceAccessStatusCode.SOURCE_CHANGED,
                SourceAccessStatusCode.SYMLINK_NOT_ALLOWED,
            }:
                code = ContentReadCode.SOURCE_CHANGED
                mutation = ContentMutationResult.CHANGED
            else:
                code = ContentReadCode.SOURCE_UNREADABLE
                mutation = ContentMutationResult.UNREADABLE
            if capture_buffer is not None:
                capture_buffer.close()
            return await self._failure(
                occurrence,
                attempt_id=attempt_id,
                config_digest=config_digest,
                code=code,
                mutation=mutation,
                reason=exc.reason,
                bytes_read=0,
                started_at=started_at,
                elapsed_seconds=time.monotonic() - started_clock,
            )

        before: os.stat_result = handle.opened_stat
        after: os.stat_result | None = None
        bytes_read = 0
        digest = hashlib.sha256()
        error_code: ContentReadCode | None = None
        mutation = ContentMutationResult.NOT_CHECKED
        error_reason: str | None = None
        try:
            if hash_policy.max_bytes is not None and before.st_size > hash_policy.max_bytes:
                error_code = ContentReadCode.READ_LIMIT
                mutation = ContentMutationResult.NOT_CHECKED
                error_reason = "read_byte_budget_exceeded"
            else:
                while True:
                    if time.monotonic() - started_clock > hash_policy.max_duration_seconds:
                        error_code = ContentReadCode.READ_LIMIT
                        mutation = ContentMutationResult.UNREADABLE
                        error_reason = "read_duration_budget_exceeded"
                        break
                    chunk = handle.read(hash_policy.chunk_size)
                    if not chunk:
                        break
                    bytes_read += len(chunk)
                    if hash_policy.max_bytes is not None and bytes_read > hash_policy.max_bytes:
                        error_code = ContentReadCode.READ_LIMIT
                        mutation = ContentMutationResult.UNREADABLE
                        error_reason = "read_byte_budget_exceeded"
                        break
                    digest.update(chunk)
                    if capture_buffer is not None:
                        capture_buffer.write(chunk)
                    if progress is not None:
                        await progress(bytes_read, occurrence.size_bytes)
                after = handle.stat()
                if error_code is None and not _same_read_identity(before, after):
                    error_code = ContentReadCode.SOURCE_CHANGED
                    mutation = ContentMutationResult.CHANGED
                    error_reason = "source_mutated_during_read"
                elif error_code is None:
                    try:
                        handle.verify_after_read()
                    except SourceAccessError as exc:
                        if exc.code is SourceAccessStatusCode.SOURCE_NOT_FOUND:
                            error_code = ContentReadCode.SOURCE_MISSING
                            mutation = ContentMutationResult.MISSING
                        else:
                            error_code = ContentReadCode.SOURCE_CHANGED
                            mutation = ContentMutationResult.CHANGED
                        error_reason = exc.reason
                    else:
                        mutation = ContentMutationResult.UNCHANGED
        except (OSError, ValueError) as exc:
            error_code = ContentReadCode.SOURCE_UNREADABLE
            mutation = ContentMutationResult.UNREADABLE
            error_reason = type(exc).__name__.lower()
        finally:
            handle.close()

        elapsed = time.monotonic() - started_clock
        if error_code is not None:
            if capture_buffer is not None:
                capture_buffer.close()
            return await self._failure(
                occurrence,
                attempt_id=attempt_id,
                config_digest=config_digest,
                code=error_code,
                mutation=mutation,
                reason=error_reason or error_code.value,
                bytes_read=bytes_read,
                started_at=started_at,
                elapsed_seconds=elapsed,
                start_stat=before,
                end_stat=after,
            )

        completed_at = datetime.now(UTC)
        identity = ContentIdentity(
            content_id=f"sha256:{digest.hexdigest()}",
            algorithm="sha256",
            digest=digest.hexdigest(),
            size_bytes=bytes_read,
            first_verified_at=started_at,
            last_verified_at=completed_at,
        )
        link = OccurrenceContentLink(
            link_id=_link_id(occurrence.occurrence_id, attempt_id),
            occurrence_id=occurrence.occurrence_id,
            attempt_id=attempt_id,
            content_id=identity.content_id,
            read_started_at=started_at,
            read_completed_at=completed_at,
            **_metadata(before, prefix="start"),
            **_metadata(after, prefix="end"),
            mutation_result=ContentMutationResult.UNCHANGED,
            capture_status=ContentCaptureStatus.VERIFIED,
            algorithm_version=self.algorithm_version,
            config_digest=config_digest,
            created_at=completed_at,
        )
        existing_identity = await self._store.content.get_identity(identity.content_id)
        async with self._store.transaction() as transaction:
            persisted_identity = await self._store.content.create_or_get_identity(identity, transaction=transaction)
            await self._store.content.append_occurrence_link(link, transaction=transaction)
        identity_status = (
            ContentIdentityResolution.KNOWN
            if existing_identity is not None or persisted_identity != identity
            else ContentIdentityResolution.NEW
        )
        blob: BlobRecord | None = None
        capture_error: str | None = None
        capture_result: ContentCaptureResult | None = None
        if self._capture_service is not None and capture_buffer is not None:
            try:
                capture_buffer.seek(0)
                capture_result = await self._capture_service.capture_verified(
                    persisted_identity,
                    capture_buffer,
                    retention_policy=retention_policy or self._retention_policy or ContentRetentionPolicy(
                        mode=RetentionMode.PREFERRED,
                        provider=self._content_store.capabilities.provider,
                    ),
                    source_occurrence_id=occurrence.occurrence_id,
                    capture_attempt_id=attempt_id,
                    job_id=job_id,
                    job_quota_bytes=job_quota_bytes,
                    global_quota_bytes=global_quota_bytes,
                )
                blob = capture_result.blob
                capture_error = capture_result.error
            finally:
                capture_buffer.close()
        return ContentReadOutcome(
            link,
            persisted_identity,
            bytes_read,
            elapsed,
            identity_status,
            blob=blob,
            capture_error=capture_error,
            capture_result=capture_result,
        )

    async def _failure(
        self,
        occurrence: ArtifactOccurrence,
        *,
        attempt_id: str,
        config_digest: str,
        code: ContentReadCode,
        mutation: ContentMutationResult,
        reason: str,
        bytes_read: int,
        started_at: datetime,
        elapsed_seconds: float,
        start_stat: os.stat_result | None = None,
        end_stat: os.stat_result | None = None,
    ) -> ContentReadOutcome:
        completed_at = datetime.now(UTC)
        link = OccurrenceContentLink(
            link_id=_link_id(occurrence.occurrence_id, attempt_id),
            occurrence_id=occurrence.occurrence_id,
            attempt_id=attempt_id,
            read_started_at=started_at,
            read_completed_at=completed_at,
            **_metadata(start_stat, prefix="start"),
            **_metadata(end_stat, prefix="end"),
            mutation_result=mutation,
            capture_status=(
                ContentCaptureStatus.CONFLICT
                if mutation is ContentMutationResult.CHANGED
                else ContentCaptureStatus.FAILED
            ),
            error_reason=f"{code.value}:{reason}",
            algorithm_version=self.algorithm_version,
            config_digest=config_digest,
            created_at=completed_at,
        )
        async with self._store.transaction() as transaction:
            await self._store.content.append_occurrence_link(link, transaction=transaction)
        identity_status = (
            ContentIdentityResolution.STALE
            if mutation in {ContentMutationResult.CHANGED, ContentMutationResult.MISSING}
            else ContentIdentityResolution.NOT_CREATED
        )
        return ContentReadOutcome(link, None, bytes_read, elapsed_seconds, identity_status)


__all__ = [
    "ContentIdentityService",
    "ContentIdentityResolution",
    "ContentLookupResult",
    "ContentReadCode",
    "ContentReadOutcome",
    "ContentReuseDecision",
    "StreamingHashPolicy",
]
