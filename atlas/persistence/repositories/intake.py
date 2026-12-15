"""SQLite persistence for registered sources and immutable intake observations."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any, AsyncIterator

from atlas.artifacts import (
    ArtifactEntryType,
    ArtifactOccurrence,
    IntakeGeneration,
    IntakeGenerationState,
    LinkStatus,
    ObservationDecision,
    SourceAccessPolicy,
    SourceRoot,
)
from atlas.persistence.base import Transaction
from atlas.persistence.sqlite_repositories import _connection_for_write


def _from_timestamp(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _row_source_root(row: sqlite3.Row) -> SourceRoot:
    return SourceRoot(
        source_root_id=row["source_root_id"],
        provider_type=row["provider_type"],
        normalized_locator=row["normalized_locator"],
        allowed_root_policy=SourceAccessPolicy(**json.loads(row["allowed_root_policy"])),
        registered_at=datetime.fromisoformat(row["registered_at"]),
        schema_version=row["schema_version"],
    )


def _row_generation(row: sqlite3.Row) -> IntakeGeneration:
    return IntakeGeneration(
        generation_id=row["generation_id"],
        source_root_id=row["source_root_id"],
        traversal_policy_digest=row["traversal_policy_digest"],
        state=IntakeGenerationState(row["state"]),
        manifest_digest=row["manifest_digest"],
        created_at=datetime.fromisoformat(row["created_at"]),
        completed_at=_from_timestamp(row["completed_at"]),
        supersedes_generation_id=row["supersedes_generation_id"],
        observed_entry_count=row["observed_entry_count"],
        included_entry_count=row["included_entry_count"],
        excluded_entry_count=row["excluded_entry_count"],
        error_count=row["error_count"],
        total_bytes=row["total_bytes"],
        failure_reason=row["failure_reason"],
        schema_version=row["schema_version"],
    )


def _row_occurrence(row: sqlite3.Row) -> ArtifactOccurrence:
    return ArtifactOccurrence(
        occurrence_id=row["occurrence_id"],
        generation_id=row["generation_id"],
        source_root_id=row["source_root_id"],
        relative_path=row["relative_path"],
        path_key=row["path_key"],
        entry_type=ArtifactEntryType(row["entry_type"]),
        observation_sequence=row["observation_sequence"],
        decision=ObservationDecision(row["decision"]),
        size_bytes=row["size_bytes"],
        mode_bits=row["mode_bits"],
        observed_at=datetime.fromisoformat(row["observed_at"]),
        modified_time_ns=row["modified_time_ns"],
        device_id=row["device_id"],
        inode=row["inode"],
        link_status=LinkStatus(row["link_status"]),
        special_kind=row["special_kind"],
        exclusion_reason=row["exclusion_reason"],
        error_reason=row["error_reason"],
        schema_version=row["schema_version"],
    )


class SQLiteIntakeRepository:
    """Own intake writes inside the StateStore transaction boundary."""

    def __init__(self, store: Any) -> None:
        self._store = store

    async def create_source_root(self, source_root: SourceRoot, *, transaction: Transaction) -> None:
        connection = _connection_for_write(transaction)
        connection.execute(
            """
            INSERT INTO atlas_source_roots
                (source_root_id, provider_type, normalized_locator,
                 allowed_root_policy, policy_digest, registered_at, schema_version)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                source_root.source_root_id,
                source_root.provider_type,
                source_root.normalized_locator,
                json.dumps(source_root.allowed_root_policy.to_dict(), sort_keys=True, separators=(",", ":")),
                source_root.policy_digest,
                source_root.registered_at.isoformat(),
                source_root.schema_version,
            ),
        )

    async def get_source_root(self, source_root_id: str) -> SourceRoot | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_source_roots WHERE source_root_id = ?", (source_root_id,)
        ).fetchone()
        return None if row is None else _row_source_root(row)

    async def create_generation(self, generation: IntakeGeneration, *, transaction: Transaction) -> None:
        _connection_for_write(transaction).execute(
            """
            INSERT INTO atlas_intake_generations
                (generation_id, source_root_id, state, traversal_policy_digest,
                 manifest_digest, created_at, completed_at, supersedes_generation_id,
                 observed_entry_count, included_entry_count, excluded_entry_count,
                 error_count, total_bytes, failure_reason, schema_version)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                generation.generation_id,
                generation.source_root_id,
                generation.state,
                generation.traversal_policy_digest,
                generation.manifest_digest,
                generation.created_at.isoformat(),
                generation.completed_at.isoformat() if generation.completed_at else None,
                generation.supersedes_generation_id,
                generation.observed_entry_count,
                generation.included_entry_count,
                generation.excluded_entry_count,
                generation.error_count,
                generation.total_bytes,
                generation.failure_reason,
                generation.schema_version,
            ),
        )

    async def get_generation(self, generation_id: str) -> IntakeGeneration | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_intake_generations WHERE generation_id = ?", (generation_id,)
        ).fetchone()
        return None if row is None else _row_generation(row)

    async def has_superseding_generation(self, source_root_id: str, generation_id: str) -> bool:
        row = self._store._read_connection().execute(
            """
            SELECT 1 FROM atlas_intake_generations
            WHERE source_root_id = ? AND supersedes_generation_id = ?
            LIMIT 1
            """,
            (source_root_id, generation_id),
        ).fetchone()
        return row is not None

    async def update_generation(self, generation: IntakeGeneration, *, transaction: Transaction) -> None:
        _connection_for_write(transaction).execute(
            """
            UPDATE atlas_intake_generations SET
                state = ?, traversal_policy_digest = ?, manifest_digest = ?,
                created_at = ?, completed_at = ?, supersedes_generation_id = ?,
                observed_entry_count = ?, included_entry_count = ?,
                excluded_entry_count = ?, error_count = ?, total_bytes = ?,
                failure_reason = ?, schema_version = ?
            WHERE generation_id = ?
            """,
            (
                generation.state,
                generation.traversal_policy_digest,
                generation.manifest_digest,
                generation.created_at.isoformat(),
                generation.completed_at.isoformat() if generation.completed_at else None,
                generation.supersedes_generation_id,
                generation.observed_entry_count,
                generation.included_entry_count,
                generation.excluded_entry_count,
                generation.error_count,
                generation.total_bytes,
                generation.failure_reason,
                generation.schema_version,
                generation.generation_id,
            ),
        )

    async def append_occurrence(self, occurrence: ArtifactOccurrence, *, transaction: Transaction) -> None:
        _connection_for_write(transaction).execute(
            """
            INSERT INTO atlas_artifact_occurrences
                (occurrence_id, generation_id, source_root_id, relative_path,
                 path_key, entry_type, observation_sequence, decision, size_bytes,
                 mode_bits, observed_at, modified_time_ns, device_id, inode,
                 link_status, special_kind, exclusion_reason, error_reason,
                 schema_version)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                occurrence.occurrence_id,
                occurrence.generation_id,
                occurrence.source_root_id,
                occurrence.relative_path,
                occurrence.path_key,
                occurrence.entry_type,
                occurrence.observation_sequence,
                occurrence.decision,
                occurrence.size_bytes,
                occurrence.mode_bits,
                occurrence.observed_at.isoformat(),
                occurrence.modified_time_ns,
                occurrence.device_id,
                occurrence.inode,
                occurrence.link_status,
                occurrence.special_kind,
                occurrence.exclusion_reason,
                occurrence.error_reason,
                occurrence.schema_version,
            ),
        )

    async def get_occurrence(self, occurrence_id: str) -> ArtifactOccurrence | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_artifact_occurrences WHERE occurrence_id = ?",
            (occurrence_id,),
        ).fetchone()
        return None if row is None else _row_occurrence(row)

    async def list_occurrences(self, generation_id: str) -> list[ArtifactOccurrence]:
        rows = self._store._read_connection().execute(
            "SELECT * FROM atlas_artifact_occurrences WHERE generation_id = ? ORDER BY observation_sequence",
            (generation_id,),
        ).fetchall()
        return [_row_occurrence(row) for row in rows]

    async def iter_occurrences(self, generation_id: str) -> AsyncIterator[ArtifactOccurrence]:
        cursor = self._store._read_connection().execute(
            "SELECT * FROM atlas_artifact_occurrences WHERE generation_id = ? ORDER BY observation_sequence",
            (generation_id,),
        )
        for row in cursor:
            yield _row_occurrence(row)


__all__ = ["SQLiteIntakeRepository"]
