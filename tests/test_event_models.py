"""Typed durable event/outbox schema and migration tests."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

import pytest

from atlas.events import DurableEvent, EventClass, OutboxRecord, OutboxStatus
from atlas.persistence.sqlite import SQLiteStateStore


STAMP = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)


def _event(**overrides) -> DurableEvent:
    values = {
        "event_id": "event-1",
        "local_sequence": 1,
        "stream_key": "job:job-1",
        "event_class": EventClass.STATE_TRANSITION,
        "payload_version": "1.0",
        "occurred_at": STAMP,
        "recorded_at": STAMP,
        "correlation_id": "correlation-1",
        "actor": "lifecycle-coordinator",
        "payload": {"state": "running", "references": ["job-1"]},
        "job_id": "job-1",
    }
    values.update(overrides)
    return DurableEvent(**values)


def test_event_schema_is_typed_bounded_and_deterministically_hashed() -> None:
    event = _event()
    assert event.event_class == EventClass.STATE_TRANSITION.value
    assert event.payload_digest == _event(payload={"references": ["job-1"], "state": "running"}).payload_digest
    assert event.to_dict()["schema_version"] == "1.0"
    created = DurableEvent.create(
        local_sequence=2,
        stream_key="job:job-1",
        event_class=EventClass.PROGRESS,
        payload_version="1.0",
        occurred_at=STAMP,
        correlation_id="correlation-1",
        actor="phase-worker",
        payload={"percent": 50},
    )
    assert created.event_id != event.event_id


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("occurred_at", datetime(2026, 11, 10), "timezone-aware"),
        ("event_class", "future-command", "event_class"),
        ("payload", {"bytes": b"secret"}, "unsupported"),
        ("payload", {"number": float("nan")}, "non-finite"),
        ("payload", {"text": "x" * 4097}, "string exceeds"),
        ("schema_version", "2.0", "unsupported event schema"),
    ],
)
def test_event_schema_rejects_unsafe_or_unknown_values(field, value, message) -> None:
    with pytest.raises(ValueError, match=message):
        _event(**{field: value})


def test_outbox_separates_transport_state_and_requires_valid_terminal_shape() -> None:
    pending = OutboxRecord.create(
        event_id="event-1",
        destination="atlas.events",
        delivery_key="job-1:1",
        routing_key="atlas.lifecycle",
        transport_payload={"event_id": "event-1"},
    )
    assert pending.status == OutboxStatus.PENDING.value
    with pytest.raises(ValueError, match="delivered_at"):
        OutboxRecord(
            **{
                **pending.__dict__,
                "status": OutboxStatus.DELIVERED,
            }
        )
    with pytest.raises(ValueError, match="leased_until"):
        OutboxRecord(
            **{
                **pending.__dict__,
                "status": OutboxStatus.LEASED,
            }
        )


@pytest.mark.asyncio
async def test_event_and_outbox_migration_enforces_ordering_identity_and_immutability() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    event = _event()
    outbox = OutboxRecord.create(
        event_id=event.event_id,
        destination="atlas.events",
        delivery_key="job-1:1",
        routing_key="atlas.lifecycle",
        transport_payload={"event_id": event.event_id},
    )
    try:
        connection = store._read_connection()
        connection.execute(
            """
            INSERT INTO atlas_durable_events (
                event_id, local_sequence, stream_key, event_class, schema_version,
                payload_version, occurred_at, recorded_at, correlation_id,
                causation_id, actor, job_id, phase_id, phase_run_id, attempt_id,
                work_id, content_id, payload, payload_digest
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                '{"references":["job-1"],"state":"running"}',
                event.payload_digest,
            ),
        )
        connection.execute(
            """
            INSERT INTO atlas_event_outbox (
                outbox_id, event_id, destination, delivery_key, routing_key,
                transport_payload, transport_headers, status, attempts,
                next_attempt_at, leased_until, last_error, created_at,
                delivered_at, schema_version
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                outbox.outbox_id,
                outbox.event_id,
                outbox.destination,
                outbox.delivery_key,
                outbox.routing_key,
                '{"event_id":"event-1"}',
                "{}",
                outbox.status,
                outbox.attempts,
                None,
                None,
                None,
                outbox.created_at.isoformat(),
                None,
                outbox.schema_version,
            ),
        )
        connection.commit()
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute(
                "UPDATE atlas_durable_events SET actor = ? WHERE event_id = ?",
                ("changed", event.event_id),
            )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute(
                "UPDATE atlas_event_outbox SET event_id = ? WHERE outbox_id = ?",
                ("other-event", outbox.outbox_id),
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO atlas_durable_events (event_id, local_sequence, stream_key, event_class, schema_version, payload_version, occurred_at, recorded_at, correlation_id, actor, payload, payload_digest) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "event-2",
                    1,
                    event.stream_key,
                    event.event_class,
                    "1.0",
                    "1.0",
                    STAMP.isoformat(),
                    STAMP.isoformat(),
                    "correlation-2",
                    "actor",
                    "{}",
                    "0" * 64,
                ),
            )
    finally:
        await store.close()
