"""SQLite repository for the canonical command ledger."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from atlas.models.commands import CommandConflictError, CommandRequest, CommandState, CommandTarget
from atlas.persistence.base import Transaction
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.persistence.sqlite_repositories import _connection_for_write


def _row_command(row: sqlite3.Row) -> CommandRequest:
    target = CommandTarget(
        job_id=row["job_id"],
        scope=row["scope"],
        phase_run_id=row["phase_run_id"],
        attempt_id=row["attempt_id"],
        schema_version=row["schema_version"],
    )
    result = CommandRequest(
        command_id=row["command_id"],
        action=row["action"],
        target=target,
        actor=row["actor"],
        correlation_id=row["correlation_id"],
        idempotency_key=row["idempotency_key"],
        reason=row["reason"],
        expected_state=row["expected_state"],
        expected_version=row["expected_version"],
        payload_digest=row["payload_digest"],
        requested_at=datetime.fromisoformat(row["requested_at"]),
        state=row["state"],
        decided_by=row["decided_by"],
        decision_reason=row["decision_reason"],
        result_code=row["result_code"],
        result_ref=row["result_ref"],
        result_digest=row["result_digest"],
        decided_at=datetime.fromisoformat(row["decided_at"]) if row["decided_at"] else None,
        schema_version=row["schema_version"],
    )
    if result.request_digest != row["request_digest"] or result.record_digest != row["record_digest"]:
        raise PersistenceError(
            PersistenceErrorCode.SCHEMA_MISMATCH,
            operation="commands.read",
            retryable=False,
            reason="command digest verification failed",
        )
    return result


def _same_idempotent_payload(existing: CommandRequest, candidate: CommandRequest) -> bool:
    return (
        existing.action == candidate.action
        and existing.target.to_dict() == candidate.target.to_dict()
        and existing.actor == candidate.actor
        and existing.reason == candidate.reason
        and existing.expected_state == candidate.expected_state
        and existing.expected_version == candidate.expected_version
        and existing.payload_digest == candidate.payload_digest
    )


class SQLiteCommandRepository:
    """Own command identity, idempotency, settlement, and read projections."""

    def __init__(self, store: Any) -> None:
        self._store = store

    async def create_or_get(
        self,
        command: CommandRequest,
        *,
        transaction: Transaction,
    ) -> tuple[CommandRequest, bool]:
        connection = _connection_for_write(transaction)
        existing_row = connection.execute(
            "SELECT * FROM atlas_commands WHERE idempotency_key = ?",
            (command.idempotency_key,),
        ).fetchone()
        if existing_row is not None:
            existing = _row_command(existing_row)
            if not _same_idempotent_payload(existing, command):
                raise CommandConflictError("command idempotency key conflicts with an existing request")
            return existing, False
        try:
            connection.execute(
                """
                INSERT INTO atlas_commands (
                    command_id, action, job_id, scope, phase_run_id, attempt_id,
                    actor, correlation_id, idempotency_key, reason,
                    expected_state, expected_version, payload_digest, requested_at,
                    state, decided_by, decision_reason, result_code, result_ref,
                    result_digest, decided_at, schema_version, request_digest,
                    record_digest, state_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    command.command_id,
                    command.action,
                    command.target.job_id,
                    command.target.scope,
                    command.target.phase_run_id,
                    command.target.attempt_id,
                    command.actor,
                    command.correlation_id,
                    command.idempotency_key,
                    command.reason,
                    command.expected_state,
                    command.expected_version,
                    command.payload_digest,
                    command.requested_at.isoformat(),
                    command.state,
                    command.decided_by,
                    command.decision_reason,
                    command.result_code,
                    command.result_ref,
                    command.result_digest,
                    command.decided_at.isoformat() if command.decided_at else None,
                    command.schema_version,
                    command.request_digest,
                    command.record_digest,
                    0,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="commands.create",
                retryable=False,
                reason="command identity or lifecycle binding rejected the write",
            ) from exc
        return command, True

    async def get(self, command_id: str) -> CommandRequest | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_commands WHERE command_id = ?",
            (command_id,),
        ).fetchone()
        return None if row is None else _row_command(row)

    async def get_by_idempotency(self, idempotency_key: str) -> CommandRequest | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_commands WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        return None if row is None else _row_command(row)

    async def list(
        self,
        *,
        job_id: str | None = None,
        state: str | None = None,
        limit: int = 100,
    ) -> list[CommandRequest]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("command limit must be a non-negative integer")
        clauses: list[str] = []
        values: list[Any] = []
        if job_id is not None:
            clauses.append("job_id = ?")
            values.append(job_id)
        if state is not None:
            if state not in {item.value for item in CommandState}:
                raise ValueError("unsupported command state filter")
            clauses.append("state = ?")
            values.append(state)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        values.append(limit)
        rows = self._store._read_connection().execute(
            f"SELECT * FROM atlas_commands {where} ORDER BY requested_at, command_id LIMIT ?",
            tuple(values),
        ).fetchall()
        return [_row_command(row) for row in rows]

    async def settle(
        self,
        command: CommandRequest,
        settlement: CommandRequest,
        *,
        transaction: Transaction,
    ) -> CommandRequest:
        connection = _connection_for_write(transaction)
        if command.state != CommandState.PENDING.value:
            return command
        cursor = connection.execute(
            """
            UPDATE atlas_commands
            SET state = ?, decided_by = ?, decision_reason = ?, result_code = ?,
                result_ref = ?, result_digest = ?, decided_at = ?,
                record_digest = ?, state_version = state_version + 1
            WHERE command_id = ? AND state = 'pending' AND state_version = 0
            """,
            (
                settlement.state,
                settlement.decided_by,
                settlement.decision_reason,
                settlement.result_code,
                settlement.result_ref,
                settlement.result_digest,
                settlement.decided_at.isoformat() if settlement.decided_at else None,
                settlement.record_digest,
                command.command_id,
            ),
        )
        if cursor.rowcount != 1:
            current = await self.get(command.command_id)
            if current is None:
                raise PersistenceError(
                    PersistenceErrorCode.CONSTRAINT,
                    operation="commands.settle",
                    retryable=False,
                    reason="command disappeared before settlement",
                )
            return current
        return settlement


__all__ = ["SQLiteCommandRepository"]
