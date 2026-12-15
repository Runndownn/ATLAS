"""SQLite retention repository with immutable evidence rows and CAS updates."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

from atlas.persistence.base import Transaction
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.retention.models import (
    CleanupAttempt,
    RetentionHold,
    RetentionObject,
    RetentionPlan,
    RetentionPlanItem,
    RetentionPolicy,
    RetentionTombstone,
)

from atlas.persistence.sqlite_repositories import _connection_for_write


def _timestamp(value: str | datetime) -> datetime:
    return value if isinstance(value, datetime) else datetime.fromisoformat(value)


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _page(limit: int, *, name: str = "retention") -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= 1000:
        raise ValueError(f"{name} limit must be between 1 and 1000")
    return limit


def _row_object(row: sqlite3.Row) -> RetentionObject:
    return RetentionObject(
        object_id=row["object_id"],
        object_kind=row["object_kind"],
        provider=row["provider"],
        provider_key=row["provider_key"],
        retention_class=row["retention_class"],
        size_bytes=row["size_bytes"],
        created_at=_timestamp(row["created_at"]),
        last_referenced_at=_timestamp(row["last_referenced_at"]) if row["last_referenced_at"] else None,
        reference_count=row["reference_count"],
        lease_count=row["lease_count"],
        lifecycle_state=row["lifecycle_state"],
        ownership_state=row["ownership_state"],
        backup_state=row["backup_state"],
        status=row["status"],
        managed_root_id=row["managed_root_id"],
        schema_version=row["schema_version"],
        record_digest=row["record_digest"],
    )


def _row_hold(row: sqlite3.Row) -> RetentionHold:
    return RetentionHold(
        hold_id=row["hold_id"],
        object_id=row["object_id"],
        kind=row["kind"],
        reason=row["reason"],
        actor=row["actor"],
        created_at=_timestamp(row["created_at"]),
        released_at=_timestamp(row["released_at"]) if row["released_at"] else None,
        schema_version=row["schema_version"],
        record_digest=row["record_digest"],
    )


def _row_plan(row: sqlite3.Row) -> RetentionPlan:
    return RetentionPlan(
        plan_id=row["plan_id"],
        policy_version=row["policy_version"],
        policy_digest=row["policy_digest"],
        policy_document=json.loads(row["policy_json"]),
        created_at=_timestamp(row["created_at"]),
        actor=row["actor"],
        reason=row["reason"],
        status=row["status"],
        item_count=row["item_count"],
        eligible_count=row["eligible_count"],
        eligible_bytes=row["eligible_bytes"],
        precondition_digest=row["precondition_digest"],
        confirmed_at=_timestamp(row["confirmed_at"]) if row["confirmed_at"] else None,
        confirmed_by=row["confirmed_by"],
        schema_version=row["schema_version"],
        record_digest=row["record_digest"],
    )


def _row_item(row: sqlite3.Row) -> RetentionPlanItem:
    return RetentionPlanItem(
        item_id=row["item_id"],
        plan_id=row["plan_id"],
        object_id=row["object_id"],
        decision=row["decision"],
        reason_code=row["reason_code"],
        reason=row["reason"],
        object_digest=row["object_digest"],
        hold_digest=row["hold_digest"],
        precondition_digest=row["precondition_digest"],
        size_bytes=row["size_bytes"],
        execution_status=row["execution_status"],
        last_attempt_id=row["last_attempt_id"],
        tombstone_id=row["tombstone_id"],
        schema_version=row["schema_version"],
        record_digest=row["record_digest"],
    )


def _row_attempt(row: sqlite3.Row) -> CleanupAttempt:
    return CleanupAttempt(
        attempt_id=row["attempt_id"],
        plan_id=row["plan_id"],
        item_id=row["item_id"],
        object_id=row["object_id"],
        attempt_number=row["attempt_number"],
        status=row["status"],
        started_at=_timestamp(row["started_at"]),
        finished_at=_timestamp(row["finished_at"]) if row["finished_at"] else None,
        provider_status=row["provider_status"],
        error_code=row["error_code"],
        error_reason=row["error_reason"],
        precondition_digest=row["precondition_digest"],
        tombstone_id=row["tombstone_id"],
        schema_version=row["schema_version"],
        record_digest=row["record_digest"],
    )


def _row_tombstone(row: sqlite3.Row) -> RetentionTombstone:
    return RetentionTombstone(
        tombstone_id=row["tombstone_id"],
        plan_id=row["plan_id"],
        item_id=row["item_id"],
        attempt_id=row["attempt_id"],
        object_id=row["object_id"],
        provider=row["provider"],
        provider_key=row["provider_key"],
        status=row["status"],
        bytes_deleted=row["bytes_deleted"],
        observed_at=_timestamp(row["observed_at"]),
        reason=row["reason"],
        precondition_digest=row["precondition_digest"],
        schema_version=row["schema_version"],
        record_digest=row["record_digest"],
    )


class SQLiteRetentionRepository:
    """Persist retention evidence without exposing SQL to the service."""

    def __init__(self, store: Any) -> None:
        self._store = store

    async def upsert_object(self, record: RetentionObject, *, transaction: Transaction) -> None:
        if not isinstance(record, RetentionObject):
            raise TypeError("record must be a RetentionObject")
        connection = _connection_for_write(transaction)
        existing_row = connection.execute(
            "SELECT * FROM atlas_retention_objects WHERE object_id = ?",
            (record.object_id,),
        ).fetchone()
        if existing_row is not None:
            existing = _row_object(existing_row)
            if existing.status != "active":
                raise PersistenceError(
                    PersistenceErrorCode.CONSTRAINT,
                    operation="retention.object.upsert",
                    retryable=False,
                    reason="retention object is fenced after cleanup state transition",
                )
            immutable = (
                existing.object_kind,
                existing.provider,
                existing.provider_key,
                existing.retention_class,
                existing.size_bytes,
                existing.created_at,
                existing.managed_root_id,
            )
            proposed = (
                record.object_kind,
                record.provider,
                record.provider_key,
                record.retention_class,
                record.size_bytes,
                record.created_at,
                record.managed_root_id,
            )
            if immutable != proposed:
                raise PersistenceError(
                    PersistenceErrorCode.CONSTRAINT,
                    operation="retention.object.upsert",
                    retryable=False,
                    reason="retention object identity conflicts with retained evidence",
                )
            connection.execute(
                """
                UPDATE atlas_retention_objects
                SET last_referenced_at = ?, reference_count = ?, lease_count = ?,
                    lifecycle_state = ?, ownership_state = ?, backup_state = ?,
                    status = ?, record_digest = ?
                WHERE object_id = ?
                """,
                (
                    record.last_referenced_at.isoformat() if record.last_referenced_at else None,
                    record.reference_count,
                    record.lease_count,
                    record.lifecycle_state,
                    record.ownership_state,
                    record.backup_state,
                    record.status,
                    record.record_digest,
                    record.object_id,
                ),
            )
            return
        try:
            connection.execute(
                """
                INSERT INTO atlas_retention_objects (
                    object_id, object_kind, provider, provider_key, retention_class,
                    size_bytes, created_at, last_referenced_at, reference_count,
                    lease_count, lifecycle_state, ownership_state, backup_state,
                    status, managed_root_id, schema_version, record_digest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.object_id,
                    record.object_kind,
                    record.provider,
                    record.provider_key,
                    record.retention_class,
                    record.size_bytes,
                    record.created_at.isoformat(),
                    record.last_referenced_at.isoformat() if record.last_referenced_at else None,
                    record.reference_count,
                    record.lease_count,
                    record.lifecycle_state,
                    record.ownership_state,
                    record.backup_state,
                    record.status,
                    record.managed_root_id,
                    record.schema_version,
                    record.record_digest,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="retention.object.insert",
                retryable=False,
                reason="retention object identity conflicts with retained evidence",
            ) from exc

    async def get_object(self, object_id: str) -> RetentionObject | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_retention_objects WHERE object_id = ?",
            (object_id,),
        ).fetchone()
        return None if row is None else _row_object(row)

    async def list_objects(self, *, limit: int = 1000) -> list[RetentionObject]:
        limit = _page(limit, name="retention object")
        rows = self._store._read_connection().execute(
            "SELECT * FROM atlas_retention_objects ORDER BY created_at ASC, object_id ASC LIMIT ?",
            (limit,),
        ).fetchall()
        return [_row_object(row) for row in rows]

    async def update_object_status(self, object_id: str, *, status: str, transaction: Transaction) -> RetentionObject | None:
        connection = _connection_for_write(transaction)
        row = connection.execute(
            "SELECT * FROM atlas_retention_objects WHERE object_id = ?",
            (object_id,),
        ).fetchone()
        if row is None:
            return None
        updated = _row_object(row).with_status(status)
        connection.execute(
            "UPDATE atlas_retention_objects SET status = ?, record_digest = ? WHERE object_id = ?",
            (updated.status, updated.record_digest, updated.object_id),
        )
        return updated

    async def add_hold(self, hold: RetentionHold, *, transaction: Transaction) -> None:
        if not isinstance(hold, RetentionHold):
            raise TypeError("hold must be a RetentionHold")
        connection = _connection_for_write(transaction)
        try:
            connection.execute(
                """
                INSERT INTO atlas_retention_holds
                    (hold_id, object_id, kind, reason, actor, created_at, released_at, schema_version, record_digest)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    hold.hold_id,
                    hold.object_id,
                    hold.kind,
                    hold.reason,
                    hold.actor,
                    hold.created_at.isoformat(),
                    hold.released_at.isoformat() if hold.released_at else None,
                    hold.schema_version,
                    hold.record_digest,
                ),
            )
        except sqlite3.IntegrityError as exc:
            existing = connection.execute(
                "SELECT record_digest FROM atlas_retention_holds WHERE hold_id = ?",
                (hold.hold_id,),
            ).fetchone()
            if existing is not None and existing[0] == hold.record_digest:
                return
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="retention.hold.insert",
                retryable=False,
                reason="retention hold identity conflicts with retained evidence",
            ) from exc

    async def release_hold(self, hold_id: str, *, released_at: datetime, transaction: Transaction) -> RetentionHold | None:
        connection = _connection_for_write(transaction)
        row = connection.execute(
            "SELECT * FROM atlas_retention_holds WHERE hold_id = ?",
            (hold_id,),
        ).fetchone()
        if row is None:
            return None
        current = _row_hold(row)
        if current.released_at is not None:
            return current
        updated = current.release(released_at=released_at)
        connection.execute(
            "UPDATE atlas_retention_holds SET released_at = ?, record_digest = ? WHERE hold_id = ?",
            (updated.released_at.isoformat() if updated.released_at else None, updated.record_digest, updated.hold_id),
        )
        return updated

    async def list_holds(self, object_id: str, *, active_only: bool = True) -> list[RetentionHold]:
        connection = self._store._read_connection()
        rows = connection.execute(
            """
            SELECT * FROM atlas_retention_holds
            WHERE object_id = ? AND (? = 0 OR released_at IS NULL)
            ORDER BY created_at ASC, hold_id ASC
            """,
            (object_id, int(active_only)),
        ).fetchall()
        return [_row_hold(row) for row in rows]

    async def save_policy(self, policy: RetentionPolicy, *, transaction: Transaction) -> None:
        if not isinstance(policy, RetentionPolicy):
            raise TypeError("policy must be a RetentionPolicy")
        connection = _connection_for_write(transaction)
        policy_json = _json(policy.to_dict())
        existing = connection.execute(
            "SELECT record_digest, policy_json FROM atlas_retention_policies WHERE policy_digest = ?",
            (policy.policy_digest,),
        ).fetchone()
        if existing is not None:
            if existing[0] != policy.policy_digest or existing[1] != policy_json:
                raise PersistenceError(
                    PersistenceErrorCode.CONSTRAINT,
                    operation="retention.policy.save",
                    retryable=False,
                    reason="retention policy digest conflicts with retained policy snapshot",
                )
            return
        connection.execute(
            """
            INSERT INTO atlas_retention_policies
                (policy_digest, policy_version, policy_json, deletion_enabled, created_at, schema_version, record_digest)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                policy.policy_digest,
                policy.policy_version,
                policy_json,
                int(policy.deletion_enabled),
                datetime.now(UTC).isoformat(),
                policy.schema_version,
                policy.policy_digest,
            ),
        )

    async def get_policy(self, policy_digest: str) -> RetentionPolicy | None:
        row = self._store._read_connection().execute(
            "SELECT policy_json FROM atlas_retention_policies WHERE policy_digest = ?",
            (policy_digest,),
        ).fetchone()
        return None if row is None else RetentionPolicy.from_dict(json.loads(row[0]))

    async def create_plan(self, plan: RetentionPlan, items: tuple[RetentionPlanItem, ...], *, transaction: Transaction) -> None:
        if not isinstance(plan, RetentionPlan) or any(not isinstance(item, RetentionPlanItem) for item in items):
            raise TypeError("plan and items must be typed retention records")
        if plan.item_count != len(items):
            raise ValueError("plan item_count does not match supplied items")
        connection = _connection_for_write(transaction)
        try:
            connection.execute(
                """
                INSERT INTO atlas_retention_plans (
                    plan_id, policy_version, policy_digest, policy_json, created_at,
                    actor, reason, status, item_count, eligible_count, eligible_bytes,
                    precondition_digest, confirmed_at, confirmed_by, schema_version, record_digest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    plan.plan_id,
                    plan.policy_version,
                    plan.policy_digest,
                    _json(plan.policy_document),
                    plan.created_at.isoformat(),
                    plan.actor,
                    plan.reason,
                    plan.status,
                    plan.item_count,
                    plan.eligible_count,
                    plan.eligible_bytes,
                    plan.precondition_digest,
                    plan.confirmed_at.isoformat() if plan.confirmed_at else None,
                    plan.confirmed_by,
                    plan.schema_version,
                    plan.record_digest,
                ),
            )
            for item in items:
                if item.plan_id != plan.plan_id:
                    raise ValueError("plan item belongs to a different plan")
                connection.execute(
                    """
                    INSERT INTO atlas_retention_plan_items (
                        item_id, plan_id, object_id, decision, reason_code, reason,
                        object_digest, hold_digest, precondition_digest, size_bytes,
                        execution_status, last_attempt_id, tombstone_id, schema_version, record_digest
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item.item_id,
                        item.plan_id,
                        item.object_id,
                        item.decision,
                        item.reason_code,
                        item.reason,
                        item.object_digest,
                        item.hold_digest,
                        item.precondition_digest,
                        item.size_bytes,
                        item.execution_status,
                        item.last_attempt_id,
                        item.tombstone_id,
                        item.schema_version,
                        item.record_digest,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="retention.plan.create",
                retryable=False,
                reason="retention plan or item identity conflicts with retained evidence",
            ) from exc

    async def get_plan(self, plan_id: str) -> RetentionPlan | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_retention_plans WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        return None if row is None else _row_plan(row)

    async def list_plan_items(self, plan_id: str) -> list[RetentionPlanItem]:
        rows = self._store._read_connection().execute(
            "SELECT * FROM atlas_retention_plan_items WHERE plan_id = ? ORDER BY item_id ASC",
            (plan_id,),
        ).fetchall()
        return [_row_item(row) for row in rows]

    async def update_plan(self, plan: RetentionPlan, *, transaction: Transaction) -> None:
        connection = _connection_for_write(transaction)
        cursor = connection.execute(
            """
            UPDATE atlas_retention_plans SET
                status = ?, confirmed_at = ?, confirmed_by = ?, record_digest = ?
            WHERE plan_id = ?
            """,
            (
                plan.status,
                plan.confirmed_at.isoformat() if plan.confirmed_at else None,
                plan.confirmed_by,
                plan.record_digest,
                plan.plan_id,
            ),
        )
        if cursor.rowcount != 1:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="retention.plan.update",
                retryable=False,
                reason="retention plan is stale or missing",
            )

    async def update_plan_item(self, item: RetentionPlanItem, *, transaction: Transaction) -> None:
        connection = _connection_for_write(transaction)
        cursor = connection.execute(
            """
            UPDATE atlas_retention_plan_items SET
                execution_status = ?, last_attempt_id = ?, tombstone_id = ?, record_digest = ?
            WHERE item_id = ?
            """,
            (item.execution_status, item.last_attempt_id, item.tombstone_id, item.record_digest, item.item_id),
        )
        if cursor.rowcount != 1:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="retention.plan_item.update",
                retryable=False,
                reason="retention plan item is missing",
            )

    async def next_attempt_number(self, item_id: str) -> int:
        row = self._store._read_connection().execute(
            "SELECT COALESCE(MAX(attempt_number), 0) + 1 FROM atlas_retention_cleanup_attempts WHERE item_id = ?",
            (item_id,),
        ).fetchone()
        return int(row[0])

    async def append_attempt(self, attempt: CleanupAttempt, *, transaction: Transaction) -> None:
        connection = _connection_for_write(transaction)
        try:
            connection.execute(
                """
                INSERT INTO atlas_retention_cleanup_attempts (
                    attempt_id, plan_id, item_id, object_id, attempt_number, status,
                    started_at, finished_at, provider_status, error_code, error_reason,
                    precondition_digest, tombstone_id, schema_version, record_digest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt.attempt_id,
                    attempt.plan_id,
                    attempt.item_id,
                    attempt.object_id,
                    attempt.attempt_number,
                    attempt.status,
                    attempt.started_at.isoformat(),
                    attempt.finished_at.isoformat() if attempt.finished_at else None,
                    attempt.provider_status,
                    attempt.error_code,
                    attempt.error_reason,
                    attempt.precondition_digest,
                    attempt.tombstone_id,
                    attempt.schema_version,
                    attempt.record_digest,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="retention.attempt.append",
                retryable=False,
                reason="retention cleanup attempt identity conflicts with retained evidence",
            ) from exc

    async def update_attempt(self, attempt: CleanupAttempt, *, transaction: Transaction) -> None:
        connection = _connection_for_write(transaction)
        cursor = connection.execute(
            """
            UPDATE atlas_retention_cleanup_attempts SET
                status = ?, finished_at = ?, provider_status = ?, error_code = ?,
                error_reason = ?, tombstone_id = ?, record_digest = ?
            WHERE attempt_id = ?
            """,
            (
                attempt.status,
                attempt.finished_at.isoformat() if attempt.finished_at else None,
                attempt.provider_status,
                attempt.error_code,
                attempt.error_reason,
                attempt.tombstone_id,
                attempt.record_digest,
                attempt.attempt_id,
            ),
        )
        if cursor.rowcount != 1:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="retention.attempt.update",
                retryable=False,
                reason="retention cleanup attempt is missing",
            )

    async def append_tombstone(self, tombstone: RetentionTombstone, *, transaction: Transaction) -> None:
        connection = _connection_for_write(transaction)
        try:
            connection.execute(
                """
                INSERT INTO atlas_retention_tombstones (
                    tombstone_id, plan_id, item_id, attempt_id, object_id, provider,
                    provider_key, status, bytes_deleted, observed_at, reason,
                    precondition_digest, schema_version, record_digest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tombstone.tombstone_id,
                    tombstone.plan_id,
                    tombstone.item_id,
                    tombstone.attempt_id,
                    tombstone.object_id,
                    tombstone.provider,
                    tombstone.provider_key,
                    tombstone.status,
                    tombstone.bytes_deleted,
                    tombstone.observed_at.isoformat(),
                    tombstone.reason,
                    tombstone.precondition_digest,
                    tombstone.schema_version,
                    tombstone.record_digest,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="retention.tombstone.append",
                retryable=False,
                reason="retention tombstone identity conflicts with retained evidence",
            ) from exc

    async def list_attempts(self, *, item_id: str | None = None, limit: int = 1000) -> list[CleanupAttempt]:
        limit = _page(limit, name="retention attempt")
        rows = self._store._read_connection().execute(
            """
            SELECT * FROM atlas_retention_cleanup_attempts
            WHERE (? IS NULL OR item_id = ?)
            ORDER BY started_at ASC, attempt_id ASC LIMIT ?
            """,
            (item_id, item_id, limit),
        ).fetchall()
        return [_row_attempt(row) for row in rows]


__all__ = ["SQLiteRetentionRepository"]
