"""SQLite persistence for immutable durable events and outbox intent."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from atlas.events.models import DurableEvent, OutboxRecord, OutboxStatus
from atlas.persistence.base import Transaction
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.persistence.sqlite_repositories import _connection_for_write

_MAX_QUERY_LIMIT = 10_000
_DELIVERY_DISPOSITIONS = frozenset(
    {"started", "delivered", "retryable_failure", "permanent_failure", "unknown", "expired", "skipped"}
)


def _query_limit(value: int, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > _MAX_QUERY_LIMIT:
        raise ValueError(f"{field_name} must be an integer between 0 and {_MAX_QUERY_LIMIT}")
    return value


def _json_document(value: dict[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


class SQLiteDurableEventRepository:
    """Own durable-event append and outbox insertion inside caller transactions."""

    def __init__(self, store: Any) -> None:
        self._store = store

    async def allocate_sequence(self, stream_key: str, *, transaction: Transaction) -> int:
        if not isinstance(stream_key, str) or not stream_key or len(stream_key) > 256 or "\x00" in stream_key:
            raise ValueError("stream_key must be a bounded non-empty string")
        connection = _connection_for_write(transaction)
        row = connection.execute(
            "SELECT COALESCE(MAX(local_sequence), 0) + 1 AS next_sequence FROM atlas_durable_events WHERE stream_key = ?",
            (stream_key,),
        ).fetchone()
        sequence = int(row["next_sequence"])
        if sequence < 1:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="durable_events.allocate_sequence",
                retryable=False,
                reason="event sequence overflowed its positive domain",
            )
        return sequence

    async def append(
        self,
        event: DurableEvent,
        outbox: OutboxRecord,
        *,
        transaction: Transaction,
    ) -> None:
        if event.event_id != outbox.event_id:
            raise ValueError("outbox event reference must match the durable event")
        connection = _connection_for_write(transaction)
        connection.execute(
            """
            INSERT INTO atlas_durable_events
                (event_id, local_sequence, stream_key, event_class, schema_version,
                 payload_version, occurred_at, recorded_at, correlation_id,
                 causation_id, actor, job_id, phase_id, phase_run_id, attempt_id,
                 work_id, content_id, payload, payload_digest)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.event_id,
                event.local_sequence,
                event.stream_key,
                event.event_class,
                event.schema_version,
                event.payload_version,
                event.occurred_at.isoformat(),
                event.recorded_at.isoformat(),
                event.correlation_id,
                event.causation_id,
                event.actor,
                event.job_id,
                event.phase_id,
                event.phase_run_id,
                event.attempt_id,
                event.work_id,
                event.content_id,
                _json_document(event.payload),
                event.payload_digest,
            ),
        )
        connection.execute(
            """
            INSERT INTO atlas_event_outbox
                (outbox_id, event_id, destination, delivery_key, routing_key,
                 transport_payload, transport_headers, status, attempts,
                 next_attempt_at, leased_until, last_error, created_at,
                 delivered_at, lease_token, leased_by, dead_lettered_at, schema_version)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                outbox.outbox_id,
                outbox.event_id,
                outbox.destination,
                outbox.delivery_key,
                outbox.routing_key,
                _json_document(outbox.transport_payload),
                _json_document(outbox.transport_headers),
                outbox.status,
                outbox.attempts,
                None if outbox.next_attempt_at is None else outbox.next_attempt_at.isoformat(),
                None if outbox.leased_until is None else outbox.leased_until.isoformat(),
                outbox.last_error,
                outbox.created_at.isoformat(),
                None if outbox.delivered_at is None else outbox.delivered_at.isoformat(),
                outbox.lease_token,
                outbox.leased_by,
                None if outbox.dead_lettered_at is None else outbox.dead_lettered_at.isoformat(),
                outbox.schema_version,
            ),
        )

    async def list(
        self,
        *,
        stream_key: str | None = None,
        after_sequence: int = 0,
        include_archived: bool = False,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        bounded_limit = _query_limit(limit, field_name="event limit")
        if isinstance(after_sequence, bool) or not isinstance(after_sequence, int) or after_sequence < 0:
            raise ValueError("after_sequence must be a non-negative integer")
        connection = self._store._read_connection()
        clauses = ["local_sequence > ?"]
        arguments: list[Any] = [after_sequence]
        if stream_key is not None:
            clauses.append("stream_key = ?")
            arguments.append(stream_key)
        if not include_archived:
            clauses.append("retention_state = 'active'")
        arguments.append(bounded_limit)
        rows = connection.execute(
            f"""
            SELECT event_id, local_sequence, stream_key, event_class,
                   schema_version, payload_version, occurred_at, recorded_at,
                   correlation_id, causation_id, actor, job_id, phase_id,
                   phase_run_id, attempt_id, work_id, content_id, payload,
                   payload_digest, retention_state, archived_at, archive_reason
            FROM atlas_durable_events
            WHERE {' AND '.join(clauses)}
            ORDER BY local_sequence, event_id
            LIMIT ?
            """,
            arguments,
        ).fetchall()
        return [_event_row(row) for row in rows]

    async def list_outbox(self, *, status: str | None = None, limit: int = 1000) -> list[dict[str, Any]]:
        bounded_limit = _query_limit(limit, field_name="outbox limit")
        connection = self._store._read_connection()
        if status is None:
            rows = connection.execute(
                """
                SELECT outbox_id, event_id, destination, delivery_key, routing_key,
                       transport_payload, transport_headers, status, attempts,
                       next_attempt_at, leased_until, last_error, created_at,
                       delivered_at, lease_token, leased_by, dead_lettered_at,
                       schema_version
                FROM atlas_event_outbox
                ORDER BY created_at, outbox_id
                LIMIT ?
                """,
                (bounded_limit,),
            ).fetchall()
        else:
            normalized_status = getattr(status, "value", status)
            rows = connection.execute(
                """
                SELECT outbox_id, event_id, destination, delivery_key, routing_key,
                       transport_payload, transport_headers, status, attempts,
                       next_attempt_at, leased_until, last_error, created_at,
                       delivered_at, lease_token, leased_by, dead_lettered_at,
                       schema_version
                FROM atlas_event_outbox
                WHERE status = ?
                ORDER BY created_at, outbox_id
                LIMIT ?
                """,
                (normalized_status, bounded_limit),
            ).fetchall()
        return [_outbox_row(row) for row in rows]

    async def claim_outbox(
        self,
        *,
        destinations: tuple[str, ...],
        owner: str,
        now: datetime,
        lease_seconds: int,
        limit: int,
        transaction: Transaction,
    ) -> list[OutboxRecord]:
        if not destinations:
            return []
        if not isinstance(owner, str) or not owner or len(owner) > 128 or "\x00" in owner:
            raise ValueError("outbox owner must be a bounded non-empty string")
        if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or lease_seconds < 1:
            raise ValueError("lease_seconds must be a positive integer")
        bounded_limit = _query_limit(limit, field_name="claim limit")
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("outbox claim time must be timezone-aware")
        normalized_now = now.astimezone(UTC)
        placeholders = ",".join("?" for _ in destinations)
        connection = _connection_for_write(transaction)
        rows = connection.execute(
            f"""
            SELECT {_OUTBOX_COLUMNS_QUALIFIED}
            FROM atlas_event_outbox AS outbox
            JOIN atlas_durable_events AS event
              ON event.event_id = outbox.event_id
            WHERE outbox.destination IN ({placeholders})
              AND (
                    (outbox.status IN ('pending', 'retry')
                     AND (outbox.next_attempt_at IS NULL OR outbox.next_attempt_at <= ?))
                    OR (outbox.status = 'leased' AND outbox.leased_until IS NOT NULL AND outbox.leased_until <= ?)
                  )
            ORDER BY event.stream_key, event.local_sequence, event.event_id,
                     outbox.created_at, outbox.outbox_id
            LIMIT ?
            """,
            (*destinations, normalized_now.isoformat(), normalized_now.isoformat(), bounded_limit),
        ).fetchall()
        claimed: list[OutboxRecord] = []
        lease_until = normalized_now + timedelta(seconds=lease_seconds)
        for row in rows:
            old = _outbox_row(row)
            if old["status"] == OutboxStatus.LEASED.value and old["lease_token"]:
                connection.execute(
                    """
                    UPDATE atlas_event_delivery_attempts
                    SET disposition = 'expired', error = ?, finished_at = ?
                    WHERE outbox_id = ? AND lease_token = ? AND disposition = 'started'
                    """,
                    ("lease expired before acknowledgement", normalized_now.isoformat(), old["outbox_id"], old["lease_token"]),
                )
            token = str(uuid4())
            cursor = connection.execute(
                """
                UPDATE atlas_event_outbox
                SET status = 'leased', attempts = attempts + 1,
                    next_attempt_at = NULL, leased_until = ?,
                    lease_token = ?, leased_by = ?
                WHERE outbox_id = ?
                  AND (
                        (status IN ('pending', 'retry')
                         AND (next_attempt_at IS NULL OR next_attempt_at <= ?))
                        OR (status = 'leased' AND leased_until IS NOT NULL AND leased_until <= ?)
                      )
                """,
                (
                    lease_until.isoformat(),
                    token,
                    owner,
                    old["outbox_id"],
                    normalized_now.isoformat(),
                    normalized_now.isoformat(),
                ),
            )
            if cursor.rowcount != 1:
                continue
            attempt_number = int(old["attempts"]) + 1
            connection.execute(
                """
                INSERT INTO atlas_event_delivery_attempts
                    (delivery_attempt_id, outbox_id, event_id, attempt_number,
                     lease_token, worker_id, disposition, started_at)
                VALUES (?, ?, ?, ?, ?, ?, 'started', ?)
                """,
                (
                    str(uuid4()),
                    old["outbox_id"],
                    old["event_id"],
                    attempt_number,
                    token,
                    owner,
                    normalized_now.isoformat(),
                ),
            )
            updated = connection.execute(
                f"SELECT {_OUTBOX_COLUMNS} FROM atlas_event_outbox WHERE outbox_id = ?",
                (old["outbox_id"],),
            ).fetchone()
            if updated is not None:
                claimed.append(_outbox_model(_outbox_row(updated)))
        return claimed

    async def settle_outbox(
        self,
        *,
        outbox_id: str,
        lease_token: str,
        status: str,
        disposition: str,
        now: datetime,
        error: str | None,
        next_attempt_at: datetime | None,
        transaction: Transaction,
    ) -> bool:
        normalized_status = getattr(status, "value", status)
        if normalized_status not in {OutboxStatus.RETRY.value, OutboxStatus.DELIVERED.value, OutboxStatus.DEAD_LETTER.value}:
            raise ValueError("outbox settlement status is not supported")
        if disposition not in _DELIVERY_DISPOSITIONS or disposition == "started":
            raise ValueError("outbox settlement disposition is not terminal")
        if not isinstance(error, (str, type(None))) or (error is not None and (not error or len(error) > 512)):
            raise ValueError("outbox settlement error must be absent or a bounded non-empty string")
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("outbox settlement time must be timezone-aware")
        if next_attempt_at is not None and (next_attempt_at.tzinfo is None or next_attempt_at.utcoffset() is None):
            raise ValueError("outbox retry time must be timezone-aware")
        normalized_now = now.astimezone(UTC)
        normalized_next = None if next_attempt_at is None else next_attempt_at.astimezone(UTC)
        connection = _connection_for_write(transaction)
        delivered_at = normalized_now.isoformat() if normalized_status == OutboxStatus.DELIVERED.value else None
        dead_lettered_at = normalized_now.isoformat() if normalized_status == OutboxStatus.DEAD_LETTER.value else None
        cursor = connection.execute(
            """
            UPDATE atlas_event_outbox
            SET status = ?, next_attempt_at = ?, leased_until = NULL,
                lease_token = NULL, leased_by = NULL, last_error = ?,
                delivered_at = ?, dead_lettered_at = ?
            WHERE outbox_id = ? AND status = 'leased' AND lease_token = ?
            """,
            (
                normalized_status,
                None if normalized_next is None else normalized_next.isoformat(),
                error,
                delivered_at,
                dead_lettered_at,
                outbox_id,
                lease_token,
            ),
        )
        if cursor.rowcount != 1:
            return False
        attempt_cursor = connection.execute(
            """
            UPDATE atlas_event_delivery_attempts
            SET disposition = ?, error = ?, finished_at = ?
            WHERE outbox_id = ? AND lease_token = ? AND disposition = 'started'
            """,
            (disposition, error, normalized_now.isoformat(), outbox_id, lease_token),
        )
        if attempt_cursor.rowcount != 1:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="durable_events.settle_outbox",
                retryable=False,
                reason="leased outbox row has no matching delivery-attempt record",
            )
        return True

    async def retry_dead_letter(self, outbox_id: str, *, now: datetime, transaction: Transaction) -> bool:
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("dead-letter retry time must be timezone-aware")
        connection = _connection_for_write(transaction)
        cursor = connection.execute(
            """
            UPDATE atlas_event_outbox
            SET status = 'pending', next_attempt_at = ?, leased_until = NULL,
                lease_token = NULL, leased_by = NULL, last_error = NULL,
                delivered_at = NULL, dead_lettered_at = NULL
            WHERE outbox_id = ? AND status = 'dead_letter'
            """,
            (now.astimezone(UTC).isoformat(), outbox_id),
        )
        return cursor.rowcount == 1

    async def backlog(
        self,
        *,
        destinations: tuple[str, ...] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        connection = self._store._read_connection()
        clauses = ["status IN ('pending', 'retry', 'leased')"]
        arguments: list[Any] = []
        if destinations is not None:
            if not destinations:
                return {"size": 0, "ready": 0, "retry": 0, "leased": 0, "oldest_age_seconds": 0.0}
            clauses.append(f"destination IN ({','.join('?' for _ in destinations)})")
            arguments.extend(destinations)
        row = connection.execute(
            f"""
            SELECT COUNT(*) AS size,
                   SUM(CASE WHEN status IN ('pending', 'retry') THEN 1 ELSE 0 END) AS ready,
                   SUM(CASE WHEN status = 'retry' THEN 1 ELSE 0 END) AS retry,
                   SUM(CASE WHEN status = 'leased' THEN 1 ELSE 0 END) AS leased,
                   MIN(created_at) AS oldest_created_at
            FROM atlas_event_outbox
            WHERE {' AND '.join(clauses)}
            """,
            arguments,
        ).fetchone()
        oldest_age = 0.0
        if row["oldest_created_at"] and now is not None:
            if now.tzinfo is None or now.utcoffset() is None:
                raise ValueError("backlog time must be timezone-aware")
            oldest = datetime.fromisoformat(str(row["oldest_created_at"]))
            oldest_age = max(0.0, (now.astimezone(UTC) - oldest.astimezone(UTC)).total_seconds())
        return {
            "size": int(row["size"] or 0),
            "ready": int(row["ready"] or 0),
            "retry": int(row["retry"] or 0),
            "leased": int(row["leased"] or 0),
            "oldest_age_seconds": oldest_age,
        }

    async def list_delivery_attempts(self, *, outbox_id: str | None = None, limit: int = 1000) -> list[dict[str, Any]]:
        bounded_limit = _query_limit(limit, field_name="delivery-attempt limit")
        connection = self._store._read_connection()
        if outbox_id is None:
            rows = connection.execute(
                """
                SELECT delivery_attempt_id, outbox_id, event_id, attempt_number,
                       lease_token, worker_id, disposition, error, started_at,
                       finished_at
                FROM atlas_event_delivery_attempts
                ORDER BY started_at, delivery_attempt_id
                LIMIT ?
                """,
                (bounded_limit,),
            ).fetchall()
        else:
            rows = connection.execute(
                """
                SELECT delivery_attempt_id, outbox_id, event_id, attempt_number,
                       lease_token, worker_id, disposition, error, started_at,
                       finished_at
                FROM atlas_event_delivery_attempts
                WHERE outbox_id = ?
                ORDER BY attempt_number, delivery_attempt_id
                LIMIT ?
                """,
                (outbox_id, bounded_limit),
            ).fetchall()
        return [dict(row) for row in rows]

    async def archive_eligible(
        self,
        *,
        stream_key: str | None = None,
        cutoff: datetime,
        required_event_classes: tuple[str, ...],
        actor: str,
        reason: str,
        limit: int,
        transaction: Transaction,
    ) -> int:
        if cutoff.tzinfo is None or cutoff.utcoffset() is None:
            raise ValueError("retention cutoff must be timezone-aware")
        if not isinstance(actor, str) or not actor or len(actor) > 128 or "\x00" in actor:
            raise ValueError("retention actor must be a bounded non-empty string")
        if not isinstance(reason, str) or not reason or len(reason) > 256 or "\x00" in reason:
            raise ValueError("retention reason must be a bounded non-empty string")
        bounded_limit = _query_limit(limit, field_name="retention limit")
        required = tuple(getattr(item, "value", item) for item in required_event_classes)
        connection = _connection_for_write(transaction)
        arguments: list[Any] = [cutoff.astimezone(UTC).isoformat()]
        stream_clause = ""
        if stream_key is not None:
            if not isinstance(stream_key, str) or not stream_key or len(stream_key) > 256 or "\x00" in stream_key:
                raise ValueError("stream_key must be a bounded non-empty string")
            stream_clause = "AND stream_key = ?"
            arguments.append(stream_key)
        class_clause = ""
        if required:
            class_clause = f"AND event_class NOT IN ({','.join('?' for _ in required)})"
            arguments.extend(required)
        arguments.append(bounded_limit)
        rows = connection.execute(
            f"""
            SELECT event_id, stream_key
            FROM atlas_durable_events
            WHERE retention_state = 'active'
              AND recorded_at < ?
              {stream_clause}
              {class_clause}
            ORDER BY recorded_at, local_sequence, event_id
            LIMIT ?
            """,
            arguments,
        ).fetchall()
        archived_at = datetime.now(UTC).isoformat()
        archived = 0
        for row in rows:
            cursor = connection.execute(
                """
                UPDATE atlas_durable_events
                SET retention_state = 'archived', archived_at = ?, archive_reason = ?
                WHERE event_id = ? AND retention_state = 'active'
                """,
                (archived_at, reason, row["event_id"]),
            )
            if cursor.rowcount != 1:
                continue
            connection.execute(
                """
                INSERT INTO atlas_event_retention_actions
                    (action_id, event_id, stream_key, previous_state, new_state,
                     reason, actor, recorded_at)
                VALUES (?, ?, ?, 'active', 'archived', ?, ?, ?)
                """,
                (str(uuid4()), row["event_id"], row["stream_key"], reason, actor, archived_at),
            )
            archived += 1
        return archived

    async def retention_watermark(self, *, stream_key: str | None = None) -> int | None:
        connection = self._store._read_connection()
        if stream_key is None:
            row = connection.execute(
                "SELECT MAX(local_sequence) AS watermark FROM atlas_durable_events WHERE retention_state = 'archived'"
            ).fetchone()
        else:
            row = connection.execute(
                "SELECT MAX(local_sequence) AS watermark FROM atlas_durable_events WHERE stream_key = ? AND retention_state = 'archived'",
                (stream_key,),
            ).fetchone()
        return None if row["watermark"] is None else int(row["watermark"])

    async def list_retention_actions(self, *, stream_key: str | None = None, limit: int = 1000) -> list[dict[str, Any]]:
        bounded_limit = _query_limit(limit, field_name="retention-action limit")
        connection = self._store._read_connection()
        if stream_key is None:
            rows = connection.execute(
                """
                SELECT action_id, event_id, stream_key, previous_state, new_state,
                       reason, actor, recorded_at
                FROM atlas_event_retention_actions
                ORDER BY recorded_at, action_id
                LIMIT ?
                """,
                (bounded_limit,),
            ).fetchall()
        else:
            rows = connection.execute(
                """
                SELECT action_id, event_id, stream_key, previous_state, new_state,
                       reason, actor, recorded_at
                FROM atlas_event_retention_actions
                WHERE stream_key = ?
                ORDER BY recorded_at, action_id
                LIMIT ?
                """,
                (stream_key, bounded_limit),
            ).fetchall()
        return [dict(row) for row in rows]


def _event_row(row: sqlite3.Row) -> dict[str, Any]:
    values = dict(row)
    values["payload"] = json.loads(values["payload"])
    return values


def _outbox_row(row: sqlite3.Row) -> dict[str, Any]:
    values = dict(row)
    values["transport_payload"] = json.loads(values["transport_payload"])
    values["transport_headers"] = json.loads(values["transport_headers"])
    return values


_OUTBOX_COLUMNS = (
    "outbox_id, event_id, destination, delivery_key, routing_key, "
    "transport_payload, transport_headers, status, attempts, next_attempt_at, "
    "leased_until, last_error, created_at, delivered_at, lease_token, leased_by, "
    "dead_lettered_at, schema_version"
)

_OUTBOX_COLUMNS_QUALIFIED = (
    "outbox.outbox_id, outbox.event_id, outbox.destination, outbox.delivery_key, outbox.routing_key, "
    "outbox.transport_payload, outbox.transport_headers, outbox.status, outbox.attempts, "
    "outbox.next_attempt_at, outbox.leased_until, outbox.last_error, outbox.created_at, "
    "outbox.delivered_at, outbox.lease_token, outbox.leased_by, outbox.dead_lettered_at, "
    "outbox.schema_version"
)


def _outbox_model(values: dict[str, Any]) -> OutboxRecord:
    for field_name in ("next_attempt_at", "leased_until", "created_at", "delivered_at", "dead_lettered_at"):
        if values[field_name] is not None:
            values[field_name] = datetime.fromisoformat(str(values[field_name]))
    return OutboxRecord(**values)


__all__ = ["SQLiteDurableEventRepository"]
