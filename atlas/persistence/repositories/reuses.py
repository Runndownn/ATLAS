"""SQLite persistence for exact-key structural report use provenance."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from atlas.artifacts import (
    ContentIntegrityStatus,
    StructuralReuseError,
    StructuralReuseKey,
    StructuralReuseRecord,
)
from atlas.persistence.base import Transaction
from atlas.persistence.sqlite_repositories import _connection_for_write


_COLUMNS = (
    "reuse_id",
    "report_id",
    "reuse_key",
    "parent_content_id",
    "inspector_name",
    "inspector_version",
    "operation_version",
    "config_digest",
    "policy_digest",
    "schema_version",
    "deterministic",
    "capability_version",
    "occurrence_id",
    "generation_id",
    "source_root_id",
    "job_id",
    "phase_run_id",
    "attempt_id",
    "used_at",
    "record_digest",
)


def _row_record(row: sqlite3.Row) -> StructuralReuseRecord:
    key = StructuralReuseKey(
        parent_content_id=row["parent_content_id"],
        inspector_name=row["inspector_name"],
        inspector_version=row["inspector_version"],
        operation_version=row["operation_version"],
        config_digest=row["config_digest"],
        policy_digest=row["policy_digest"],
        schema_version=row["schema_version"],
        deterministic=bool(row["deterministic"]),
        capability_version=row["capability_version"],
    )
    return StructuralReuseRecord(
        report_id=row["report_id"],
        key=key,
        occurrence_id=row["occurrence_id"],
        generation_id=row["generation_id"],
        source_root_id=row["source_root_id"],
        job_id=row["job_id"],
        phase_run_id=row["phase_run_id"],
        attempt_id=row["attempt_id"],
        used_at=datetime.fromisoformat(row["used_at"]),
        reuse_id=row["reuse_id"],
        record_digest=row["record_digest"],
    )


def _bounded_page(limit: int, offset: int) -> tuple[int, int]:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    return limit, offset


class SQLiteStructuralReuseRepository:
    """Own immutable report-use records and revalidate every binding on append."""

    def __init__(self, store: Any) -> None:
        self._store = store

    @staticmethod
    def _values(record: StructuralReuseRecord) -> tuple[object, ...]:
        key = record.key
        return (
            record.reuse_id,
            record.report_id,
            key.digest,
            key.parent_content_id,
            key.inspector_name,
            key.inspector_version,
            key.operation_version,
            key.config_digest,
            key.policy_digest,
            key.schema_version,
            int(key.deterministic),
            key.capability_version,
            record.occurrence_id,
            record.generation_id,
            record.source_root_id,
            record.job_id,
            record.phase_run_id,
            record.attempt_id,
            record.used_at.isoformat(),
            record.record_digest,
        )

    @staticmethod
    def _validate_references(connection: sqlite3.Connection, record: StructuralReuseRecord) -> None:
        report = connection.execute(
            """
            SELECT parent_content_id, inspector_name, inspector_version,
                   operation_version, config_digest, policy_digest,
                   schema_version, deterministic, capability_version,
                   safe, complete, unknown, partial, acceptance_decision,
                   cacheable
            FROM atlas_structural_reports WHERE report_id = ?
            """,
            (record.report_id,),
        ).fetchone()
        if report is None:
            raise StructuralReuseError("reuse report is absent")
        key = record.key
        expected = (
            key.parent_content_id,
            key.inspector_name,
            key.inspector_version,
            key.operation_version,
            key.config_digest,
            key.policy_digest,
            key.schema_version,
            int(key.deterministic),
            key.capability_version,
        )
        actual = tuple(report[index] for index in range(9))
        if actual != expected:
            raise StructuralReuseError("reuse key does not exactly match report bindings")
        if (
            not bool(report[9])
            or not bool(report[10])
            or bool(report[11])
            or bool(report[12])
            or report[13] != "accepted"
            or not bool(report[14])
            or not key.deterministic
        ):
            raise StructuralReuseError("only complete deterministic accepted reports may be reused")
        if connection.execute(
            "SELECT 1 FROM atlas_structural_reports WHERE supersedes_report_id = ? LIMIT 1",
            (record.report_id,),
        ).fetchone() is not None:
            raise StructuralReuseError("superseded structural reports cannot be reused")

        identity = connection.execute(
            "SELECT integrity_status FROM atlas_content_identities WHERE content_id = ?",
            (key.parent_content_id,),
        ).fetchone()
        if identity is None or identity[0] != ContentIntegrityStatus.VERIFIED.value:
            raise StructuralReuseError("reuse parent content identity is absent or not verified")
        occurrence = connection.execute(
            """
            SELECT generation_id, source_root_id, decision, size_bytes
            FROM atlas_artifact_occurrences WHERE occurrence_id = ?
            """,
            (record.occurrence_id,),
        ).fetchone()
        generation = connection.execute(
            """
            SELECT source_root_id, state FROM atlas_intake_generations
            WHERE generation_id = ?
            """,
            (record.generation_id,),
        ).fetchone()
        if occurrence is None or generation is None:
            raise StructuralReuseError("reuse occurrence or generation is absent")
        if (
            occurrence[0] != record.generation_id
            or occurrence[1] != record.source_root_id
            or occurrence[2] != "included"
            or generation[0] != record.source_root_id
            or generation[1] != "accepted"
        ):
            raise StructuralReuseError("reuse occurrence is not bound to the accepted source generation")
        if connection.execute(
            "SELECT 1 FROM atlas_intake_generations WHERE source_root_id = ? AND supersedes_generation_id = ? LIMIT 1",
            (record.source_root_id, record.generation_id),
        ).fetchone() is not None:
            raise StructuralReuseError("superseded source generations cannot be reused")
        content_size = connection.execute(
            "SELECT size_bytes FROM atlas_content_identities WHERE content_id = ?",
            (key.parent_content_id,),
        ).fetchone()
        if content_size is None or occurrence[3] != content_size[0]:
            raise StructuralReuseError("reuse occurrence size differs from parent content identity")
        if connection.execute(
            """
            SELECT 1 FROM atlas_occurrence_content_links
            WHERE occurrence_id = ? AND content_id = ? AND capture_status = 'verified'
            LIMIT 1
            """,
            (record.occurrence_id, key.parent_content_id),
        ).fetchone() is None:
            raise StructuralReuseError("reuse occurrence has no verified content-read evidence")
        attempt = connection.execute(
            """
            SELECT 1 FROM atlas_attempts
            WHERE attempt_id = ? AND phase_run_id = ? AND job_id = ?
            """,
            (record.attempt_id, record.phase_run_id, record.job_id),
        ).fetchone()
        if attempt is None:
            raise StructuralReuseError("reuse provenance attempt identity is not canonical")

    async def append(self, record: StructuralReuseRecord, *, transaction: Transaction) -> None:
        if not isinstance(record, StructuralReuseRecord):
            raise TypeError("record must be a StructuralReuseRecord")
        connection = _connection_for_write(transaction)
        existing = connection.execute(
            "SELECT * FROM atlas_structural_reuse_records WHERE reuse_id = ?",
            (record.reuse_id,),
        ).fetchone()
        if existing is not None:
            if _row_record(existing) != record:
                raise StructuralReuseError("reuse identity already has conflicting provenance")
            return
        self._validate_references(connection, record)
        try:
            columns = ", ".join(_COLUMNS)
            placeholders = ", ".join("?" for _ in _COLUMNS)
            connection.execute(
                f"INSERT INTO atlas_structural_reuse_records ({columns}) VALUES ({placeholders})",
                self._values(record),
            )
        except sqlite3.IntegrityError as exc:
            raise StructuralReuseError("structural reuse provenance conflicts with retained lineage") from exc

    async def get(self, reuse_id: str) -> StructuralReuseRecord | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_structural_reuse_records WHERE reuse_id = ?",
            (reuse_id,),
        ).fetchone()
        return None if row is None else _row_record(row)

    async def _list(self, column: str, value: str, *, limit: int, offset: int) -> list[StructuralReuseRecord]:
        limit, offset = _bounded_page(limit, offset)
        rows = self._store._read_connection().execute(
            f"SELECT * FROM atlas_structural_reuse_records WHERE {column} = ? ORDER BY used_at, reuse_id LIMIT ? OFFSET ?",
            (value, limit, offset),
        ).fetchall()
        return [_row_record(row) for row in rows]

    async def list_by_report(self, report_id: str, *, limit: int = 1000, offset: int = 0) -> list[StructuralReuseRecord]:
        return await self._list("report_id", report_id, limit=limit, offset=offset)

    async def list_by_attempt(self, attempt_id: str, *, limit: int = 1000, offset: int = 0) -> list[StructuralReuseRecord]:
        return await self._list("attempt_id", attempt_id, limit=limit, offset=offset)


__all__ = ["SQLiteStructuralReuseRepository"]
