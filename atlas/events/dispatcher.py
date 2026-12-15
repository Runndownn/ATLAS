"""Bounded, fenced, projection-only transactional-outbox dispatcher."""

from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Callable, Mapping

from atlas.events.models import OutboxRecord, OutboxStatus
from atlas.events.transports.base import DeliveryDisposition, DeliveryResult, EventTransport
from atlas.persistence.base import StateStore


@dataclass(frozen=True)
class DispatcherPolicy:
    """Explicit limits for one bounded dispatcher pass."""

    batch_size: int = 32
    concurrency: int = 8
    lease_seconds: int = 60
    max_attempts: int = 5
    base_backoff_seconds: float = 1.0
    max_backoff_seconds: float = 300.0
    jitter_ratio: float = 0.0
    backlog_max_count: int = 10_000
    backlog_max_age_seconds: float = 86_400.0

    def __post_init__(self) -> None:
        for field_name in ("batch_size", "concurrency", "lease_seconds", "max_attempts", "backlog_max_count"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{field_name} must be a positive integer")
        for field_name in ("base_backoff_seconds", "max_backoff_seconds", "backlog_max_age_seconds"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise ValueError(f"{field_name} must be a non-negative number")
        if self.max_backoff_seconds < self.base_backoff_seconds:
            raise ValueError("max_backoff_seconds cannot be lower than base_backoff_seconds")
        if isinstance(self.jitter_ratio, bool) or not isinstance(self.jitter_ratio, (int, float)) or not 0 <= self.jitter_ratio <= 1:
            raise ValueError("jitter_ratio must be between zero and one")


@dataclass(frozen=True)
class DispatchReport:
    """Redacted bounded result of one dispatcher pass."""

    claimed: int = 0
    delivered: int = 0
    retried: int = 0
    dead_lettered: int = 0
    unknown: int = 0
    stale: int = 0
    backlog_size: int = 0
    oldest_age_seconds: float = 0.0
    degraded: bool = False
    reason: str | None = None


@dataclass(frozen=True)
class _Settlement:
    outcome: str
    disposition: str


class OutboxDispatcher:
    """Deliver outbox projections without owning lifecycle state."""

    def __init__(
        self,
        state_store: StateStore,
        transports: Mapping[str, EventTransport] | None = None,
        *,
        owner: str = "atlas.outbox.dispatcher",
        policy: DispatcherPolicy | None = None,
        clock: Callable[[], datetime] | None = None,
        random_seed: int | None = None,
    ) -> None:
        if not isinstance(owner, str) or not owner or len(owner) > 128 or "\x00" in owner:
            raise ValueError("dispatcher owner must be a bounded non-empty string")
        self._state_store = state_store
        self._transports = dict(transports or {})
        for destination, transport in self._transports.items():
            if not isinstance(destination, str) or not destination or len(destination) > 128 or "\x00" in destination:
                raise ValueError("transport destinations must be bounded non-empty strings")
            if not hasattr(transport, "deliver"):
                raise TypeError("transport adapters must provide deliver")
        self._owner = owner
        self._policy = policy or DispatcherPolicy()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._random = random.Random(random_seed)

    async def dispatch_once(self) -> DispatchReport:
        now = self._now()
        backlog = await self._state_store.durable_events.backlog(now=now)
        if backlog["size"] > self._policy.backlog_max_count or backlog["oldest_age_seconds"] > self._policy.backlog_max_age_seconds:
            return DispatchReport(
                backlog_size=backlog["size"],
                oldest_age_seconds=backlog["oldest_age_seconds"],
                degraded=True,
                reason="backlog_limit_exceeded",
            )
        destinations = tuple(self._transports)
        if not destinations:
            return DispatchReport(
                backlog_size=backlog["size"],
                oldest_age_seconds=backlog["oldest_age_seconds"],
                degraded=backlog["size"] > 0,
                reason="no_enabled_transports" if backlog["size"] > 0 else None,
            )
        async with self._state_store.transaction() as transaction:
            claimed = await self._state_store.durable_events.claim_outbox(
                destinations=destinations,
                owner=self._owner,
                now=now,
                lease_seconds=self._policy.lease_seconds,
                limit=self._policy.batch_size,
                transaction=transaction,
            )
        if not claimed:
            available_backlog = await self._state_store.durable_events.backlog(destinations=destinations, now=now)
            return DispatchReport(
                backlog_size=available_backlog["size"],
                oldest_age_seconds=available_backlog["oldest_age_seconds"],
            )
        semaphore = asyncio.Semaphore(self._policy.concurrency)
        # A batch may contain multiple events from one stream.  Keep those
        # events serialized while allowing unrelated streams to use the
        # configured concurrency budget; a concurrent gather of every row
        # could publish sequence N+1 before sequence N.
        groups: dict[tuple[str, str], list[OutboxRecord]] = {}
        for record in claimed:
            groups.setdefault(self._ordering_key(record), []).append(record)
        grouped_results = await asyncio.gather(
            *(self._deliver_group(records, semaphore) for records in groups.values())
        )
        results = [settlement for group in grouped_results for settlement in group]
        counters = {"delivered": 0, "retried": 0, "dead_lettered": 0, "unknown": 0, "stale": 0}
        for result in results:
            counters[result.outcome] += 1
            if result.disposition == DeliveryDisposition.UNKNOWN.value:
                counters["unknown"] += 1
        after = await self._state_store.durable_events.backlog(destinations=destinations, now=self._now())
        return DispatchReport(
            claimed=len(claimed),
            delivered=counters["delivered"],
            retried=counters["retried"],
            dead_lettered=counters["dead_lettered"],
            unknown=counters["unknown"],
            stale=counters["stale"],
            backlog_size=after["size"],
            oldest_age_seconds=after["oldest_age_seconds"],
            degraded=False,
        )

    async def retry_dead_letter(self, outbox_id: str) -> bool:
        now = self._now()
        async with self._state_store.transaction() as transaction:
            return await self._state_store.durable_events.retry_dead_letter(
                outbox_id,
                now=now,
                transaction=transaction,
            )

    async def _deliver_one(self, record: OutboxRecord, semaphore: asyncio.Semaphore) -> _Settlement:
        async with semaphore:
            return await self._deliver_one_bounded(record)

    async def _deliver_group(self, records: list[OutboxRecord], semaphore: asyncio.Semaphore) -> list[_Settlement]:
        results: list[_Settlement] = []
        for record in records:
            results.append(await self._deliver_one(record, semaphore))
        return results

    async def _deliver_one_bounded(self, record: OutboxRecord) -> _Settlement:
        transport = self._transports.get(record.destination)
        if transport is None:
            # This should not occur because claims are destination-filtered;
            # retain a fail-closed guard if an adapter map changes in flight.
            return _Settlement("stale", DeliveryDisposition.UNKNOWN.value)
        result = await self._invoke_transport(transport, record)
        disposition = result.disposition
        error = result.error
        final_status = OutboxStatus.RETRY.value
        next_attempt_at: datetime | None = self._now() + timedelta(seconds=self._backoff(record.attempts))
        outcome = "retried"
        if disposition == DeliveryDisposition.DELIVERED.value:
            final_status = OutboxStatus.DELIVERED.value
            next_attempt_at = None
            outcome = "delivered"
        elif disposition == DeliveryDisposition.PERMANENT_FAILURE.value or record.attempts >= self._policy.max_attempts:
            final_status = OutboxStatus.DEAD_LETTER.value
            next_attempt_at = None
            outcome = "dead_lettered"
        elif disposition == DeliveryDisposition.UNKNOWN.value:
            outcome = "retried"
        async with self._state_store.transaction() as transaction:
            settled = await self._state_store.durable_events.settle_outbox(
                outbox_id=record.outbox_id,
                lease_token=record.lease_token or "",
                status=final_status,
                disposition=disposition,
                now=self._now(),
                error=error,
                next_attempt_at=next_attempt_at,
                transaction=transaction,
            )
        if not settled:
            return _Settlement("stale", disposition)
        return _Settlement(outcome, disposition)

    async def _invoke_transport(self, transport: EventTransport, record: OutboxRecord) -> DeliveryResult:
        try:
            result = await transport.deliver(record)
            if not isinstance(result, DeliveryResult):
                raise TypeError("transport returned an invalid delivery result")
            return result
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Do not persist arbitrary exception text; adapter payloads may
            # contain secrets or broker internals. Unknown outcome is retried
            # under the same bounded idempotency key.
            return DeliveryResult(DeliveryDisposition.UNKNOWN, f"transport_exception:{type(exc).__name__}")

    def _backoff(self, attempts: int) -> float:
        exponent = min(max(0, attempts - 1), 30)
        delay = min(self._policy.max_backoff_seconds, self._policy.base_backoff_seconds * (2**exponent))
        if self._policy.jitter_ratio:
            delay *= 1 + self._random.uniform(-self._policy.jitter_ratio, self._policy.jitter_ratio)
        return max(0.0, min(self._policy.max_backoff_seconds, delay))

    def _now(self) -> datetime:
        value = self._clock()
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("dispatcher clock must return an aware datetime")
        return value.astimezone(UTC)

    @staticmethod
    def _ordering_key(record: OutboxRecord) -> tuple[str, str]:
        payload = record.transport_payload
        stream_key = payload.get("stream_key") if isinstance(payload, dict) else None
        if not isinstance(stream_key, str) or not stream_key or len(stream_key) > 256 or "\x00" in stream_key:
            stream_key = f"outbox:{record.outbox_id}"
        return record.destination, stream_key


__all__ = ["DispatchReport", "DispatcherPolicy", "OutboxDispatcher"]
