"""SQLite repositories for operation idempotency and retry schedules."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import datetime
from typing import Any

from atlas.models.contracts import aware_utc, bounded_text, json_safe
from atlas.persistence.base import Transaction
from atlas.persistence.sqlite_repositories import _connection_for_write
from atlas.recovery.idempotency import (
    IdempotencyRecord,
    IdempotencyReservation,
    IdempotencyStatus,
    ReservationDisposition,
    validate_idempotency_key,
)
from atlas.recovery.policy import RetrySchedule, RetryScheduleState


def _timestamp(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _from_timestamp(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _row_idempotency(row: sqlite3.Row) -> IdempotencyRecord:
    result_payload = json.loads(row["result_json"]) if row["result_json"] is not None else None
    return IdempotencyRecord(
        idempotency_key=row["idempotency_key"],
        operation_id=row["operation_id"],
        operation_version=row["operation_version"],
        identity_digest=row["identity_digest"],
        owner_id=row["owner_id"],
        status=row["status"],
        result_digest=row["result_digest"],
        result_payload=result_payload,
        semantics_id=row["semantics_id"],
        semantics_version=row["semantics_version"],
        semantics_digest=row["semantics_digest"],
        policy_id=row["policy_id"],
        policy_version=row["policy_version"],
        policy_digest=row["policy_digest"],
        created_at=_from_timestamp(row["created_at"]),  # type: ignore[arg-type]
        updated_at=_from_timestamp(row["updated_at"]),  # type: ignore[arg-type]
        lease_expires_at=_from_timestamp(row["lease_expires_at"]),
        schema_version=row["schema_version"],
    )


def _row_schedule(row: sqlite3.Row) -> RetrySchedule:
    return RetrySchedule(
        schedule_id=row["schedule_id"],
        job_id=row["job_id"],
        phase_run_id=row["phase_run_id"],
        predecessor_attempt_id=row["predecessor_attempt_id"],
        successor_attempt_id=row["successor_attempt_id"],
        operation_id=row["operation_id"],
        attempt_number=row["attempt_number"],
        idempotency_key=row["idempotency_key"],
        checkpoint_ref=row["checkpoint_ref"],
        reason_code=row["reason_code"],
        error_code=row["error_code"],
        error_digest=row["error_digest"],
        policy_id=row["policy_id"],
        policy_version=row["policy_version"],
        policy_digest=row["policy_digest"],
        semantics_id=row["semantics_id"],
        semantics_version=row["semantics_version"],
        semantics_digest=row["semantics_digest"],
        next_eligible_at=_from_timestamp(row["next_eligible_at"]),  # type: ignore[arg-type]
        deadline_at=_from_timestamp(row["deadline_at"]),  # type: ignore[arg-type]
        attempt_deadline_at=_from_timestamp(row["attempt_deadline_at"]),  # type: ignore[arg-type]
        delay_seconds=row["delay_seconds"],
        state=row["state"],
        claimed_by=row["claimed_by"],
        claimed_at=_from_timestamp(row["claimed_at"]),
        created_at=_from_timestamp(row["created_at"]),  # type: ignore[arg-type]
        updated_at=_from_timestamp(row["updated_at"]),  # type: ignore[arg-type]
        decision_digest=row["decision_digest"],
    )


class SQLiteIdempotencyRepository:
    """Serialize reservations with SQLite's transaction lock and unique key."""

    def __init__(self, store: Any) -> None:
        self._store = store

    async def reserve(
        self,
        candidate: IdempotencyRecord,
        *,
        transaction: Transaction,
        now: datetime,
    ) -> IdempotencyReservation:
        connection = _connection_for_write(transaction)
        current = aware_utc(now, field_name="now")
        existing_row = connection.execute(
            "SELECT * FROM atlas_idempotency_records WHERE idempotency_key = ?",
            (validate_idempotency_key(candidate.idempotency_key),),
        ).fetchone()
        if existing_row is None:
            try:
                self._insert(connection, candidate)
            except sqlite3.IntegrityError:
                existing_row = connection.execute(
                    "SELECT * FROM atlas_idempotency_records WHERE idempotency_key = ?",
                    (candidate.idempotency_key,),
                ).fetchone()
                if existing_row is None:
                    raise
            else:
                return IdempotencyReservation(ReservationDisposition.RESERVED, candidate, "idempotency.reserved")

        existing = _row_idempotency(existing_row)
        if (
            existing.identity_digest != candidate.identity_digest
            or existing.operation_id != candidate.operation_id
            or existing.operation_version != candidate.operation_version
        ):
            return IdempotencyReservation(ReservationDisposition.CONFLICT, existing, "idempotency.identity_conflict")
        if existing.status == IdempotencyStatus.COMPLETED.value:
            return IdempotencyReservation(ReservationDisposition.REPLAY, existing, "idempotency.completed_replay")
        if existing.lease_expires_at is not None and current >= existing.lease_expires_at:
            # Expiry is not proof that an external effect did not commit.  It
            # is therefore a conflict requiring reconciliation, never a
            # silent lease steal that could repeat an effect.
            return IdempotencyReservation(ReservationDisposition.CONFLICT, existing, "idempotency.lease_expired_reconciliation_required")
        return IdempotencyReservation(ReservationDisposition.IN_PROGRESS, existing, "idempotency.reservation_in_progress")

    async def finalize(
        self,
        *,
        idempotency_key: str,
        identity_digest: str,
        owner_id: str,
        result_digest: str,
        result_payload: dict[str, Any] | None,
        transaction: Transaction,
        now: datetime,
    ) -> IdempotencyRecord:
        connection = _connection_for_write(transaction)
        key = validate_idempotency_key(idempotency_key)
        current = aware_utc(now, field_name="now")
        row = connection.execute(
            "SELECT * FROM atlas_idempotency_records WHERE idempotency_key = ?",
            (key,),
        ).fetchone()
        if row is None:
            raise ValueError("idempotency record does not exist")
        existing = _row_idempotency(row)
        if existing.identity_digest != identity_digest:
            raise ValueError("idempotency identity conflicts with the reserved operation")
        if existing.status == IdempotencyStatus.COMPLETED.value:
            if existing.result_digest == result_digest:
                return existing
            raise ValueError("idempotency key is already finalized with a different result")
        if existing.owner_id != owner_id:
            raise ValueError("only the reservation owner may finalize the operation")
        normalized_payload = json_safe(result_payload, path="result_payload") if result_payload is not None else None
        if normalized_payload is not None and not isinstance(normalized_payload, dict):
            raise ValueError("result_payload must be a JSON object")
        updated = replace(
            existing,
            status=IdempotencyStatus.COMPLETED,
            result_digest=result_digest,
            result_payload=normalized_payload,
            updated_at=current,
            lease_expires_at=None,
        )
        cursor = connection.execute(
            """
            UPDATE atlas_idempotency_records
            SET status = ?, result_digest = ?, result_json = ?, updated_at = ?,
                lease_expires_at = NULL, record_digest = ?
            WHERE idempotency_key = ? AND status = 'reserved' AND owner_id = ?
            """,
            (
                updated.status,
                updated.result_digest,
                json.dumps(updated.result_payload, sort_keys=True, separators=(",", ":")) if updated.result_payload is not None else None,
                updated.updated_at.isoformat(),
                updated.record_digest,
                key,
                owner_id,
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError("idempotency reservation changed before finalization")
        return updated

    async def get(self, idempotency_key: str) -> IdempotencyRecord | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_idempotency_records WHERE idempotency_key = ?",
            (validate_idempotency_key(idempotency_key),),
        ).fetchone()
        return None if row is None else _row_idempotency(row)

    async def list(
        self,
        *,
        operation_id: str | None = None,
        status: str | None = None,
        limit: int = 1000,
    ) -> list[IdempotencyRecord]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0 or limit > 10_000:
            raise ValueError("idempotency record limit must be between 0 and 10000")
        rows = self._store._read_connection().execute(
            """
            SELECT * FROM atlas_idempotency_records
            WHERE (? IS NULL OR operation_id = ?)
              AND (? IS NULL OR status = ?)
            ORDER BY updated_at, idempotency_key
            LIMIT ?
            """,
            (operation_id, operation_id, status, status, limit),
        ).fetchall()
        return [_row_idempotency(row) for row in rows]

    @staticmethod
    def _insert(connection: sqlite3.Connection, record: IdempotencyRecord) -> None:
        connection.execute(
            """
            INSERT INTO atlas_idempotency_records (
                idempotency_key, operation_id, operation_version, identity_digest,
                owner_id, status, result_digest, result_json, semantics_id,
                semantics_version, semantics_digest, policy_id, policy_version,
                policy_digest, created_at, updated_at, lease_expires_at,
                schema_version, record_digest
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.idempotency_key,
                record.operation_id,
                record.operation_version,
                record.identity_digest,
                record.owner_id,
                record.status,
                record.result_digest,
                json.dumps(record.result_payload, sort_keys=True, separators=(",", ":")) if record.result_payload is not None else None,
                record.semantics_id,
                record.semantics_version,
                record.semantics_digest,
                record.policy_id,
                record.policy_version,
                record.policy_digest,
                record.created_at.isoformat(),
                record.updated_at.isoformat(),
                _timestamp(record.lease_expires_at),
                record.schema_version,
                record.record_digest,
            ),
        )


class SQLiteRetryScheduleRepository:
    """Persist retry eligibility and claim it with a compare-and-set update."""

    def __init__(self, store: Any) -> None:
        self._store = store

    async def create(self, schedule: RetrySchedule, *, transaction: Transaction) -> RetrySchedule:
        connection = _connection_for_write(transaction)
        try:
            connection.execute(
                """
                INSERT INTO atlas_retry_schedules (
                    schedule_id, job_id, phase_run_id, predecessor_attempt_id,
                    successor_attempt_id, operation_id, attempt_number,
                    idempotency_key, checkpoint_ref, reason_code, error_code,
                    error_digest, policy_id, policy_version, policy_digest,
                    semantics_id, semantics_version, semantics_digest,
                    next_eligible_at, deadline_at, attempt_deadline_at,
                    delay_seconds, state, claimed_by, claimed_at, created_at,
                    updated_at, decision_digest, record_digest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    schedule.schedule_id,
                    schedule.job_id,
                    schedule.phase_run_id,
                    schedule.predecessor_attempt_id,
                    schedule.successor_attempt_id,
                    schedule.operation_id,
                    schedule.attempt_number,
                    schedule.idempotency_key,
                    schedule.checkpoint_ref,
                    schedule.reason_code,
                    schedule.error_code,
                    schedule.error_digest,
                    schedule.policy_id,
                    schedule.policy_version,
                    schedule.policy_digest,
                    schedule.semantics_id,
                    schedule.semantics_version,
                    schedule.semantics_digest,
                    schedule.next_eligible_at.isoformat(),
                    schedule.deadline_at.isoformat(),
                    schedule.attempt_deadline_at.isoformat(),
                    schedule.delay_seconds,
                    schedule.state,
                    schedule.claimed_by,
                    _timestamp(schedule.claimed_at),
                    schedule.created_at.isoformat(),
                    schedule.updated_at.isoformat(),
                    schedule.decision_digest,
                    schedule.record_digest,
                ),
            )
        except sqlite3.IntegrityError:
            existing = await self.get(schedule.schedule_id)
            if existing is None:
                raise
            if existing.record_digest != schedule.record_digest:
                raise ValueError("retry schedule identity conflicts with an existing durable schedule")
            return existing
        return schedule

    async def get(self, schedule_id: str) -> RetrySchedule | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_retry_schedules WHERE schedule_id = ?",
            (schedule_id,),
        ).fetchone()
        return None if row is None else _row_schedule(row)

    async def list_due(self, *, now: datetime, limit: int = 100) -> list[RetrySchedule]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0 or limit > 10_000:
            raise ValueError("retry schedule limit must be between 0 and 10000")
        current = aware_utc(now, field_name="now")
        rows = self._store._read_connection().execute(
            """
            SELECT * FROM atlas_retry_schedules
            WHERE state = 'scheduled' AND next_eligible_at <= ?
            ORDER BY next_eligible_at, schedule_id
            LIMIT ?
            """,
            (current.isoformat(), limit),
        ).fetchall()
        return [_row_schedule(row) for row in rows]

    async def list_for_attempt(self, attempt_id: str, *, limit: int = 100) -> list[RetrySchedule]:
        if not isinstance(attempt_id, str) or not attempt_id:
            raise ValueError("attempt_id must be a bounded non-empty string")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0 or limit > 10_000:
            raise ValueError("retry schedule limit must be between 0 and 10000")
        rows = self._store._read_connection().execute(
            """
            SELECT * FROM atlas_retry_schedules
            WHERE predecessor_attempt_id = ? OR successor_attempt_id = ?
            ORDER BY attempt_number, schedule_id
            LIMIT ?
            """,
            (attempt_id, attempt_id, limit),
        ).fetchall()
        return [_row_schedule(row) for row in rows]

    async def claim_due(
        self,
        schedule_id: str,
        *,
        owner_id: str,
        now: datetime,
        transaction: Transaction,
    ) -> RetrySchedule | None:
        connection = _connection_for_write(transaction)
        current = aware_utc(now, field_name="now")
        owner = bounded_owner(owner_id)
        row = connection.execute(
            "SELECT * FROM atlas_retry_schedules WHERE schedule_id = ?",
            (schedule_id,),
        ).fetchone()
        if row is None:
            return None
        existing = _row_schedule(row)
        if existing.state != RetryScheduleState.SCHEDULED.value or existing.next_eligible_at > current:
            return None
        updated = replace(existing, state=RetryScheduleState.CLAIMED, claimed_by=owner, claimed_at=current, updated_at=current)
        cursor = connection.execute(
            """
            UPDATE atlas_retry_schedules
            SET state = ?, claimed_by = ?, claimed_at = ?, updated_at = ?, record_digest = ?
            WHERE schedule_id = ? AND state = 'scheduled' AND next_eligible_at <= ?
            """,
            (updated.state, updated.claimed_by, updated.claimed_at.isoformat(), updated.updated_at.isoformat(), updated.record_digest, schedule_id, current.isoformat()),
        )
        return updated if cursor.rowcount == 1 else None

    async def cancel(
        self,
        schedule_id: str,
        *,
        reason_code: str,
        now: datetime,
        transaction: Transaction,
    ) -> RetrySchedule | None:
        connection = _connection_for_write(transaction)
        current = aware_utc(now, field_name="now")
        row = connection.execute("SELECT * FROM atlas_retry_schedules WHERE schedule_id = ?", (schedule_id,)).fetchone()
        if row is None:
            return None
        existing = _row_schedule(row)
        if existing.state in {RetryScheduleState.CANCELLED.value, RetryScheduleState.COMPLETED.value, RetryScheduleState.EXHAUSTED.value}:
            return existing
        updated = replace(existing, state=RetryScheduleState.CANCELLED, reason_code=bounded_reason(reason_code), updated_at=current)
        return await self._update_state(connection, existing, updated)

    async def complete(
        self,
        schedule_id: str,
        *,
        owner_id: str,
        now: datetime,
        transaction: Transaction,
    ) -> RetrySchedule | None:
        connection = _connection_for_write(transaction)
        current = aware_utc(now, field_name="now")
        row = connection.execute("SELECT * FROM atlas_retry_schedules WHERE schedule_id = ?", (schedule_id,)).fetchone()
        if row is None:
            return None
        existing = _row_schedule(row)
        if existing.state == RetryScheduleState.COMPLETED.value:
            return existing
        if existing.state != RetryScheduleState.CLAIMED.value or existing.claimed_by != owner_id:
            raise ValueError("retry schedule is not claimed by the completing owner")
        updated = replace(existing, state=RetryScheduleState.COMPLETED, updated_at=current)
        return await self._update_state(connection, existing, updated)

    async def _update_state(self, connection: sqlite3.Connection, existing: RetrySchedule, updated: RetrySchedule) -> RetrySchedule:
        cursor = connection.execute(
            """
            UPDATE atlas_retry_schedules
            SET state = ?, reason_code = ?, claimed_by = ?, claimed_at = ?,
                updated_at = ?, record_digest = ?
            WHERE schedule_id = ? AND state = ?
            """,
            (
                updated.state,
                updated.reason_code,
                updated.claimed_by,
                _timestamp(updated.claimed_at),
                updated.updated_at.isoformat(),
                updated.record_digest,
                existing.schedule_id,
                existing.state,
            ),
        )
        if cursor.rowcount != 1:
            return await self.get(existing.schedule_id)  # type: ignore[return-value]
        return updated


def bounded_owner(value: object) -> str:
    return bounded_text(value, field_name="owner_id", maximum=256)


def bounded_reason(value: object) -> str:
    return bounded_text(value, field_name="reason_code", maximum=128)


__all__ = ["SQLiteIdempotencyRepository", "SQLiteRetryScheduleRepository"]
