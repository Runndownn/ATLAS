"""SQLite persistence for bounded current progress and job projections."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from atlas.models.progress import ProgressSnapshot, ProgressUpdate
from atlas.models.contracts import bounded_text, finite_number, nonnegative_integer
from atlas.persistence.base import Transaction
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.persistence.sqlite_repositories import _connection_for_write
from atlas.status.projection import PhaseProgressInput, project_job_progress


@dataclass(frozen=True)
class ProgressWritePolicy:
    """Bounded write coalescing with an explicit maximum status staleness."""

    min_interval_seconds: float = 0.25
    max_staleness_seconds: float = 2.0
    min_work_delta: int = 100

    def __post_init__(self) -> None:
        minimum = finite_number(self.min_interval_seconds, field_name="min_interval_seconds", minimum=0.0)
        maximum = finite_number(self.max_staleness_seconds, field_name="max_staleness_seconds", minimum=0.0)
        if maximum < minimum:
            raise ValueError("max_staleness_seconds must be at least min_interval_seconds")
        object.__setattr__(self, "min_interval_seconds", minimum)
        object.__setattr__(self, "max_staleness_seconds", maximum)
        object.__setattr__(self, "min_work_delta", nonnegative_integer(self.min_work_delta, field_name="min_work_delta"))

    def should_flush(self, current: ProgressSnapshot, update: ProgressUpdate) -> bool:
        """Return whether the update crosses a write/coalescing boundary."""

        elapsed = (update.reported_at - current.observed_at).total_seconds()
        if elapsed < 0:
            raise ValueError("progress timestamp must not move backward")
        if elapsed >= self.max_staleness_seconds:
            return True
        if update.percent >= 100.0:
            return True
        if update.history_sample_ref != current.history_sample_ref:
            return True
        if update.message_code != current.message_code:
            return True
        work_delta = update.processed - current.processed
        return elapsed >= self.min_interval_seconds and work_delta >= self.min_work_delta


def _row_snapshot(row: sqlite3.Row) -> ProgressSnapshot:
    return ProgressSnapshot(
        job_id=row["job_id"],
        phase_run_id=row["phase_run_id"],
        attempt_id=row["attempt_id"],
        retry_generation=row["retry_generation"],
        sequence=row["sequence"],
        percent=row["percent"],
        processed=row["units_completed"],
        total=row["units_total"],
        message=row["message"],
        message_code=row["message_code"],
        aggregation=row["aggregation"],
        resource_counters=json.loads(row["resource_counters"]),
        history_sample_ref=row["history_sample_ref"],
        observed_at=datetime.fromisoformat(row["observed_at"]),
        schema_version=row["schema_version"],
    )


def _resource_counters_are_monotonic(current: ProgressSnapshot, update: ProgressUpdate) -> bool:
    for key, old_value in current.resource_counters.items():
        new_value = update.resource_counters.get(key, old_value)
        if new_value < old_value:
            return False
    return True


class SQLiteProgressRepository:
    """Own one current row per phase run and the durable job projection."""

    def __init__(self, store: Any, *, write_policy: ProgressWritePolicy | None = None) -> None:
        self._store = store
        self._write_policy = write_policy or ProgressWritePolicy()

    async def record(
        self,
        *,
        job_id: str,
        phase_run_id: str,
        attempt_id: str,
        update: ProgressUpdate,
        retry_generation: int = 0,
        transaction: Transaction,
    ) -> ProgressSnapshot:
        job_id = bounded_text(job_id, field_name="job_id")
        phase_run_id = bounded_text(phase_run_id, field_name="phase_run_id")
        attempt_id = bounded_text(attempt_id, field_name="attempt_id")
        retry_generation = nonnegative_integer(retry_generation, field_name="retry_generation")
        if not isinstance(update, ProgressUpdate):
            raise TypeError("update must be a ProgressUpdate")
        connection = _connection_for_write(transaction)
        row = connection.execute(
            "SELECT * FROM atlas_progress_current WHERE phase_run_id = ?",
            (phase_run_id,),
        ).fetchone()
        current = _row_snapshot(row) if row is not None else None
        if current is not None and current.job_id != job_id:
            raise ValueError("progress phase run is bound to a different job")

        if current is None:
            snapshot = self._snapshot_from_update(
                job_id=job_id,
                phase_run_id=phase_run_id,
                attempt_id=attempt_id,
                retry_generation=retry_generation,
                sequence=1,
                update=update,
            )
        elif current.attempt_id == attempt_id:
            if retry_generation != current.retry_generation:
                raise ValueError("progress retry generation does not match the current attempt")
            if not _resource_counters_are_monotonic(current, update):
                raise ValueError("resource counters must not move backward within an attempt")
            snapshot = self._snapshot_from_update(
                job_id=job_id,
                phase_run_id=phase_run_id,
                attempt_id=attempt_id,
                retry_generation=current.retry_generation,
                sequence=current.sequence + 1,
                update=update,
                resource_counters={**current.resource_counters, **dict(update.resource_counters)},
            )
            snapshot.validate_monotonic_successor(current)
            if not self._write_policy.should_flush(current, update):
                return current
        else:
            if retry_generation <= current.retry_generation:
                raise ValueError("a new progress attempt requires a higher retry generation")
            snapshot = self._snapshot_from_update(
                job_id=job_id,
                phase_run_id=phase_run_id,
                attempt_id=attempt_id,
                retry_generation=retry_generation,
                sequence=1,
                update=update,
            )

        values = (
            snapshot.phase_run_id,
            snapshot.job_id,
            snapshot.attempt_id,
            snapshot.retry_generation,
            snapshot.sequence,
            snapshot.percent,
            snapshot.processed,
            snapshot.total,
            snapshot.message_code,
            snapshot.message,
            snapshot.aggregation,
            json.dumps(dict(snapshot.resource_counters), sort_keys=True, separators=(",", ":"), allow_nan=False),
            snapshot.history_sample_ref,
            snapshot.observed_at.isoformat(),
            snapshot.observed_at.isoformat(),
            snapshot.schema_version,
        )
        try:
            if current is None:
                connection.execute(
                    """
                    INSERT INTO atlas_progress_current (
                        phase_run_id, job_id, attempt_id, retry_generation,
                        sequence, percent, units_completed, units_total,
                        message_code, message, aggregation, resource_counters,
                        history_sample_ref, observed_at, updated_at, schema_version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    values,
                )
            else:
                connection.execute(
                    """
                    UPDATE atlas_progress_current SET
                        job_id = ?, attempt_id = ?, retry_generation = ?,
                        sequence = ?, percent = ?, units_completed = ?,
                        units_total = ?, message_code = ?, message = ?,
                        aggregation = ?, resource_counters = ?, history_sample_ref = ?,
                        observed_at = ?, updated_at = ?, schema_version = ?
                    WHERE phase_run_id = ?
                    """,
                    values[1:] + (values[0],),
                )
            await self.project_job(job_id, transaction=transaction)
        except sqlite3.IntegrityError as exc:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="progress.record",
                retryable=False,
                reason="progress identity or lifecycle binding rejected the write",
            ) from exc
        return snapshot

    @staticmethod
    def _snapshot_from_update(
        *,
        job_id: str,
        phase_run_id: str,
        attempt_id: str,
        retry_generation: int,
        sequence: int,
        update: ProgressUpdate,
        resource_counters: dict[str, int | float] | None = None,
    ) -> ProgressSnapshot:
        return ProgressSnapshot(
            job_id=job_id,
            phase_run_id=phase_run_id,
            attempt_id=attempt_id,
            retry_generation=retry_generation,
            sequence=sequence,
            percent=update.percent,
            processed=update.processed,
            total=update.total,
            message=update.message,
            message_code=update.message_code,
            aggregation=update.aggregation,
            history_sample_ref=update.history_sample_ref,
            resource_counters=resource_counters if resource_counters is not None else update.resource_counters,
            observed_at=update.reported_at,
        )

    async def get(self, phase_run_id: str) -> ProgressSnapshot | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_progress_current WHERE phase_run_id = ?",
            (phase_run_id,),
        ).fetchone()
        return None if row is None else _row_snapshot(row)

    async def list(self, job_id: str) -> list[ProgressSnapshot]:
        rows = self._store._read_connection().execute(
            "SELECT * FROM atlas_progress_current WHERE job_id = ? ORDER BY phase_run_id",
            (job_id,),
        ).fetchall()
        return [_row_snapshot(row) for row in rows]

    async def project_job(
        self,
        job_id: str,
        *,
        transaction: Transaction,
        allow_generation_reset: bool = False,
    ) -> dict[str, Any]:
        connection = _connection_for_write(transaction)
        rows = connection.execute(
            """
            WITH ranked_phase_runs AS (
                SELECT
                    phase_runs.phase_run_id,
                    phase_runs.phase,
                    phase_runs.state,
                    phase_runs.ordinal,
                    ROW_NUMBER() OVER (
                        PARTITION BY phase_runs.phase
                        ORDER BY phase_runs.ordinal DESC, phase_runs.phase_run_id DESC
                    ) AS phase_rank
                FROM atlas_phase_runs AS phase_runs
                WHERE phase_runs.job_id = ?
            )
            SELECT
                ranked_phase_runs.phase_run_id,
                ranked_phase_runs.phase,
                ranked_phase_runs.state,
                COALESCE(progress.percent, 0.0) AS percent,
                COALESCE(progress.retry_generation, 0) AS retry_generation
            FROM ranked_phase_runs
            LEFT JOIN atlas_progress_current AS progress
                ON progress.phase_run_id = ranked_phase_runs.phase_run_id
            WHERE ranked_phase_runs.phase_rank = 1
            ORDER BY ranked_phase_runs.ordinal, ranked_phase_runs.phase_run_id
            """,
            (job_id,),
        ).fetchall()
        projection = project_job_progress(
            job_id,
            tuple(
                PhaseProgressInput(
                    phase_run_id=row["phase_run_id"],
                    phase=row["phase"],
                    state=row["state"],
                    percent=row["percent"],
                    retry_generation=row["retry_generation"],
                )
                for row in rows
            ),
        )
        job = connection.execute(
            "SELECT progress_percent, progress_sequence, progress_generation FROM atlas_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if job is None:
            raise ValueError("cannot project progress for an unknown job")
        current_percent = float(job["progress_percent"] or 0.0)
        current_sequence = int(job["progress_sequence"] or 0)
        current_generation = int(job["progress_generation"] or 0)
        if projection.retry_generation > current_generation and allow_generation_reset:
            next_percent = projection.percent
        else:
            next_percent = max(current_percent, projection.percent)
        next_generation = max(current_generation, projection.retry_generation)
        if next_percent != current_percent or next_generation != current_generation:
            now = projection.projected_at.isoformat()
            connection.execute(
                """
                UPDATE atlas_jobs SET
                    progress_percent = ?,
                    progress_sequence = ?,
                    progress_generation = ?,
                    progress_updated_at = ?,
                    updated_at = ?
                WHERE job_id = ?
                """,
                (next_percent, current_sequence + 1, next_generation, now, now, job_id),
            )
            current_percent = next_percent
            current_sequence += 1
            current_generation = next_generation
        return {
            "job_id": job_id,
            "progress_percent": current_percent,
            "progress_sequence": current_sequence,
            "progress_generation": current_generation,
            "progress_updated_at": projection.projected_at.isoformat() if current_sequence else None,
        }

    async def job_projection(self, job_id: str) -> dict[str, Any] | None:
        row = self._store._read_connection().execute(
            """
            SELECT job_id, progress_percent, progress_sequence,
                   progress_generation, progress_updated_at, updated_at
            FROM atlas_jobs WHERE job_id = ?
            """,
            (job_id,),
        ).fetchone()
        if row is None:
            return None
        return dict(row)


__all__ = ["ProgressWritePolicy", "SQLiteProgressRepository"]
