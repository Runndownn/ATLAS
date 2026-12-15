"""Replay, sampling, retention, and diagnostic evidence tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from atlas.events import (
    DurableEvent,
    DurableEventQueryService,
    EventClass,
    EventDiagnosticsService,
    EventRetentionPolicy,
    OutboxRecord,
    ProgressSampler,
)
from atlas.persistence.sqlite import SQLiteStateStore


def _event(*, event_id: str, stream_key: str, sequence: int, event_class: EventClass, recorded_at: datetime) -> DurableEvent:
    return DurableEvent(
        event_id=event_id,
        local_sequence=sequence,
        stream_key=stream_key,
        event_class=event_class,
        payload_version="1.0",
        occurred_at=recorded_at,
        recorded_at=recorded_at,
        correlation_id=f"correlation:{event_id}",
        actor="test",
        payload={"event_id": event_id},
    )


async def _append(store: SQLiteStateStore, event: DurableEvent) -> None:
    outbox = OutboxRecord.create(
        event_id=event.event_id,
        destination="test.retention",
        delivery_key=f"delivery:{event.event_id}",
        routing_key="atlas.test",
        transport_payload=event.to_dict(),
    )
    async with store.transaction() as transaction:
        await store.durable_events.append(event, outbox, transaction=transaction)


@pytest.mark.asyncio
async def test_replay_distinguishes_retention_gap_and_preserves_required_history() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    now = datetime(2026, 11, 10, tzinfo=UTC)
    old = now - timedelta(days=40)
    try:
        await _append(store, _event(event_id="progress-1", stream_key="stream-retain", sequence=1, event_class=EventClass.PROGRESS, recorded_at=old))
        await _append(store, _event(event_id="progress-2", stream_key="stream-retain", sequence=2, event_class=EventClass.PROGRESS, recorded_at=old + timedelta(seconds=1)))
        await _append(store, _event(event_id="transition-3", stream_key="stream-retain", sequence=3, event_class=EventClass.STATE_TRANSITION, recorded_at=old + timedelta(seconds=2)))
        queries = DurableEventQueryService(store)
        policy = EventRetentionPolicy(archive_after_seconds=30 * 24 * 60 * 60)
        assert await queries.archive_before(
            now=now,
            policy=policy,
            actor="retention.test",
            reason="bounded test retention",
            stream_key="stream-retain",
        ) == 2
        active = await queries.replay("stream-retain")
        assert active.gap_detected is True
        assert active.gap_reason == "retention"
        assert active.retention_watermark == 2
        assert [item["event_id"] for item in active.events] == ["transition-3"]
        complete = await queries.replay("stream-retain", include_archived=True)
        assert complete.gap_detected is False
        assert [item["event_id"] for item in complete.events] == ["progress-1", "progress-2", "transition-3"]
        actions = await store.durable_events.list_retention_actions(stream_key="stream-retain")
        assert len(actions) == 2
        assert all(item["new_state"] == "archived" for item in actions)
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_replay_reports_real_sequence_gap_and_schema_incompatibility() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    timestamp = datetime(2026, 11, 10, tzinfo=UTC)
    try:
        await _append(store, _event(event_id="gap-1", stream_key="stream-gap", sequence=1, event_class=EventClass.DIAGNOSTIC, recorded_at=timestamp))
        await _append(store, _event(event_id="gap-3", stream_key="stream-gap", sequence=3, event_class=EventClass.DIAGNOSTIC, recorded_at=timestamp + timedelta(seconds=2)))
        page = await DurableEventQueryService(store, supported_schema_versions=frozenset({"2.0"})).replay("stream-gap")
        assert page.gap_detected is True
        assert page.gap_reason == "sequence_gap"
        assert page.incompatible_schema_versions == ("1.0",)
    finally:
        await store.close()


def test_progress_sampling_never_replaces_required_history() -> None:
    sampler = ProgressSampler(interval_seconds=10)
    start = datetime(2026, 11, 10, tzinfo=UTC)
    assert sampler.should_emit(EventClass.PROGRESS, "job:1", start) is True
    assert sampler.should_emit(EventClass.PROGRESS, "job:1", start + timedelta(seconds=1)) is False
    assert sampler.should_emit(EventClass.PROGRESS, "job:1", start + timedelta(seconds=10)) is True
    assert sampler.should_emit(EventClass.STATE_TRANSITION, "job:1", start + timedelta(seconds=1)) is True


@pytest.mark.asyncio
async def test_diagnostics_exposes_backlog_and_retention_state() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        await _append(
            store,
            _event(
                event_id="diagnostic-1",
                stream_key="stream-diagnostics",
                sequence=1,
                event_class=EventClass.DIAGNOSTIC,
                recorded_at=datetime(2026, 11, 10, tzinfo=UTC),
            ),
        )
        snapshot = await EventDiagnosticsService(
            store,
            clock=lambda: datetime(2026, 11, 10, tzinfo=UTC),
        ).snapshot(stream_key="stream-diagnostics")
        assert snapshot.backlog_size == 1
        assert snapshot.dead_letter_count == 0
        assert snapshot.retention_watermark is None
        assert snapshot.sequence_gap_detected is False
    finally:
        await store.close()
