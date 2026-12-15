"""SQLite repository for durable attempt-owned workspace records."""

from __future__ import annotations

import sqlite3

from atlas.artifacts.workspace import WorkspaceRecord
from atlas.persistence.base import Transaction
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.persistence.sqlite_repositories import _connection_for_write


def _row_workspace(row: sqlite3.Row) -> WorkspaceRecord:
    return WorkspaceRecord.from_dict({
        "workspace_id": row["workspace_id"],
        "job_id": row["job_id"],
        "phase_id": row["phase_id"],
        "phase_run_id": row["phase_run_id"],
        "attempt_id": row["attempt_id"],
        "root_path": row["root_path"],
        "quota_bytes": row["quota_bytes"],
        "quota_files": row["quota_files"],
        "permissions_mode": row["permissions_mode"],
        "provider": row["provider"],
        "manifest_digest": row["manifest_digest"],
        "status": row["status"],
        "usage_bytes": row["usage_bytes"],
        "usage_files": row["usage_files"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "sealed_at": row["sealed_at"],
        "cleaned_at": row["cleaned_at"],
        "status_reason": row["status_reason"],
        "root_device": row["root_device"],
        "root_inode": row["root_inode"],
        "state_version": row["state_version"],
        "schema_version": row["schema_version"],
        "record_digest": row["record_digest"],
    })


_COLUMNS = (
    "workspace_id", "job_id", "phase_id", "phase_run_id", "attempt_id", "root_path",
    "quota_bytes", "quota_files", "permissions_mode", "provider", "manifest_digest",
    "status", "usage_bytes", "usage_files", "created_at", "updated_at", "sealed_at",
    "cleaned_at", "status_reason", "root_device", "root_inode", "state_version",
    "schema_version", "record_digest",
)


class SQLiteWorkspaceRepository:
    """Own durable workspace rows inside the StateStore transaction boundary."""

    def __init__(self, store) -> None:
        self._store = store

    @staticmethod
    def _values(workspace: WorkspaceRecord) -> tuple[object, ...]:
        payload = workspace.to_dict()
        return tuple(payload[column] for column in _COLUMNS)

    async def create(self, workspace: WorkspaceRecord, *, transaction: Transaction) -> None:
        connection = _connection_for_write(transaction)
        placeholders = ", ".join("?" for _ in _COLUMNS)
        columns = ", ".join(_COLUMNS)
        try:
            connection.execute(
                f"INSERT INTO atlas_workspaces ({columns}) VALUES ({placeholders})",
                self._values(workspace),
            )
        except sqlite3.IntegrityError as exc:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="workspace.create",
                retryable=False,
                reason="workspace identity, attempt binding, or record digest conflicts with retained state",
            ) from exc

    async def update(self, workspace: WorkspaceRecord, *, transaction: Transaction) -> None:
        connection = _connection_for_write(transaction)
        payload = workspace.to_dict()
        assignments = ", ".join(f"{column} = :{column}" for column in _COLUMNS if column not in {"workspace_id", "state_version"})
        cursor = connection.execute(
            f"""
            UPDATE atlas_workspaces
            SET {assignments}, state_version = :state_version
            WHERE workspace_id = :workspace_id AND state_version = :expected_state_version
            """,
            {**payload, "expected_state_version": workspace.state_version - 1},
        )
        if cursor.rowcount != 1:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="workspace.update",
                retryable=False,
                reason="workspace state version is stale or the record is missing",
            )

    async def get(self, workspace_id: str) -> WorkspaceRecord | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_workspaces WHERE workspace_id = ?",
            (workspace_id,),
        ).fetchone()
        return None if row is None else _row_workspace(row)

    async def get_for_attempt(self, attempt_id: str) -> WorkspaceRecord | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_workspaces WHERE attempt_id = ?",
            (attempt_id,),
        ).fetchone()
        return None if row is None else _row_workspace(row)

    async def list(self, *, status: str | None = None, limit: int = 1000) -> list[WorkspaceRecord]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("workspace limit must be a non-negative integer")
        rows = self._store._read_connection().execute(
            "SELECT * FROM atlas_workspaces WHERE (? IS NULL OR status = ?) ORDER BY updated_at DESC, workspace_id DESC LIMIT ?",
            (status, status, limit),
        ).fetchall()
        return [_row_workspace(row) for row in rows]


__all__ = ["SQLiteWorkspaceRepository"]
