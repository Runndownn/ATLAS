"""Typed, bounded, versioned durable event and outbox records."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any
from uuid import uuid4

EVENT_SCHEMA_VERSION = "1.0"
MAX_EVENT_PAYLOAD_BYTES = 64 * 1024
MAX_EVENT_PAYLOAD_DEPTH = 16
MAX_EVENT_COLLECTION_ITEMS = 4096


class EventClass(str, Enum):
    """Stable event categories interpreted by the core, not transports."""

    STATE_TRANSITION = "state_transition"
    LIFECYCLE = "lifecycle"
    CONTROL = "control"
    PROGRESS = "progress"
    DIAGNOSTIC = "diagnostic"


class OutboxStatus(str, Enum):
    """Delivery state kept separate from immutable event history."""

    PENDING = "pending"
    LEASED = "leased"
    RETRY = "retry"
    DELIVERED = "delivered"
    DEAD_LETTER = "dead_letter"
    CANCELLED = "cancelled"


def _bounded(value: str, *, field_name: str, maximum: int = 256) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum or "\x00" in value:
        raise ValueError(f"{field_name} must be a bounded non-empty string")
    return value


def _optional_bounded(value: str | None, *, field_name: str, maximum: int = 256) -> str | None:
    if value is None:
        return None
    return _bounded(value, field_name=field_name, maximum=maximum)


def _aware(value: datetime, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def _nonnegative(value: int, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be a non-negative integer")
    return value


def _positive(value: int, *, field_name: str) -> int:
    normalized = _nonnegative(value, field_name=field_name)
    if normalized == 0:
        raise ValueError(f"{field_name} must be positive")
    return normalized


def _json_safe(value: Any, *, depth: int = 0) -> Any:
    if depth > MAX_EVENT_PAYLOAD_DEPTH:
        raise ValueError("event payload nesting exceeds the schema bound")
    if value is None or isinstance(value, (str, bool, int)):
        if isinstance(value, str) and len(value) > 4096:
            raise ValueError("event payload string exceeds the schema bound")
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("event payload cannot contain non-finite numbers")
        return value
    if isinstance(value, dict):
        if len(value) > MAX_EVENT_COLLECTION_ITEMS:
            raise ValueError("event payload object exceeds the schema bound")
        normalized: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str) or not key or len(key) > 256 or "\x00" in key:
                raise ValueError("event payload keys must be bounded strings")
            normalized[key] = _json_safe(item, depth=depth + 1)
        return normalized
    if isinstance(value, (list, tuple)):
        if len(value) > MAX_EVENT_COLLECTION_ITEMS:
            raise ValueError("event payload array exceeds the schema bound")
        return [_json_safe(item, depth=depth + 1) for item in value]
    raise ValueError(f"event payload contains unsupported value type {type(value).__name__}")


def _payload_document(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
    normalized = _json_safe(payload)
    if not isinstance(normalized, dict):
        raise ValueError("event payload must be a JSON object")
    encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    if len(encoded.encode("utf-8")) > MAX_EVENT_PAYLOAD_BYTES:
        raise ValueError("event payload exceeds the schema byte bound")
    return normalized, hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class DurableEvent:
    """Immutable lifecycle history with core-owned ordering and references."""

    event_id: str
    local_sequence: int
    stream_key: str
    event_class: EventClass | str
    payload_version: str
    occurred_at: datetime
    recorded_at: datetime
    correlation_id: str
    actor: str
    payload: dict[str, Any]
    causation_id: str | None = None
    job_id: str | None = None
    phase_id: str | None = None
    phase_run_id: str | None = None
    attempt_id: str | None = None
    work_id: str | None = None
    content_id: str | None = None
    schema_version: str = EVENT_SCHEMA_VERSION
    payload_digest: str = field(init=False)

    @classmethod
    def create(
        cls,
        *,
        local_sequence: int,
        stream_key: str,
        event_class: EventClass | str,
        payload_version: str,
        occurred_at: datetime,
        correlation_id: str,
        actor: str,
        payload: dict[str, Any],
        causation_id: str | None = None,
        job_id: str | None = None,
        phase_id: str | None = None,
        phase_run_id: str | None = None,
        attempt_id: str | None = None,
        work_id: str | None = None,
        content_id: str | None = None,
        recorded_at: datetime | None = None,
    ) -> "DurableEvent":
        """Create an event with an ID generated by the core boundary."""

        return cls(
            event_id=str(uuid4()),
            local_sequence=local_sequence,
            stream_key=stream_key,
            event_class=event_class,
            payload_version=payload_version,
            occurred_at=occurred_at,
            recorded_at=recorded_at or datetime.now(UTC),
            correlation_id=correlation_id,
            actor=actor,
            payload=payload,
            causation_id=causation_id,
            job_id=job_id,
            phase_id=phase_id,
            phase_run_id=phase_run_id,
            attempt_id=attempt_id,
            work_id=work_id,
            content_id=content_id,
        )

    def __post_init__(self) -> None:
        object.__setattr__(self, "event_id", _bounded(self.event_id, field_name="event_id"))
        object.__setattr__(self, "stream_key", _bounded(self.stream_key, field_name="stream_key"))
        object.__setattr__(self, "payload_version", _bounded(self.payload_version, field_name="payload_version", maximum=64))
        object.__setattr__(self, "correlation_id", _bounded(self.correlation_id, field_name="correlation_id"))
        object.__setattr__(self, "actor", _bounded(self.actor, field_name="actor", maximum=128))
        if isinstance(self.local_sequence, bool) or not isinstance(self.local_sequence, int) or self.local_sequence < 1:
            raise ValueError("local_sequence must be a positive integer")
        event_class = getattr(self.event_class, "value", self.event_class)
        if event_class not in {item.value for item in EventClass}:
            raise ValueError("event_class is not supported")
        object.__setattr__(self, "event_class", event_class)
        object.__setattr__(self, "occurred_at", _aware(self.occurred_at, field_name="occurred_at"))
        object.__setattr__(self, "recorded_at", _aware(self.recorded_at, field_name="recorded_at"))
        object.__setattr__(self, "causation_id", _optional_bounded(self.causation_id, field_name="causation_id"))
        for field_name in ("job_id", "phase_id", "phase_run_id", "attempt_id", "work_id", "content_id"):
            object.__setattr__(self, field_name, _optional_bounded(getattr(self, field_name), field_name=field_name))
        if self.schema_version != EVENT_SCHEMA_VERSION:
            raise ValueError(f"unsupported event schema version {self.schema_version!r}")
        normalized_payload, payload_digest = _payload_document(self.payload)
        object.__setattr__(self, "payload", normalized_payload)
        object.__setattr__(self, "payload_digest", payload_digest)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "local_sequence": self.local_sequence,
            "stream_key": self.stream_key,
            "event_class": self.event_class,
            "schema_version": self.schema_version,
            "payload_version": self.payload_version,
            "occurred_at": self.occurred_at.isoformat(),
            "recorded_at": self.recorded_at.isoformat(),
            "correlation_id": self.correlation_id,
            "causation_id": self.causation_id,
            "actor": self.actor,
            "job_id": self.job_id,
            "phase_id": self.phase_id,
            "phase_run_id": self.phase_run_id,
            "attempt_id": self.attempt_id,
            "work_id": self.work_id,
            "content_id": self.content_id,
            "payload": dict(self.payload),
            "payload_digest": self.payload_digest,
        }


@dataclass(frozen=True)
class OutboxRecord:
    """Mutable delivery state around one immutable event reference."""

    outbox_id: str
    event_id: str
    destination: str
    delivery_key: str
    routing_key: str
    transport_payload: dict[str, Any]
    transport_headers: dict[str, Any] = field(default_factory=dict)
    status: OutboxStatus | str = OutboxStatus.PENDING
    attempts: int = 0
    next_attempt_at: datetime | None = None
    leased_until: datetime | None = None
    last_error: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    delivered_at: datetime | None = None
    lease_token: str | None = None
    leased_by: str | None = None
    dead_lettered_at: datetime | None = None
    schema_version: str = EVENT_SCHEMA_VERSION

    @classmethod
    def create(
        cls,
        *,
        event_id: str,
        destination: str,
        delivery_key: str,
        routing_key: str,
        transport_payload: dict[str, Any],
        transport_headers: dict[str, Any] | None = None,
    ) -> "OutboxRecord":
        return cls(
            outbox_id=str(uuid4()),
            event_id=event_id,
            destination=destination,
            delivery_key=delivery_key,
            routing_key=routing_key,
            transport_payload=transport_payload,
            transport_headers=transport_headers or {},
        )

    def __post_init__(self) -> None:
        for field_name in ("outbox_id", "event_id", "destination", "delivery_key", "routing_key"):
            maximum = 256 if field_name != "destination" else 128
            object.__setattr__(self, field_name, _bounded(getattr(self, field_name), field_name=field_name, maximum=maximum))
        status = getattr(self.status, "value", self.status)
        if status not in {item.value for item in OutboxStatus}:
            raise ValueError("outbox status is not supported")
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "attempts", _nonnegative(self.attempts, field_name="attempts"))
        for field_name in ("created_at", "next_attempt_at", "leased_until", "delivered_at", "dead_lettered_at"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _aware(value, field_name=field_name))
        object.__setattr__(self, "last_error", _optional_bounded(self.last_error, field_name="last_error", maximum=512))
        object.__setattr__(self, "lease_token", _optional_bounded(self.lease_token, field_name="lease_token"))
        object.__setattr__(self, "leased_by", _optional_bounded(self.leased_by, field_name="leased_by", maximum=128))
        if self.schema_version != EVENT_SCHEMA_VERSION:
            raise ValueError(f"unsupported outbox schema version {self.schema_version!r}")
        normalized_payload, _ = _payload_document(self.transport_payload)
        normalized_headers, _ = _payload_document(self.transport_headers)
        object.__setattr__(self, "transport_payload", normalized_payload)
        object.__setattr__(self, "transport_headers", normalized_headers)
        if status == OutboxStatus.DELIVERED.value and self.delivered_at is None:
            raise ValueError("delivered outbox records require delivered_at")
        if status != OutboxStatus.DELIVERED.value and self.delivered_at is not None:
            raise ValueError("only delivered outbox records may have delivered_at")
        if status == OutboxStatus.LEASED.value and (
            self.leased_until is None or self.lease_token is None or self.leased_by is None
        ):
            raise ValueError("leased outbox records require leased_until, lease_token, and leased_by")
        if status != OutboxStatus.LEASED.value and any(
            value is not None for value in (self.leased_until, self.lease_token, self.leased_by)
        ):
            raise ValueError("non-leased outbox records cannot retain an active lease")
        if status == OutboxStatus.DEAD_LETTER.value and self.dead_lettered_at is None:
            raise ValueError("dead-letter records require dead_lettered_at")
        if status != OutboxStatus.DEAD_LETTER.value and self.dead_lettered_at is not None:
            raise ValueError("only dead-letter records may have dead_lettered_at")

    def to_dict(self) -> dict[str, Any]:
        return {
            "outbox_id": self.outbox_id,
            "event_id": self.event_id,
            "destination": self.destination,
            "delivery_key": self.delivery_key,
            "routing_key": self.routing_key,
            "transport_payload": dict(self.transport_payload),
            "transport_headers": dict(self.transport_headers),
            "status": self.status,
            "attempts": self.attempts,
            "next_attempt_at": self.next_attempt_at.isoformat() if self.next_attempt_at else None,
            "leased_until": self.leased_until.isoformat() if self.leased_until else None,
            "last_error": self.last_error,
            "created_at": self.created_at.isoformat(),
            "delivered_at": self.delivered_at.isoformat() if self.delivered_at else None,
            "lease_token": self.lease_token,
            "leased_by": self.leased_by,
            "dead_lettered_at": self.dead_lettered_at.isoformat() if self.dead_lettered_at else None,
            "schema_version": self.schema_version,
        }


__all__ = [
    "EVENT_SCHEMA_VERSION",
    "MAX_EVENT_PAYLOAD_BYTES",
    "DurableEvent",
    "EventClass",
    "OutboxRecord",
    "OutboxStatus",
]
