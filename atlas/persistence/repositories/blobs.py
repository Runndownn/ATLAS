"""SQLite authority for managed-byte provenance, references, leases, and quotas."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from atlas.artifacts import (
    BlobIntegrity,
    BlobIntegrityError,
    BlobObservation,
    BlobObservationKind,
    BlobRecord,
    BlobStatus,
    QuotaDecision,
    QuotaLimit,
    QuotaReservationState,
    canonical_content_id,
)
from atlas.artifacts.store import BlobLease, QuotaError
from atlas.models.contracts import bounded_text, document_digest, nonnegative_integer
from atlas.persistence.base import Transaction
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.persistence.sqlite_repositories import _connection_for_write


_BLOB_COLUMNS = (
    "blob_id",
    "content_id",
    "provider",
    "provider_key",
    "status",
    "integrity",
    "size_bytes",
    "retention_mode",
    "source_occurrence_id",
    "capture_attempt_id",
    "created_at",
    "updated_at",
    "verified_at",
    "reference_count",
    "lease_count",
    "schema_version",
    "record_digest",
)


def _timestamp(value: str | datetime) -> datetime:
    return value if isinstance(value, datetime) else datetime.fromisoformat(value)


def _row_blob(row: sqlite3.Row) -> BlobRecord:
    return BlobRecord(
        blob_id=row["blob_id"],
        content_id=row["content_id"],
        provider=row["provider"],
        provider_key=row["provider_key"],
        status=row["status"],
        integrity=row["integrity"],
        size_bytes=row["size_bytes"],
        retention_mode=row["retention_mode"],
        source_occurrence_id=row["source_occurrence_id"],
        capture_attempt_id=row["capture_attempt_id"],
        created_at=_timestamp(row["created_at"]),
        updated_at=_timestamp(row["updated_at"]),
        verified_at=_timestamp(row["verified_at"]) if row["verified_at"] else None,
        reference_count=row["reference_count"],
        lease_count=row["lease_count"],
        schema_version=row["schema_version"],
        record_digest=row["record_digest"],
    )


def _bounded_page(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= 1000:
        raise ValueError("blob limit must be between 1 and 1000")
    return limit


def _record_values(record: BlobRecord) -> tuple[object, ...]:
    payload = record.to_dict()
    return tuple(payload[column] for column in _BLOB_COLUMNS)


def _same_blob_identity(left: BlobRecord, right: BlobRecord) -> bool:
    return (
        left.blob_id == right.blob_id
        and left.content_id == right.content_id
        and left.provider == right.provider
        and left.provider_key == right.provider_key
        and left.size_bytes == right.size_bytes
        and left.retention_mode == right.retention_mode
        and left.source_occurrence_id == right.source_occurrence_id
        and left.capture_attempt_id == right.capture_attempt_id
        and left.created_at == right.created_at
    )


class SQLiteBlobRepository:
    """Persist only typed provider evidence inside StateStore transactions."""

    def __init__(self, store: Any) -> None:
        self._store = store

    @staticmethod
    def _validate_provider(provider: str) -> str:
        return bounded_text(provider, field_name="provider", maximum=128)

    def _read_blob(self, connection: sqlite3.Connection, content_id: str, provider: str) -> BlobRecord | None:
        row = connection.execute(
            "SELECT * FROM atlas_blob_records WHERE content_id = ? AND provider = ?",
            (canonical_content_id(content_id), self._validate_provider(provider)),
        ).fetchone()
        return None if row is None else _row_blob(row)

    def _counts(self, connection: sqlite3.Connection, record: BlobRecord) -> tuple[int, int]:
        reference_count = int(
            connection.execute(
                "SELECT COUNT(*) FROM atlas_blob_references WHERE content_id = ? AND provider = ? AND active = 1",
                (record.content_id, record.provider),
            ).fetchone()[0]
        )
        lease_count = int(
            connection.execute(
                """
                SELECT COUNT(*) FROM atlas_blob_leases
                WHERE content_id = ? AND provider = ? AND released_at IS NULL AND expires_at > ?
                """,
                (record.content_id, record.provider, datetime.now(UTC).isoformat()),
            ).fetchone()[0]
        )
        return reference_count, lease_count

    def _with_counts(self, connection: sqlite3.Connection, record: BlobRecord) -> BlobRecord:
        references, leases = self._counts(connection, record)
        if references == record.reference_count and leases == record.lease_count:
            return record
        return replace(record, reference_count=references, lease_count=leases, record_digest="")

    def _write_record(self, connection: sqlite3.Connection, record: BlobRecord, *, existing: BlobRecord | None) -> None:
        if existing is None:
            placeholders = ", ".join("?" for _ in _BLOB_COLUMNS)
            columns = ", ".join(_BLOB_COLUMNS)
            connection.execute(
                f"INSERT INTO atlas_blob_records ({columns}) VALUES ({placeholders})",
                _record_values(record),
            )
            return
        assignments = ", ".join(f"{column} = ?" for column in _BLOB_COLUMNS if column != "blob_id")
        values = tuple(record.to_dict()[column] for column in _BLOB_COLUMNS if column != "blob_id") + (record.blob_id,)
        cursor = connection.execute(
            f"UPDATE atlas_blob_records SET {assignments} WHERE blob_id = ?",
            values,
        )
        if cursor.rowcount != 1:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="blob.update",
                retryable=False,
                reason="blob record disappeared during update",
            )

    async def get(self, content_id: str, *, provider: str = "local") -> BlobRecord | None:
        connection = self._store._read_connection()
        record = self._read_blob(connection, content_id, provider)
        return None if record is None else self._with_counts(connection, record)

    async def upsert(self, record: BlobRecord, *, transaction: Transaction) -> BlobRecord:
        if not isinstance(record, BlobRecord):
            raise TypeError("record must be a BlobRecord")
        connection = _connection_for_write(transaction)
        identity_row = connection.execute(
            "SELECT integrity_status FROM atlas_content_identities WHERE content_id = ?",
            (record.content_id,),
        ).fetchone()
        if identity_row is None:
            raise BlobIntegrityError("blob record requires a persisted content identity")
        if record.status == BlobStatus.COMMITTED.value and identity_row[0] != "verified":
            raise BlobIntegrityError("committed blob requires a verified content identity")
        existing = self._read_blob(connection, record.content_id, record.provider)
        if existing is not None and not _same_blob_identity(existing, record):
            raise BlobIntegrityError("blob identity or provenance conflicts with retained state")
        normalized = self._with_counts(connection, record)
        try:
            self._write_record(connection, normalized, existing=existing)
        except sqlite3.IntegrityError as exc:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="blob.upsert",
                retryable=False,
                reason="blob provider identity or record digest conflicts with retained state",
            ) from exc
        return normalized

    def _append_observation(self, connection: sqlite3.Connection, observation: BlobObservation) -> None:
        payload = {
            "content_id": observation.content_id,
            "provider": observation.provider,
            "availability": observation.availability,
            "status": observation.status,
            "size_bytes": observation.size_bytes,
            "reason": observation.reason,
            "observed_at": observation.observed_at.isoformat(),
            "schema_version": observation.schema_version,
        }
        connection.execute(
            """
            INSERT OR IGNORE INTO atlas_blob_integrity_events (
                event_id, content_id, provider, availability, status, size_bytes,
                reason, observed_at, schema_version, event_digest
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uuid4().hex,
                observation.content_id,
                observation.provider,
                observation.availability,
                observation.status,
                observation.size_bytes,
                observation.reason,
                observation.observed_at.isoformat(),
                observation.schema_version,
                document_digest(payload),
            ),
        )

    async def observe(self, observation: BlobObservation, *, transaction: Transaction) -> BlobRecord | None:
        if not isinstance(observation, BlobObservation):
            raise TypeError("observation must be a BlobObservation")
        connection = _connection_for_write(transaction)
        existing = self._read_blob(connection, observation.content_id, observation.provider)
        persisted: BlobRecord | None = None
        if observation.availability == BlobObservationKind.VERIFIED.value:
            if observation.record is None:
                raise BlobIntegrityError("verified observation requires its provider record")
            persisted = await self.upsert(observation.record, transaction=transaction)
        elif existing is not None and observation.availability in {
            BlobObservationKind.ABSENT.value,
            BlobObservationKind.CORRUPT.value,
        }:
            status = (
                BlobStatus.MISSING
                if observation.availability == BlobObservationKind.ABSENT.value
                else BlobStatus.CORRUPT
            )
            integrity = BlobIntegrity.ABSENT if status is BlobStatus.MISSING else BlobIntegrity.CORRUPT
            updated = replace(
                existing,
                status=status,
                integrity=integrity,
                # The identity-sized allocation is immutable.  A corrupt
                # provider observation may report a different on-disk size,
                # but that measured value belongs in the evidence event, not
                # in the durable blob identity.
                size_bytes=existing.size_bytes,
                updated_at=observation.observed_at,
                verified_at=None,
                record_digest="",
            )
            persisted = await self.upsert(updated, transaction=transaction)
        elif existing is not None and observation.availability == BlobObservationKind.UNKNOWN.value and observation.status in {
            BlobStatus.ORPHANED.value,
            BlobStatus.STAGING.value,
            BlobStatus.DELETING.value,
        }:
            updated = replace(
                existing,
                status=observation.status,
                integrity=BlobIntegrity.UNKNOWN,
                updated_at=observation.observed_at,
                verified_at=None,
                record_digest="",
            )
            persisted = await self.upsert(updated, transaction=transaction)
        elif existing is not None:
            persisted = self._with_counts(connection, existing)
        self._append_observation(connection, observation)
        return persisted

    def _ensure_quota_policy(self, connection: sqlite3.Connection, limit: QuotaLimit, *, now: datetime) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM atlas_blob_quota_policies WHERE scope = ? AND scope_id = ?",
            (limit.scope, limit.scope_id),
        ).fetchone()
        if row is not None:
            if int(row["limit_bytes"]) != limit.limit_bytes:
                raise QuotaError("quota policy changed while a reservation was being evaluated")
            return row
        connection.execute(
            """
            INSERT INTO atlas_blob_quota_policies
                (scope, scope_id, limit_bytes, used_bytes, reserved_bytes, state_version, updated_at, schema_version)
            VALUES (?, ?, ?, 0, 0, 0, ?, '1.0')
            """,
            (limit.scope, limit.scope_id, limit.limit_bytes, now.isoformat()),
        )
        row = connection.execute(
            "SELECT * FROM atlas_blob_quota_policies WHERE scope = ? AND scope_id = ?",
            (limit.scope, limit.scope_id),
        ).fetchone()
        assert row is not None
        return row

    async def reserve(
        self,
        content_id: str,
        provider: str,
        size_bytes: int,
        *,
        limits: tuple[QuotaLimit, ...] = (),
        ttl_seconds: int = 900,
        transaction: Transaction,
    ) -> QuotaDecision:
        canonical = canonical_content_id(content_id)
        provider = self._validate_provider(provider)
        size = nonnegative_integer(size_bytes, field_name="size_bytes")
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        connection = _connection_for_write(transaction)
        existing = self._read_blob(connection, canonical, provider)
        if existing is not None and existing.status == BlobStatus.COMMITTED.value and existing.integrity == BlobIntegrity.VERIFIED.value:
            if existing.size_bytes != size:
                raise BlobIntegrityError("existing blob size conflicts with requested identity size")
            return QuotaDecision(True, "already_captured", size, deduplicated=True)
        normalized_limits = tuple(limits)
        if len({(item.scope, item.scope_id) for item in normalized_limits}) != len(normalized_limits):
            raise ValueError("quota limits must have unique scopes")
        if not normalized_limits:
            return QuotaDecision(True, "unbounded", size)
        now = datetime.now(UTC)
        available: list[tuple[str, str, int]] = []
        for limit in normalized_limits:
            row = self._ensure_quota_policy(connection, limit, now=now)
            available_bytes = int(row["limit_bytes"]) - int(row["used_bytes"]) - int(row["reserved_bytes"])
            available.append((limit.scope, limit.scope_id, max(0, available_bytes)))
        if any(size > available_bytes for _scope, _scope_id, available_bytes in available):
            return QuotaDecision(False, "quota_exceeded", size, available_by_scope=tuple(available))
        reservation_id = uuid4().hex
        expires_at = now + timedelta(seconds=ttl_seconds)
        for limit in normalized_limits:
            connection.execute(
                """
                INSERT INTO atlas_blob_quota_reservations (
                    reservation_id, scope, scope_id, content_id, provider,
                    bytes_reserved, state, created_at, expires_at, finalized_at, schema_version
                ) VALUES (?, ?, ?, ?, ?, ?, 'reserved', ?, ?, NULL, '1.0')
                """,
                (
                    reservation_id,
                    limit.scope,
                    limit.scope_id,
                    canonical,
                    provider,
                    size,
                    now.isoformat(),
                    expires_at.isoformat(),
                ),
            )
            connection.execute(
                """
                UPDATE atlas_blob_quota_policies
                SET reserved_bytes = reserved_bytes + ?, state_version = state_version + 1, updated_at = ?
                WHERE scope = ? AND scope_id = ?
                """,
                (size, now.isoformat(), limit.scope, limit.scope_id),
            )
        return QuotaDecision(True, "reserved", size, reservation_id=reservation_id, available_by_scope=tuple(available), expires_at=expires_at)

    async def finalize_reservation(
        self,
        reservation_id: str,
        *,
        committed: bool,
        actual_size: int | None = None,
        transaction: Transaction,
    ) -> None:
        reservation_id = bounded_text(reservation_id, field_name="reservation_id", maximum=256)
        if not isinstance(committed, bool):
            raise ValueError("committed must be boolean")
        if actual_size is not None:
            actual_size = nonnegative_integer(actual_size, field_name="actual_size")
        connection = _connection_for_write(transaction)
        rows = connection.execute(
            "SELECT * FROM atlas_blob_quota_reservations WHERE reservation_id = ? ORDER BY scope, scope_id",
            (reservation_id,),
        ).fetchall()
        if not rows:
            return
        states = {row["state"] for row in rows}
        if states != {QuotaReservationState.RESERVED.value}:
            return
        expected = int(rows[0]["bytes_reserved"])
        if any(int(row["bytes_reserved"]) != expected for row in rows):
            raise QuotaError("quota reservation scopes disagree on reserved bytes")
        if committed and actual_size is not None and actual_size > expected:
            raise QuotaError("committed blob exceeded its durable quota reservation")
        now = datetime.now(UTC)
        new_state = QuotaReservationState.COMMITTED.value if committed else QuotaReservationState.RELEASED.value
        for row in rows:
            delta_used = actual_size if committed and actual_size is not None else expected if committed else 0
            connection.execute(
                """
                UPDATE atlas_blob_quota_policies
                SET used_bytes = used_bytes + ?, reserved_bytes = reserved_bytes - ?,
                    state_version = state_version + 1, updated_at = ?
                WHERE scope = ? AND scope_id = ?
                """,
                (delta_used, expected, now.isoformat(), row["scope"], row["scope_id"]),
            )
            connection.execute(
                """
                UPDATE atlas_blob_quota_reservations
                SET state = ?, finalized_at = ?
                WHERE reservation_id = ? AND scope = ? AND scope_id = ?
                """,
                (new_state, now.isoformat(), reservation_id, row["scope"], row["scope_id"]),
            )

    async def reconcile_reservations(self, *, transaction: Transaction, now: datetime | None = None) -> int:
        connection = _connection_for_write(transaction)
        current = (now or datetime.now(UTC)).astimezone(UTC)
        rows = connection.execute(
            "SELECT DISTINCT reservation_id FROM atlas_blob_quota_reservations WHERE state = 'reserved' AND expires_at <= ?",
            (current.isoformat(),),
        ).fetchall()
        count = 0
        for row in rows:
            reservation_id = row["reservation_id"]
            reservation_rows = connection.execute(
                "SELECT * FROM atlas_blob_quota_reservations WHERE reservation_id = ? AND state = 'reserved'",
                (reservation_id,),
            ).fetchall()
            for reservation in reservation_rows:
                connection.execute(
                    """
                    UPDATE atlas_blob_quota_policies
                    SET reserved_bytes = reserved_bytes - ?, state_version = state_version + 1, updated_at = ?
                    WHERE scope = ? AND scope_id = ?
                    """,
                    (reservation["bytes_reserved"], current.isoformat(), reservation["scope"], reservation["scope_id"]),
                )
                connection.execute(
                    """
                    UPDATE atlas_blob_quota_reservations
                    SET state = 'expired', finalized_at = ?
                    WHERE reservation_id = ? AND scope = ? AND scope_id = ?
                    """,
                    (current.isoformat(), reservation_id, reservation["scope"], reservation["scope_id"]),
                )
            count += 1
        return count

    async def add_reference(
        self,
        content_id: str,
        provider: str,
        *,
        reference_id: str,
        owner_id: str,
        reference_kind: str,
        transaction: Transaction,
    ) -> BlobRecord:
        connection = _connection_for_write(transaction)
        provider = self._validate_provider(provider)
        reference_id = bounded_text(reference_id, field_name="reference_id", maximum=256)
        owner_id = bounded_text(owner_id, field_name="owner_id", maximum=256)
        reference_kind = bounded_text(reference_kind, field_name="reference_kind", maximum=128)
        record = self._read_blob(connection, content_id, provider)
        if record is None or record.status != BlobStatus.COMMITTED.value or record.integrity != BlobIntegrity.VERIFIED.value:
            raise BlobIntegrityError("references require a committed verified blob")
        existing = connection.execute(
            "SELECT * FROM atlas_blob_references WHERE reference_id = ?",
            (reference_id,),
        ).fetchone()
        now = datetime.now(UTC)
        if existing is not None:
            if (existing["content_id"], existing["provider"], existing["owner_id"], existing["reference_kind"]) != (record.content_id, provider, owner_id, reference_kind):
                raise BlobIntegrityError("reference identity conflicts with retained state")
            if int(existing["active"]) == 0:
                connection.execute(
                    "UPDATE atlas_blob_references SET active = 1, released_at = NULL WHERE reference_id = ?",
                    (reference_id,),
                )
        else:
            unique = connection.execute(
                """
                SELECT reference_id, active FROM atlas_blob_references
                WHERE content_id = ? AND provider = ? AND owner_id = ? AND reference_kind = ?
                """,
                (record.content_id, provider, owner_id, reference_kind),
            ).fetchone()
            if unique is not None:
                if int(unique["active"]) == 0:
                    connection.execute("UPDATE atlas_blob_references SET active = 1, released_at = NULL WHERE reference_id = ?", (unique["reference_id"],))
            else:
                connection.execute(
                    """
                    INSERT INTO atlas_blob_references
                        (reference_id, content_id, provider, owner_id, reference_kind, active, created_at, released_at, schema_version)
                    VALUES (?, ?, ?, ?, ?, 1, ?, NULL, '1.0')
                    """,
                    (reference_id, record.content_id, provider, owner_id, reference_kind, now.isoformat()),
                )
        refreshed = self._with_counts(connection, record)
        self._write_record(connection, refreshed, existing=record)
        return refreshed

    async def release_reference(self, reference_id: str, *, transaction: Transaction) -> BlobRecord | None:
        connection = _connection_for_write(transaction)
        reference_id = bounded_text(reference_id, field_name="reference_id", maximum=256)
        row = connection.execute(
            "SELECT * FROM atlas_blob_references WHERE reference_id = ?",
            (reference_id,),
        ).fetchone()
        if row is None:
            return None
        if int(row["active"]):
            connection.execute(
                "UPDATE atlas_blob_references SET active = 0, released_at = ? WHERE reference_id = ?",
                (datetime.now(UTC).isoformat(), reference_id),
            )
        record = self._read_blob(connection, row["content_id"], row["provider"])
        if record is None:
            return None
        refreshed = self._with_counts(connection, record)
        self._write_record(connection, refreshed, existing=record)
        return refreshed

    async def acquire_lease(
        self,
        content_id: str,
        provider: str,
        *,
        owner_id: str,
        ttl_seconds: int,
        transaction: Transaction,
    ) -> BlobLease:
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        connection = _connection_for_write(transaction)
        provider = self._validate_provider(provider)
        owner_id = bounded_text(owner_id, field_name="owner_id", maximum=256)
        record = self._read_blob(connection, content_id, provider)
        if record is None or record.status != BlobStatus.COMMITTED.value or record.integrity != BlobIntegrity.VERIFIED.value:
            raise BlobIntegrityError("leases require a committed verified blob")
        lease = BlobLease(
            lease_id=uuid4().hex,
            content_id=record.content_id,
            owner_id=owner_id,
            expires_at=datetime.now(UTC) + timedelta(seconds=ttl_seconds),
        )
        connection.execute(
            """
            INSERT INTO atlas_blob_leases
                (lease_id, content_id, provider, owner_id, expires_at, released_at, schema_version)
            VALUES (?, ?, ?, ?, ?, NULL, '1.0')
            """,
            (lease.lease_id, lease.content_id, provider, lease.owner_id, lease.expires_at.isoformat()),
        )
        refreshed = self._with_counts(connection, record)
        self._write_record(connection, refreshed, existing=record)
        return lease

    async def release_lease(self, lease_id: str, *, transaction: Transaction) -> BlobRecord | None:
        connection = _connection_for_write(transaction)
        lease_id = bounded_text(lease_id, field_name="lease_id", maximum=256)
        row = connection.execute(
            "SELECT * FROM atlas_blob_leases WHERE lease_id = ?",
            (lease_id,),
        ).fetchone()
        if row is None:
            return None
        if row["released_at"] is None:
            connection.execute(
                "UPDATE atlas_blob_leases SET released_at = ? WHERE lease_id = ?",
                (datetime.now(UTC).isoformat(), lease_id),
            )
        record = self._read_blob(connection, row["content_id"], row["provider"])
        if record is None:
            return None
        refreshed = self._with_counts(connection, record)
        self._write_record(connection, refreshed, existing=record)
        return refreshed

    async def list(self, *, provider: str | None = None, status: str | None = None, limit: int = 1000) -> list[BlobRecord]:
        limit = _bounded_page(limit)
        if provider is not None:
            provider = self._validate_provider(provider)
        if status is not None:
            status = bounded_text(status, field_name="status", maximum=64)
        rows = self._store._read_connection().execute(
            """
            SELECT * FROM atlas_blob_records
            WHERE (? IS NULL OR provider = ?) AND (? IS NULL OR status = ?)
            ORDER BY updated_at DESC, blob_id DESC LIMIT ?
            """,
            (provider, provider, status, status, limit),
        ).fetchall()
        connection = self._store._read_connection()
        return [self._with_counts(connection, _row_blob(row)) for row in rows]


__all__ = ["SQLiteBlobRepository"]
