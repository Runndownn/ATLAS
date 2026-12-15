"""SQLite persistence for immutable phase plans and fenced work-item claims."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from atlas.core.work_planner import PhaseWorkPlan
from atlas.models.contracts import aware_utc, bounded_text, nonnegative_integer, positive_integer, sha256_digest
from atlas.models.work_items import (
    WORK_ITEM_TERMINAL_STATES,
    WorkItem,
    WorkItemState,
)
from atlas.persistence.base import Transaction
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.persistence.sqlite_repositories import _connection_for_write


WORK_ITEM_REPOSITORY_SCHEMA_VERSION = "1.0"
MAX_REPOSITORY_PAGE = 4096


def _opaque(value: object, *, field_name: str, maximum: int = 256) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=maximum)
    if any(character.isspace() for character in normalized):
        raise ValueError(f"{field_name} must not contain whitespace")
    return normalized


def _limit(value: object, *, field_name: str) -> int:
    normalized = positive_integer(value, field_name=field_name)
    if normalized > MAX_REPOSITORY_PAGE:
        raise ValueError(f"{field_name} exceeds the bounded repository page size")
    return normalized


def _timestamp(value: datetime) -> str:
    return aware_utc(value, field_name="timestamp").isoformat()


def _from_timestamp(value: str | None) -> datetime | None:
    return None if value is None else aware_utc(datetime.fromisoformat(value), field_name="timestamp")


@dataclass(frozen=True)
class WorkItemRecord:
    """One item identity plus the mutable, fenced execution observation."""

    item: WorkItem
    plan_digest: str
    state_version: int
    fencing_epoch: int
    attempt_count: int
    claim_owner: str | None = None
    claim_token: str | None = None
    claim_expires_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.item, WorkItem):
            raise TypeError("item must be a WorkItem")
        object.__setattr__(self, "plan_digest", sha256_digest(self.plan_digest, field_name="plan_digest"))
        for field_name in ("state_version", "fencing_epoch", "attempt_count"):
            object.__setattr__(self, field_name, nonnegative_integer(getattr(self, field_name), field_name=field_name))
        owners = (self.claim_owner, self.claim_token, self.claim_expires_at)
        if any(value is not None for value in owners) and not all(value is not None for value in owners):
            raise ValueError("work-item claims require owner, token, and expiry together")
        if self.claim_owner is not None:
            object.__setattr__(self, "claim_owner", _opaque(self.claim_owner, field_name="claim_owner"))
            object.__setattr__(self, "claim_token", _opaque(self.claim_token, field_name="claim_token"))
            object.__setattr__(self, "claim_expires_at", aware_utc(self.claim_expires_at, field_name="claim_expires_at"))
        for field_name in ("created_at", "updated_at"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, aware_utc(value, field_name=field_name))

    @property
    def claimed(self) -> bool:
        return self.claim_token is not None


def _record_from_row(row: sqlite3.Row) -> WorkItemRecord:
    item = WorkItem.from_dict(json.loads(row["item_json"]))
    if item.work_item_id != row["work_item_id"] or item.item_digest != row["item_digest"]:
        raise PersistenceError(
            PersistenceErrorCode.SCHEMA_MISMATCH,
            operation="work_item.read",
            retryable=False,
            reason="persisted work-item identity does not match its canonical record",
        )
    if item.phase_run_id != row["phase_run_id"] or item.job_id != row["job_id"] or item.ordinal != row["ordinal"]:
        raise PersistenceError(
            PersistenceErrorCode.SCHEMA_MISMATCH,
            operation="work_item.read",
            retryable=False,
            reason="persisted work-item scope does not match its canonical record",
        )
    if item.state != row["state"] or bool(item.required) != bool(row["required"]):
        raise PersistenceError(
            PersistenceErrorCode.SCHEMA_MISMATCH,
            operation="work_item.read",
            retryable=False,
            reason="persisted work-item observation does not match its canonical record",
        )
    return WorkItemRecord(
        item=item,
        plan_digest=row["plan_digest"],
        state_version=row["state_version"],
        fencing_epoch=row["fencing_epoch"],
        attempt_count=row["attempt_count"],
        claim_owner=row["claim_owner"],
        claim_token=row["claim_token"],
        claim_expires_at=_from_timestamp(row["claim_expires_at"]),
        created_at=_from_timestamp(row["created_at"]),
        updated_at=_from_timestamp(row["updated_at"]),
    )


class SQLiteWorkItemRepository:
    """Own deterministic plan persistence and compare-and-set item claims."""

    def __init__(self, store: Any) -> None:
        self._store = store

    async def create_plan(self, plan: PhaseWorkPlan, *, transaction: Transaction) -> bool:
        if not isinstance(plan, PhaseWorkPlan):
            raise TypeError("plan must be a PhaseWorkPlan")
        if any(item.state not in {WorkItemState.PENDING.value, WorkItemState.READY.value} for item in plan.items):
            raise ValueError("new work plans may contain only pending or ready items")
        connection = _connection_for_write(transaction)
        existing = connection.execute(
            "SELECT plan_digest, plan_json, barrier_json FROM atlas_work_item_plans WHERE phase_run_id = ?",
            (plan.phase_run_id,),
        ).fetchone()
        plan_payload = plan.to_dict()
        plan_json = json.dumps(plan_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        barrier_json = json.dumps(plan.barrier.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        now = datetime.now(UTC)
        if existing is not None:
            if existing["plan_digest"] != plan.plan_digest or existing["plan_json"] != plan_json:
                raise PersistenceError(
                    PersistenceErrorCode.CONSTRAINT,
                    operation="work_item_plan.create",
                    retryable=False,
                    reason="phase run is already bound to a different work plan",
                )
            return False
        try:
            connection.execute(
                """
                INSERT INTO atlas_work_item_plans
                    (phase_run_id, job_id, phase, plan_digest, plan_json, barrier_json,
                     created_at, updated_at, schema_version)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    plan.phase_run_id,
                    plan.job_id,
                    plan.phase,
                    plan.plan_digest,
                    plan_json,
                    barrier_json,
                    _timestamp(now),
                    _timestamp(now),
                    WORK_ITEM_REPOSITORY_SCHEMA_VERSION,
                ),
            )
            for item in plan.items:
                connection.execute(
                    """
                    INSERT INTO atlas_work_items
                        (work_item_id, phase_run_id, job_id, ordinal, item_digest, item_json,
                         state, required, attempt_id, claim_owner, claim_token,
                         claim_expires_at, state_version, fencing_epoch, attempt_count,
                         result_ref, result_digest, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, 0, 0, 0, NULL, NULL, ?, ?)
                    """,
                    (
                        item.work_item_id,
                        item.phase_run_id,
                        item.job_id,
                        item.ordinal,
                        item.item_digest,
                        json.dumps(item.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                        item.state,
                        int(item.required),
                        _timestamp(now),
                        _timestamp(now),
                    ),
                )
            for item in plan.items:
                for dependency_id in item.dependency_ids:
                    connection.execute(
                        "INSERT INTO atlas_work_item_dependencies (work_item_id, dependency_id) VALUES (?, ?)",
                        (item.work_item_id, dependency_id),
                    )
        except sqlite3.IntegrityError as exc:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="work_item_plan.create",
                retryable=False,
                reason="work plan or item identity conflicts with retained state",
            ) from exc
        return True

    async def get_plan(self, phase_run_id: str) -> PhaseWorkPlan | None:
        _opaque(phase_run_id, field_name="phase_run_id")
        row = self._store._read_connection().execute(
            "SELECT plan_json FROM atlas_work_item_plans WHERE phase_run_id = ?", (phase_run_id,)
        ).fetchone()
        return None if row is None else PhaseWorkPlan.from_dict(json.loads(row["plan_json"]))

    def _select_sql(self) -> str:
        return """
            SELECT i.*, p.plan_digest
            FROM atlas_work_items AS i
            JOIN atlas_work_item_plans AS p ON p.phase_run_id = i.phase_run_id
        """

    async def get(self, work_item_id: str) -> WorkItemRecord | None:
        _opaque(work_item_id, field_name="work_item_id")
        row = self._store._read_connection().execute(
            self._select_sql() + " WHERE i.work_item_id = ?", (work_item_id,)
        ).fetchone()
        return None if row is None else _record_from_row(row)

    async def list_phase(
        self,
        phase_run_id: str,
        *,
        state: str | None = None,
        limit: int = 100,
        after_ordinal: int | None = None,
    ) -> list[WorkItemRecord]:
        _opaque(phase_run_id, field_name="phase_run_id")
        page_size = _limit(limit, field_name="limit")
        if state is not None and state not in {item.value for item in WorkItemState}:
            raise ValueError(f"unsupported work-item state {state!r}")
        if after_ordinal is not None:
            nonnegative_integer(after_ordinal, field_name="after_ordinal")
        clauses = ["i.phase_run_id = ?"]
        params: list[Any] = [phase_run_id]
        if state is not None:
            clauses.append("i.state = ?")
            params.append(state)
        if after_ordinal is not None:
            clauses.append("i.ordinal > ?")
            params.append(after_ordinal)
        params.append(page_size)
        rows = self._store._read_connection().execute(
            self._select_sql() + " WHERE " + " AND ".join(clauses) + " ORDER BY i.ordinal, i.work_item_id LIMIT ?",
            tuple(params),
        ).fetchall()
        return [_record_from_row(row) for row in rows]

    async def list_ready(
        self,
        phase_run_id: str,
        *,
        limit: int = 100,
        after_ordinal: int | None = None,
        now: datetime | None = None,
    ) -> list[WorkItemRecord]:
        _opaque(phase_run_id, field_name="phase_run_id")
        page_size = _limit(limit, field_name="limit")
        if after_ordinal is not None:
            nonnegative_integer(after_ordinal, field_name="after_ordinal")
        when = _timestamp(now or datetime.now(UTC))
        clauses = [
            "i.phase_run_id = ?",
            "i.state IN ('pending', 'ready')",
            "i.claim_token IS NULL",
            "NOT EXISTS (SELECT 1 FROM atlas_work_item_dependencies d "
            "JOIN atlas_work_items dependency ON dependency.work_item_id = d.dependency_id "
            "WHERE d.work_item_id = i.work_item_id AND dependency.state <> 'succeeded')",
        ]
        params: list[Any] = [phase_run_id]
        if after_ordinal is not None:
            clauses.append("i.ordinal > ?")
            params.append(after_ordinal)
        # A timestamp parameter keeps the query explicit for future backends;
        # pending/ready rows do not have active claims, so expiry is not used
        # as an implicit admission path.
        _ = when
        params.append(page_size)
        rows = self._store._read_connection().execute(
            self._select_sql() + " WHERE " + " AND ".join(clauses) + " ORDER BY i.ordinal, i.work_item_id LIMIT ?",
            tuple(params),
        ).fetchall()
        return [_record_from_row(row) for row in rows]

    async def claim(
        self,
        work_item_id: str,
        *,
        owner: str,
        claim_token: str,
        attempt_id: str,
        lease_seconds: int,
        expected_state_version: int | None = None,
        transaction: Transaction,
    ) -> WorkItemRecord | None:
        _opaque(work_item_id, field_name="work_item_id")
        owner = _opaque(owner, field_name="claim_owner")
        claim_token = _opaque(claim_token, field_name="claim_token")
        attempt_id = _opaque(attempt_id, field_name="attempt_id")
        lease_seconds = positive_integer(lease_seconds, field_name="lease_seconds")
        if expected_state_version is not None:
            nonnegative_integer(expected_state_version, field_name="expected_state_version")
        connection = _connection_for_write(transaction)
        current = connection.execute(self._select_sql() + " WHERE i.work_item_id = ?", (work_item_id,)).fetchone()
        if current is None or current["state"] not in {WorkItemState.PENDING.value, WorkItemState.READY.value}:
            return None
        if expected_state_version is not None and current["state_version"] != expected_state_version:
            return None
        dependency_blocked = connection.execute(
            """
            SELECT 1
            FROM atlas_work_item_dependencies AS d
            JOIN atlas_work_items AS dependency ON dependency.work_item_id = d.dependency_id
            WHERE d.work_item_id = ? AND dependency.state <> 'succeeded'
            LIMIT 1
            """,
            (work_item_id,),
        ).fetchone()
        if dependency_blocked is not None:
            return None
        item = WorkItem.from_dict(json.loads(current["item_json"]))
        running = replace(item, state=WorkItemState.RUNNING, attempt_id=attempt_id, result_ref=None, result_digest=None)
        expires = datetime.now(UTC) + timedelta(seconds=lease_seconds)
        cursor = connection.execute(
            """
            UPDATE atlas_work_items
            SET item_json = ?, state = 'running', attempt_id = ?, claim_owner = ?,
                claim_token = ?, claim_expires_at = ?, state_version = state_version + 1,
                fencing_epoch = fencing_epoch + 1, attempt_count = attempt_count + 1,
                result_ref = NULL, result_digest = NULL, updated_at = ?
            WHERE work_item_id = ? AND state IN ('pending', 'ready')
              AND claim_token IS NULL AND state_version = ?
            """,
            (
                json.dumps(running.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                attempt_id,
                owner,
                claim_token,
                _timestamp(expires),
                _timestamp(datetime.now(UTC)),
                work_item_id,
                current["state_version"],
            ),
        )
        if cursor.rowcount != 1:
            return None
        row = connection.execute(self._select_sql() + " WHERE i.work_item_id = ?", (work_item_id,)).fetchone()
        return None if row is None else _record_from_row(row)

    async def finish(
        self,
        work_item_id: str,
        *,
        owner: str,
        claim_token: str,
        state: str,
        result_ref: str | None = None,
        result_digest: str | None = None,
        expected_state_version: int | None = None,
        retry: bool = False,
        transaction: Transaction,
    ) -> WorkItemRecord | None:
        _opaque(work_item_id, field_name="work_item_id")
        owner = _opaque(owner, field_name="claim_owner")
        claim_token = _opaque(claim_token, field_name="claim_token")
        if state not in WORK_ITEM_TERMINAL_STATES:
            raise ValueError("finish state must be terminal")
        if retry and state not in {WorkItemState.FAILED.value, WorkItemState.TIMED_OUT.value, WorkItemState.CANCELLED.value}:
            raise ValueError("only failed, timed-out, or cancelled work may be retried")
        if (result_ref is None) != (result_digest is None):
            raise ValueError("result_ref and result_digest must be supplied together")
        if result_ref is not None:
            result_ref = _opaque(result_ref, field_name="result_ref")
            result_digest = sha256_digest(result_digest, field_name="result_digest")
        if expected_state_version is not None:
            nonnegative_integer(expected_state_version, field_name="expected_state_version")
        connection = _connection_for_write(transaction)
        current = connection.execute(self._select_sql() + " WHERE i.work_item_id = ?", (work_item_id,)).fetchone()
        if current is None or current["state"] != WorkItemState.RUNNING.value:
            return None
        if current["claim_owner"] != owner or current["claim_token"] != claim_token:
            return None
        if expected_state_version is not None and current["state_version"] != expected_state_version:
            return None
        item = WorkItem.from_dict(json.loads(current["item_json"]))
        if retry:
            next_item = replace(item, state=WorkItemState.READY, attempt_id=None, result_ref=None, result_digest=None)
            next_state = WorkItemState.READY.value
            next_attempt_id = None
            next_ref = None
            next_digest = None
        else:
            next_item = replace(item, state=state, result_ref=result_ref, result_digest=result_digest)
            next_state = state
            next_attempt_id = item.attempt_id
            next_ref = result_ref
            next_digest = result_digest
        cursor = connection.execute(
            """
            UPDATE atlas_work_items
            SET item_json = ?, state = ?, attempt_id = ?, claim_owner = NULL,
                claim_token = NULL, claim_expires_at = NULL, state_version = state_version + 1,
                result_ref = ?, result_digest = ?, updated_at = ?
            WHERE work_item_id = ? AND state = 'running' AND claim_owner = ?
              AND claim_token = ? AND state_version = ?
            """,
            (
                json.dumps(next_item.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                next_state,
                next_attempt_id,
                next_ref,
                next_digest,
                _timestamp(datetime.now(UTC)),
                work_item_id,
                owner,
                claim_token,
                current["state_version"],
            ),
        )
        if cursor.rowcount != 1:
            return None
        row = connection.execute(self._select_sql() + " WHERE i.work_item_id = ?", (work_item_id,)).fetchone()
        return None if row is None else _record_from_row(row)

    async def release(
        self,
        work_item_id: str,
        *,
        owner: str,
        claim_token: str,
        expected_state_version: int | None = None,
        transaction: Transaction,
    ) -> WorkItemRecord | None:
        _opaque(work_item_id, field_name="work_item_id")
        owner = _opaque(owner, field_name="claim_owner")
        claim_token = _opaque(claim_token, field_name="claim_token")
        if expected_state_version is not None:
            nonnegative_integer(expected_state_version, field_name="expected_state_version")
        connection = _connection_for_write(transaction)
        current = connection.execute(self._select_sql() + " WHERE i.work_item_id = ?", (work_item_id,)).fetchone()
        if current is None or current["state"] != WorkItemState.RUNNING.value:
            return None
        if current["claim_owner"] != owner or current["claim_token"] != claim_token:
            return None
        if expected_state_version is not None and current["state_version"] != expected_state_version:
            return None
        item = WorkItem.from_dict(json.loads(current["item_json"]))
        ready = replace(item, state=WorkItemState.READY, attempt_id=None, result_ref=None, result_digest=None)
        cursor = connection.execute(
            """
            UPDATE atlas_work_items
            SET item_json = ?, state = 'ready', attempt_id = NULL, claim_owner = NULL,
                claim_token = NULL, claim_expires_at = NULL, state_version = state_version + 1,
                updated_at = ?
            WHERE work_item_id = ? AND state = 'running' AND claim_owner = ?
              AND claim_token = ? AND state_version = ?
            """,
            (
                json.dumps(ready.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                _timestamp(datetime.now(UTC)),
                work_item_id,
                owner,
                claim_token,
                current["state_version"],
            ),
        )
        if cursor.rowcount != 1:
            return None
        row = connection.execute(self._select_sql() + " WHERE i.work_item_id = ?", (work_item_id,)).fetchone()
        return None if row is None else _record_from_row(row)

    async def reclaim_expired(
        self,
        *,
        phase_run_id: str | None = None,
        now: datetime | None = None,
        limit: int = 100,
        transaction: Transaction,
    ) -> int:
        page_size = _limit(limit, field_name="limit")
        if phase_run_id is not None:
            _opaque(phase_run_id, field_name="phase_run_id")
        when = aware_utc(now or datetime.now(UTC), field_name="now")
        connection = _connection_for_write(transaction)
        clauses = ["state = 'running'", "claim_expires_at IS NOT NULL", "claim_expires_at <= ?"]
        params: list[Any] = [_timestamp(when)]
        if phase_run_id is not None:
            clauses.append("phase_run_id = ?")
            params.append(phase_run_id)
        params.append(page_size)
        rows = connection.execute(
            "SELECT work_item_id, state_version, item_json FROM atlas_work_items WHERE "
            + " AND ".join(clauses)
            + " ORDER BY ordinal, work_item_id LIMIT ?",
            tuple(params),
        ).fetchall()
        reclaimed = 0
        for row in rows:
            item = WorkItem.from_dict(json.loads(row["item_json"]))
            ready = replace(item, state=WorkItemState.READY, attempt_id=None, result_ref=None, result_digest=None)
            cursor = connection.execute(
                """
                UPDATE atlas_work_items
                SET item_json = ?, state = 'ready', attempt_id = NULL,
                    claim_owner = NULL, claim_token = NULL, claim_expires_at = NULL,
                    state_version = state_version + 1, fencing_epoch = fencing_epoch + 1,
                    updated_at = ?
                WHERE work_item_id = ? AND state = 'running' AND state_version = ?
                  AND claim_expires_at <= ?
                """,
                (
                    json.dumps(ready.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    _timestamp(when),
                    row["work_item_id"],
                    row["state_version"],
                    _timestamp(when),
                ),
            )
            reclaimed += int(cursor.rowcount == 1)
        return reclaimed


__all__ = [
    "MAX_REPOSITORY_PAGE",
    "SQLiteWorkItemRepository",
    "WORK_ITEM_REPOSITORY_SCHEMA_VERSION",
    "WorkItemRecord",
]
