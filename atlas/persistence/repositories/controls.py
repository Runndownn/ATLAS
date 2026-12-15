"""SQLite persistence for idempotent control requests."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from atlas.models.controls import ControlRequest, ControlRequestState, ControlTarget
from atlas.persistence.base import Transaction
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.persistence.sqlite_repositories import _connection_for_write


def _row_request(row: sqlite3.Row) -> ControlRequest:
    return ControlRequest(
        request_id=row["request_id"],
        action=row["action"],
        target=ControlTarget(
            job_id=row["job_id"],
            scope=row["scope"],
            phase_run_id=row["phase_run_id"],
            attempt_id=row["attempt_id"],
            schema_version=row["schema_version"],
        ),
        actor=row["actor"],
        correlation_id=row["correlation_id"],
        idempotency_key=row["idempotency_key"],
        reason=row["reason"],
        expected_state=row["expected_state"],
        expected_version=row["expected_version"],
        requested_at=datetime.fromisoformat(row["requested_at"]),
        state=row["state"],
        decided_by=row["decided_by"],
        decision_reason=row["decision_reason"],
        decided_at=datetime.fromisoformat(row["decided_at"]) if row["decided_at"] else None,
        checkpoint_ref=row["checkpoint_ref"],
        schema_version=row["schema_version"],
    )


def _same_idempotent_payload(existing: ControlRequest, candidate: ControlRequest) -> bool:
    return (
        existing.target.job_id == candidate.target.job_id
        and existing.action == candidate.action
        and existing.target.to_dict() == candidate.target.to_dict()
        and existing.actor == candidate.actor
        and existing.reason == candidate.reason
        and existing.expected_state == candidate.expected_state
        and existing.expected_version == candidate.expected_version
    )


class SQLiteControlRequestRepository:
    """Own durable request identity, idempotency, and acknowledgement rows."""

    def __init__(self, store: Any) -> None:
        self._store = store

    async def create_or_get(self, request: ControlRequest, *, transaction: Transaction) -> tuple[ControlRequest, bool]:
        connection = _connection_for_write(transaction)
        existing_row = connection.execute(
            "SELECT * FROM atlas_control_requests WHERE job_id = ? AND idempotency_key = ?",
            (request.target.job_id, request.idempotency_key),
        ).fetchone()
        if existing_row is not None:
            existing = _row_request(existing_row)
            if not _same_idempotent_payload(existing, request):
                raise ValueError("control idempotency key conflicts with an existing request")
            return existing, False
        try:
            connection.execute(
                """
                INSERT INTO atlas_control_requests (
                    request_id, job_id, action, scope, phase_run_id, attempt_id,
                    actor, correlation_id, idempotency_key, reason,
                    expected_state, expected_version, requested_at, state,
                    decided_by, decision_reason, decided_at, checkpoint_ref,
                    schema_version, request_digest, record_digest, state_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request.request_id,
                    request.target.job_id,
                    request.action,
                    request.target.scope,
                    request.target.phase_run_id,
                    request.target.attempt_id,
                    request.actor,
                    request.correlation_id,
                    request.idempotency_key,
                    request.reason,
                    request.expected_state,
                    request.expected_version,
                    request.requested_at.isoformat(),
                    request.state,
                    request.decided_by,
                    request.decision_reason,
                    request.decided_at.isoformat() if request.decided_at else None,
                    request.checkpoint_ref,
                    request.schema_version,
                    request.request_digest,
                    request.record_digest,
                    0,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="control.create",
                retryable=False,
                reason="control request identity or lifecycle binding rejected the write",
            ) from exc
        return request, True

    async def get(self, request_id: str) -> ControlRequest | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_control_requests WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        return None if row is None else _row_request(row)

    async def list_pending(
        self,
        *,
        job_id: str,
        phase_run_id: str | None = None,
        attempt_id: str | None = None,
        limit: int = 100,
    ) -> list[ControlRequest]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("control request limit must be a non-negative integer")
        rows = self._store._read_connection().execute(
            """
            SELECT * FROM atlas_control_requests
            WHERE job_id = ? AND state = 'pending'
              AND (
                    scope = 'job'
                    OR (scope = 'phase' AND phase_run_id = ?)
                    OR (scope = 'attempt' AND phase_run_id = ? AND attempt_id = ?)
              )
            ORDER BY requested_at, request_id
            LIMIT ?
            """,
            (job_id, phase_run_id, phase_run_id, attempt_id, limit),
        ).fetchall()
        return [_row_request(row) for row in rows]

    async def acknowledge(
        self,
        request: ControlRequest,
        acknowledgement: ControlRequest,
        *,
        transaction: Transaction,
    ) -> ControlRequest:
        connection = _connection_for_write(transaction)
        if request.state != ControlRequestState.PENDING.value:
            return request
        cursor = connection.execute(
            """
            UPDATE atlas_control_requests
            SET state = ?, decided_by = ?, decision_reason = ?, decided_at = ?,
                checkpoint_ref = ?, record_digest = ?, state_version = state_version + 1
            WHERE request_id = ? AND state = 'pending' AND state_version = 0
            """,
            (
                acknowledgement.state,
                acknowledgement.decided_by,
                acknowledgement.decision_reason,
                acknowledgement.decided_at.isoformat() if acknowledgement.decided_at else None,
                acknowledgement.checkpoint_ref,
                acknowledgement.record_digest,
                request.request_id,
            ),
        )
        if cursor.rowcount != 1:
            current = await self.get(request.request_id)
            if current is None:
                raise PersistenceError(
                    PersistenceErrorCode.CONSTRAINT,
                    operation="control.acknowledge",
                    retryable=False,
                    reason="control request disappeared before acknowledgement",
                )
            return current
        return acknowledgement


__all__ = ["SQLiteControlRequestRepository"]
