"""Outbox-driven RabbitMQ notification transport.

This module is deliberately separate from the lifecycle owner.  It reads a
leased, immutable outbox projection, publishes one confirmed message, and
returns a bounded transport disposition to :class:`OutboxDispatcher`.  Broker
failure never changes the committed event or lifecycle state, and there is no
in-memory fallback that could silently lose an outbox delivery.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Protocol

from atlas.events.contracts import (
    EVENT_ENVELOPE_CONTENT_TYPE,
    MAX_EVENT_ENVELOPE_BYTES,
    ROUTING_MODE_LEGACY,
    ROUTING_MODE_VERSIONED,
    EventEnvelopeError,
    EventEnvelopeV1,
)
from atlas.events.models import OutboxRecord
from atlas.events.transports.base import DeliveryDisposition, DeliveryResult


class RabbitMQTransportError(RuntimeError):
    """Base class for bounded RabbitMQ adapter failures."""


class RabbitMQUnavailable(RabbitMQTransportError):
    """Raised when the broker or optional client dependency is unavailable."""


class RabbitMQConfirmLost(RabbitMQTransportError):
    """Raised when publish outcome cannot be proven after send."""


class RabbitMQRejected(RabbitMQTransportError):
    """Raised when the broker explicitly rejects a publish."""


@dataclass(frozen=True)
class RabbitMQSettings:
    """Bounded topology and connection settings; URL is never logged."""

    url: str = field(default="amqp://localhost:5672/", repr=False)
    exchange_name: str = "atlas.events"
    destination: str = "atlas.lifecycle"
    exchange_type: str = "topic"
    durable: bool = True
    require_tls: bool = False
    routing_mode: str = ROUTING_MODE_LEGACY
    connect_timeout_seconds: float = 10.0
    confirm_timeout_seconds: float = 10.0
    max_body_bytes: int = MAX_EVENT_ENVELOPE_BYTES
    message_ttl_seconds: float | None = None

    def __post_init__(self) -> None:
        for field_name, maximum in (("url", 2048), ("exchange_name", 128), ("destination", 128)):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value or len(value) > maximum or any(character in value for character in "\x00\r\n"):
                raise ValueError(f"{field_name} is outside its bound")
        if self.exchange_type not in {"topic", "direct", "fanout"}:
            raise ValueError("exchange_type must be topic, direct, or fanout")
        if not isinstance(self.durable, bool) or not isinstance(self.require_tls, bool):
            raise TypeError("durable and require_tls must be booleans")
        if self.require_tls and not self.url.casefold().startswith("amqps://"):
            raise ValueError("require_tls requires an amqps URL")
        if self.routing_mode not in {ROUTING_MODE_LEGACY, "versioned"}:
            raise ValueError("routing_mode is unsupported")
        for field_name in ("connect_timeout_seconds", "confirm_timeout_seconds"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0.1 <= float(value) <= 120.0:
                raise ValueError(f"{field_name} is outside its bound")
        if isinstance(self.max_body_bytes, bool) or not isinstance(self.max_body_bytes, int) or not 1024 <= self.max_body_bytes <= MAX_EVENT_ENVELOPE_BYTES:
            raise ValueError("max_body_bytes is outside its bound")
        if self.message_ttl_seconds is not None and (
            isinstance(self.message_ttl_seconds, bool)
            or not isinstance(self.message_ttl_seconds, (int, float))
            or not 1.0 <= float(self.message_ttl_seconds) <= 604_800.0
        ):
            raise ValueError("message_ttl_seconds is outside its bound")


class RabbitPublisher(Protocol):
    """Small confirm-capable interface used by the transport and tests."""

    async def connect(self) -> None: ...

    async def publish(
        self,
        *,
        body: bytes,
        routing_key: str,
        headers: Mapping[str, str],
        message_id: str,
        correlation_id: str,
        expiration_seconds: float | None = None,
    ) -> str | None: ...

    async def close(self) -> None: ...


DeprecationRecorder = Callable[[Mapping[str, str]], Any | Awaitable[Any]]


class _AioPikaPublisher:
    """Lazy aio-pika publisher with explicit publisher confirms."""

    def __init__(self, settings: RabbitMQSettings) -> None:
        self._settings = settings
        self._connection: Any = None
        self._channel: Any = None
        self._exchange: Any = None

    async def connect(self) -> None:
        try:
            aio_pika = importlib.import_module("aio_pika")
        except ImportError as exc:
            raise RabbitMQUnavailable("aio-pika is not installed") from exc
        try:
            self._connection = await asyncio.wait_for(
                aio_pika.connect(self._settings.url),
                timeout=float(self._settings.connect_timeout_seconds),
            )
            # Explicit confirms are required.  A lost confirmation is an
            # unknown outcome and is retried from the durable outbox.
            self._channel = await self._connection.channel(publisher_confirms=True)
            exchange_type = getattr(aio_pika.ExchangeType, self._settings.exchange_type.upper())
            self._exchange = await self._channel.declare_exchange(
                self._settings.exchange_name,
                exchange_type,
                durable=self._settings.durable,
                auto_delete=False,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self.close()
            raise RabbitMQUnavailable("broker connection or topology declaration failed") from exc

    async def publish(
        self,
        *,
        body: bytes,
        routing_key: str,
        headers: Mapping[str, str],
        message_id: str,
        correlation_id: str,
        expiration_seconds: float | None = None,
    ) -> str | None:
        if self._exchange is None:
            raise RabbitMQUnavailable("publisher is not connected")
        try:
            aio_pika = importlib.import_module("aio_pika")
            message_kwargs: dict[str, Any] = {
                "body": body,
                "content_type": EVENT_ENVELOPE_CONTENT_TYPE,
                "headers": dict(headers),
                "message_id": message_id,
                "correlation_id": correlation_id,
                "delivery_mode": aio_pika.DeliveryMode.PERSISTENT,
            }
            if expiration_seconds is not None:
                message_kwargs["expiration"] = timedelta(seconds=float(expiration_seconds))
            message = aio_pika.Message(
                **message_kwargs,
            )
            await self._exchange.publish(
                message,
                routing_key=routing_key,
                timeout=float(self._settings.confirm_timeout_seconds),
            )
            return message_id
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError as exc:
            raise RabbitMQConfirmLost("publisher confirmation timed out") from exc
        except Exception as exc:
            name = type(exc).__name__.casefold()
            if "reject" in name or "nack" in name:
                raise RabbitMQRejected("broker rejected the message") from exc
            if "confirm" in name or "timeout" in name:
                raise RabbitMQConfirmLost("publisher confirmation was not received") from exc
            raise RabbitMQUnavailable("broker publish failed before confirmation") from exc

    async def close(self) -> None:
        connection = self._connection
        self._connection = None
        self._channel = None
        self._exchange = None
        if connection is not None:
            try:
                await connection.close()
            except Exception:
                pass


class RabbitMQTransport:
    """Confirming outbox transport with no broker-to-lifecycle authority."""

    def __init__(
        self,
        settings: RabbitMQSettings | str | None = None,
        *,
        url: str | None = None,
        publisher: RabbitPublisher | None = None,
        deprecation_recorder: DeprecationRecorder | None = None,
    ) -> None:
        if isinstance(settings, str):
            if url is not None:
                raise ValueError("provide either settings URL or url, not both")
            settings = RabbitMQSettings(url=settings)
        if settings is not None and not isinstance(settings, RabbitMQSettings):
            raise TypeError("settings must be RabbitMQSettings, a URL, or None")
        if url is not None:
            if settings is not None:
                raise ValueError("provide either settings or url, not both")
            settings = RabbitMQSettings(url=url)
        self._settings = settings or RabbitMQSettings()
        self._publisher = publisher
        self._deprecation_recorder = deprecation_recorder
        self._connected = False

    @property
    def destination(self) -> str:
        return self._settings.destination

    @property
    def connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        publisher = self._publisher
        if publisher is None:
            publisher = _AioPikaPublisher(self._settings)
            self._publisher = publisher
        connect = getattr(publisher, "connect", None)
        if callable(connect):
            await asyncio.wait_for(connect(), timeout=float(self._settings.connect_timeout_seconds))
        self._connected = True

    async def deliver(self, record: OutboxRecord) -> DeliveryResult:
        if not isinstance(record, OutboxRecord):
            return DeliveryResult(DeliveryDisposition.PERMANENT_FAILURE, "invalid_outbox_record")
        if record.destination != self.destination:
            return DeliveryResult(DeliveryDisposition.PERMANENT_FAILURE, "destination_mismatch")
        try:
            envelope = EventEnvelopeV1.from_outbox_record(
                record,
                routing_mode=self._settings.routing_mode,
            )
            body, headers, routing_key = envelope.to_message()
            if len(body) > self._settings.max_body_bytes:
                raise EventEnvelopeError("message_too_large")
        except EventEnvelopeError as exc:
            return DeliveryResult(DeliveryDisposition.PERMANENT_FAILURE, f"envelope:{exc.code}")
        try:
            if not self._connected:
                await self.connect()
            assert self._publisher is not None
            publish_kwargs: dict[str, Any] = {
                "body": body,
                "routing_key": routing_key,
                "headers": headers,
                "message_id": envelope.event_id,
                "correlation_id": envelope.correlation_id,
            }
            if self._settings.message_ttl_seconds is not None:
                publish_kwargs["expiration_seconds"] = self._settings.message_ttl_seconds
            provider_id = await asyncio.wait_for(
                self._publisher.publish(**publish_kwargs),
                timeout=float(self._settings.confirm_timeout_seconds),
            )
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            self._connected = False
            return DeliveryResult(DeliveryDisposition.UNKNOWN, "confirm_timeout")
        except RabbitMQConfirmLost:
            self._connected = False
            return DeliveryResult(DeliveryDisposition.UNKNOWN, "confirm_lost")
        except RabbitMQRejected:
            return DeliveryResult(DeliveryDisposition.PERMANENT_FAILURE, "broker_rejected")
        except RabbitMQUnavailable:
            self._connected = False
            return DeliveryResult(DeliveryDisposition.RETRYABLE_FAILURE, "broker_unavailable")
        except (ConnectionError, OSError):
            self._connected = False
            return DeliveryResult(DeliveryDisposition.RETRYABLE_FAILURE, "broker_unavailable")
        except Exception:
            self._connected = False
            return DeliveryResult(DeliveryDisposition.UNKNOWN, "publish_outcome_unknown")
        await self._record_deprecation(envelope)
        return DeliveryResult(DeliveryDisposition.DELIVERED, provider_id=provider_id)

    async def _record_deprecation(self, envelope: EventEnvelopeV1) -> None:
        if self._deprecation_recorder is None or envelope.routing_mode != ROUTING_MODE_VERSIONED:
            return
        event = {
            "schema_version": "atlas-events/routing-telemetry/v1",
            "event_id": envelope.event_id,
            "legacy_routing_key": envelope.legacy_routing_key,
            "routing_mode": envelope.routing_mode,
        }
        try:
            result = self._deprecation_recorder(event)
            if inspect.isawaitable(result):
                await result
        except Exception:
            # Deprecation telemetry cannot make a confirmed event look
            # undelivered; it is diagnostic and deliberately best-effort.
            return

    async def close(self) -> None:
        publisher = self._publisher
        self._connected = False
        if publisher is not None:
            close = getattr(publisher, "close", None)
            if callable(close):
                await close()


__all__ = [
    "DeprecationRecorder",
    "RabbitMQConfirmLost",
    "RabbitMQRejected",
    "RabbitMQSettings",
    "RabbitMQTransport",
    "RabbitMQTransportError",
    "RabbitMQUnavailable",
    "RabbitPublisher",
]
