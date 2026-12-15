"""SQLite persistence for canonical content identities and read links."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from atlas.artifacts import (
    ContentCaptureStatus,
    ContentIntegrityStatus,
    ContentIdentity,
    ContentMutationResult,
    ContentIntegrityError,
    OccurrenceContentLink,
    OccurrenceContentLinkPage,
)
from atlas.persistence.base import Transaction
from atlas.persistence.sqlite_repositories import _connection_for_write


def _row_identity(row: sqlite3.Row) -> ContentIdentity:
    return ContentIdentity(
        content_id=row["content_id"],
        algorithm=row["algorithm"],
        digest=row["digest"],
        size_bytes=row["size_bytes"],
        first_verified_at=datetime.fromisoformat(row["first_verified_at"]),
        last_verified_at=datetime.fromisoformat(row["last_verified_at"]),
        secondary_algorithm=row["secondary_algorithm"],
        secondary_digest=row["secondary_digest"],
        verification_count=row["verification_count"],
        integrity_status=ContentIntegrityStatus(row["integrity_status"]),
        blob_retained=bool(row["blob_retained"]),
        replayable=bool(row["replayable"]),
        schema_version=row["schema_version"],
    )


def _row_link(row: sqlite3.Row) -> OccurrenceContentLink:
    return OccurrenceContentLink(
        link_id=row["link_id"],
        occurrence_id=row["occurrence_id"],
        attempt_id=row["attempt_id"],
        content_id=row["content_id"],
        error_reason=row["error_reason"],
        read_started_at=datetime.fromisoformat(row["read_started_at"]),
        read_completed_at=(datetime.fromisoformat(row["read_completed_at"]) if row["read_completed_at"] else None),
        start_size_bytes=row["start_size_bytes"],
        end_size_bytes=row["end_size_bytes"],
        start_modified_time_ns=row["start_modified_time_ns"],
        end_modified_time_ns=row["end_modified_time_ns"],
        start_device_id=row["start_device_id"],
        start_inode=row["start_inode"],
        end_device_id=row["end_device_id"],
        end_inode=row["end_inode"],
        mutation_result=ContentMutationResult(row["mutation_result"]),
        capture_status=ContentCaptureStatus(row["capture_status"]),
        algorithm_version=row["algorithm_version"],
        config_digest=row["config_digest"],
        created_at=datetime.fromisoformat(row["created_at"]),
        schema_version=row["schema_version"],
    )


def _identity_immutable_projection(identity: ContentIdentity) -> tuple[Any, ...]:
    return (
        identity.content_id,
        identity.algorithm,
        identity.digest,
        identity.size_bytes,
        identity.secondary_algorithm,
        identity.secondary_digest,
        identity.schema_version,
    )


class SQLiteContentRepository:
    """Own content identity/link writes inside the StateStore boundary."""

    def __init__(self, store: Any) -> None:
        self._store = store

    async def get_identity(self, content_id: str) -> ContentIdentity | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_content_identities WHERE content_id = ?", (content_id,)
        ).fetchone()
        return None if row is None else _row_identity(row)

    async def get_identity_by_digest(self, algorithm: str, digest: str) -> ContentIdentity | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_content_identities WHERE algorithm = ? AND digest = ?",
            (algorithm, digest),
        ).fetchone()
        return None if row is None else _row_identity(row)

    async def create_or_get_identity(
        self,
        identity: ContentIdentity,
        *,
        transaction: Transaction,
    ) -> ContentIdentity:
        connection = _connection_for_write(transaction)
        existing = connection.execute(
            "SELECT * FROM atlas_content_identities WHERE content_id = ?", (identity.content_id,)
        ).fetchone()
        if existing is not None:
            current = _row_identity(existing)
            if _identity_immutable_projection(current) != _identity_immutable_projection(identity):
                raise ContentIntegrityError("content identity conflicts with an existing immutable record")
            return current
        try:
            connection.execute(
                """
                INSERT INTO atlas_content_identities (
                    content_id, algorithm, digest, size_bytes, first_verified_at,
                    last_verified_at, secondary_algorithm, secondary_digest,
                    verification_count, integrity_status, blob_retained, replayable,
                    schema_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    identity.content_id,
                    identity.algorithm,
                    identity.digest,
                    identity.size_bytes,
                    identity.first_verified_at.isoformat(),
                    identity.last_verified_at.isoformat(),
                    identity.secondary_algorithm,
                    identity.secondary_digest,
                    identity.verification_count,
                    identity.integrity_status,
                    int(identity.blob_retained),
                    int(identity.replayable),
                    identity.schema_version,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ContentIntegrityError("content identity could not be persisted") from exc
        return identity

    async def update_managed_status(
        self,
        content_id: str,
        *,
        blob_retained: bool,
        replayable: bool,
        transaction: Transaction,
    ) -> ContentIdentity:
        """Update only provider-derived retention flags for one identity."""

        if not isinstance(blob_retained, bool) or not isinstance(replayable, bool):
            raise ValueError("managed-byte status flags must be boolean")
        if replayable and not blob_retained:
            raise ValueError("replayable identity status requires retained bytes")
        connection = _connection_for_write(transaction)
        current_row = connection.execute(
            "SELECT * FROM atlas_content_identities WHERE content_id = ?",
            (content_id,),
        ).fetchone()
        if current_row is None:
            raise ContentIntegrityError("cannot update managed-byte status for an unknown identity")
        current = _row_identity(current_row)
        if replayable and current.integrity_status != ContentIntegrityStatus.VERIFIED.value:
            raise ContentIntegrityError("unverified identity cannot claim managed-byte replayability")
        connection.execute(
            """
            UPDATE atlas_content_identities
            SET blob_retained = ?, replayable = ?, last_verified_at = ?
            WHERE content_id = ?
            """,
            (int(blob_retained), int(replayable), current.last_verified_at.isoformat(), content_id),
        )
        updated = connection.execute(
            "SELECT * FROM atlas_content_identities WHERE content_id = ?",
            (content_id,),
        ).fetchone()
        assert updated is not None
        return _row_identity(updated)

    async def get_occurrence_link(self, occurrence_id: str, attempt_id: str) -> OccurrenceContentLink | None:
        row = self._store._read_connection().execute(
            """
            SELECT * FROM atlas_occurrence_content_links
            WHERE occurrence_id = ? AND attempt_id = ?
            """,
            (occurrence_id, attempt_id),
        ).fetchone()
        return None if row is None else _row_link(row)

    async def append_occurrence_link(
        self,
        link: OccurrenceContentLink,
        *,
        transaction: Transaction,
    ) -> None:
        connection = _connection_for_write(transaction)
        existing = connection.execute(
            """
            SELECT * FROM atlas_occurrence_content_links
            WHERE occurrence_id = ? AND attempt_id = ?
            """,
            (link.occurrence_id, link.attempt_id),
        ).fetchone()
        if existing is not None:
            if _row_link(existing) != link:
                raise ContentIntegrityError("occurrence/read attempt already has a conflicting content link")
            return
        try:
            connection.execute(
                """
                INSERT INTO atlas_occurrence_content_links (
                    link_id, occurrence_id, content_id, attempt_id,
                    error_reason, read_started_at, read_completed_at, start_size_bytes,
                    end_size_bytes, start_modified_time_ns, end_modified_time_ns,
                    start_device_id, start_inode, end_device_id, end_inode,
                    mutation_result, capture_status, algorithm_version,
                    config_digest, created_at, schema_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    link.link_id,
                    link.occurrence_id,
                    link.content_id,
                    link.attempt_id,
                    link.error_reason,
                    link.read_started_at.isoformat(),
                    link.read_completed_at.isoformat() if link.read_completed_at else None,
                    link.start_size_bytes,
                    link.end_size_bytes,
                    link.start_modified_time_ns,
                    link.end_modified_time_ns,
                    link.start_device_id,
                    link.start_inode,
                    link.end_device_id,
                    link.end_inode,
                    link.mutation_result,
                    link.capture_status,
                    link.algorithm_version,
                    link.config_digest,
                    link.created_at.isoformat(),
                    link.schema_version,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ContentIntegrityError("occurrence content link could not be persisted") from exc

    async def list_occurrence_links(self, occurrence_id: str) -> list[OccurrenceContentLink]:
        rows = self._store._read_connection().execute(
            """
            SELECT * FROM atlas_occurrence_content_links
            WHERE occurrence_id = ? ORDER BY created_at, link_id
            """,
            (occurrence_id,),
        ).fetchall()
        return [_row_link(row) for row in rows]

    async def list_occurrence_links_by_content(
        self,
        content_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
        algorithm_version: str | None = None,
        config_digest: str | None = None,
    ) -> OccurrenceContentLinkPage:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        if (algorithm_version is None) != (config_digest is None):
            raise ValueError("algorithm_version and config_digest must be supplied together")
        clauses = ["content_id = ?", "capture_status = 'verified'"]
        values: list[object] = [content_id]
        if algorithm_version is not None and config_digest is not None:
            clauses.extend(["algorithm_version = ?", "config_digest = ?"])
            values.extend([algorithm_version, config_digest])
        where = " AND ".join(clauses)
        connection = self._store._read_connection()
        total = int(connection.execute(f"SELECT COUNT(*) FROM atlas_occurrence_content_links WHERE {where}", values).fetchone()[0])
        rows = connection.execute(
            f"""
            SELECT * FROM atlas_occurrence_content_links
            WHERE {where}
            ORDER BY created_at, link_id
            LIMIT ? OFFSET ?
            """,
            [*values, limit, offset],
        ).fetchall()
        return OccurrenceContentLinkPage(
            links=tuple(_row_link(row) for row in rows),
            total=total,
            offset=offset,
            limit=limit,
        )


__all__ = ["SQLiteContentRepository"]
