"""Versioned event envelopes and compatibility contracts for event transports.

The envelope is a notification contract only.  It carries immutable durable
event identity and payload evidence, but it intentionally has no operation
that can turn a replayed message into a lifecycle command.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from atlas.events.models import DurableEvent, OutboxRecord


EVENT_ENVELOPE_SCHEMA_VERSION = "atlas-events/v1"
EVENT_ENVELOPE_CONTENT_TYPE = "application/vnd.atlas.event+json"
MAX_EVENT_ENVELOPE_BYTES = 256 * 1024
MAX_EVENT_HEADER_COUNT = 32
MAX_EVENT_HEADER_BYTES = 256
ROUTING_MODE_LEGACY = "legacy"
ROUTING_MODE_VERSIONED = "versioned"
_ROUTING_MODES = frozenset({ROUTING_MODE_LEGACY, ROUTING_MODE_VERSIONED})
_ROUTING_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,255}$")
_ENVELOPE_FIELDS = frozenset(
    {
        "schema_version",
        "event_schema_version",
        "payload_version",
        "event_id",
        "local_sequence",
        "stream_key",
        "event_class",
        "occurred_at",
        "recorded_at",
        "correlation_id",
        "causation_id",
        "actor",
        "job_id",
        "phase_id",
        "phase_run_id",
        "attempt_id",
        "work_id",
        "content_id",
        "payload",
        "payload_digest",
        "delivery_key",
        "legacy_routing_key",
        "routing_key",
        "routing_mode",
    }
)


class EventEnvelopeError(ValueError):
    """Raised when an outbox row cannot become a safe event envelope."""

    def __init__(self, code: str, message: str = "event envelope is invalid") -> None:
        self.code = code
        super().__init__(message)


class EventEnvelopeConflict(EventEnvelopeError):
    """Raised when one stream sequence is claimed by different event IDs."""

    def __init__(self) -> None:
        super().__init__("sequence_conflict", "event stream sequence conflicts with another event identity")


class ConsumerObservation(str, Enum):
    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"


def _bounded_text(value: object, *, field_name: str, maximum: int = 256) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum or "\x00" in value:
        raise EventEnvelopeError("invalid_field", f"{field_name} is outside its bound")
    if any(character in value for character in "\r\n"):
        raise EventEnvelopeError("invalid_field", f"{field_name} contains a control character")
    return value


def _optional_text(value: object, *, field_name: str, maximum: int = 256) -> str | None:
    if value is None:
        return None
    return _bounded_text(value, field_name=field_name, maximum=maximum)


def _datetime(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, str):
        raise EventEnvelopeError("invalid_field", f"{field_name} is not a timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise EventEnvelopeError("invalid_field", f"{field_name} is not a timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise EventEnvelopeError("invalid_field", f"{field_name} must be timezone-aware")
    return parsed.astimezone(UTC)


def _routing_key(value: object, *, field_name: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 255
        or "\x00" in value
        or any(character in value for character in "\r\n")
    ):
        raise EventEnvelopeError("invalid_routing_key", f"{field_name} contains unsupported routing characters")
    normalized = value
    if _ROUTING_KEY_PATTERN.fullmatch(normalized) is None or "*" in normalized or "#" in normalized:
        raise EventEnvelopeError("invalid_routing_key", f"{field_name} contains unsupported routing characters")
    return normalized


def _duplicate_reject(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise EventEnvelopeError("duplicate_field", f"duplicate envelope field {key!r}")
        result[key] = value
    return result


@dataclass(frozen=True)
class EventIdentity:
    """Stable identity used by consumers for replay/deduplication."""

    event_id: str
    stream_key: str
    local_sequence: int


@dataclass(frozen=True)
class ConsumerResult:
    observation: ConsumerObservation
    identity: EventIdentity

    @property
    def duplicate(self) -> bool:
        return self.observation is ConsumerObservation.DUPLICATE


class IdempotentEventLedger:
    """Bounded reference ledger for consumers that only observe events.

    Production consumers must persist the event ID and per-stream sequence
    before acknowledging a message.  This in-memory ledger is intentionally a
    small conformance helper; it never calls lifecycle services or interprets
    event payloads as commands.
    """

    def __init__(self, *, max_entries: int = 10_000) -> None:
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or not 1 <= max_entries <= 1_000_000:
            raise ValueError("max_entries must be between 1 and 1000000")
        self._max_entries = max_entries
        self._by_event_id: dict[str, EventIdentity] = {}
        self._by_sequence: dict[tuple[str, int], str] = {}

    def observe(self, envelope: "EventEnvelopeV1") -> ConsumerResult:
        identity = envelope.identity
        prior = self._by_event_id.get(identity.event_id)
        if prior is not None:
            if prior != identity:
                raise EventEnvelopeConflict()
            return ConsumerResult(ConsumerObservation.DUPLICATE, identity)
        sequence_key = (identity.stream_key, identity.local_sequence)
        prior_event_id = self._by_sequence.get(sequence_key)
        if prior_event_id is not None and prior_event_id != identity.event_id:
            raise EventEnvelopeConflict()
        if len(self._by_event_id) >= self._max_entries:
            raise EventEnvelopeError("consumer_capacity", "consumer deduplication ledger is full")
        self._by_event_id[identity.event_id] = identity
        self._by_sequence[sequence_key] = identity.event_id
        return ConsumerResult(ConsumerObservation.ACCEPTED, identity)


@dataclass(frozen=True)
class EventEnvelopeV1:
    """Strict, transport-neutral representation of one durable event."""

    event_schema_version: str
    payload_version: str
    event_id: str
    local_sequence: int
    stream_key: str
    event_class: str
    occurred_at: datetime
    recorded_at: datetime
    correlation_id: str
    causation_id: str | None
    actor: str
    job_id: str | None
    phase_id: str | None
    phase_run_id: str | None
    attempt_id: str | None
    work_id: str | None
    content_id: str | None
    payload: dict[str, Any]
    payload_digest: str
    delivery_key: str
    legacy_routing_key: str
    routing_key: str
    routing_mode: str = ROUTING_MODE_LEGACY
    schema_version: str = EVENT_ENVELOPE_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != EVENT_ENVELOPE_SCHEMA_VERSION:
            raise EventEnvelopeError("unsupported_version", "event envelope schema version is unsupported")
        if self.routing_mode not in _ROUTING_MODES:
            raise EventEnvelopeError("invalid_routing_mode", "routing_mode is unsupported")
        try:
            event = DurableEvent(
                event_id=self.event_id,
                local_sequence=self.local_sequence,
                stream_key=self.stream_key,
                event_class=self.event_class,
                payload_version=self.payload_version,
                occurred_at=self.occurred_at,
                recorded_at=self.recorded_at,
                correlation_id=self.correlation_id,
                causation_id=self.causation_id,
                actor=self.actor,
                payload=self.payload,
                job_id=self.job_id,
                phase_id=self.phase_id,
                phase_run_id=self.phase_run_id,
                attempt_id=self.attempt_id,
                work_id=self.work_id,
                content_id=self.content_id,
                schema_version=self.event_schema_version,
            )
        except (TypeError, ValueError) as exc:
            raise EventEnvelopeError("invalid_event_payload", "event envelope failed durable-event validation") from exc
        if self.payload_digest != event.payload_digest:
            raise EventEnvelopeError("payload_digest_mismatch", "event envelope payload digest does not match")
        legacy = _routing_key(self.legacy_routing_key, field_name="legacy_routing_key")
        selected = _routing_key(self.routing_key, field_name="routing_key")
        expected = legacy if self.routing_mode == ROUTING_MODE_LEGACY else _routing_key(
            f"atlas.v1.{event.event_class}",
            field_name="routing_key",
        )
        if selected != expected:
            raise EventEnvelopeError("routing_mismatch", "event envelope routing key is not canonical")
        object.__setattr__(self, "event_id", event.event_id)
        object.__setattr__(self, "local_sequence", event.local_sequence)
        object.__setattr__(self, "stream_key", event.stream_key)
        object.__setattr__(self, "event_class", event.event_class)
        object.__setattr__(self, "occurred_at", event.occurred_at)
        object.__setattr__(self, "recorded_at", event.recorded_at)
        object.__setattr__(self, "correlation_id", event.correlation_id)
        object.__setattr__(self, "causation_id", event.causation_id)
        object.__setattr__(self, "actor", event.actor)
        object.__setattr__(self, "payload", event.payload)
        object.__setattr__(self, "delivery_key", _bounded_text(self.delivery_key, field_name="delivery_key"))
        object.__setattr__(self, "legacy_routing_key", legacy)
        object.__setattr__(self, "routing_key", selected)

    @classmethod
    def from_outbox_record(
        cls,
        record: OutboxRecord,
        *,
        routing_mode: str = ROUTING_MODE_LEGACY,
    ) -> "EventEnvelopeV1":
        if not isinstance(record, OutboxRecord):
            raise TypeError("record must be an OutboxRecord")
        raw = record.transport_payload
        if not isinstance(raw, Mapping) or set(raw) != {
            "event_id",
            "local_sequence",
            "stream_key",
            "event_class",
            "schema_version",
            "payload_version",
            "occurred_at",
            "recorded_at",
            "correlation_id",
            "causation_id",
            "actor",
            "job_id",
            "phase_id",
            "phase_run_id",
            "attempt_id",
            "work_id",
            "content_id",
            "payload",
            "payload_digest",
        }:
            raise EventEnvelopeError("invalid_event_payload", "outbox payload is not a canonical durable event")
        return cls._from_event_mapping(
            raw,
            delivery_key=record.delivery_key,
            legacy_routing_key=record.routing_key,
            routing_mode=routing_mode,
        )

    @classmethod
    def _from_event_mapping(
        cls,
        raw: Mapping[str, Any],
        *,
        delivery_key: str,
        legacy_routing_key: str,
        routing_mode: str,
    ) -> "EventEnvelopeV1":
        try:
            event = DurableEvent(
                event_id=raw["event_id"],
                local_sequence=raw["local_sequence"],
                stream_key=raw["stream_key"],
                event_class=raw["event_class"],
                payload_version=raw["payload_version"],
                occurred_at=_datetime(raw["occurred_at"], field_name="occurred_at"),
                recorded_at=_datetime(raw["recorded_at"], field_name="recorded_at"),
                correlation_id=raw["correlation_id"],
                causation_id=raw.get("causation_id"),
                actor=raw["actor"],
                payload=raw["payload"],
                job_id=raw.get("job_id"),
                phase_id=raw.get("phase_id"),
                phase_run_id=raw.get("phase_run_id"),
                attempt_id=raw.get("attempt_id"),
                work_id=raw.get("work_id"),
                content_id=raw.get("content_id"),
                schema_version=raw["schema_version"],
            )
        except EventEnvelopeError:
            raise
        except (TypeError, ValueError) as exc:
            raise EventEnvelopeError("invalid_event_payload", "outbox payload failed durable-event validation") from exc
        if raw.get("payload_digest") != event.payload_digest:
            raise EventEnvelopeError("payload_digest_mismatch", "outbox payload digest does not match its payload")
        if event.event_id != _bounded_text(raw["event_id"], field_name="event_id"):
            raise EventEnvelopeError("invalid_event_payload")
        if routing_mode not in _ROUTING_MODES:
            raise EventEnvelopeError("invalid_routing_mode", "routing_mode is unsupported")
        legacy = _routing_key(legacy_routing_key, field_name="legacy_routing_key")
        versioned = _routing_key(f"atlas.v1.{event.event_class}", field_name="routing_key")
        selected = legacy if routing_mode == ROUTING_MODE_LEGACY else versioned
        return cls(
            event_schema_version=event.schema_version,
            payload_version=event.payload_version,
            event_id=event.event_id,
            local_sequence=event.local_sequence,
            stream_key=event.stream_key,
            event_class=event.event_class,
            occurred_at=event.occurred_at,
            recorded_at=event.recorded_at,
            correlation_id=event.correlation_id,
            causation_id=event.causation_id,
            actor=event.actor,
            job_id=event.job_id,
            phase_id=event.phase_id,
            phase_run_id=event.phase_run_id,
            attempt_id=event.attempt_id,
            work_id=event.work_id,
            content_id=event.content_id,
            payload=event.payload,
            payload_digest=event.payload_digest,
            delivery_key=_bounded_text(delivery_key, field_name="delivery_key"),
            legacy_routing_key=legacy,
            routing_key=selected,
            routing_mode=routing_mode,
        )

    @classmethod
    def from_mapping(cls, value: object) -> "EventEnvelopeV1":
        if not isinstance(value, Mapping) or set(value) != _ENVELOPE_FIELDS:
            raise EventEnvelopeError("invalid_envelope", "event envelope fields are not exact")
        if value["schema_version"] != EVENT_ENVELOPE_SCHEMA_VERSION:
            raise EventEnvelopeError("unsupported_version", "event envelope schema version is unsupported")
        if not isinstance(value["payload"], dict):
            raise EventEnvelopeError("invalid_envelope", "event envelope payload must be an object")
        # Rebuild a durable event mapping so the same core validation is used
        # for producer and consumer paths.
        event_mapping = {
            "event_id": value["event_id"],
            "local_sequence": value["local_sequence"],
            "stream_key": value["stream_key"],
            "event_class": value["event_class"],
            "schema_version": value["event_schema_version"],
            "payload_version": value["payload_version"],
            "occurred_at": value["occurred_at"],
            "recorded_at": value["recorded_at"],
            "correlation_id": value["correlation_id"],
            "causation_id": value["causation_id"],
            "actor": value["actor"],
            "job_id": value["job_id"],
            "phase_id": value["phase_id"],
            "phase_run_id": value["phase_run_id"],
            "attempt_id": value["attempt_id"],
            "work_id": value["work_id"],
            "content_id": value["content_id"],
            "payload": value["payload"],
            "payload_digest": value["payload_digest"],
        }
        result = cls._from_event_mapping(
            event_mapping,
            delivery_key=value["delivery_key"],
            legacy_routing_key=value["legacy_routing_key"],
            routing_mode=value["routing_mode"],
        )
        if result.routing_key != value["routing_key"]:
            raise EventEnvelopeError("routing_mismatch", "envelope routing key is not canonical")
        return result

    @classmethod
    def from_json(cls, body: bytes | str) -> "EventEnvelopeV1":
        if isinstance(body, bytes):
            if len(body) > MAX_EVENT_ENVELOPE_BYTES:
                raise EventEnvelopeError("message_too_large", "event envelope exceeds its byte bound")
            try:
                text = body.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise EventEnvelopeError("invalid_encoding", "event envelope is not UTF-8") from exc
        elif isinstance(body, str):
            if len(body.encode("utf-8")) > MAX_EVENT_ENVELOPE_BYTES:
                raise EventEnvelopeError("message_too_large", "event envelope exceeds its byte bound")
            text = body
        else:
            raise EventEnvelopeError("invalid_encoding", "event envelope must be bytes or text")
        try:
            value = json.loads(text, object_pairs_hook=_duplicate_reject)
        except EventEnvelopeError:
            raise
        except (TypeError, json.JSONDecodeError) as exc:
            raise EventEnvelopeError("invalid_json", "event envelope is not valid JSON") from exc
        return cls.from_mapping(value)

    @property
    def identity(self) -> EventIdentity:
        return EventIdentity(self.event_id, self.stream_key, self.local_sequence)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "event_schema_version": self.event_schema_version,
            "payload_version": self.payload_version,
            "event_id": self.event_id,
            "local_sequence": self.local_sequence,
            "stream_key": self.stream_key,
            "event_class": self.event_class,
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
            "delivery_key": self.delivery_key,
            "legacy_routing_key": self.legacy_routing_key,
            "routing_key": self.routing_key,
            "routing_mode": self.routing_mode,
        }

    def to_message(self) -> tuple[bytes, dict[str, str], str]:
        document = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(document) > MAX_EVENT_ENVELOPE_BYTES:
            raise EventEnvelopeError("message_too_large", "event envelope exceeds its byte bound")
        headers = {
            "content_type": EVENT_ENVELOPE_CONTENT_TYPE,
            "x-atlas-envelope-version": self.schema_version,
            "x-atlas-event-schema-version": self.event_schema_version,
            "x-atlas-event-id": self.event_id,
            "x-atlas-stream-key": self.stream_key,
            "x-atlas-local-sequence": str(self.local_sequence),
            "x-atlas-delivery-key": self.delivery_key,
            "x-atlas-payload-digest": self.payload_digest,
            "x-atlas-correlation-id": self.correlation_id,
            "x-atlas-routing-mode": self.routing_mode,
        }
        if self.routing_mode == ROUTING_MODE_VERSIONED:
            headers["x-atlas-legacy-routing-key"] = self.legacy_routing_key
            headers["x-atlas-deprecation"] = "legacy routing key preserved in envelope; migrate consumers to atlas.v1 routing"
        if len(headers) > MAX_EVENT_HEADER_COUNT or any(
            len(key.encode("utf-8")) + len(value.encode("utf-8")) > MAX_EVENT_HEADER_BYTES
            for key, value in headers.items()
        ):
            raise EventEnvelopeError("headers_too_large", "event envelope headers exceed their bound")
        return document, headers, self.routing_key


__all__ = [
    "ConsumerObservation",
    "ConsumerResult",
    "EVENT_ENVELOPE_CONTENT_TYPE",
    "EVENT_ENVELOPE_SCHEMA_VERSION",
    "EventEnvelopeError",
    "EventEnvelopeConflict",
    "EventEnvelopeV1",
    "EventIdentity",
    "IdempotentEventLedger",
    "MAX_EVENT_ENVELOPE_BYTES",
    "ROUTING_MODE_LEGACY",
    "ROUTING_MODE_VERSIONED",
]
