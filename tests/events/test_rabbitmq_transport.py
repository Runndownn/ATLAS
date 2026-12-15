"""RabbitMQ outbox transport, confirm, replay, and compatibility tests."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from jsonschema import Draft202012Validator

from atlas.core.job_store import JobRecord, JobStore
from atlas.core.lifecycle import LifecycleCoordinator
from atlas.events.contracts import (
    ConsumerObservation,
    EventEnvelopeConflict,
    EventEnvelopeV1,
    IdempotentEventLedger,
    ROUTING_MODE_VERSIONED,
)
from atlas.events.dispatcher import DispatcherPolicy, OutboxDispatcher
from atlas.events.models import DurableEvent
from atlas.events.rabbitmq import (
    RabbitMQConfirmLost,
    RabbitMQSettings,
    RabbitMQTransport,
    RabbitMQUnavailable,
)
from atlas.events.recorder import DurableEventRecorder
from atlas.models.states import StateEntity, TransitionCommand, TransitionReason


@dataclass
class FakePublisher:
    outcomes: list[object] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)
    connect_count: int = 0

    async def connect(self) -> None:
        self.connect_count += 1

    async def publish(self, **kwargs: Any) -> str | None:
        self.calls.append(dict(kwargs))
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome if isinstance(outcome, str) else "provider-message-1"

    async def close(self) -> None:
        return None


@dataclass
class SlowFirstPublisher(FakePublisher):
    async def publish(self, **kwargs: Any) -> str | None:
        envelope = EventEnvelopeV1.from_json(kwargs["body"])
        if envelope.local_sequence == 1:
            await asyncio.sleep(0.01)
        return await super().publish(**kwargs)


class Clock:
    def __init__(self) -> None:
        self.value = datetime(2026, 11, 11, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.value


async def _store() -> JobStore:
    store = JobStore(":memory:")
    await store.connect()
    return store


def _dispatcher(store: JobStore, transport: RabbitMQTransport, clock: Clock) -> OutboxDispatcher:
    return OutboxDispatcher(
        store.state_store,
        {transport.destination: transport},
        clock=clock,
        policy=DispatcherPolicy(
            batch_size=4,
            concurrency=1,
            lease_seconds=30,
            max_attempts=2,
            base_backoff_seconds=0,
            max_backoff_seconds=0,
        ),
    )


@pytest.mark.asyncio
async def test_outbox_publish_uses_confirmed_v1_envelope_and_legacy_route() -> None:
    store = await _store()
    publisher = FakePublisher()
    transport = RabbitMQTransport(publisher=publisher)
    clock = Clock()
    dispatcher = _dispatcher(store, transport, clock)
    try:
        await store.store_event("job-rabbit", "atlas.lifecycle.running", {"state": "running"}, transport.destination)
        report = await dispatcher.dispatch_once()
        assert report.delivered == 1
        assert len(publisher.calls) == 1
        call = publisher.calls[0]
        envelope = EventEnvelopeV1.from_json(call["body"])
        assert call["routing_key"] == "atlas.lifecycle.running"
        assert call["message_id"] == envelope.event_id
        assert call["correlation_id"] == envelope.correlation_id
        assert call["headers"]["x-atlas-envelope-version"] == "atlas-events/v1"
        assert call["headers"]["x-atlas-local-sequence"] == str(envelope.local_sequence)
        assert envelope.routing_mode == "legacy"
        assert envelope.legacy_routing_key == "atlas.lifecycle.running"
        assert (await store.state_store.durable_events.list_outbox())[0]["status"] == "delivered"
    finally:
        await transport.close()
        await store.close()


@pytest.mark.asyncio
async def test_versioned_route_preserves_legacy_key_and_emits_deprecation_telemetry() -> None:
    store = await _store()
    publisher = FakePublisher()
    telemetry: list[dict[str, str]] = []

    async def record(event: dict[str, str]) -> None:
        telemetry.append(event)

    transport = RabbitMQTransport(
        RabbitMQSettings(routing_mode=ROUTING_MODE_VERSIONED, message_ttl_seconds=60),
        publisher=publisher,
        deprecation_recorder=record,
    )
    clock = Clock()
    dispatcher = _dispatcher(store, transport, clock)
    try:
        await store.store_event("job-rabbit-versioned", "atlas.legacy.key", {"value": 1}, transport.destination)
        report = await dispatcher.dispatch_once()
        assert report.delivered == 1
        envelope = EventEnvelopeV1.from_json(publisher.calls[0]["body"])
        assert publisher.calls[0]["routing_key"] == "atlas.v1.lifecycle"
        assert envelope.routing_key == "atlas.v1.lifecycle"
        assert envelope.legacy_routing_key == "atlas.legacy.key"
        assert publisher.calls[0]["headers"]["x-atlas-legacy-routing-key"] == "atlas.legacy.key"
        assert publisher.calls[0]["expiration_seconds"] == 60
        assert telemetry == [
            {
                "schema_version": "atlas-events/routing-telemetry/v1",
                "event_id": envelope.event_id,
                "legacy_routing_key": "atlas.legacy.key",
                "routing_mode": ROUTING_MODE_VERSIONED,
            }
        ]
    finally:
        await transport.close()
        await store.close()


@pytest.mark.asyncio
async def test_outbox_dispatch_preserves_stream_sequence_even_when_created_at_is_reversed() -> None:
    store = await _store()
    publisher = SlowFirstPublisher()
    transport = RabbitMQTransport(RabbitMQSettings(message_ttl_seconds=60), publisher=publisher)
    clock = Clock()
    dispatcher = OutboxDispatcher(
        store.state_store,
        {transport.destination: transport},
        clock=clock,
        policy=DispatcherPolicy(
            batch_size=4,
            concurrency=4,
            lease_seconds=30,
            max_attempts=2,
            base_backoff_seconds=0,
            max_backoff_seconds=0,
        ),
    )
    try:
        recorder = DurableEventRecorder(store.state_store)
        async with store.state_store.transaction() as transaction:
            await recorder.record_compatibility_event(
                legacy_event_id="legacy-order-1",
                job_id="job-order",
                routing_key="atlas.order.one",
                payload={"value": 1},
                queue=transport.destination,
                created_at=clock.value + timedelta(seconds=30),
                transaction=transaction,
            )
            await recorder.record_compatibility_event(
                legacy_event_id="legacy-order-2",
                job_id="job-order",
                routing_key="atlas.order.two",
                payload={"value": 2},
                queue=transport.destination,
                created_at=clock.value,
                transaction=transaction,
            )
        report = await dispatcher.dispatch_once()
        assert report.delivered == 2
        assert [
            EventEnvelopeV1.from_json(call["body"]).local_sequence for call in publisher.calls
        ] == [1, 2]
    finally:
        await transport.close()
        await store.close()


@pytest.mark.asyncio
async def test_broker_outage_retries_without_rolling_back_committed_transition() -> None:
    store = await _store()
    publisher = FakePublisher(outcomes=[RabbitMQUnavailable("offline"), None])
    transport = RabbitMQTransport(publisher=publisher)
    clock = Clock()
    dispatcher = _dispatcher(store, transport, clock)
    try:
        job = JobRecord(job_id="rabbit-job", root_id=str(uuid4()), source_path="/private/source")
        await store.create_job(job)
        receipt = await LifecycleCoordinator(store.state_store).transition_job(
            TransitionCommand(
                entity=StateEntity.JOB,
                entity_id=job.job_id,
                current="pending",
                requested="running",
                reason=TransitionReason.WORKER_CLAIMED,
                expected_version=job.state_version,
                correlation_id=str(uuid4()),
            ),
            job=job,
        )
        assert receipt.changed and receipt.requested == "running"
        first = await dispatcher.dispatch_once()
        assert first.retried == 1
        assert (await store.state_store.jobs.get(job.job_id)).lifecycle_state == "running"
        assert len(await store.state_store.durable_events.list()) == 1
        assert (await store.state_store.durable_events.list_outbox())[0]["status"] == "retry"

        second = await dispatcher.dispatch_once()
        assert second.delivered == 1
        assert (await store.state_store.durable_events.list_outbox())[0]["status"] == "delivered"
        assert publisher.connect_count == 2
    finally:
        await transport.close()
        await store.close()


@pytest.mark.asyncio
async def test_confirm_loss_redelivery_is_same_identity_and_consumer_dedupes() -> None:
    store = await _store()
    publisher = FakePublisher(outcomes=[RabbitMQConfirmLost("lost"), None])
    transport = RabbitMQTransport(publisher=publisher)
    clock = Clock()
    dispatcher = _dispatcher(store, transport, clock)
    try:
        await store.store_event("job-confirm", "atlas.confirm", {"value": 1}, transport.destination)
        first = await dispatcher.dispatch_once()
        assert first.retried == 1
        assert first.unknown == 1
        second = await dispatcher.dispatch_once()
        assert second.delivered == 1
        assert len(publisher.calls) == 2

        first_envelope = EventEnvelopeV1.from_json(publisher.calls[0]["body"])
        second_envelope = EventEnvelopeV1.from_json(publisher.calls[1]["body"])
        assert first_envelope.identity == second_envelope.identity
        ledger = IdempotentEventLedger()
        assert ledger.observe(first_envelope).observation is ConsumerObservation.ACCEPTED
        assert ledger.observe(second_envelope).duplicate
        assert len(await store.state_store.durable_events.list()) == 1
    finally:
        await transport.close()
        await store.close()


@pytest.mark.asyncio
async def test_poison_route_is_dead_lettered_and_rejected_payload_is_not_published() -> None:
    store = await _store()
    publisher = FakePublisher()
    transport = RabbitMQTransport(publisher=publisher)
    clock = Clock()
    dispatcher = _dispatcher(store, transport, clock)
    try:
        await store.store_event("job-poison-route", "atlas.bad\r\nroute", {"value": 1}, transport.destination)
        report = await dispatcher.dispatch_once()
        assert report.dead_lettered == 1
        assert publisher.calls == []
        row = (await store.state_store.durable_events.list_outbox())[0]
        assert row["status"] == "dead_letter"
        assert row["last_error"] == "envelope:invalid_routing_key"
    finally:
        await transport.close()
        await store.close()


def test_consumer_sequence_conflict_is_rejected_without_lifecycle_adapter() -> None:
    event = DurableEvent(
        event_id="event-1",
        local_sequence=1,
        stream_key="job:job-1",
        event_class="lifecycle",
        payload_version="1.0",
        occurred_at=datetime(2026, 11, 11, tzinfo=UTC),
        recorded_at=datetime(2026, 11, 11, tzinfo=UTC),
        correlation_id="correlation-1",
        actor="test",
        payload={"value": 1},
        job_id="job-1",
    )
    envelope = EventEnvelopeV1(
        event_schema_version="1.0",
        payload_version="1.0",
        event_id="event-1",
        local_sequence=1,
        stream_key="job:job-1",
        event_class="lifecycle",
        occurred_at=datetime(2026, 11, 11, tzinfo=UTC),
        recorded_at=datetime(2026, 11, 11, tzinfo=UTC),
        correlation_id="correlation-1",
        causation_id=None,
        actor="test",
        job_id="job-1",
        phase_id=None,
        phase_run_id=None,
        attempt_id=None,
        work_id=None,
        content_id=None,
        payload={"value": 1},
        payload_digest=event.payload_digest,
        delivery_key="delivery-1",
        legacy_routing_key="atlas.lifecycle",
        routing_key="atlas.lifecycle",
    )
    ledger = IdempotentEventLedger()
    ledger.observe(envelope)
    conflicting = replace(envelope, event_id="event-2")
    with pytest.raises(EventEnvelopeConflict):
        ledger.observe(conflicting)


def test_event_envelope_schema_validates_the_canonical_body() -> None:
    event = DurableEvent(
        event_id="event-schema-1",
        local_sequence=1,
        stream_key="job:job-schema",
        event_class="lifecycle",
        payload_version="1.0",
        occurred_at=datetime(2026, 11, 11, tzinfo=UTC),
        recorded_at=datetime(2026, 11, 11, tzinfo=UTC),
        correlation_id="correlation-schema-1",
        actor="test",
        payload={"value": 1},
        job_id="job-schema",
    )
    envelope = EventEnvelopeV1(
        event_schema_version="1.0",
        payload_version="1.0",
        event_id=event.event_id,
        local_sequence=event.local_sequence,
        stream_key=event.stream_key,
        event_class=event.event_class,
        occurred_at=event.occurred_at,
        recorded_at=event.recorded_at,
        correlation_id=event.correlation_id,
        causation_id=None,
        actor=event.actor,
        job_id=event.job_id,
        phase_id=None,
        phase_run_id=None,
        attempt_id=None,
        work_id=None,
        content_id=None,
        payload=event.payload,
        payload_digest=event.payload_digest,
        delivery_key="delivery-schema-1",
        legacy_routing_key="atlas.lifecycle",
        routing_key="atlas.lifecycle",
    )
    schema_path = Path(__file__).parents[2] / "atlas" / "schema" / "event-envelope-v1.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    assert list(Draft202012Validator(schema).iter_errors(envelope.to_dict())) == []
