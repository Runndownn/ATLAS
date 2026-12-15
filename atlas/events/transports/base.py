"""Bounded transport contracts for the transactional outbox dispatcher."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from atlas.events.models import OutboxRecord


class DeliveryDisposition(str, Enum):
    """Transport outcome interpreted by the dispatcher, never lifecycle state."""

    DELIVERED = "delivered"
    RETRYABLE_FAILURE = "retryable_failure"
    PERMANENT_FAILURE = "permanent_failure"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class DeliveryResult:
    """Bounded adapter result for one leased delivery attempt."""

    disposition: DeliveryDisposition | str
    error: str | None = None
    provider_id: str | None = None

    def __post_init__(self) -> None:
        disposition = getattr(self.disposition, "value", self.disposition)
        if disposition not in {item.value for item in DeliveryDisposition}:
            raise ValueError("unsupported delivery disposition")
        object.__setattr__(self, "disposition", disposition)
        if self.error is not None and (not isinstance(self.error, str) or not self.error or len(self.error) > 512 or "\x00" in self.error):
            raise ValueError("delivery error must be a bounded non-empty string")
        if self.provider_id is not None and (not isinstance(self.provider_id, str) or not self.provider_id or len(self.provider_id) > 256 or "\x00" in self.provider_id):
            raise ValueError("provider_id must be a bounded non-empty string")


class EventTransport(Protocol):
    """A projection adapter keyed by one outbox destination."""

    @property
    def destination(self) -> str: ...

    async def deliver(self, record: OutboxRecord) -> DeliveryResult: ...


__all__ = ["DeliveryDisposition", "DeliveryResult", "EventTransport"]
