"""SQLite persistence for signed webhook policy and delivery evidence."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from atlas.models.webhooks import (
    WebhookDelivery,
    WebhookDeliveryAttempt,
    WebhookIntegrityError,
    WebhookSubscription,
)
from atlas.persistence.base import Transaction
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.persistence.sqlite_repositories import _connection_for_write


_SUBSCRIPTION_COLUMNS = (
    "subscription_id", "endpoint_url", "secret_ref", "event_classes_json", "status",
    "timeout_seconds", "max_attempts", "max_response_bytes", "disable_after_failures",
    "consecutive_failures", "created_at", "updated_at", "disabled_at", "schema_version", "record_digest",
)
_DELIVERY_COLUMNS = (
    "delivery_id", "subscription_id", "event_id", "stream_key", "local_sequence",
    "event_schema_version", "body_digest", "status", "attempt_count", "next_attempt_at",
    "last_response_status", "last_response_content_type", "last_response_length",
    "last_error_code", "last_error_reason", "created_at", "updated_at", "delivered_at",
    "dead_lettered_at", "schema_version", "record_digest",
)
_ATTEMPT_COLUMNS = (
    "attempt_id", "delivery_id", "subscription_id", "attempt_number", "event_id",
    "local_sequence", "event_schema_version", "body_digest", "signed_at", "nonce", "status",
    "started_at", "finished_at", "response_status", "response_content_type", "response_length",
    "error_code", "error_reason", "schema_version", "record_digest",
)


def _persistence_error(operation: str, reason: str, *, constraint: bool = False) -> PersistenceError:
    return PersistenceError(
        PersistenceErrorCode.CONSTRAINT if constraint else PersistenceErrorCode.SCHEMA_MISMATCH,
        operation=operation,
        retryable=False,
        reason=reason,
    )


def _row_subscription(row: sqlite3.Row) -> WebhookSubscription:
    payload = {column: row[column] for column in _SUBSCRIPTION_COLUMNS if column != "event_classes_json"}
    try:
        payload["event_classes"] = tuple(json.loads(row["event_classes_json"]))
        result = WebhookSubscription.from_dict(payload)
    except (TypeError, ValueError, json.JSONDecodeError, WebhookIntegrityError) as exc:
        raise _persistence_error("webhooks.subscription.read", "webhook subscription digest or schema verification failed") from exc
    return result


def _row_delivery(row: sqlite3.Row) -> WebhookDelivery:
    payload = {column: row[column] for column in _DELIVERY_COLUMNS}
    for field_name in ("next_attempt_at", "created_at", "updated_at", "delivered_at", "dead_lettered_at"):
        if payload[field_name] is not None:
            payload[field_name] = datetime.fromisoformat(str(payload[field_name]))
    try:
        result = WebhookDelivery(
            delivery_id=payload["delivery_id"],
            subscription_id=payload["subscription_id"],
            event_id=payload["event_id"],
            stream_key=payload["stream_key"],
            local_sequence=payload["local_sequence"],
            event_schema_version=payload["event_schema_version"],
            body_digest=payload["body_digest"],
            status=payload["status"],
            attempt_count=payload["attempt_count"],
            next_attempt_at=payload["next_attempt_at"],
            last_response_status=payload["last_response_status"],
            last_response_content_type=payload["last_response_content_type"],
            last_response_length=payload["last_response_length"],
            last_error_code=payload["last_error_code"],
            last_error_reason=payload["last_error_reason"],
            created_at=payload["created_at"],
            updated_at=payload["updated_at"],
            delivered_at=payload["delivered_at"],
            dead_lettered_at=payload["dead_lettered_at"],
            schema_version=payload["schema_version"],
        )
    except (TypeError, ValueError, WebhookIntegrityError) as exc:
        raise _persistence_error("webhooks.delivery.read", "webhook delivery schema verification failed") from exc
    if result.record_digest != payload["record_digest"]:
        raise _persistence_error("webhooks.delivery.read", "webhook delivery digest verification failed")
    return result


def _row_attempt(row: sqlite3.Row) -> WebhookDeliveryAttempt:
    payload = {column: row[column] for column in _ATTEMPT_COLUMNS}
    for field_name in ("signed_at", "started_at", "finished_at"):
        if payload[field_name] is not None:
            payload[field_name] = datetime.fromisoformat(str(payload[field_name]))
    try:
        result = WebhookDeliveryAttempt(**{key: payload[key] for key in _ATTEMPT_COLUMNS if key != "record_digest"})
    except (TypeError, ValueError, WebhookIntegrityError) as exc:
        raise _persistence_error("webhooks.attempt.read", "webhook attempt schema verification failed") from exc
    if result.record_digest != payload["record_digest"]:
        raise _persistence_error("webhooks.attempt.read", "webhook attempt digest verification failed")
    return result


class SQLiteWebhookRepository:
    """Persist policy, stable delivery identity, and bounded attempt evidence."""

    def __init__(self, store: Any) -> None:
        self._store = store

    async def create_subscription(self, subscription: WebhookSubscription, *, transaction: Transaction) -> WebhookSubscription:
        if not isinstance(subscription, WebhookSubscription):
            raise TypeError("subscription must be a WebhookSubscription")
        connection = _connection_for_write(transaction)
        payload = subscription.to_dict()
        try:
            connection.execute(
                """
                INSERT INTO atlas_webhook_subscriptions (
                    subscription_id, endpoint_url, secret_ref, event_classes_json, status,
                    timeout_seconds, max_attempts, max_response_bytes, disable_after_failures,
                    consecutive_failures, created_at, updated_at, disabled_at, schema_version, record_digest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload["subscription_id"], payload["endpoint_url"], payload["secret_ref"],
                    json.dumps(payload["event_classes"], sort_keys=True, separators=(",", ":")),
                    payload["status"], payload["timeout_seconds"], payload["max_attempts"],
                    payload["max_response_bytes"], payload["disable_after_failures"],
                    payload["consecutive_failures"], payload["created_at"], payload["updated_at"],
                    payload["disabled_at"], payload["schema_version"], payload["record_digest"],
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise _persistence_error("webhooks.subscription.create", "webhook subscription identity or policy was rejected", constraint=True) from exc
        return subscription

    async def get_subscription(self, subscription_id: str) -> WebhookSubscription | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_webhook_subscriptions WHERE subscription_id = ?",
            (subscription_id,),
        ).fetchone()
        return None if row is None else _row_subscription(row)

    async def list_subscriptions(self, *, status: str | None = "active", limit: int = 1000) -> tuple[WebhookSubscription, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= 1000:
            raise ValueError("webhook subscription limit must be between 1 and 1000")
        if status is None:
            rows = self._store._read_connection().execute(
                "SELECT * FROM atlas_webhook_subscriptions ORDER BY created_at, subscription_id LIMIT ?",
                (limit,),
            ).fetchall()
        else:
            rows = self._store._read_connection().execute(
                "SELECT * FROM atlas_webhook_subscriptions WHERE status = ? ORDER BY created_at, subscription_id LIMIT ?",
                (getattr(status, "value", status), limit),
            ).fetchall()
        return tuple(_row_subscription(row) for row in rows)

    async def update_subscription(self, subscription: WebhookSubscription, *, transaction: Transaction) -> WebhookSubscription:
        if not isinstance(subscription, WebhookSubscription):
            raise TypeError("subscription must be a WebhookSubscription")
        connection = _connection_for_write(transaction)
        payload = subscription.to_dict()
        cursor = connection.execute(
            """
            UPDATE atlas_webhook_subscriptions
            SET endpoint_url = ?, secret_ref = ?, event_classes_json = ?, status = ?,
                timeout_seconds = ?, max_attempts = ?, max_response_bytes = ?,
                disable_after_failures = ?, consecutive_failures = ?, updated_at = ?,
                disabled_at = ?, record_digest = ?
            WHERE subscription_id = ?
            """,
            (
                payload["endpoint_url"], payload["secret_ref"],
                json.dumps(payload["event_classes"], sort_keys=True, separators=(",", ":")),
                payload["status"], payload["timeout_seconds"], payload["max_attempts"],
                payload["max_response_bytes"], payload["disable_after_failures"],
                payload["consecutive_failures"], payload["updated_at"], payload["disabled_at"],
                payload["record_digest"], payload["subscription_id"],
            ),
        )
        if cursor.rowcount != 1:
            raise _persistence_error("webhooks.subscription.update", "webhook subscription does not exist")
        return subscription

    async def create_or_get_delivery(self, delivery: WebhookDelivery, *, transaction: Transaction) -> tuple[WebhookDelivery, bool]:
        if not isinstance(delivery, WebhookDelivery):
            raise TypeError("delivery must be a WebhookDelivery")
        connection = _connection_for_write(transaction)
        existing_row = connection.execute(
            "SELECT * FROM atlas_webhook_deliveries WHERE delivery_id = ?",
            (delivery.delivery_id,),
        ).fetchone()
        if existing_row is not None:
            existing = _row_delivery(existing_row)
            immutable = ("subscription_id", "event_id", "stream_key", "local_sequence", "event_schema_version", "body_digest")
            if any(getattr(existing, field) != getattr(delivery, field) for field in immutable):
                raise _persistence_error("webhooks.delivery.create", "webhook delivery identity conflict", constraint=True)
            return existing, False
        payload = delivery.to_dict()
        try:
            connection.execute(
                """
                INSERT INTO atlas_webhook_deliveries (
                    delivery_id, subscription_id, event_id, stream_key, local_sequence,
                    event_schema_version, body_digest, status, attempt_count, next_attempt_at,
                    last_response_status, last_response_content_type, last_response_length,
                    last_error_code, last_error_reason, created_at, updated_at, delivered_at,
                    dead_lettered_at, schema_version, record_digest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                tuple(payload[field] for field in _DELIVERY_COLUMNS[:9])
                + tuple(payload[field] for field in _DELIVERY_COLUMNS[9:]),
            )
        except sqlite3.IntegrityError as exc:
            existing_row = connection.execute(
                "SELECT * FROM atlas_webhook_deliveries WHERE delivery_id = ?",
                (delivery.delivery_id,),
            ).fetchone()
            if existing_row is not None:
                existing = _row_delivery(existing_row)
                immutable = ("subscription_id", "event_id", "stream_key", "local_sequence", "event_schema_version", "body_digest")
                if any(getattr(existing, field) != getattr(delivery, field) for field in immutable):
                    raise _persistence_error("webhooks.delivery.create", "webhook delivery identity conflict", constraint=True) from exc
                return existing, False
            raise _persistence_error("webhooks.delivery.create", "webhook delivery identity was rejected", constraint=True) from exc
        return delivery, True

    async def get_delivery(self, delivery_id: str) -> WebhookDelivery | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_webhook_deliveries WHERE delivery_id = ?",
            (delivery_id,),
        ).fetchone()
        return None if row is None else _row_delivery(row)

    async def update_delivery(self, delivery: WebhookDelivery, *, transaction: Transaction) -> WebhookDelivery:
        if not isinstance(delivery, WebhookDelivery):
            raise TypeError("delivery must be a WebhookDelivery")
        payload = delivery.to_dict()
        connection = _connection_for_write(transaction)
        cursor = connection.execute(
            """
            UPDATE atlas_webhook_deliveries
            SET status = ?, attempt_count = ?, next_attempt_at = ?, last_response_status = ?,
                last_response_content_type = ?, last_response_length = ?, last_error_code = ?,
                last_error_reason = ?, updated_at = ?, delivered_at = ?, dead_lettered_at = ?,
                record_digest = ?
            WHERE delivery_id = ?
            """,
            (
                payload["status"], payload["attempt_count"], payload["next_attempt_at"],
                payload["last_response_status"], payload["last_response_content_type"],
                payload["last_response_length"], payload["last_error_code"], payload["last_error_reason"],
                payload["updated_at"], payload["delivered_at"], payload["dead_lettered_at"],
                payload["record_digest"], payload["delivery_id"],
            ),
        )
        if cursor.rowcount != 1:
            raise _persistence_error("webhooks.delivery.update", "webhook delivery does not exist")
        return delivery

    async def create_attempt(self, attempt: WebhookDeliveryAttempt, *, transaction: Transaction) -> WebhookDeliveryAttempt:
        if not isinstance(attempt, WebhookDeliveryAttempt):
            raise TypeError("attempt must be a WebhookDeliveryAttempt")
        payload = attempt.to_dict()
        connection = _connection_for_write(transaction)
        try:
            connection.execute(
                """
                INSERT INTO atlas_webhook_delivery_attempts (
                    attempt_id, delivery_id, subscription_id, attempt_number, event_id,
                    local_sequence, event_schema_version, body_digest, signed_at, nonce, status,
                    started_at, finished_at, response_status, response_content_type, response_length,
                    error_code, error_reason, schema_version, record_digest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                tuple(payload[field] for field in _ATTEMPT_COLUMNS),
            )
        except sqlite3.IntegrityError as exc:
            raise _persistence_error("webhooks.attempt.create", "webhook attempt identity was rejected", constraint=True) from exc
        return attempt

    async def update_attempt(self, attempt: WebhookDeliveryAttempt, *, transaction: Transaction) -> WebhookDeliveryAttempt:
        if not isinstance(attempt, WebhookDeliveryAttempt):
            raise TypeError("attempt must be a WebhookDeliveryAttempt")
        payload = attempt.to_dict()
        connection = _connection_for_write(transaction)
        cursor = connection.execute(
            """
            UPDATE atlas_webhook_delivery_attempts
            SET status = ?, finished_at = ?, response_status = ?, response_content_type = ?,
                response_length = ?, error_code = ?, error_reason = ?, record_digest = ?
            WHERE attempt_id = ?
            """,
            (
                payload["status"], payload["finished_at"], payload["response_status"],
                payload["response_content_type"], payload["response_length"], payload["error_code"],
                payload["error_reason"], payload["record_digest"], payload["attempt_id"],
            ),
        )
        if cursor.rowcount != 1:
            raise _persistence_error("webhooks.attempt.update", "webhook attempt does not exist")
        return attempt

    async def list_attempts(self, delivery_id: str, *, limit: int = 1000) -> tuple[WebhookDeliveryAttempt, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= 1000:
            raise ValueError("webhook attempt limit must be between 1 and 1000")
        rows = self._store._read_connection().execute(
            "SELECT * FROM atlas_webhook_delivery_attempts WHERE delivery_id = ? ORDER BY attempt_number LIMIT ?",
            (delivery_id, limit),
        ).fetchall()
        return tuple(_row_attempt(row) for row in rows)


__all__ = ["SQLiteWebhookRepository"]
