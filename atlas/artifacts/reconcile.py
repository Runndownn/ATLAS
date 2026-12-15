"""Bounded, preservation-first managed-byte reconciliation."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any
from uuid import uuid4

from atlas.artifacts.models import BlobIntegrity, BlobRecord, BlobStatus, canonical_content_id
from atlas.artifacts.store import (
    BlobObservation,
    BlobObservationKind,
    ContentStore,
    ContentStoreError,
    ReconciliationAction,
)
from atlas.models.contracts import aware_utc, bounded_text, document_digest, nonnegative_integer


RECONCILIATION_SCHEMA_VERSION = "1.0"


class ReconciliationClass(str, Enum):
    """Stable divergence classes emitted by one bounded scan."""

    HEALTHY = "healthy"
    UNREFERENCED = "unreferenced"
    MISSING = "missing"
    CORRUPT = "corrupt"
    ORPHANED_PROVIDER = "orphaned_provider"
    ORPHANED_UNBOUND = "orphaned_unbound"
    ABANDONED_STAGING = "abandoned_staging"
    STALE_DATABASE = "stale_database"
    DATABASE_PROVIDER_CONFLICT = "database_provider_conflict"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ReconciliationEntry:
    """One redacted, deterministic divergence decision."""

    content_id: str
    provider: str
    classification: ReconciliationClass | str
    action: ReconciliationAction | str
    reason: str
    database_status: str | None = None
    provider_status: str | None = None
    size_bytes: int | None = None
    reference_count: int = 0
    lease_count: int = 0
    observed_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    scan_cursor: str | None = None
    repaired: bool = False
    schema_version: str = RECONCILIATION_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "content_id", canonical_content_id(self.content_id))
        object.__setattr__(self, "provider", bounded_text(self.provider, field_name="provider", maximum=128))
        for field_name in ("classification", "action"):
            value = getattr(self, field_name)
            value = getattr(value, "value", value)
            object.__setattr__(self, field_name, bounded_text(value, field_name=field_name, maximum=128))
        object.__setattr__(self, "reason", bounded_text(self.reason, field_name="reason", maximum=512))
        for field_name in ("database_status", "provider_status"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, bounded_text(value, field_name=field_name, maximum=64))
        if self.size_bytes is not None:
            object.__setattr__(self, "size_bytes", nonnegative_integer(self.size_bytes, field_name="size_bytes"))
        object.__setattr__(self, "reference_count", nonnegative_integer(self.reference_count, field_name="reference_count"))
        object.__setattr__(self, "lease_count", nonnegative_integer(self.lease_count, field_name="lease_count"))
        object.__setattr__(self, "observed_at", aware_utc(self.observed_at, field_name="observed_at"))
        if self.scan_cursor is not None:
            object.__setattr__(self, "scan_cursor", bounded_text(self.scan_cursor, field_name="scan_cursor", maximum=4096))
        if not isinstance(self.repaired, bool):
            raise ValueError("repaired must be boolean")
        if self.schema_version != RECONCILIATION_SCHEMA_VERSION:
            raise ValueError(f"unsupported reconciliation schema version {self.schema_version!r}")

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "content_id": self.content_id,
            "provider": self.provider,
            "classification": self.classification,
            "action": self.action,
            "reason": self.reason,
            "database_status": self.database_status,
            "provider_status": self.provider_status,
            "size_bytes": self.size_bytes,
            "reference_count": self.reference_count,
            "lease_count": self.lease_count,
            "observed_at": self.observed_at.isoformat(),
            "scan_cursor": self.scan_cursor,
            "repaired": self.repaired,
        }


@dataclass(frozen=True)
class ReconciliationReport:
    """Bounded scan result suitable for operator review or a manifest."""

    provider: str
    cursor: str | None
    next_cursor: str | None
    complete: bool
    dry_run: bool
    scanned: int
    entries: tuple[ReconciliationEntry, ...] = ()
    repaired: int = 0
    expired_reservations: int = 0
    error: str | None = None
    schema_version: str = RECONCILIATION_SCHEMA_VERSION
    report_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "provider", bounded_text(self.provider, field_name="provider", maximum=128))
        for field_name in ("cursor", "next_cursor"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, bounded_text(value, field_name=field_name, maximum=4096))
        if not isinstance(self.complete, bool) or not isinstance(self.dry_run, bool):
            raise ValueError("reconciliation completion and dry_run must be boolean")
        object.__setattr__(self, "scanned", nonnegative_integer(self.scanned, field_name="scanned"))
        object.__setattr__(self, "repaired", nonnegative_integer(self.repaired, field_name="repaired"))
        object.__setattr__(self, "expired_reservations", nonnegative_integer(self.expired_reservations, field_name="expired_reservations"))
        if any(not isinstance(entry, ReconciliationEntry) for entry in self.entries):
            raise TypeError("entries must contain ReconciliationEntry values")
        if self.error is not None:
            object.__setattr__(self, "error", bounded_text(self.error, field_name="error", maximum=512))
        if self.schema_version != RECONCILIATION_SCHEMA_VERSION:
            raise ValueError(f"unsupported reconciliation schema version {self.schema_version!r}")
        object.__setattr__(self, "report_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "provider": self.provider,
            "cursor": self.cursor,
            "next_cursor": self.next_cursor,
            "complete": self.complete,
            "dry_run": self.dry_run,
            "scanned": self.scanned,
            "entries": [entry.to_dict() for entry in self.entries],
            "repaired": self.repaired,
            "expired_reservations": self.expired_reservations,
            "error": self.error,
        }

    def to_dict(self) -> dict[str, object]:
        return {**self._unsigned_dict(), "report_digest": self.report_digest}


def _provider_identity_matches(database: BlobRecord, provider: BlobRecord) -> bool:
    return (
        database.blob_id == provider.blob_id
        and database.content_id == provider.content_id
        and database.provider == provider.provider
        and database.provider_key == provider.provider_key
        and database.size_bytes == provider.size_bytes
        and database.retention_mode == provider.retention_mode
        and database.source_occurrence_id == provider.source_occurrence_id
        and database.capture_attempt_id == provider.capture_attempt_id
        and database.created_at == provider.created_at
    )


class ContentStoreReconciler:
    """Compare provider evidence with StateStore state without unsafe cleanup."""

    def __init__(self, state_store: Any, provider: ContentStore) -> None:
        self._state_store = state_store
        self._provider = provider

    @staticmethod
    def _safe_error(exc: BaseException) -> str:
        return f"{type(exc).__name__}: provider operation failed; preserve evidence and retry"

    @staticmethod
    def _entry(
        observation: BlobObservation,
        classification: ReconciliationClass,
        action: ReconciliationAction,
        reason: str,
        database: BlobRecord | None,
    ) -> ReconciliationEntry:
        return ReconciliationEntry(
            content_id=observation.content_id,
            provider=observation.provider,
            classification=classification,
            action=action,
            reason=reason,
            database_status=database.status if database is not None else None,
            provider_status=observation.status,
            size_bytes=database.size_bytes if database is not None else observation.size_bytes,
            reference_count=database.reference_count if database is not None else 0,
            lease_count=database.lease_count if database is not None else 0,
            observed_at=observation.observed_at,
            scan_cursor=observation.scan_cursor,
        )

    async def _classify(self, observation: BlobObservation) -> tuple[ReconciliationEntry, BlobRecord | None]:
        database = await self._state_store.blobs.get(observation.content_id, provider=observation.provider)
        if observation.availability == BlobObservationKind.VERIFIED.value and observation.record is not None:
            provider_record = observation.record
            if database is None:
                identity = await self._state_store.content.get_identity(observation.content_id)
                if identity is not None and identity.integrity_status == "verified" and identity.size_bytes == provider_record.size_bytes:
                    return (
                        self._entry(
                            observation,
                            ReconciliationClass.ORPHANED_PROVIDER,
                            ReconciliationAction.IMPORT_RECORD,
                            "provider record is verified and identity exists but database provenance is absent",
                            None,
                        ),
                        None,
                    )
                return (
                    self._entry(
                        observation,
                        ReconciliationClass.ORPHANED_UNBOUND,
                        ReconciliationAction.QUARANTINE,
                        "verified provider object has no compatible persisted identity",
                        None,
                    ),
                    None,
                )
            if not _provider_identity_matches(database, provider_record):
                return (
                    self._entry(
                        observation,
                        ReconciliationClass.DATABASE_PROVIDER_CONFLICT,
                        ReconciliationAction.QUARANTINE,
                        "database and provider provenance disagree; no overwrite is permitted",
                        database,
                    ),
                    database,
                )
            if database.status != BlobStatus.COMMITTED.value or database.integrity != BlobIntegrity.VERIFIED.value:
                return (
                    self._entry(
                        observation,
                        ReconciliationClass.STALE_DATABASE,
                        ReconciliationAction.IMPORT_RECORD,
                        "provider is verified while the database lifecycle state is stale",
                        database,
                    ),
                    database,
                )
            if database.reference_count == 0 and database.lease_count == 0:
                return (
                    self._entry(
                        observation,
                        ReconciliationClass.UNREFERENCED,
                        ReconciliationAction.PRESERVE,
                        "verified blob has no active reference or lease; deletion is not authorized by reconciliation",
                        database,
                    ),
                    database,
                )
            return (
                self._entry(observation, ReconciliationClass.HEALTHY, ReconciliationAction.NONE, "provider and database agree", database),
                database,
            )

        if observation.availability == BlobObservationKind.ABSENT.value:
            if database is None:
                return (
                    self._entry(observation, ReconciliationClass.ORPHANED_UNBOUND, ReconciliationAction.PRESERVE, "provider reports absence without a database record", None),
                    None,
                )
            return (
                self._entry(observation, ReconciliationClass.MISSING, ReconciliationAction.MARK_MISSING, "database record has no provider payload", database),
                database,
            )
        if observation.availability == BlobObservationKind.CORRUPT.value:
            if database is None:
                return (
                    self._entry(observation, ReconciliationClass.ORPHANED_UNBOUND, ReconciliationAction.QUARANTINE, "corrupt provider object has no database record", None),
                    None,
                )
            return (
                self._entry(observation, ReconciliationClass.CORRUPT, ReconciliationAction.MARK_CORRUPT, "provider bytes or metadata failed verification", database),
                database,
            )
        if observation.status == BlobStatus.STAGING.value:
            return (
                self._entry(observation, ReconciliationClass.ABANDONED_STAGING, ReconciliationAction.PRESERVE, "staging artifact is preserved for bounded operator review", database),
                database,
            )
        if observation.status == BlobStatus.ORPHANED.value:
            return (
                self._entry(observation, ReconciliationClass.ORPHANED_PROVIDER, ReconciliationAction.QUARANTINE, "provider payload has no trusted published metadata", database),
                database,
            )
        return (
            self._entry(observation, ReconciliationClass.UNKNOWN, ReconciliationAction.RETRY, observation.reason or "provider state is indeterminate", database),
            database,
        )

    async def _repair(self, observation: BlobObservation, entry: ReconciliationEntry) -> bool:
        if entry.action not in {
            ReconciliationAction.IMPORT_RECORD.value,
            ReconciliationAction.MARK_MISSING.value,
            ReconciliationAction.MARK_CORRUPT.value,
        }:
            return False
        async with self._state_store.transaction() as transaction:
            persisted = await self._state_store.blobs.observe(observation, transaction=transaction)
            identity = await self._state_store.content.get_identity(observation.content_id)
            if identity is not None:
                replayable = (
                    persisted is not None
                    and persisted.status == BlobStatus.COMMITTED.value
                    and persisted.integrity == BlobIntegrity.VERIFIED.value
                )
                await self._state_store.content.update_managed_status(
                    observation.content_id,
                    blob_retained=replayable,
                    replayable=replayable,
                    transaction=transaction,
                )
        return True

    async def verify(self, content_id: str, *, apply_repairs: bool = False) -> ReconciliationReport:
        """Verify one canonical identity and optionally persist the safe result."""

        canonical = canonical_content_id(content_id)
        observation = await self._provider.verify(canonical)
        entry, _database = await self._classify(observation)
        repaired = 0
        if apply_repairs and await self._repair(observation, entry):
            repaired = 1
            entry = replace(entry, repaired=True)
        return ReconciliationReport(
            provider=self._provider.capabilities.provider,
            cursor=None,
            next_cursor=None,
            complete=True,
            dry_run=not apply_repairs,
            scanned=1,
            entries=(entry,),
            repaired=repaired,
        )

    async def reconcile(
        self,
        *,
        cursor: str | None = None,
        limit: int = 100,
        apply_repairs: bool = False,
    ) -> ReconciliationReport:
        """Run one bounded provider scan with an opaque resumable cursor."""

        if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= 1000:
            raise ValueError("reconciliation limit must be between 1 and 1000")
        if cursor is not None:
            cursor = bounded_text(cursor, field_name="cursor", maximum=4096)
        provider_name = self._provider.capabilities.provider
        if not self._provider.capabilities.supports_reconciliation:
            return ReconciliationReport(
                provider=provider_name,
                cursor=cursor,
                next_cursor=None,
                complete=False,
                dry_run=not apply_repairs,
                scanned=0,
                error="provider reconciliation is unsupported; preserve state and do not infer absence",
            )
        try:
            observations = await self._provider.reconcile(cursor=cursor, limit=limit)
        except (ContentStoreError, OSError, ValueError) as exc:
            return ReconciliationReport(
                provider=provider_name,
                cursor=cursor,
                next_cursor=None,
                complete=False,
                dry_run=not apply_repairs,
                scanned=0,
                error=self._safe_error(exc),
            )

        complete = len(observations) < limit
        next_cursor = observations[-1].scan_cursor if observations and not complete else None
        entries: list[ReconciliationEntry] = []
        observation_by_content: dict[str, BlobObservation] = {}
        for observation in observations:
            verified_observation = observation
            if observation.availability == BlobObservationKind.UNKNOWN.value and observation.status == BlobStatus.COMMITTED.value:
                try:
                    verified_observation = replace(
                        await self._provider.verify(observation.content_id),
                        scan_cursor=observation.scan_cursor,
                    )
                except (ContentStoreError, OSError, ValueError) as exc:
                    verified_observation = replace(
                        observation,
                        reason=self._safe_error(exc),
                    )
            observation_by_content[verified_observation.content_id] = verified_observation
            entry, _database = await self._classify(verified_observation)
            entries.append(entry)

        # Only a completed provider listing can prove an object was not seen.
        # A bounded database page prevents an unbounded repair operation.
        database_records = await self._state_store.blobs.list(provider=provider_name, limit=1000)
        if complete:
            for database in database_records:
                if database.content_id in observation_by_content:
                    continue
                try:
                    observation = await self._provider.verify(database.content_id)
                except (ContentStoreError, OSError, ValueError) as exc:
                    observation = BlobObservation(
                        database.content_id,
                        provider_name,
                        BlobObservationKind.UNKNOWN,
                        status=database.status,
                        size_bytes=database.size_bytes,
                        reason=self._safe_error(exc),
                    )
                entry, _database = await self._classify(observation)
                entries.append(entry)
                observation_by_content[observation.content_id] = observation

        repaired = 0
        if apply_repairs:
            for index, entry in enumerate(entries):
                observation = observation_by_content.get(entry.content_id)
                if observation is None:
                    continue
                if await self._repair(observation, entry):
                    entries[index] = replace(entry, repaired=True)
                    repaired += 1
            async with self._state_store.transaction() as transaction:
                expired = await self._state_store.blobs.reconcile_reservations(transaction=transaction)
        else:
            expired = 0
        if not complete and observations and next_cursor is None:
            return ReconciliationReport(
                provider=provider_name,
                cursor=cursor,
                next_cursor=None,
                complete=False,
                dry_run=not apply_repairs,
                scanned=len(observations),
                entries=tuple(entries),
                repaired=repaired,
                expired_reservations=expired,
                error="provider did not return a resumable scan cursor; preserve the partial scan",
            )
        return ReconciliationReport(
            provider=provider_name,
            cursor=cursor,
            next_cursor=next_cursor,
            complete=complete,
            dry_run=not apply_repairs,
            scanned=len(observations),
            entries=tuple(entries),
            repaired=repaired,
            expired_reservations=expired,
        )

    @staticmethod
    def write_manifest(report: ReconciliationReport, path: str | Path) -> Path:
        """Publish one private, no-overwrite reconciliation manifest."""

        target = Path(path).expanduser()
        if not target.parent.is_dir():
            raise ValueError("reconciliation manifest parent must already exist")
        payload = json.dumps(report.to_dict(), ensure_ascii=True, sort_keys=True, indent=2).encode("utf-8")
        temporary = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
        descriptor = -1
        try:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            offset = 0
            while offset < len(payload):
                written = os.write(descriptor, payload[offset:])
                if written <= 0:
                    raise OSError("manifest write made no progress")
                offset += written
            os.fsync(descriptor)
        except BaseException:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        try:
            os.link(temporary, target, follow_symlinks=False)
        except BaseException:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            # The no-replace publication is already authoritative. Preserve
            # the temporary for bounded cleanup if unlinking is interrupted.
            pass
        return target


__all__ = [
    "ContentStoreReconciler",
    "RECONCILIATION_SCHEMA_VERSION",
    "ReconciliationClass",
    "ReconciliationEntry",
    "ReconciliationReport",
]
