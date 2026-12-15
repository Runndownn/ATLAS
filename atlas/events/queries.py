"""Bounded replay, export, and retention queries over durable event history."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime

from atlas.events.policy import EventRetentionPolicy
from atlas.persistence.base import StateStore

_MAX_QUERY_LIMIT = 10_000


@dataclass(frozen=True)
class ReplayPage:
    """A replay page with explicit gap and schema-compatibility evidence."""

    stream_key: str
    events: tuple[dict[str, object], ...]
    next_sequence: int | None
    has_more: bool
    gap_detected: bool
    gap_reason: str | None
    retention_watermark: int | None
    incompatible_schema_versions: tuple[str, ...]


class DurableEventQueryService:
    """Read durable history without turning replay into lifecycle authority."""

    def __init__(self, state_store: StateStore, *, supported_schema_versions: frozenset[str] | None = None) -> None:
        self._state_store = state_store
        self._supported_schema_versions = supported_schema_versions or frozenset({"1.0"})

    async def replay(
        self,
        stream_key: str,
        *,
        after_sequence: int = 0,
        limit: int = 1000,
        include_archived: bool = False,
    ) -> ReplayPage:
        if not isinstance(stream_key, str) or not stream_key or len(stream_key) > 256 or "\x00" in stream_key:
            raise ValueError("stream_key must be a bounded non-empty string")
        if isinstance(after_sequence, bool) or not isinstance(after_sequence, int) or after_sequence < 0:
            raise ValueError("after_sequence must be a non-negative integer")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > _MAX_QUERY_LIMIT:
            raise ValueError(f"limit must be between 1 and {_MAX_QUERY_LIMIT}")
        read_limit = min(_MAX_QUERY_LIMIT, limit + 1)
        rows = await self._state_store.durable_events.list(
            stream_key=stream_key,
            after_sequence=after_sequence,
            include_archived=include_archived,
            limit=read_limit,
        )
        has_more = len(rows) > limit
        events = tuple(rows[:limit])
        retention_watermark = await self._state_store.durable_events.retention_watermark(stream_key=stream_key)
        gap_detected = False
        gap_reason: str | None = None
        expected = after_sequence + 1
        for event in events:
            sequence = int(event["local_sequence"])
            if sequence > expected:
                gap_detected = True
                gap_reason = "retention" if retention_watermark is not None and retention_watermark >= expected else "sequence_gap"
                break
            expected = sequence + 1
        if not events and retention_watermark is not None and retention_watermark >= expected and not include_archived:
            gap_detected = True
            gap_reason = "retention"
        incompatible = tuple(
            sorted(
                {
                    str(event["schema_version"])
                    for event in events
                    if str(event["schema_version"]) not in self._supported_schema_versions
                }
            )
        )
        return ReplayPage(
            stream_key=stream_key,
            events=events,
            next_sequence=None if not events else int(events[-1]["local_sequence"]),
            has_more=has_more,
            gap_detected=gap_detected,
            gap_reason=gap_reason,
            retention_watermark=retention_watermark,
            incompatible_schema_versions=incompatible,
        )

    async def export(
        self,
        stream_key: str,
        *,
        after_sequence: int = 0,
        limit: int = 1000,
        include_archived: bool = False,
    ) -> dict[str, object]:
        page = await self.replay(
            stream_key,
            after_sequence=after_sequence,
            limit=limit,
            include_archived=include_archived,
        )
        document: dict[str, object] = {
            "schema_version": "atlas-event-export/1.0",
            "stream_key": page.stream_key,
            "after_sequence": after_sequence,
            "events": [dict(event) for event in page.events],
            "next_sequence": page.next_sequence,
            "has_more": page.has_more,
            "gap_detected": page.gap_detected,
            "gap_reason": page.gap_reason,
            "retention_watermark": page.retention_watermark,
            "incompatible_schema_versions": list(page.incompatible_schema_versions),
        }
        canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        document["export_digest"] = hashlib.sha256(canonical).hexdigest()
        return document

    async def archive_before(
        self,
        *,
        now: datetime,
        policy: EventRetentionPolicy,
        actor: str,
        reason: str,
        stream_key: str | None = None,
    ) -> int:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("retention time must be timezone-aware")
        async with self._state_store.transaction() as transaction:
            return await self._state_store.durable_events.archive_eligible(
                stream_key=stream_key,
                cutoff=policy.cutoff(now.astimezone(UTC)),
                required_event_classes=tuple(sorted(policy.required_event_classes)),
                actor=actor,
                reason=reason,
                limit=policy.max_archive_batch,
                transaction=transaction,
            )


__all__ = ["DurableEventQueryService", "ReplayPage"]
