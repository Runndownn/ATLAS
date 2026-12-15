"""Signed, idempotent, non-authoritative webhook delivery over durable events."""

from __future__ import annotations

import asyncio
import http.client
import inspect
import ipaddress
import socket
import ssl
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from urllib.parse import urlsplit
from typing import Protocol
from uuid import uuid4

from atlas.events.contracts import EventEnvelopeError, EventEnvelopeV1
from atlas.events.models import OutboxRecord
from atlas.models.webhooks import (
    MAX_WEBHOOK_BODY_BYTES,
    MAX_WEBHOOK_RESPONSE_BYTES,
    WEBHOOK_ENVELOPE_SCHEMA_VERSION,
    WebhookAttemptStatus,
    WebhookDelivery,
    WebhookDeliveryAttempt,
    WebhookDeliveryStatus,
    WebhookSubscription,
    WebhookSubscriptionStatus,
    delivery_id_for,
    sign_webhook,
)
from atlas.persistence.base import StateStore


class WebhookDispatchError(RuntimeError):
    """A webhook request could not be safely admitted or classified."""

    def __init__(self, code: str, reason: str, *, unknown: bool = False) -> None:
        if not isinstance(code, str) or not code or len(code) > 128 or "\x00" in code:
            raise ValueError("webhook error code is invalid")
        if not isinstance(reason, str) or not reason or len(reason) > 512 or "\x00" in reason:
            raise ValueError("webhook error reason is invalid")
        self.code = code
        self.reason = reason
        self.unknown = bool(unknown)
        super().__init__(f"{code}: {reason}")


class WebhookEndpointPolicyError(WebhookDispatchError):
    """An endpoint violates the explicit outbound network policy."""


@dataclass(frozen=True)
class ResolvedEndpoint:
    """An endpoint plus addresses vetted immediately before connection."""

    url: str
    scheme: str
    hostname: str
    port: int
    addresses: tuple[str, ...]


@dataclass(frozen=True)
class WebhookEndpointPolicy:
    """Fail-closed URL/DNS policy; redirects are never part of this contract."""

    allowed_schemes: tuple[str, ...] = ("https",)
    allowed_hosts: tuple[str, ...] = ()
    allow_loopback: bool = False
    allow_private: bool = False
    allow_link_local: bool = False
    allow_reserved: bool = False
    dns_timeout_seconds: float = 5.0

    def __post_init__(self) -> None:
        schemes = tuple(item.casefold() for item in self.allowed_schemes)
        if not schemes or any(item not in {"http", "https"} for item in schemes):
            raise ValueError("allowed_schemes must contain only http or https")
        object.__setattr__(self, "allowed_schemes", schemes)
        hosts = tuple(item.casefold() for item in self.allowed_hosts)
        if any(not item or len(item) > 255 or any(character in item for character in "\r\n\x00") for item in hosts):
            raise ValueError("allowed_hosts contains an invalid host")
        object.__setattr__(self, "allowed_hosts", hosts)
        for field_name in ("allow_loopback", "allow_private", "allow_link_local", "allow_reserved"):
            if not isinstance(getattr(self, field_name), bool):
                raise TypeError(f"{field_name} must be boolean")
        if isinstance(self.dns_timeout_seconds, bool) or not isinstance(self.dns_timeout_seconds, (int, float)) or not 0.1 <= self.dns_timeout_seconds <= 30.0:
            raise ValueError("dns_timeout_seconds must be between 0.1 and 30.0")

    def resolve(self, url: str) -> ResolvedEndpoint:
        if not isinstance(url, str) or not url or len(url) > 2048 or any(character in url for character in "\r\n\x00"):
            raise WebhookEndpointPolicyError("endpoint_invalid", "webhook endpoint is malformed")
        try:
            parsed = urlsplit(url)
            scheme = parsed.scheme.casefold()
            hostname = (parsed.hostname or "").casefold()
        except ValueError as exc:
            raise WebhookEndpointPolicyError("endpoint_invalid", "webhook endpoint is malformed") from exc
        if scheme not in self.allowed_schemes:
            raise WebhookEndpointPolicyError("scheme_not_allowed", "webhook endpoint scheme is not allowed")
        if not hostname or parsed.username or parsed.password or parsed.fragment:
            raise WebhookEndpointPolicyError("endpoint_invalid", "webhook endpoint contains unsupported components")
        if self.allowed_hosts and hostname not in self.allowed_hosts:
            raise WebhookEndpointPolicyError("host_not_allowed", "webhook endpoint host is not allowlisted")
        try:
            port = parsed.port or (443 if scheme == "https" else 80)
        except ValueError as exc:
            raise WebhookEndpointPolicyError("endpoint_invalid", "webhook endpoint port is invalid") from exc
        try:
            literal = ipaddress.ip_address(hostname)
            addresses = (str(literal),)
        except ValueError:
            try:
                info = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
            except OSError as exc:
                raise WebhookEndpointPolicyError("dns_resolution_failed", "webhook endpoint DNS resolution failed", unknown=True) from exc
            addresses = tuple(dict.fromkeys(str(item[4][0]) for item in info if item[4] and item[4][0]))
        if not addresses:
            raise WebhookEndpointPolicyError("dns_resolution_failed", "webhook endpoint has no usable address", unknown=True)
        for address in addresses:
            try:
                parsed_address = ipaddress.ip_address(address)
            except ValueError as exc:
                raise WebhookEndpointPolicyError("dns_address_invalid", "webhook DNS returned an invalid address") from exc
            if parsed_address.is_loopback and not self.allow_loopback:
                raise WebhookEndpointPolicyError("loopback_blocked", "webhook endpoint resolves to loopback")
            if parsed_address.is_private and not self.allow_private:
                raise WebhookEndpointPolicyError("private_network_blocked", "webhook endpoint resolves to a private network")
            if parsed_address.is_link_local and not self.allow_link_local:
                raise WebhookEndpointPolicyError("link_local_blocked", "webhook endpoint resolves to a link-local network")
            if parsed_address.is_reserved and not self.allow_reserved:
                raise WebhookEndpointPolicyError("reserved_network_blocked", "webhook endpoint resolves to a reserved network")
            if parsed_address.is_unspecified:
                raise WebhookEndpointPolicyError("unspecified_address_blocked", "webhook endpoint resolves to an unspecified address")
            if parsed_address.is_multicast:
                raise WebhookEndpointPolicyError("multicast_address_blocked", "webhook endpoint resolves to a multicast address")
        return ResolvedEndpoint(url=url, scheme=scheme, hostname=hostname, port=port, addresses=addresses)

    async def resolve_async(self, url: str) -> ResolvedEndpoint:
        """Resolve without blocking the event loop and bound DNS admission time."""

        try:
            return await asyncio.wait_for(asyncio.to_thread(self.resolve, url), timeout=self.dns_timeout_seconds)
        except TimeoutError as exc:
            raise WebhookEndpointPolicyError("dns_resolution_timeout", "webhook endpoint DNS resolution timed out", unknown=True) from exc


@dataclass(frozen=True)
class WebhookResponse:
    status_code: int
    content_type: str | None = None
    body_length: int = 0

    def __post_init__(self) -> None:
        if isinstance(self.status_code, bool) or not isinstance(self.status_code, int) or not 100 <= self.status_code <= 599:
            raise ValueError("webhook response status is outside the HTTP range")
        if self.content_type is not None and (not isinstance(self.content_type, str) or not self.content_type or len(self.content_type) > 256 or any(character in self.content_type for character in "\r\n\x00")):
            raise ValueError("webhook response content type is outside its bound")
        if isinstance(self.body_length, bool) or not isinstance(self.body_length, int) or not 0 <= self.body_length <= MAX_WEBHOOK_RESPONSE_BYTES:
            raise ValueError("webhook response length is outside its bound")


class WebhookHttpClient(Protocol):
    async def post(
        self,
        endpoint: ResolvedEndpoint,
        *,
        body: bytes,
        headers: Mapping[str, str],
        timeout_seconds: float,
        max_response_bytes: int,
    ) -> WebhookResponse: ...


class SecretResolver(Protocol):
    def resolve(self, secret_ref: str) -> bytes | Sequence[bytes] | Awaitable[bytes | Sequence[bytes]]: ...


WebhookAuditRecorder = Callable[[Mapping[str, object]], object | Awaitable[object]]


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection that pins the socket address while preserving SNI."""

    def __init__(self, address: str, port: int, hostname: str, *, timeout: float) -> None:
        super().__init__(address, port, timeout=timeout, context=ssl.create_default_context())
        self._atlas_address = address
        self._atlas_hostname = hostname

    def connect(self) -> None:
        self.sock = socket.create_connection((self._atlas_address, self.port), self.timeout)
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self._atlas_hostname)


class PinnedWebhookHttpClient:
    """Small standard-library client with no redirects and pinned DNS use."""

    async def post(
        self,
        endpoint: ResolvedEndpoint,
        *,
        body: bytes,
        headers: Mapping[str, str],
        timeout_seconds: float,
        max_response_bytes: int,
    ) -> WebhookResponse:
        return await asyncio.to_thread(
            self._post_sync,
            endpoint,
            body,
            dict(headers),
            timeout_seconds,
            max_response_bytes,
        )

    @staticmethod
    def _post_sync(
        endpoint: ResolvedEndpoint,
        body: bytes,
        headers: dict[str, str],
        timeout_seconds: float,
        max_response_bytes: int,
    ) -> WebhookResponse:
        parsed = urlsplit(endpoint.url)
        address = endpoint.addresses[0]
        request_path = parsed.path or "/"
        if parsed.query:
            request_path += f"?{parsed.query}"
        request_headers = dict(headers)
        host_header = f"[{endpoint.hostname}]" if ":" in endpoint.hostname else endpoint.hostname
        request_headers["Host"] = host_header if endpoint.port in {80, 443} else f"{host_header}:{endpoint.port}"
        request_headers["Content-Length"] = str(len(body))
        request_headers["Connection"] = "close"
        connection: http.client.HTTPConnection | None = None
        try:
            if endpoint.scheme == "https":
                connection = _PinnedHTTPSConnection(address, endpoint.port, endpoint.hostname, timeout=timeout_seconds)
            else:
                connection = http.client.HTTPConnection(address, endpoint.port, timeout=timeout_seconds)
            connection.request("POST", request_path, body=body, headers=request_headers)
            response = connection.getresponse()
            length = 0
            while True:
                chunk = response.read(min(8192, max_response_bytes + 1 - length))
                if not chunk:
                    break
                length += len(chunk)
                if length > max_response_bytes:
                    raise WebhookDispatchError("response_too_large", "webhook response exceeded its bound")
            content_type = response.getheader("Content-Type")
            return WebhookResponse(response.status, content_type, length)
        except WebhookDispatchError:
            raise
        except TimeoutError as exc:
            raise WebhookDispatchError("request_timeout", "webhook request timed out", unknown=True) from exc
        except (OSError, http.client.HTTPException) as exc:
            raise WebhookDispatchError("network_error", "webhook network operation failed", unknown=True) from exc
        finally:
            if connection is not None:
                connection.close()


@dataclass(frozen=True)
class WebhookPolicy:
    """Dispatcher-wide concurrency, lease, replay, and retry bounds."""

    concurrency: int = 8
    attempt_lease_seconds: int = 120
    replay_window_seconds: int = 300
    base_backoff_seconds: float = 1.0
    max_backoff_seconds: float = 300.0

    def __post_init__(self) -> None:
        for field_name in ("concurrency", "attempt_lease_seconds", "replay_window_seconds"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{field_name} must be positive")
        for field_name in ("base_backoff_seconds", "max_backoff_seconds"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise ValueError(f"{field_name} must be non-negative")
        if self.max_backoff_seconds < self.base_backoff_seconds:
            raise ValueError("max_backoff_seconds cannot be lower than base_backoff_seconds")


@dataclass(frozen=True)
class WebhookDeliveryResult:
    delivery_id: str
    subscription_id: str
    status: str
    attempt_number: int
    duplicate: bool = False
    deferred: bool = False
    reason: str | None = None


@dataclass(frozen=True)
class WebhookDispatchReport:
    attempted: int = 0
    delivered: int = 0
    retried: int = 0
    dead_lettered: int = 0
    disabled: int = 0
    duplicate: int = 0
    deferred: int = 0
    results: tuple[WebhookDeliveryResult, ...] = ()


class WebhookDispatcher:
    """Deliver durable event notifications without lifecycle authority."""

    def __init__(
        self,
        store: StateStore,
        *,
        secret_resolver: SecretResolver,
        http_client: WebhookHttpClient | None = None,
        endpoint_policy: WebhookEndpointPolicy | None = None,
        policy: WebhookPolicy | None = None,
        clock: Callable[[], datetime] | None = None,
        audit_recorder: WebhookAuditRecorder | None = None,
    ) -> None:
        if not hasattr(secret_resolver, "resolve"):
            raise TypeError("secret_resolver must provide resolve")
        self._store = store
        self._secret_resolver = secret_resolver
        self._http_client = http_client or PinnedWebhookHttpClient()
        self._endpoint_policy = endpoint_policy or WebhookEndpointPolicy()
        self._policy = policy or WebhookPolicy()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._audit_recorder = audit_recorder
        self._semaphore = asyncio.Semaphore(self._policy.concurrency)

    async def register(self, subscription: WebhookSubscription) -> WebhookSubscription:
        async with self._store.transaction() as transaction:
            result = await self._store.webhooks.create_subscription(subscription, transaction=transaction)
        await self._record_audit(
            {
                "schema_version": "atlas-webhook/audit/v1",
                "event_type": "webhook.subscription.registered",
                "occurred_at": result.updated_at.isoformat(),
                "subscription_id": result.subscription_id,
                "status": result.status,
            }
        )
        return result

    async def reenable(self, subscription_id: str, *, now: datetime | None = None) -> WebhookSubscription:
        subscription = await self._store.webhooks.get_subscription(subscription_id)
        if subscription is None:
            raise WebhookDispatchError("subscription_not_found", "webhook subscription does not exist")
        timestamp = self._now(now)
        updated = replace(
            subscription,
            status=WebhookSubscriptionStatus.ACTIVE,
            consecutive_failures=0,
            updated_at=timestamp,
            disabled_at=None,
        )
        async with self._store.transaction() as transaction:
            result = await self._store.webhooks.update_subscription(updated, transaction=transaction)
        await self._record_audit(
            {
                "schema_version": "atlas-webhook/audit/v1",
                "event_type": "webhook.subscription.reenabled",
                "occurred_at": result.updated_at.isoformat(),
                "subscription_id": result.subscription_id,
                "status": result.status,
            }
        )
        return result

    async def retry_delivery(self, delivery_id: str, *, now: datetime | None = None) -> WebhookDelivery | None:
        delivery = await self._store.webhooks.get_delivery(delivery_id)
        if delivery is None:
            return None
        timestamp = self._now(now)
        if delivery.status not in {WebhookDeliveryStatus.RETRY.value, WebhookDeliveryStatus.UNKNOWN.value, WebhookDeliveryStatus.DEAD_LETTER.value, WebhookDeliveryStatus.DISABLED.value}:
            return delivery
        updated = replace(
            delivery,
            status=WebhookDeliveryStatus.RETRY,
            next_attempt_at=timestamp,
            dead_lettered_at=None,
            updated_at=timestamp,
        )
        async with self._store.transaction() as transaction:
            return await self._store.webhooks.update_delivery(updated, transaction=transaction)

    async def dispatch_event(self, record: OutboxRecord, *, now: datetime | None = None) -> WebhookDispatchReport:
        if not isinstance(record, OutboxRecord):
            raise TypeError("record must be an OutboxRecord")
        try:
            envelope = EventEnvelopeV1.from_outbox_record(record)
            body, _, _ = envelope.to_message()
        except EventEnvelopeError as exc:
            raise WebhookDispatchError(f"event_{exc.code}", "event could not be converted to a webhook envelope") from exc
        if len(body) > MAX_WEBHOOK_BODY_BYTES:
            raise WebhookDispatchError("body_too_large", "webhook body exceeds its bound")
        subscriptions = await self._store.webhooks.list_subscriptions(status=WebhookSubscriptionStatus.ACTIVE.value)
        timestamp = self._now(now)
        selected = tuple(subscription for subscription in subscriptions if not subscription.event_classes or envelope.event_class in subscription.event_classes)
        results = await asyncio.gather(*(self._deliver_one(subscription, envelope, body, timestamp) for subscription in selected))
        return WebhookDispatchReport(
            attempted=sum(1 for result in results if not result.duplicate and not result.deferred),
            delivered=sum(result.status == WebhookDeliveryStatus.DELIVERED.value for result in results),
            retried=sum(result.status in {WebhookDeliveryStatus.RETRY.value, WebhookDeliveryStatus.UNKNOWN.value} for result in results),
            dead_lettered=sum(result.status == WebhookDeliveryStatus.DEAD_LETTER.value for result in results),
            disabled=sum(result.status == WebhookDeliveryStatus.DISABLED.value for result in results),
            duplicate=sum(result.duplicate for result in results),
            deferred=sum(result.deferred for result in results),
            results=tuple(results),
        )

    async def _deliver_one(
        self,
        subscription: WebhookSubscription,
        envelope: EventEnvelopeV1,
        body: bytes,
        now: datetime,
    ) -> WebhookDeliveryResult:
        async with self._semaphore:
            return await self._deliver_one_bounded(subscription, envelope, body, now)

    async def _deliver_one_bounded(
        self,
        subscription: WebhookSubscription,
        envelope: EventEnvelopeV1,
        body: bytes,
        now: datetime,
    ) -> WebhookDeliveryResult:
        delivery_id = delivery_id_for(subscription.subscription_id, envelope.event_id)
        body_digest = sha256(body).hexdigest()
        existing = await self._store.webhooks.get_delivery(delivery_id)
        if existing is not None:
            if existing.status == WebhookDeliveryStatus.DELIVERED.value:
                return WebhookDeliveryResult(delivery_id, subscription.subscription_id, existing.status, existing.attempt_count, duplicate=True)
            if existing.status in {WebhookDeliveryStatus.DISABLED.value, WebhookDeliveryStatus.DEAD_LETTER.value}:
                return WebhookDeliveryResult(delivery_id, subscription.subscription_id, existing.status, existing.attempt_count, deferred=True, reason="terminal")
            if existing.status in {WebhookDeliveryStatus.RETRY.value, WebhookDeliveryStatus.UNKNOWN.value} and existing.next_attempt_at is not None and existing.next_attempt_at > now:
                return WebhookDeliveryResult(delivery_id, subscription.subscription_id, existing.status, existing.attempt_count, deferred=True, reason="backoff")
            if existing.status == WebhookDeliveryStatus.IN_FLIGHT and existing.updated_at + timedelta(seconds=self._policy.attempt_lease_seconds) > now:
                return WebhookDeliveryResult(delivery_id, subscription.subscription_id, existing.status, existing.attempt_count, deferred=True, reason="lease")
        expired_attempt: WebhookDeliveryAttempt | None = None
        if existing is not None and existing.status == WebhookDeliveryStatus.IN_FLIGHT:
            prior_attempts = await self._store.webhooks.list_attempts(delivery_id)
            if prior_attempts and prior_attempts[-1].status == WebhookAttemptStatus.IN_FLIGHT.value:
                expired_attempt = replace(
                    prior_attempts[-1],
                    status=WebhookAttemptStatus.UNKNOWN,
                    finished_at=max(now, prior_attempts[-1].started_at),
                    error_code="attempt_lease_expired",
                    error_reason="previous webhook attempt lease expired before settlement",
                )
        delivery = existing or WebhookDelivery(
            delivery_id=delivery_id,
            subscription_id=subscription.subscription_id,
            event_id=envelope.event_id,
            stream_key=envelope.stream_key,
            local_sequence=envelope.local_sequence,
            event_schema_version=envelope.event_schema_version,
            body_digest=body_digest,
            created_at=now,
            updated_at=now,
        )
        if delivery.body_digest != body_digest:
            raise WebhookDispatchError("body_digest_conflict", "webhook delivery body identity changed")
        attempt_number = delivery.attempt_count + 1
        if attempt_number > subscription.max_attempts:
            if expired_attempt is not None:
                async with self._store.transaction() as transaction:
                    await self._store.webhooks.update_attempt(expired_attempt, transaction=transaction)
            return await self._settle_without_request(subscription, delivery, now, code="max_attempts", reason="webhook retry budget exhausted")
        nonce = str(uuid4())
        attempt = WebhookDeliveryAttempt(
            attempt_id=str(uuid4()),
            delivery_id=delivery_id,
            subscription_id=subscription.subscription_id,
            attempt_number=attempt_number,
            event_id=envelope.event_id,
            local_sequence=envelope.local_sequence,
            event_schema_version=envelope.event_schema_version,
            body_digest=body_digest,
            signed_at=now,
            nonce=nonce,
            started_at=now,
        )
        in_flight = replace(delivery, status=WebhookDeliveryStatus.IN_FLIGHT, attempt_count=attempt_number, next_attempt_at=None, updated_at=now, last_error_code=None, last_error_reason=None)
        async with self._store.transaction() as transaction:
            if existing is None:
                persisted, created = await self._store.webhooks.create_or_get_delivery(delivery, transaction=transaction)
                if not created:
                    return WebhookDeliveryResult(
                        delivery_id,
                        subscription.subscription_id,
                        persisted.status,
                        persisted.attempt_count,
                        duplicate=persisted.status == WebhookDeliveryStatus.DELIVERED.value,
                        deferred=persisted.status != WebhookDeliveryStatus.DELIVERED.value,
                        reason="concurrent_delivery_admission",
                    )
            if expired_attempt is not None:
                await self._store.webhooks.update_attempt(expired_attempt, transaction=transaction)
            await self._store.webhooks.update_delivery(in_flight, transaction=transaction)
            await self._store.webhooks.create_attempt(attempt, transaction=transaction)
        try:
            secrets = await self._resolve_secrets(subscription.secret_ref)
            endpoint = await self._endpoint_policy.resolve_async(subscription.endpoint_url)
            headers = self._headers(envelope, body, subscription, delivery_id, attempt, secrets[0])
            response = await self._http_client.post(
                endpoint,
                body=body,
                headers=headers,
                timeout_seconds=subscription.timeout_seconds,
                max_response_bytes=subscription.max_response_bytes,
            )
            if 200 <= response.status_code <= 299:
                return await self._settle(
                    subscription, in_flight, attempt, status=WebhookDeliveryStatus.DELIVERED,
                    response=response, now=now, reason=None,
                )
            if response.status_code in {408, 425, 429} or response.status_code >= 500:
                return await self._settle(
                    subscription,
                    in_flight,
                    attempt,
                    status=WebhookDeliveryStatus.UNKNOWN if response.status_code >= 500 else WebhookDeliveryStatus.RETRY,
                    response=response,
                    now=now,
                    code="receiver_retryable",
                    reason="webhook receiver returned a retryable status",
                )
            return await self._settle(
                subscription,
                in_flight,
                attempt,
                status=WebhookDeliveryStatus.RETRY,
                response=response,
                now=now,
                code="receiver_rejected",
                reason="webhook receiver returned a permanent failure",
            )
        except asyncio.CancelledError:
            raise
        except WebhookDispatchError as exc:
            return await self._settle(
                subscription, in_flight, attempt,
                status=WebhookDeliveryStatus.UNKNOWN if exc.unknown else WebhookDeliveryStatus.RETRY,
                now=now, code=exc.code, reason=exc.reason,
            )
        except (OSError, TimeoutError):
            return await self._settle(
                subscription, in_flight, attempt, status=WebhookDeliveryStatus.UNKNOWN,
                now=now, code="network_error", reason="webhook network operation failed",
            )

    async def _settle_without_request(
        self,
        subscription: WebhookSubscription,
        delivery: WebhookDelivery,
        now: datetime,
        *,
        code: str,
        reason: str,
    ) -> WebhookDeliveryResult:
        attempt = await self._store.webhooks.list_attempts(delivery.delivery_id)
        if not attempt:
            terminal = replace(
                delivery,
                status=WebhookDeliveryStatus.DEAD_LETTER,
                next_attempt_at=None,
                last_error_code=code,
                last_error_reason=reason,
                updated_at=now,
                dead_lettered_at=now,
            )
            async with self._store.transaction() as transaction:
                await self._store.webhooks.update_delivery(terminal, transaction=transaction)
            await self._record_audit(
                {
                    "schema_version": "atlas-webhook/audit/v1",
                    "event_type": "webhook.delivery.settled",
                    "occurred_at": now.isoformat(),
                    "subscription_id": subscription.subscription_id,
                    "delivery_id": delivery.delivery_id,
                    "event_id": delivery.event_id,
                    "attempt_number": delivery.attempt_count,
                    "status": WebhookDeliveryStatus.DEAD_LETTER.value,
                    "response_status": None,
                    "error_code": code,
                }
            )
            return WebhookDeliveryResult(delivery.delivery_id, delivery.subscription_id, terminal.status, delivery.attempt_count, reason=reason)
        return await self._settle(subscription, delivery, attempt[-1], status=WebhookDeliveryStatus.DEAD_LETTER, now=now, code=code, reason=reason)

    async def _settle(
        self,
        subscription: WebhookSubscription,
        delivery: WebhookDelivery,
        attempt: WebhookDeliveryAttempt,
        *,
        status: WebhookDeliveryStatus,
        now: datetime,
        response: WebhookResponse | None = None,
        code: str | None = None,
        reason: str | None = None,
    ) -> WebhookDeliveryResult:
        permanent = status == WebhookDeliveryStatus.RETRY and code in {"receiver_rejected", "scheme_not_allowed", "host_not_allowed", "endpoint_invalid", "loopback_blocked", "private_network_blocked", "link_local_blocked", "reserved_network_blocked", "unspecified_address_blocked", "multicast_address_blocked", "secret_unavailable", "response_too_large"}
        failures = subscription.consecutive_failures + (1 if permanent else 0)
        disabled = permanent and failures >= subscription.disable_after_failures
        final_status = WebhookDeliveryStatus.DISABLED if disabled else WebhookDeliveryStatus.DEAD_LETTER if permanent else status
        if not permanent and status in {WebhookDeliveryStatus.RETRY, WebhookDeliveryStatus.UNKNOWN} and attempt.attempt_number >= subscription.max_attempts:
            final_status = WebhookDeliveryStatus.DEAD_LETTER
        response_status = response.status_code if response else None
        response_type = response.content_type if response else None
        response_length = response.body_length if response else None
        finished_attempt = replace(
            attempt,
            status=WebhookAttemptStatus(final_status.value),
            finished_at=now,
            response_status=response_status,
            response_content_type=response_type,
            response_length=response_length,
            error_code=None if final_status == WebhookDeliveryStatus.DELIVERED else code or "delivery_failed",
            error_reason=None if final_status == WebhookDeliveryStatus.DELIVERED else reason or "webhook delivery failed",
        )
        next_attempt = None
        if final_status in {WebhookDeliveryStatus.RETRY, WebhookDeliveryStatus.UNKNOWN}:
            next_attempt = now + timedelta(seconds=self._backoff(attempt.attempt_number))
        finished_delivery = replace(
            delivery,
            status=final_status,
            next_attempt_at=next_attempt,
            last_response_status=response_status,
            last_response_content_type=response_type,
            last_response_length=response_length,
            last_error_code=finished_attempt.error_code,
            last_error_reason=finished_attempt.error_reason,
            updated_at=now,
            delivered_at=now if final_status == WebhookDeliveryStatus.DELIVERED else None,
            dead_lettered_at=now if final_status == WebhookDeliveryStatus.DEAD_LETTER else None,
        )
        updated_subscription = subscription
        if final_status == WebhookDeliveryStatus.DELIVERED:
            updated_subscription = replace(subscription, consecutive_failures=0, updated_at=now)
        elif permanent:
            updated_subscription = replace(
                subscription,
                consecutive_failures=failures,
                status=WebhookSubscriptionStatus.DISABLED if disabled else subscription.status,
                updated_at=now,
                disabled_at=now if disabled else subscription.disabled_at,
            )
        async with self._store.transaction() as transaction:
            await self._store.webhooks.update_attempt(finished_attempt, transaction=transaction)
            await self._store.webhooks.update_delivery(finished_delivery, transaction=transaction)
            if updated_subscription != subscription:
                await self._store.webhooks.update_subscription(updated_subscription, transaction=transaction)
        await self._record_audit(
            {
                "schema_version": "atlas-webhook/audit/v1",
                "event_type": "webhook.delivery.settled",
                "occurred_at": now.isoformat(),
                "subscription_id": subscription.subscription_id,
                "delivery_id": delivery.delivery_id,
                "event_id": delivery.event_id,
                "attempt_number": attempt.attempt_number,
                "status": final_status.value,
                "response_status": response_status,
                "error_code": finished_attempt.error_code,
            }
        )
        return WebhookDeliveryResult(
            delivery.delivery_id,
            delivery.subscription_id,
            final_status.value,
            attempt.attempt_number,
            reason=reason,
        )

    async def _resolve_secrets(self, secret_ref: str) -> tuple[bytes, ...]:
        try:
            result = self._secret_resolver.resolve(secret_ref)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:
            raise WebhookDispatchError("secret_unavailable", "webhook signing secret could not be resolved") from exc
        candidates = (result,) if isinstance(result, bytes) else tuple(result) if isinstance(result, Sequence) and not isinstance(result, (str, bytes)) else ()
        if not candidates or any(not isinstance(value, bytes) or len(value) < 16 for value in candidates):
            raise WebhookDispatchError("secret_unavailable", "webhook signing secret is invalid")
        return candidates

    @staticmethod
    def _headers(
        envelope: EventEnvelopeV1,
        body: bytes,
        subscription: WebhookSubscription,
        delivery_id: str,
        attempt: WebhookDeliveryAttempt,
        secret: bytes,
    ) -> dict[str, str]:
        signature = sign_webhook(
            secret,
            body,
            delivery_id=delivery_id,
            event_id=envelope.event_id,
            local_sequence=envelope.local_sequence,
            signed_at=attempt.signed_at,
            nonce=attempt.nonce,
        )
        return {
            "Content-Type": "application/json",
            "User-Agent": "ATLAS-Webhook/1",
            "X-Atlas-Webhook-Version": WEBHOOK_ENVELOPE_SCHEMA_VERSION,
            "X-Atlas-Delivery-Id": delivery_id,
            "X-Atlas-Event-Id": envelope.event_id,
            "X-Atlas-Event-Sequence": str(envelope.local_sequence),
            "X-Atlas-Event-Schema": envelope.event_schema_version,
            "X-Atlas-Signed-At": str(int(attempt.signed_at.timestamp())),
            "X-Atlas-Nonce": attempt.nonce,
            "X-Atlas-Signature": signature,
        }

    def _backoff(self, attempt_number: int) -> float:
        exponent = min(max(0, attempt_number - 1), 30)
        return min(self._policy.max_backoff_seconds, self._policy.base_backoff_seconds * (2**exponent))

    async def _record_audit(self, event: Mapping[str, object]) -> None:
        if self._audit_recorder is None:
            return
        try:
            result = self._audit_recorder(dict(event))
            if inspect.isawaitable(result):
                await result
        except Exception:
            # Audit telemetry must not convert a committed delivery into a failed one.
            return

    def _now(self, value: datetime | None) -> datetime:
        current = self._clock() if value is None else value
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("webhook clock must return an aware datetime")
        return current.astimezone(UTC)


__all__ = [
    "PinnedWebhookHttpClient",
    "ResolvedEndpoint",
    "SecretResolver",
    "WebhookDeliveryResult",
    "WebhookDispatchError",
    "WebhookDispatchReport",
    "WebhookDispatcher",
    "WebhookEndpointPolicy",
    "WebhookEndpointPolicyError",
    "WebhookAuditRecorder",
    "WebhookHttpClient",
    "WebhookPolicy",
    "WebhookResponse",
]
