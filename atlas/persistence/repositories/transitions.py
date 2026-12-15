"""SQLite compare-and-set lifecycle transition repository."""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from atlas.models.states import StateEntity, TransitionCommand, TransitionErrorCode
from atlas.persistence.base import Transaction, TransitionReceipt
from atlas.persistence.sqlite_repositories import _connection_for_write


def _digest(value: str | None) -> str | None:
    if value is None:
        return None
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _evidence_digest(command: TransitionCommand) -> str | None:
    if not command.evidence_refs:
        return None
    return hashlib.sha256("\n".join(command.evidence_refs).encode("utf-8")).hexdigest()


def _legacy_job_status(state: str) -> str:
    return {
        "pending": "pending",
        "running": "running",
        "pause_requested": "running",
        "paused": "paused",
        "waiting_review": "running",
        "cancel_requested": "running",
        "succeeded": "completed",
        "failed": "error",
        "cancelled": "cancelled",
        "blocked": "error",
    }.get(state, "error")


class SQLiteTransitionRepository:
    """Own atomic state/version/fencing mutations and redacted audit rows."""

    def __init__(self, store: Any) -> None:
        self._store = store

    async def apply(
        self,
        command: TransitionCommand,
        *,
        transaction: Transaction,
        allow_parallel_attempts: bool = False,
    ) -> TransitionReceipt:
        connection = _connection_for_write(transaction)
        transition_id = str(uuid4())
        entity = str(getattr(command.entity, "value", command.entity))
        entity_id = command.entity_id or "unknown"
        correlation_id = command.correlation_id or transition_id

        existing = None
        if command.idempotency_key:
            existing = connection.execute(
                """
                SELECT transition_id, outcome, observed_state AS current_state, observed_version AS current_version,
                       resulting_version, resulting_fencing_epoch, error_code,
                       job_id, phase_run_id, attempt_id
                FROM atlas_transition_events
                WHERE entity = ? AND entity_id = ? AND idempotency_key = ?
                """,
                (entity, entity_id, command.idempotency_key),
            ).fetchone()
        if existing is not None:
            return self._receipt_from_row(existing)

        if entity == StateEntity.JOB.value:
            row = connection.execute(
                "SELECT lifecycle_state, state_version, fencing_epoch FROM atlas_jobs WHERE job_id = ?",
                (entity_id,),
            ).fetchone()
            identity = {"job_id": entity_id}
        elif entity == StateEntity.PHASE.value:
            row = connection.execute(
                "SELECT state, state_version, fencing_epoch, job_id FROM atlas_phase_runs WHERE phase_run_id = ?",
                (entity_id,),
            ).fetchone()
            identity = {"phase_run_id": entity_id, "job_id": row["job_id"] if row else None}
        elif entity == StateEntity.ATTEMPT.value:
            row = connection.execute(
                """
                SELECT a.state, a.state_version, a.fencing_epoch, a.fencing_token,
                       a.phase_run_id, a.job_id, p.fencing_epoch AS phase_fencing_epoch,
                       p.state AS phase_state
                FROM atlas_attempts AS a
                JOIN atlas_phase_runs AS p
                  ON p.phase_run_id = a.phase_run_id AND p.job_id = a.job_id
                WHERE a.attempt_id = ?
                """,
                (entity_id,),
            ).fetchone()
            identity = {
                "attempt_id": entity_id,
                "phase_run_id": row["phase_run_id"] if row else None,
                "job_id": row["job_id"] if row else None,
            }
        else:
            row = None
            identity = {}

        if row is None:
            return self._record_rejection(
                connection,
                command,
                transition_id=transition_id,
                entity=entity,
                entity_id=entity_id,
                correlation_id=correlation_id,
                identity=identity,
                current_state="unknown",
                current_version=0,
                error_code=TransitionErrorCode.UNKNOWN_RECORD.value,
            )

        current_state = str(row["lifecycle_state"] if entity == StateEntity.JOB.value else row["state"])
        current_version = int(row["state_version"])
        current_epoch = int(row["fencing_epoch"])
        if current_state != str(getattr(command.current, "value", command.current)) or current_version != command.expected_version:
            return self._record_rejection(
                connection,
                command,
                transition_id=transition_id,
                entity=entity,
                entity_id=entity_id,
                correlation_id=correlation_id,
                identity=identity,
                current_state=current_state,
                current_version=current_version,
                current_epoch=current_epoch,
                error_code=TransitionErrorCode.STALE_VERSION.value,
            )

        requested_state = str(getattr(command.requested, "value", command.requested))
        if entity == StateEntity.ATTEMPT.value and current_state != requested_state and (
            command.fencing_token is None or command.expected_fencing_epoch is None
        ):
            return self._record_rejection(
                connection,
                command,
                transition_id=transition_id,
                entity=entity,
                entity_id=entity_id,
                correlation_id=correlation_id,
                identity=identity,
                current_state=current_state,
                current_version=current_version,
                current_epoch=current_epoch,
                error_code=TransitionErrorCode.MISSING_FENCE.value,
            )

        if entity == StateEntity.ATTEMPT.value and command.fencing_token is not None:
            if command.fencing_token != row["fencing_token"]:
                return self._record_rejection(
                    connection,
                    command,
                    transition_id=transition_id,
                    entity=entity,
                    entity_id=entity_id,
                    correlation_id=correlation_id,
                    identity=identity,
                    current_state=current_state,
                    current_version=current_version,
                    current_epoch=current_epoch,
                    error_code=TransitionErrorCode.STALE_FENCE.value,
                )
        if entity == StateEntity.ATTEMPT.value and command.expected_fencing_epoch is not None:
            requested_state = str(getattr(command.requested, "value", command.requested))
            if current_state == "ready" and requested_state == "running":
                fence_mismatch = command.expected_fencing_epoch != int(row["phase_fencing_epoch"])
            else:
                fence_mismatch = command.expected_fencing_epoch != int(row["fencing_epoch"])
                if not allow_parallel_attempts:
                    fence_mismatch = fence_mismatch or int(row["phase_fencing_epoch"]) != int(row["fencing_epoch"])
                if allow_parallel_attempts and str(row["phase_state"]) != "running":
                    fence_mismatch = True
            if fence_mismatch:
                return self._record_rejection(
                    connection,
                    command,
                    transition_id=transition_id,
                    entity=entity,
                    entity_id=entity_id,
                    correlation_id=correlation_id,
                    identity=identity,
                    current_state=current_state,
                    current_version=current_version,
                    current_epoch=current_epoch,
                    error_code=TransitionErrorCode.STALE_FENCE.value,
                )

        if requested_state == current_state:
            return self._record_applied(
                connection,
                command,
                transition_id=transition_id,
                entity=entity,
                entity_id=entity_id,
                correlation_id=correlation_id,
                identity=identity,
                current_state=current_state,
                current_version=current_version,
                resulting_version=current_version,
                fencing_epoch=current_epoch,
                outcome="noop",
            )

        resulting_epoch = current_epoch
        if entity == StateEntity.JOB.value:
            cursor = connection.execute(
                """
                UPDATE atlas_jobs
                SET lifecycle_state = ?, status = ?, state_version = state_version + 1
                WHERE job_id = ? AND lifecycle_state = ? AND state_version = ?
                """,
                (
                    requested_state,
                    _legacy_job_status(requested_state),
                    entity_id,
                    current_state,
                    command.expected_version,
                ),
            )
        elif entity == StateEntity.PHASE.value:
            cursor = connection.execute(
                """
                UPDATE atlas_phase_runs
                SET state = ?, state_version = state_version + 1,
                    error_class = COALESCE(?, error_class),
                    checkpoint_ref = COALESCE(?, checkpoint_ref),
                    result_digest = COALESCE(?, result_digest),
                    ended_at = CASE WHEN ? IN ('succeeded', 'failed', 'cancelled', 'skipped', 'blocked', 'degraded')
                                    THEN COALESCE(ended_at, CURRENT_TIMESTAMP) ELSE ended_at END
                WHERE phase_run_id = ? AND state = ? AND state_version = ?
                """,
                (
                    requested_state,
                    command.error_class,
                    command.checkpoint_ref,
                    command.result_digest,
                    requested_state,
                    entity_id,
                    current_state,
                    command.expected_version,
                ),
            )
        elif entity == StateEntity.ATTEMPT.value:
            if requested_state == "running" and current_state == "ready":
                epoch_cursor = connection.execute(
                    """
                    UPDATE atlas_phase_runs
                    SET fencing_epoch = fencing_epoch + 1
                    WHERE phase_run_id = ? AND job_id = ? AND state = 'running' AND fencing_epoch = ?
                    """,
                    (row["phase_run_id"], row["job_id"], int(row["phase_fencing_epoch"])),
                )
                if epoch_cursor.rowcount != 1:
                    return self._record_rejection(
                        connection,
                        command,
                        transition_id=transition_id,
                        entity=entity,
                        entity_id=entity_id,
                        correlation_id=correlation_id,
                        identity=identity,
                        current_state=current_state,
                        current_version=current_version,
                        current_epoch=current_epoch,
                        error_code=TransitionErrorCode.STALE_FENCE.value,
                    )
                resulting_epoch = int(row["phase_fencing_epoch"]) + 1
            cursor = connection.execute(
                """
                UPDATE atlas_attempts
                SET state = ?, state_version = state_version + 1,
                    fencing_epoch = ?,
                    started_at = CASE WHEN ? = 'running' THEN COALESCE(started_at, CURRENT_TIMESTAMP) ELSE started_at END,
                    ended_at = CASE WHEN ? IN ('succeeded', 'failed', 'timed_out', 'cancelled', 'abandoned')
                                    THEN COALESCE(ended_at, CURRENT_TIMESTAMP) ELSE ended_at END
                WHERE attempt_id = ? AND state = ? AND state_version = ?
                """,
                (
                    requested_state,
                    resulting_epoch,
                    requested_state,
                    requested_state,
                    entity_id,
                    current_state,
                    command.expected_version,
                ),
            )
        else:
            return self._record_rejection(
                connection,
                command,
                transition_id=transition_id,
                entity=entity,
                entity_id=entity_id,
                correlation_id=correlation_id,
                identity=identity,
                current_state=current_state,
                current_version=current_version,
                current_epoch=current_epoch,
                error_code=TransitionErrorCode.UNKNOWN_RECORD.value,
            )

        if cursor.rowcount != 1:
            return self._record_rejection(
                connection,
                command,
                transition_id=transition_id,
                entity=entity,
                entity_id=entity_id,
                correlation_id=correlation_id,
                identity=identity,
                current_state=current_state,
                current_version=current_version,
                current_epoch=current_epoch,
                error_code=TransitionErrorCode.STALE_VERSION.value,
            )
        return self._record_applied(
            connection,
            command,
            transition_id=transition_id,
            entity=entity,
            entity_id=entity_id,
            correlation_id=correlation_id,
            identity=identity,
            current_state=current_state,
            current_version=current_version,
            resulting_version=current_version + 1,
            fencing_epoch=resulting_epoch,
            outcome="applied",
        )

    async def list(self, entity_id: str, *, limit: int = 1000) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("transition limit must be a non-negative integer")
        rows = self._store._read_connection().execute(
            """
            SELECT transition_id, entity, entity_id, job_id, phase_run_id, attempt_id,
                   expected_state, requested_state, expected_version, resulting_version,
                   expected_fencing_epoch, resulting_fencing_epoch, actor, reason,
                   correlation_id, evidence_digest, outcome, error_code, created_at
            FROM atlas_transition_events
            WHERE entity_id = ?
            ORDER BY created_at, transition_id
            LIMIT ?
            """,
            (entity_id, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def _record_applied(
        self,
        connection: sqlite3.Connection,
        command: TransitionCommand,
        *,
        transition_id: str,
        entity: str,
        entity_id: str,
        correlation_id: str,
        identity: dict[str, Any],
        current_state: str,
        current_version: int,
        resulting_version: int,
        fencing_epoch: int,
        outcome: str,
    ) -> TransitionReceipt:
        self._insert_audit(
            connection,
            command,
            transition_id=transition_id,
            entity=entity,
            entity_id=entity_id,
            correlation_id=correlation_id,
            identity=identity,
            current_state=current_state,
            current_version=current_version,
            resulting_version=resulting_version,
            resulting_fencing_epoch=fencing_epoch,
            outcome=outcome,
        )
        return TransitionReceipt(
            accepted=True,
            outcome=outcome,
            transition_id=transition_id,
            current_state=current_state,
            current_version=current_version,
            resulting_version=resulting_version,
            fencing_epoch=fencing_epoch,
            job_id=identity.get("job_id"),
            phase_run_id=identity.get("phase_run_id"),
            attempt_id=identity.get("attempt_id"),
        )

    def _record_rejection(
        self,
        connection: sqlite3.Connection,
        command: TransitionCommand,
        *,
        transition_id: str,
        entity: str,
        entity_id: str,
        correlation_id: str,
        identity: dict[str, Any],
        current_state: str,
        current_version: int,
        current_epoch: int | None = None,
        error_code: str,
    ) -> TransitionReceipt:
        self._insert_audit(
            connection,
            command,
            transition_id=transition_id,
            entity=entity,
            entity_id=entity_id,
            correlation_id=correlation_id,
            identity=identity,
            current_state=current_state,
            current_version=current_version,
            resulting_version=None,
            resulting_fencing_epoch=current_epoch,
            outcome="rejected",
            error_code=error_code,
        )
        return TransitionReceipt(
            accepted=False,
            outcome="rejected",
            transition_id=transition_id,
            current_state=current_state,
            current_version=current_version,
            fencing_epoch=current_epoch,
            error_code=error_code,
            job_id=identity.get("job_id"),
            phase_run_id=identity.get("phase_run_id"),
            attempt_id=identity.get("attempt_id"),
        )

    @staticmethod
    def _insert_audit(
        connection: sqlite3.Connection,
        command: TransitionCommand,
        *,
        transition_id: str,
        entity: str,
        entity_id: str,
        correlation_id: str,
        identity: dict[str, Any],
        current_state: str,
        current_version: int,
        resulting_version: int | None,
        resulting_fencing_epoch: int | None,
        outcome: str,
        error_code: str | None = None,
    ) -> None:
        connection.execute(
            """
            INSERT INTO atlas_transition_events
                (transition_id, entity, entity_id, job_id, phase_run_id, attempt_id,
                 expected_state, requested_state, observed_state, expected_version,
                 observed_version, resulting_version,
                 expected_fencing_epoch, resulting_fencing_epoch, actor, reason,
                 correlation_id, idempotency_key, fencing_token_digest, evidence_digest,
                 outcome, error_code, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                transition_id,
                entity,
                entity_id,
                identity.get("job_id"),
                identity.get("phase_run_id"),
                identity.get("attempt_id"),
                str(getattr(command.current, "value", command.current)),
                str(getattr(command.requested, "value", command.requested)),
                current_state,
                command.expected_version,
                current_version,
                resulting_version,
                command.expected_fencing_epoch,
                resulting_fencing_epoch,
                command.actor,
                str(getattr(command.reason, "value", command.reason)),
                correlation_id,
                command.idempotency_key,
                _digest(command.fencing_token),
                _evidence_digest(command),
                outcome,
                error_code,
                datetime.now(UTC).isoformat(),
            ),
        )

    @staticmethod
    def _receipt_from_row(row: sqlite3.Row) -> TransitionReceipt:
        outcome = str(row["outcome"])
        return TransitionReceipt(
            accepted=outcome != "rejected",
            outcome=outcome,
            transition_id=str(row["transition_id"]),
            current_state=str(row["current_state"]),
            current_version=int(row["current_version"]),
            resulting_version=None if row["resulting_version"] is None else int(row["resulting_version"]),
            fencing_epoch=None if row["resulting_fencing_epoch"] is None else int(row["resulting_fencing_epoch"]),
            error_code=None if row["error_code"] is None else str(row["error_code"]),
            replayed=True,
            job_id=None if row["job_id"] is None else str(row["job_id"]),
            phase_run_id=None if row["phase_run_id"] is None else str(row["phase_run_id"]),
            attempt_id=None if row["attempt_id"] is None else str(row["attempt_id"]),
        )


__all__ = ["SQLiteTransitionRepository"]
