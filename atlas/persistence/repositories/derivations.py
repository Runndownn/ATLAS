"""SQLite persistence for immutable materialization derivation edges."""

from __future__ import annotations

import sqlite3
from typing import Any

from atlas.artifacts import (
    ContentIntegrityStatus,
    DerivationIntegrityError,
    DerivationRecord,
    canonical_content_id,
)
from atlas.persistence.base import Transaction
from atlas.persistence.sqlite_repositories import _connection_for_write


_COLUMNS = (
    "derivation_id",
    "parent_content_id",
    "structural_report_id",
    "occurrence_id",
    "attempt_id",
    "phase_run_id",
    "job_id",
    "workspace_id",
    "size_bytes",
    "disposition",
    "member_decision_id",
    "member_path",
    "output_relative_path",
    "child_content_id",
    "error_reason",
    "created_at",
    "schema_version",
    "record_digest",
)


def _row_derivation(row: sqlite3.Row) -> DerivationRecord:
    return DerivationRecord.from_dict({column: row[column] for column in _COLUMNS})


def _bounded_page(limit: int, offset: int) -> tuple[int, int]:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    return limit, offset


class SQLiteDerivationRepository:
    """Own append-only derivation edges and bidirectional lineage checks."""

    def __init__(self, store: Any) -> None:
        self._store = store

    @staticmethod
    def _values(derivation: DerivationRecord) -> tuple[object, ...]:
        payload = derivation.to_dict()
        return tuple(payload[column] for column in _COLUMNS)

    @staticmethod
    def _validate_references(connection: sqlite3.Connection, derivation: DerivationRecord) -> None:
        parent = connection.execute(
            "SELECT integrity_status FROM atlas_content_identities WHERE content_id = ?",
            (derivation.parent_content_id,),
        ).fetchone()
        if parent is None or parent[0] != ContentIntegrityStatus.VERIFIED.value:
            raise DerivationIntegrityError("parent content identity is absent or not verified")

        link = connection.execute(
            """
            SELECT 1 FROM atlas_occurrence_content_links
            WHERE occurrence_id = ? AND content_id = ?
              AND capture_status = 'verified'
            """,
            (derivation.occurrence_id, derivation.parent_content_id),
        ).fetchone()
        if link is None:
            raise DerivationIntegrityError("parent occurrence read evidence is not verified for this attempt")

        attempt = connection.execute(
            """
            SELECT 1 FROM atlas_attempts
            WHERE attempt_id = ? AND phase_run_id = ? AND job_id = ?
            """,
            (derivation.attempt_id, derivation.phase_run_id, derivation.job_id),
        ).fetchone()
        if attempt is None:
            raise DerivationIntegrityError("derivation attempt identity is not canonical")

        workspace = connection.execute(
            """
            SELECT 1 FROM atlas_workspaces
            WHERE workspace_id = ? AND attempt_id = ?
            """,
            (derivation.workspace_id, derivation.attempt_id),
        ).fetchone()
        if workspace is None:
            raise DerivationIntegrityError("derivation workspace is not owned by the extraction attempt")

        if derivation.disposition == "verified":
            child = connection.execute(
                """
                SELECT integrity_status, size_bytes
                FROM atlas_content_identities
                WHERE content_id = ?
                """,
                (derivation.child_content_id,),
            ).fetchone()
            if child is None or child[0] != ContentIntegrityStatus.VERIFIED.value:
                raise DerivationIntegrityError("verified derivation child identity is absent or not verified")
            if int(child[1]) != derivation.size_bytes:
                raise DerivationIntegrityError("verified derivation size does not match child identity")

    async def append(self, derivation: DerivationRecord, *, transaction: Transaction) -> None:
        if not isinstance(derivation, DerivationRecord):
            raise TypeError("derivation must be a DerivationRecord")
        connection = _connection_for_write(transaction)
        existing = connection.execute(
            "SELECT * FROM atlas_derivation_records WHERE derivation_id = ?",
            (derivation.derivation_id,),
        ).fetchone()
        if existing is not None:
            if _row_derivation(existing) != derivation:
                raise DerivationIntegrityError("derivation identity already has conflicting evidence")
            return
        self._validate_references(connection, derivation)
        try:
            placeholders = ", ".join("?" for _ in _COLUMNS)
            columns = ", ".join(_COLUMNS)
            connection.execute(
                f"INSERT INTO atlas_derivation_records ({columns}) VALUES ({placeholders})",
                self._values(derivation),
            )
        except sqlite3.IntegrityError as exc:
            raise DerivationIntegrityError("derivation edge conflicts with retained lineage") from exc

    async def get(self, derivation_id: str) -> DerivationRecord | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_derivation_records WHERE derivation_id = ?",
            (derivation_id,),
        ).fetchone()
        return None if row is None else _row_derivation(row)

    async def _list(self, column: str, value: str, *, limit: int, offset: int) -> list[DerivationRecord]:
        if column == "parent_content_id" or column == "child_content_id":
            value = canonical_content_id(value)
        limit, offset = _bounded_page(limit, offset)
        await self.verify_lineage()
        rows = self._store._read_connection().execute(
            f"""
            SELECT * FROM atlas_derivation_records
            WHERE {column} = ?
            ORDER BY created_at, derivation_id
            LIMIT ? OFFSET ?
            """,
            (value, limit, offset),
        ).fetchall()
        return [_row_derivation(row) for row in rows]

    async def list_by_parent(self, parent_content_id: str, *, limit: int = 1000, offset: int = 0) -> list[DerivationRecord]:
        return await self._list("parent_content_id", parent_content_id, limit=limit, offset=offset)

    async def list_by_child(self, child_content_id: str, *, limit: int = 1000, offset: int = 0) -> list[DerivationRecord]:
        return await self._list("child_content_id", child_content_id, limit=limit, offset=offset)

    async def list_by_attempt(self, attempt_id: str, *, limit: int = 1000, offset: int = 0) -> list[DerivationRecord]:
        return await self._list("attempt_id", attempt_id, limit=limit, offset=offset)

    async def verify_lineage(self) -> int:
        """Reject retained rows whose bidirectional lineage is no longer provable."""

        row = self._store._read_connection().execute(
            """
            SELECT
                COUNT(*) AS total,
                COALESCE(SUM(CASE WHEN parent.content_id IS NULL
                    OR parent.integrity_status != 'verified'
                    OR occurrence_link.occurrence_id IS NULL
                    OR attempt.attempt_id IS NULL
                    OR workspace.workspace_id IS NULL
                    OR (derivation.disposition = 'verified' AND (
                        child.content_id IS NULL
                        OR child.integrity_status != 'verified'
                        OR child.size_bytes != derivation.size_bytes
                    )) THEN 1 ELSE 0 END), 0) AS orphans
            FROM atlas_derivation_records AS derivation
            LEFT JOIN atlas_content_identities AS parent
                ON parent.content_id = derivation.parent_content_id
            LEFT JOIN atlas_content_identities AS child
                ON child.content_id = derivation.child_content_id
            LEFT JOIN atlas_occurrence_content_links AS occurrence_link
                ON occurrence_link.occurrence_id = derivation.occurrence_id
               AND occurrence_link.content_id = derivation.parent_content_id
               AND occurrence_link.capture_status = 'verified'
            LEFT JOIN atlas_attempts AS attempt
                ON attempt.attempt_id = derivation.attempt_id
               AND attempt.phase_run_id = derivation.phase_run_id
               AND attempt.job_id = derivation.job_id
            LEFT JOIN atlas_workspaces AS workspace
                ON workspace.workspace_id = derivation.workspace_id
               AND workspace.attempt_id = derivation.attempt_id
            """,
        ).fetchone()
        if row is None:
            return 0
        if int(row["orphans"] or 0) > 0:
            raise DerivationIntegrityError("derivation lineage contains an orphan or unverifiable edge")
        return int(row["total"] or 0)


__all__ = ["SQLiteDerivationRepository"]
