"""Durable-event class, sampling, and logical-retention policy."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum

from atlas.events.models import EventClass


class RetentionState(str, Enum):
    ACTIVE = "active"
    ARCHIVED = "archived"


REQUIRED_EVENT_CLASSES = frozenset(
    {
        EventClass.STATE_TRANSITION.value,
        EventClass.LIFECYCLE.value,
        EventClass.CONTROL.value,
    }
)
SAMPLED_EVENT_CLASSES = frozenset({EventClass.PROGRESS.value, EventClass.DIAGNOSTIC.value})


def _aware(value: datetime, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


@dataclass(frozen=True)
class EventRetentionPolicy:
    """Explicit retention limits that cannot prune required history."""

    required_event_classes: frozenset[str] = field(default_factory=lambda: REQUIRED_EVENT_CLASSES)
    archive_after_seconds: float = 30 * 24 * 60 * 60
    max_archive_batch: int = 1000

    def __post_init__(self) -> None:
        normalized = frozenset(getattr(item, "value", item) for item in self.required_event_classes)
        if not normalized.issuperset(REQUIRED_EVENT_CLASSES):
            raise ValueError("state-transition, lifecycle, and control events are always required")
        if isinstance(self.archive_after_seconds, bool) or not isinstance(self.archive_after_seconds, (int, float)) or self.archive_after_seconds < 0:
            raise ValueError("archive_after_seconds must be a non-negative number")
        if isinstance(self.max_archive_batch, bool) or not isinstance(self.max_archive_batch, int) or self.max_archive_batch < 1:
            raise ValueError("max_archive_batch must be a positive integer")
        object.__setattr__(self, "required_event_classes", normalized)

    def is_required(self, event_class: EventClass | str) -> bool:
        return str(getattr(event_class, "value", event_class)) in self.required_event_classes

    def is_sampled(self, event_class: EventClass | str) -> bool:
        return str(getattr(event_class, "value", event_class)) in SAMPLED_EVENT_CLASSES

    def cutoff(self, now: datetime) -> datetime:
        return _aware(now, "retention time") - timedelta(seconds=self.archive_after_seconds)


@dataclass
class ProgressSampler:
    """In-memory history sampler that never replaces current-state updates."""

    interval_seconds: float = 1.0
    _last_emitted: dict[str, datetime] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        if isinstance(self.interval_seconds, bool) or not isinstance(self.interval_seconds, (int, float)) or self.interval_seconds < 0:
            raise ValueError("interval_seconds must be a non-negative number")

    def should_emit(self, event_class: EventClass | str, stream_key: str, now: datetime) -> bool:
        normalized_class = str(getattr(event_class, "value", event_class))
        current = _aware(now, "progress sampling time")
        if not isinstance(stream_key, str) or not stream_key or len(stream_key) > 256:
            raise ValueError("stream_key must be a bounded non-empty string")
        if normalized_class not in SAMPLED_EVENT_CLASSES:
            return True
        previous = self._last_emitted.get(stream_key)
        if previous is not None and (current - previous).total_seconds() < self.interval_seconds:
            return False
        self._last_emitted[stream_key] = current
        return True


__all__ = [
    "EventRetentionPolicy",
    "ProgressSampler",
    "REQUIRED_EVENT_CLASSES",
    "RetentionState",
    "SAMPLED_EVENT_CLASSES",
]
