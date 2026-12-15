"""SQLite repository implementations bound to a store-owned transaction."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from atlas.core.job_store import JobRecord, PhaseRecord
from atlas.persistence.base import Transaction
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode


def _connection_for_write(transaction: Transaction) -> sqlite3.Connection:
    """Obtain the private backend connection only for a live SQLite scope."""

    if not isinstance(transaction, SQLiteTransaction) or not transaction.active:
        raise PersistenceError(
            PersistenceErrorCode.TRANSACTION_REQUIRED,
            operation="sqlite.repository.write",
            retryable=False,
            reason="write repository calls require an active StateStore transaction",
        )
    return transaction._connection


def _json_safe(obj: Any) -> Any:
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, dict):
        return {key: _json_safe(value) for key, value in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(value) for value in obj]
    if hasattr(obj, "__dataclass_fields__"):
        return _json_safe(asdict(obj))
    return obj


def _value(value: Any) -> Any:
    return getattr(value, "value", value)


class SQLiteTransaction:
    """Store-owned BEGIN IMMEDIATE transaction with bounded lock waiting."""

    def __init__(self, store: Any, connection: sqlite3.Connection, *, begin_mode: str = "IMMEDIATE") -> None:
        if begin_mode not in {"DEFERRED", "IMMEDIATE", "EXCLUSIVE"}:
            raise ValueError("unsupported SQLite transaction mode")
        self._store = store
        self._connection = connection
        self._begin_mode = begin_mode
        self._active = False
        self._lock_acquired = False

    @property
    def active(self) -> bool:
        return self._active

    async def __aenter__(self) -> "SQLiteTransaction":
        if self._store._active_transaction is not None:
            raise PersistenceError(
                PersistenceErrorCode.NESTED_TRANSACTION,
                operation="sqlite.transaction.begin",
                retryable=False,
                reason="nested independent transactions are not supported",
            )
        await self._store._write_lock.acquire()
        self._lock_acquired = True
        if self._store._active_transaction is not None:
            self._release_lock()
            raise PersistenceError(
                PersistenceErrorCode.NESTED_TRANSACTION,
                operation="sqlite.transaction.begin",
                retryable=False,
                reason="nested independent transactions are not supported",
            )
        self._store._active_transaction = self
        started = self._store._clock()
        try:
            self._connection.execute(f"BEGIN {self._begin_mode}")
        except BaseException as exc:
            self._store._active_transaction = None
            self._release_lock()
            classified = self._store._classify(exc, operation="sqlite.transaction.begin")
            self._store._record_failure(classified, wait_seconds=self._store._clock() - started)
            raise classified from exc
        self._store._record_wait(self._store._clock() - started)
        self._active = True
        self._store._metrics.transactions_started += 1
        return self

    async def __aexit__(self, exc_type: Any, exc: BaseException | None, traceback: Any) -> None:
        if not self._active:
            self._release_lock()
            return
        try:
            if exc_type is None:
                try:
                    self._connection.commit()
                except BaseException as commit_error:
                    self._safe_rollback()
                    classified = self._store._classify(commit_error, operation="sqlite.transaction.commit")
                    self._store._record_failure(classified, wait_seconds=0.0)
                    raise classified from commit_error
                self._store._metrics.commits += 1
            else:
                self._safe_rollback()
                self._store._metrics.rollbacks += 1
                if isinstance(exc, PersistenceError):
                    return
                # Preserve cancellation semantics for cooperative runtime
                # shutdown; the rollback itself is the authoritative action.
                if isinstance(exc, BaseException) and exc_type is not None:
                    return
        finally:
            self._active = False
            self._store._active_transaction = None
            self._release_lock()

    def _safe_rollback(self) -> None:
        try:
            self._connection.rollback()
        except sqlite3.Error:
            # The original operation/exception remains authoritative. The
            # store health report records the failed transaction boundary.
            self._store._metrics.rollback_failures += 1

    def _release_lock(self) -> None:
        if self._lock_acquired:
            self._lock_acquired = False
            self._store._write_lock.release()


class SQLiteJobRepository:
    def __init__(self, store: Any) -> None:
        self._store = store

    async def create(self, job: JobRecord, *, transaction: Transaction) -> None:
        _connection_for_write(transaction).execute(
            """
            INSERT INTO atlas_jobs
                (job_id, root_id, source_path, phase, status,
                 progress_percent, progress_sequence, progress_generation,
                 progress_updated_at, metadata, created_at, updated_at,
                 lifecycle_state, state_version, fencing_epoch)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job.job_id,
                job.root_id,
                job.source_path,
                job.phase,
                _value(job.status),
                job.progress_percent,
                job.progress_sequence,
                job.progress_generation,
                job.progress_updated_at.isoformat() if job.progress_updated_at else None,
                job.to_dict()["metadata"],
                job.created_at.isoformat(),
                job.updated_at.isoformat(),
                job.lifecycle_state,
                job.state_version,
                job.fencing_epoch,
            ),
        )

    async def update(self, job: JobRecord, *, transaction: Transaction) -> None:
        values = job.to_dict()
        _connection_for_write(transaction).execute(
            """
            UPDATE atlas_jobs SET
                root_id = :root_id,
                source_path = :source_path,
                phase = :phase,
                status = :status,
                progress_percent = :progress_percent,
                progress_sequence = :progress_sequence,
                progress_generation = :progress_generation,
                progress_updated_at = :progress_updated_at,
                error_count = :error_count,
                last_error = :last_error,
                started_at = :started_at,
                paused_at = :paused_at,
                completed_at = :completed_at,
                cancelled_at = :cancelled_at,
                resumed_at = :resumed_at,
                metadata = :metadata,
                updated_at = :updated_at,
                lifecycle_state = :lifecycle_state,
                state_version = :state_version,
                fencing_epoch = :fencing_epoch
            WHERE job_id = :job_id
            """,
            values,
        )

    async def get(self, job_id: str) -> JobRecord | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        return None if row is None else _row_to_job(row)

    async def list(self) -> list[JobRecord]:
        rows = self._store._read_connection().execute(
            "SELECT * FROM atlas_jobs ORDER BY created_at DESC"
        ).fetchall()
        return [_row_to_job(row) for row in rows]

    async def list_page(
        self,
        *,
        limit: int = 100,
        after_created_at: datetime | None = None,
        after_job_id: str | None = None,
        state: str | None = None,
        phase: str | None = None,
    ) -> list[JobRecord]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= 1000:
            raise ValueError("job page limit must be between 1 and 1000")
        if (after_created_at is None) != (after_job_id is None):
            raise ValueError("job page cursor requires created_at and job_id together")
        clauses: list[str] = []
        values: list[Any] = []
        if after_created_at is not None and after_job_id is not None:
            cursor_timestamp = after_created_at.isoformat()
            clauses.append("(created_at < ? OR (created_at = ? AND job_id < ?))")
            values.extend([cursor_timestamp, cursor_timestamp, after_job_id])
        if state is not None:
            clauses.append("lifecycle_state = ?")
            values.append(state)
        if phase is not None:
            clauses.append("phase = ?")
            values.append(phase)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        values.append(limit)
        rows = self._store._read_connection().execute(
            f"SELECT * FROM atlas_jobs {where} ORDER BY created_at DESC, job_id DESC LIMIT ?",
            tuple(values),
        ).fetchall()
        return [_row_to_job(row) for row in rows]


class SQLitePhaseRepository:
    def __init__(self, store: Any) -> None:
        self._store = store

    async def add(self, phase: PhaseRecord, *, transaction: Transaction) -> None:
        _connection_for_write(transaction).execute(
            """
            INSERT INTO atlas_phases
                (phase_id, job_id, phase, status, progress_percent,
                 started_at, completed_at, error, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                phase.phase_id,
                phase.job_id,
                phase.phase,
                _value(phase.status),
                phase.progress_percent,
                phase.started_at.isoformat() if phase.started_at else None,
                phase.completed_at.isoformat() if phase.completed_at else None,
                phase.error,
                phase.created_at.isoformat(),
                phase.updated_at.isoformat(),
            ),
        )

    async def update(self, phase: PhaseRecord, *, transaction: Transaction) -> None:
        values = phase.to_dict()
        _connection_for_write(transaction).execute(
            """
            UPDATE atlas_phases SET
                status = :status,
                progress_percent = :progress_percent,
                completed_at = :completed_at,
                error = :error,
                updated_at = :updated_at
            WHERE phase_id = :phase_id
            """,
            values,
        )

    async def list(self, job_id: str) -> list[PhaseRecord]:
        rows = self._store._read_connection().execute(
            "SELECT * FROM atlas_phases WHERE job_id = ? ORDER BY created_at", (job_id,)
        ).fetchall()
        return [_row_to_phase(row) for row in rows]


class SQLiteEventRepository:
    def __init__(self, store: Any) -> None:
        self._store = store

    async def store(
        self,
        job_id: str,
        routing_key: str,
        payload: dict[str, Any],
        *,
        transaction: Transaction,
        queue: str = "atlas.events",
        created_at: datetime | None = None,
    ) -> str:
        event_id = str(uuid4())
        when = created_at or datetime.now(UTC)
        _connection_for_write(transaction).execute(
            """
            INSERT INTO atlas_events
                (event_id, job_id, routing_key, payload, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (event_id, job_id, routing_key, json.dumps(_json_safe(payload)), when.isoformat()),
        )
        return event_id

    async def list(self, job_id: str | None = None, *, limit: int = 1000) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("event limit must be a non-negative integer")
        connection = self._store._read_connection()
        if job_id is not None:
            rows = connection.execute(
                "SELECT event_id, job_id, routing_key, payload, created_at FROM atlas_events WHERE job_id = ? ORDER BY created_at DESC LIMIT ?",
                (job_id, limit),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT event_id, job_id, routing_key, payload, created_at FROM atlas_events ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "event_id": row["event_id"],
                "job_id": row["job_id"],
                "routing_key": row["routing_key"],
                "payload": json.loads(row["payload"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]


def _row_to_job(row: sqlite3.Row) -> JobRecord:
    values = dict(row)
    for key in ("started_at", "paused_at", "completed_at", "cancelled_at", "resumed_at", "created_at", "updated_at", "progress_updated_at"):
        if values[key]:
            values[key] = datetime.fromisoformat(values[key])
    values["metadata"] = json.loads(values["metadata"]) if values.get("metadata") else {}
    return JobRecord(**values)


def _row_to_phase(row: sqlite3.Row) -> PhaseRecord:
    values = dict(row)
    for key in ("started_at", "completed_at", "created_at", "updated_at"):
        if values[key]:
            values[key] = datetime.fromisoformat(values[key])
    return PhaseRecord(**values)


__all__ = [
    "SQLiteEventRepository",
    "SQLiteJobRepository",
    "SQLitePhaseRepository",
    "SQLiteTransaction",
]
