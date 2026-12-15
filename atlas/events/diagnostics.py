"""Bounded diagnostic projections for event backlog and replay health."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Callable

from atlas.events.queries import DurableEventQueryService
from atlas.persistence.base import StateStore


@dataclass(frozen=True)
class EventDiagnosticsSnapshot:
    backlog_size: int
    backlog_oldest_age_seconds: float
    dead_letter_count: int
    retention_watermark: int | None
    sequence_gap_detected: bool
    sequence_gap_reason: str | None
    incompatible_schema_versions: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "backlog_size": self.backlog_size,
            "backlog_oldest_age_seconds": self.backlog_oldest_age_seconds,
            "dead_letter_count": self.dead_letter_count,
            "retention_watermark": self.retention_watermark,
            "sequence_gap_detected": self.sequence_gap_detected,
            "sequence_gap_reason": self.sequence_gap_reason,
            "incompatible_schema_versions": list(self.incompatible_schema_versions),
        }


class EventDiagnosticsService:
    """Expose only bounded projections; diagnostics never own event state."""

    def __init__(self, state_store: StateStore, *, clock: Callable[[], datetime] | None = None) -> None:
        self._state_store = state_store
        self._queries = DurableEventQueryService(state_store)
        self._clock = clock or (lambda: datetime.now(UTC))

    async def snapshot(self, *, stream_key: str | None = None) -> EventDiagnosticsSnapshot:
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("diagnostic clock must return a timezone-aware datetime")
        backlog = await self._state_store.durable_events.backlog(now=now)
        dead_letters = await self._state_store.durable_events.list_outbox(status="dead_letter", limit=10_000)
        page = None if stream_key is None else await self._queries.replay(stream_key, limit=10_000)
        return EventDiagnosticsSnapshot(
            backlog_size=backlog["size"],
            backlog_oldest_age_seconds=backlog["oldest_age_seconds"],
            dead_letter_count=len(dead_letters),
            retention_watermark=await self._state_store.durable_events.retention_watermark(stream_key=stream_key),
            sequence_gap_detected=False if page is None else page.gap_detected,
            sequence_gap_reason=None if page is None else page.gap_reason,
            incompatible_schema_versions=() if page is None else page.incompatible_schema_versions,
        )


__all__ = ["EventDiagnosticsService", "EventDiagnosticsSnapshot"]
