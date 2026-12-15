"""SQLite repositories for phase-run identity, attempts, and outcomes."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from atlas.models.attempts import AttemptOutcomeRecord, AttemptRecord, PhaseRunRecord
from atlas.persistence.base import Transaction
from atlas.persistence.sqlite_repositories import _connection_for_write


def _timestamp(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _from_timestamp(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _row_phase_run(row: sqlite3.Row) -> PhaseRunRecord:
    return PhaseRunRecord(
        phase_run_id=row["phase_run_id"],
        job_id=row["job_id"],
        phase=row["phase"],
        ordinal=row["ordinal"],
        state=row["state"],
        input_digest=row["input_digest"],
        config_digest=row["config_digest"],
        policy_digest=row["policy_digest"],
        created_at=_from_timestamp(row["created_at"]),
        started_at=_from_timestamp(row["started_at"]),
        ended_at=_from_timestamp(row["ended_at"]),
        error_class=row["error_class"],
        checkpoint_ref=row["checkpoint_ref"],
        result_digest=row["result_digest"],
        predecessor_phase_run_id=row["predecessor_phase_run_id"],
        predecessor_job_id=row["predecessor_job_id"],
        successor_phase_run_id=row["successor_phase_run_id"],
        successor_job_id=row["successor_job_id"],
        state_version=row["state_version"],
        fencing_epoch=row["fencing_epoch"],
        operation_semantics_id=row["operation_semantics_id"],
        operation_semantics_version=row["operation_semantics_version"],
        operation_semantics_digest=row["operation_semantics_digest"],
    )


def _row_attempt(row: sqlite3.Row) -> AttemptRecord:
    return AttemptRecord(
        attempt_id=row["attempt_id"],
        phase_run_id=row["phase_run_id"],
        job_id=row["job_id"],
        ordinal=row["ordinal"],
        state=row["state"],
        backend_id=row["backend_id"],
        plugin_id=row["plugin_id"],
        plugin_version=row["plugin_version"],
        fencing_token=row["fencing_token"],
        input_digest=row["input_digest"],
        config_digest=row["config_digest"],
        policy_digest=row["policy_digest"],
        created_at=_from_timestamp(row["created_at"]),
        started_at=_from_timestamp(row["started_at"]),
        ended_at=_from_timestamp(row["ended_at"]),
        predecessor_attempt_id=row["predecessor_attempt_id"],
        predecessor_phase_run_id=row["predecessor_phase_run_id"],
        predecessor_job_id=row["predecessor_job_id"],
        successor_attempt_id=row["successor_attempt_id"],
        successor_phase_run_id=row["successor_phase_run_id"],
        successor_job_id=row["successor_job_id"],
        state_version=row["state_version"],
        fencing_epoch=row["fencing_epoch"],
        operation_semantics_id=row["operation_semantics_id"],
        operation_semantics_version=row["operation_semantics_version"],
        operation_semantics_digest=row["operation_semantics_digest"],
    )


def _row_outcome(row: sqlite3.Row) -> AttemptOutcomeRecord:
    return AttemptOutcomeRecord(
        outcome_id=row["outcome_id"],
        attempt_id=row["attempt_id"],
        phase_run_id=row["phase_run_id"],
        job_id=row["job_id"],
        sequence=row["sequence"],
        state=row["state"],
        recorded_at=_from_timestamp(row["recorded_at"]),
        outcome_class=row["outcome_class"],
        error_class=row["error_class"],
        error_digest=row["error_digest"],
        checkpoint_ref=row["checkpoint_ref"],
        work_digest=row["work_digest"],
        result_digest=row["result_digest"],
        evidence_digest=row["evidence_digest"],
    )


class SQLitePhaseRunRepository:
    """Own phase-run reads and transaction-bound writes."""

    def __init__(self, store: Any) -> None:
        self._store = store

    async def create(self, phase_run: PhaseRunRecord, *, transaction: Transaction) -> None:
        _connection_for_write(transaction).execute(
            """
            INSERT INTO atlas_phase_runs
                (phase_run_id, job_id, phase, state, ordinal,
                 input_digest, config_digest, policy_digest, created_at,
                 started_at, ended_at, error_class, checkpoint_ref, result_digest,
                 predecessor_phase_run_id, predecessor_job_id,
                 successor_phase_run_id, successor_job_id, state_version,
                 fencing_epoch, operation_semantics_id, operation_semantics_version,
                 operation_semantics_digest)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                phase_run.phase_run_id,
                phase_run.job_id,
                phase_run.phase,
                phase_run.state,
                phase_run.ordinal,
                phase_run.input_digest,
                phase_run.config_digest,
                phase_run.policy_digest,
                phase_run.created_at.isoformat(),
                _timestamp(phase_run.started_at),
                _timestamp(phase_run.ended_at),
                phase_run.error_class,
                phase_run.checkpoint_ref,
                phase_run.result_digest,
                phase_run.predecessor_phase_run_id,
                phase_run.predecessor_job_id,
                phase_run.successor_phase_run_id,
                phase_run.successor_job_id,
                phase_run.state_version,
                phase_run.fencing_epoch,
                phase_run.operation_semantics_id,
                phase_run.operation_semantics_version,
                phase_run.operation_semantics_digest,
            ),
        )

    async def get(self, phase_run_id: str) -> PhaseRunRecord | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_phase_runs WHERE phase_run_id = ?", (phase_run_id,)
        ).fetchone()
        return None if row is None else _row_phase_run(row)

    async def list(self, job_id: str) -> list[PhaseRunRecord]:
        rows = self._store._read_connection().execute(
            "SELECT * FROM atlas_phase_runs WHERE job_id = ? ORDER BY ordinal", (job_id,)
        ).fetchall()
        return [_row_phase_run(row) for row in rows]

    async def legacy_status(self, phase_run_id: str) -> str | None:
        row = self._store._read_connection().execute(
            "SELECT state FROM atlas_phase_runs WHERE phase_run_id = ?", (phase_run_id,)
        ).fetchone()
        if row is None:
            return None
        return {
            "succeeded": "completed",
            "degraded": "completed",
            "failed": "error",
            "blocked": "blocked",
            "cancelled": "cancelled",
            "skipped": "skipped",
        }.get(str(row[0]), str(row[0]))


class SQLiteAttemptRepository:
    """Own immutable attempt identities and append-only outcomes."""

    def __init__(self, store: Any) -> None:
        self._store = store

    async def create(self, attempt: AttemptRecord, *, transaction: Transaction) -> None:
        _connection_for_write(transaction).execute(
            """
            INSERT INTO atlas_attempts
                (attempt_id, phase_run_id, job_id, ordinal, state,
                 backend_id, plugin_id, plugin_version, fencing_token,
                 input_digest, config_digest, policy_digest, created_at,
                 started_at, ended_at, predecessor_attempt_id,
                 predecessor_phase_run_id, predecessor_job_id,
                 successor_attempt_id, successor_phase_run_id, successor_job_id,
                 state_version, fencing_epoch, operation_semantics_id, operation_semantics_version,
                 operation_semantics_digest)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                attempt.attempt_id,
                attempt.phase_run_id,
                attempt.job_id,
                attempt.ordinal,
                attempt.state,
                attempt.backend_id,
                attempt.plugin_id,
                attempt.plugin_version,
                attempt.fencing_token,
                attempt.input_digest,
                attempt.config_digest,
                attempt.policy_digest,
                attempt.created_at.isoformat(),
                _timestamp(attempt.started_at),
                _timestamp(attempt.ended_at),
                attempt.predecessor_attempt_id,
                attempt.predecessor_phase_run_id,
                attempt.predecessor_job_id,
                attempt.successor_attempt_id,
                attempt.successor_phase_run_id,
                attempt.successor_job_id,
                attempt.state_version,
                attempt.fencing_epoch,
                attempt.operation_semantics_id,
                attempt.operation_semantics_version,
                attempt.operation_semantics_digest,
            ),
        )

    async def get(self, attempt_id: str) -> AttemptRecord | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_attempts WHERE attempt_id = ?", (attempt_id,)
        ).fetchone()
        return None if row is None else _row_attempt(row)

    async def link_successor(
        self,
        predecessor_attempt_id: str,
        successor: AttemptRecord,
        *,
        transaction: Transaction,
    ) -> None:
        """Add the forward lineage edge without rewriting immutable identity."""

        cursor = _connection_for_write(transaction).execute(
            """
            UPDATE atlas_attempts
            SET successor_attempt_id = ?, successor_phase_run_id = ?, successor_job_id = ?
            WHERE attempt_id = ?
              AND (successor_attempt_id IS NULL
                   OR (successor_attempt_id = ? AND successor_phase_run_id = ? AND successor_job_id = ?))
            """,
            (
                successor.attempt_id,
                successor.phase_run_id,
                successor.job_id,
                predecessor_attempt_id,
                successor.attempt_id,
                successor.phase_run_id,
                successor.job_id,
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError("attempt successor lineage conflicts with existing durable state")

    async def list(self, phase_run_id: str) -> list[AttemptRecord]:
        rows = self._store._read_connection().execute(
            "SELECT * FROM atlas_attempts WHERE phase_run_id = ? ORDER BY ordinal", (phase_run_id,)
        ).fetchall()
        return [_row_attempt(row) for row in rows]

    async def append_outcome(self, outcome: AttemptOutcomeRecord, *, transaction: Transaction) -> None:
        _connection_for_write(transaction).execute(
            """
            INSERT INTO atlas_attempt_outcomes
                (outcome_id, attempt_id, phase_run_id, job_id, sequence, state,
                 recorded_at, outcome_class, error_class, error_digest,
                 checkpoint_ref, work_digest, result_digest, evidence_digest)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                outcome.outcome_id,
                outcome.attempt_id,
                outcome.phase_run_id,
                outcome.job_id,
                outcome.sequence,
                outcome.state,
                outcome.recorded_at.isoformat(),
                outcome.outcome_class,
                outcome.error_class,
                outcome.error_digest,
                outcome.checkpoint_ref,
                outcome.work_digest,
                outcome.result_digest,
                outcome.evidence_digest,
            ),
        )

    async def list_outcomes(self, attempt_id: str) -> list[AttemptOutcomeRecord]:
        rows = self._store._read_connection().execute(
            "SELECT * FROM atlas_attempt_outcomes WHERE attempt_id = ? ORDER BY sequence", (attempt_id,)
        ).fetchall()
        return [_row_outcome(row) for row in rows]

__all__ = ["SQLiteAttemptRepository", "SQLitePhaseRunRepository"]
