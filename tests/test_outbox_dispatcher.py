"""Bounded outbox dispatch, fencing, retry, and backpressure tests."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest

from atlas.core.job_store import JobStore
from atlas.events.dispatcher import DispatcherPolicy, OutboxDispatcher
from atlas.events.models import OutboxRecord
from atlas.events.transports.base import DeliveryDisposition, DeliveryResult


class Clock:
    def __init__(self) -> None:
        self.value = datetime(2026, 11, 10, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += timedelta(seconds=seconds)


@dataclass
class ScriptedTransport:
    destination: str
    results: list[DeliveryResult] = field(default_factory=list)
    calls: list[OutboxRecord] = field(default_factory=list)
    active: int = 0
    max_active: int = 0
    delay: float = 0.0

    async def deliver(self, record: OutboxRecord) -> DeliveryResult:
        assert record.status == "leased"
        assert record.lease_token
        self.calls.append(record)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.results:
                return self.results.pop(0)
            return DeliveryResult(DeliveryDisposition.DELIVERED)
        finally:
            self.active -= 1


async def _event_store() -> JobStore:
    store = JobStore(":memory:")
    await store.connect()
    return store


@pytest.mark.asyncio
async def test_dispatch_delivers_once_and_records_fenced_attempt() -> None:
    store = await _event_store()
    clock = Clock()
    transport = ScriptedTransport("transport.test")
    dispatcher = OutboxDispatcher(
        store.state_store,
        {transport.destination: transport},
        clock=clock,
        policy=DispatcherPolicy(batch_size=2, concurrency=1, lease_seconds=30, base_backoff_seconds=0, max_backoff_seconds=0),
    )
    try:
        await store.store_event("job-dispatch", "atlas.test", {"value": 1}, "transport.test")
        first = await dispatcher.dispatch_once()
        second = await dispatcher.dispatch_once()
        rows = await store.state_store.durable_events.list_outbox()
        attempts = await store.state_store.durable_events.list_delivery_attempts()
        assert first.delivered == 1
        assert first.claimed == 1
        assert second.claimed == 0
        assert len(transport.calls) == 1
        assert rows[0]["status"] == "delivered"
        assert rows[0]["attempts"] == 1
        assert attempts[0]["disposition"] == "delivered"
        assert attempts[0]["lease_token"] == transport.calls[0].lease_token
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_retryable_failure_uses_bounded_backoff_then_delivers() -> None:
    store = await _event_store()
    clock = Clock()
    transport = ScriptedTransport(
        "transport.retry",
        results=[
            DeliveryResult(DeliveryDisposition.RETRYABLE_FAILURE, "temporary outage"),
            DeliveryResult(DeliveryDisposition.DELIVERED),
        ],
    )
    dispatcher = OutboxDispatcher(
        store.state_store,
        {transport.destination: transport},
        clock=clock,
        policy=DispatcherPolicy(batch_size=1, concurrency=1, lease_seconds=30, max_attempts=3, base_backoff_seconds=5, max_backoff_seconds=5),
    )
    try:
        await store.store_event("job-retry", "atlas.test", {"value": 1}, "transport.retry")
        first = await dispatcher.dispatch_once()
        assert first.retried == 1
        row = (await store.state_store.durable_events.list_outbox())[0]
        assert row["status"] == "retry"
        assert row["attempts"] == 1
        assert row["next_attempt_at"] == (clock.value + timedelta(seconds=5)).isoformat()
        assert await dispatcher.dispatch_once() == first.__class__(
            claimed=0,
            delivered=0,
            retried=0,
            dead_lettered=0,
            unknown=0,
            stale=0,
            backlog_size=1,
            oldest_age_seconds=0.0,
            degraded=False,
            reason=None,
        )
        clock.advance(5)
        second = await dispatcher.dispatch_once()
        assert second.delivered == 1
        assert len(await store.state_store.durable_events.list_delivery_attempts()) == 2
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_poison_record_isolated_and_operator_can_retry_dead_letter() -> None:
    store = await _event_store()
    clock = Clock()
    transport = ScriptedTransport(
        "transport.poison",
        results=[
            DeliveryResult(DeliveryDisposition.PERMANENT_FAILURE, "invalid destination"),
            DeliveryResult(DeliveryDisposition.DELIVERED),
        ],
    )
    dispatcher = OutboxDispatcher(
        store.state_store,
        {transport.destination: transport},
        clock=clock,
        policy=DispatcherPolicy(batch_size=2, concurrency=2, lease_seconds=30, max_attempts=3, base_backoff_seconds=0, max_backoff_seconds=0),
    )
    try:
        await store.store_event("job-poison", "atlas.one", {"value": 1}, "transport.poison")
        await store.store_event("job-poison", "atlas.two", {"value": 2}, "transport.poison")
        first = await dispatcher.dispatch_once()
        rows = await store.state_store.durable_events.list_outbox()
        poison_id = rows[0]["outbox_id"]
        assert first.dead_lettered == 1
        assert first.delivered == 1
        assert rows[0]["status"] == "dead_letter"
        assert rows[1]["status"] == "delivered"
        assert await dispatcher.retry_dead_letter(poison_id) is True
        second = await dispatcher.dispatch_once()
        assert second.delivered == 1
        assert (await store.state_store.durable_events.list_outbox())[0]["attempts"] == 2
        assert [item["disposition"] for item in await store.state_store.durable_events.list_delivery_attempts(outbox_id=poison_id)] == [
            "permanent_failure",
            "delivered",
        ]
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_disabled_transports_and_backlog_limits_are_truthful_and_non_authoritative() -> None:
    store = await _event_store()
    clock = Clock()
    try:
        await store.store_event("job-disabled", "atlas.test", {"value": 1}, "transport.disabled")
        disabled = OutboxDispatcher(store.state_store, clock=clock)
        report = await disabled.dispatch_once()
        assert report.degraded is True
        assert report.reason == "no_enabled_transports"
        assert (await store.state_store.durable_events.list_outbox())[0]["status"] == "pending"
        assert await store.state_store.durable_events.list_delivery_attempts() == []

        transport = ScriptedTransport("transport.limit")
        await store.store_event("job-limit", "atlas.one", {"value": 1}, "transport.limit")
        await store.store_event("job-limit", "atlas.two", {"value": 2}, "transport.limit")
        limited = OutboxDispatcher(
            store.state_store,
            {transport.destination: transport},
            clock=clock,
            policy=DispatcherPolicy(batch_size=2, backlog_max_count=2, concurrency=1, lease_seconds=30, base_backoff_seconds=0, max_backoff_seconds=0),
        )
        blocked = await limited.dispatch_once()
        assert blocked.degraded is True
        assert blocked.reason == "backlog_limit_exceeded"
        assert transport.calls == []
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_dispatcher_enforces_bounded_concurrency() -> None:
    store = await _event_store()
    transport = ScriptedTransport("transport.concurrent", delay=0.001)
    dispatcher = OutboxDispatcher(
        store.state_store,
        {transport.destination: transport},
        policy=DispatcherPolicy(batch_size=4, concurrency=2, lease_seconds=30, base_backoff_seconds=0, max_backoff_seconds=0),
    )
    try:
        for index in range(4):
            await store.store_event("job-concurrent", f"atlas.{index}", {"index": index}, "transport.concurrent")
        report = await dispatcher.dispatch_once()
        assert report.delivered == 4
        assert transport.max_active <= 2
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_expired_lease_is_reclaimed_and_stale_ack_cannot_settle_it() -> None:
    store = await _event_store()
    clock = Clock()
    transport = ScriptedTransport("transport.fenced")
    try:
        await store.store_event("job-fenced", "atlas.test", {"value": 1}, "transport.fenced")
        async with store.state_store.transaction() as transaction:
            claimed = await store.state_store.durable_events.claim_outbox(
                destinations=("transport.fenced",),
                owner="old-worker",
                now=clock.value,
                lease_seconds=1,
                limit=1,
                transaction=transaction,
            )
        old_token = claimed[0].lease_token
        assert old_token
        clock.advance(2)
        dispatcher = OutboxDispatcher(
            store.state_store,
            {transport.destination: transport},
            clock=clock,
            policy=DispatcherPolicy(batch_size=1, concurrency=1, lease_seconds=30, base_backoff_seconds=0, max_backoff_seconds=0),
        )
        report = await dispatcher.dispatch_once()
        assert report.delivered == 1
        async with store.state_store.transaction() as transaction:
            assert await store.state_store.durable_events.settle_outbox(
                outbox_id=claimed[0].outbox_id,
                lease_token=old_token,
                status="delivered",
                disposition="delivered",
                now=clock.value,
                error=None,
                next_attempt_at=None,
                transaction=transaction,
            ) is False
        attempts = await store.state_store.durable_events.list_delivery_attempts()
        assert [item["disposition"] for item in attempts] == ["expired", "delivered"]
    finally:
        await store.close()
