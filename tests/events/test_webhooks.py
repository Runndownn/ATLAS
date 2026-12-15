"""Signed webhook delivery, replay, retry, and endpoint-policy tests."""

from __future__ import annotations

import socket
import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from atlas.core.job_store import JobStore
from atlas.events.webhooks import (
    ResolvedEndpoint,
    WebhookDispatcher,
    WebhookEndpointPolicy,
    WebhookEndpointPolicyError,
    WebhookPolicy,
    WebhookResponse,
)
from atlas.models.webhooks import (
    WebhookDeliveryStatus,
    WebhookReplayGuard,
    WebhookSubscription,
    WebhookSubscriptionStatus,
    delivery_id_for,
    sign_webhook,
    verify_webhook_signature,
)


NOW = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)
SECRET = b"webhook-secret-value-012345"
ROTATED_SECRET = b"webhook-rotated-secret-67890"


@dataclass
class Clock:
    value: datetime = NOW

    def __call__(self) -> datetime:
        return self.value


@dataclass
class Secrets:
    values: dict[str, tuple[bytes, ...]]

    def resolve(self, secret_ref: str) -> tuple[bytes, ...]:
        return self.values[secret_ref]


@dataclass
class FakeHttpClient:
    responses: list[WebhookResponse | Exception] = field(default_factory=list)
    delay_seconds: float = 0.0
    gate: asyncio.Event | None = None
    calls: list[dict[str, Any]] = field(default_factory=list)
    active_calls: int = 0
    max_active_calls: int = 0

    async def post(
        self,
        endpoint: ResolvedEndpoint,
        *,
        body: bytes,
        headers: dict[str, str],
        timeout_seconds: float,
        max_response_bytes: int,
    ) -> WebhookResponse:
        self.active_calls += 1
        self.max_active_calls = max(self.max_active_calls, self.active_calls)
        self.calls.append(
            {
                "endpoint": endpoint,
                "body": body,
                "headers": dict(headers),
                "timeout_seconds": timeout_seconds,
                "max_response_bytes": max_response_bytes,
            }
        )
        try:
            if self.gate is not None:
                await self.gate.wait()
            if self.delay_seconds:
                await asyncio.sleep(self.delay_seconds)
            result = self.responses.pop(0) if self.responses else WebhookResponse(204)
            if isinstance(result, Exception):
                raise result
            return result
        finally:
            self.active_calls -= 1


async def _store() -> JobStore:
    store = JobStore(":memory:")
    await store.connect()
    return store


def _subscription(*, subscription_id: str = "subscription-1", **overrides: Any) -> WebhookSubscription:
    values: dict[str, Any] = {
        "subscription_id": subscription_id,
        "endpoint_url": "http://127.0.0.1:8080/hooks",
        "secret_ref": "secret/current",
        "timeout_seconds": 2.0,
        "max_attempts": 3,
        "disable_after_failures": 2,
        "created_at": NOW,
        "updated_at": NOW,
    }
    values.update(overrides)
    return WebhookSubscription(**values)


def _dispatcher(
    store: JobStore,
    client: FakeHttpClient,
    clock: Clock,
    *,
    policy: WebhookPolicy | None = None,
    audit_events: list[dict[str, object]] | None = None,
) -> WebhookDispatcher:
    return WebhookDispatcher(
        store.state_store,
        secret_resolver=Secrets({"secret/current": (ROTATED_SECRET, SECRET)}),
        http_client=client,
        endpoint_policy=WebhookEndpointPolicy(
            allowed_schemes=("http", "https"),
            allow_loopback=True,
            allow_private=True,
        ),
        policy=policy or WebhookPolicy(base_backoff_seconds=0, max_backoff_seconds=0),
        clock=clock,
        audit_recorder=audit_events.append if audit_events is not None else None,
    )


def test_signature_is_rotation_aware_and_replay_bounded() -> None:
    body = b'{"event":"test"}'
    headers = {
        "X-Atlas-Webhook-Version": "atlas-webhooks/v1",
        "X-Atlas-Delivery-Id": "delivery-1",
        "X-Atlas-Event-Id": "event-1",
        "X-Atlas-Event-Sequence": "4",
        "X-Atlas-Signed-At": str(int(NOW.timestamp())),
        "X-Atlas-Nonce": "nonce-1",
    }
    headers["X-Atlas-Signature"] = sign_webhook(
        SECRET,
        body,
        delivery_id="delivery-1",
        event_id="event-1",
        local_sequence=4,
        signed_at=NOW,
        nonce="nonce-1",
    )
    assert verify_webhook_signature(
        (ROTATED_SECRET, SECRET),
        body,
        headers,
        delivery_id="delivery-1",
        event_id="event-1",
        local_sequence=4,
        now=NOW + timedelta(seconds=30),
    )
    assert not verify_webhook_signature(
        SECRET,
        body + b"tampered",
        headers,
        delivery_id="delivery-1",
        event_id="event-1",
        local_sequence=4,
        now=NOW,
    )
    assert not verify_webhook_signature(
        SECRET,
        body,
        headers,
        delivery_id="delivery-1",
        event_id="event-1",
        local_sequence=4,
        now=NOW + timedelta(seconds=301),
    )
    guard = WebhookReplayGuard(replay_window_seconds=300)
    assert guard.observe("delivery-1", "nonce-1", now=NOW)
    assert not guard.observe("delivery-1", "nonce-1", now=NOW + timedelta(seconds=1))
    assert guard.observe("delivery-1", "nonce-2", now=NOW + timedelta(seconds=1))


def test_persisted_webhook_schema_is_valid_and_has_no_response_body_field() -> None:
    schema_path = Path(__file__).parents[2] / "atlas" / "schema" / "webhook-v1.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(_subscription().to_dict())
    assert "response_body" not in json.dumps(schema, sort_keys=True)


@pytest.mark.asyncio
async def test_signed_delivery_is_durable_and_duplicate_safe() -> None:
    store = await _store()
    client = FakeHttpClient()
    clock = Clock()
    dispatcher = _dispatcher(store, client, clock)
    try:
        await dispatcher.register(_subscription())
        await store.store_event("job-webhook", "atlas.lifecycle.succeeded", {"value": 1}, "atlas.lifecycle")
        record = (await store.state_store.durable_events.list_outbox())[0]
        claimed = None
        async with store.state_store.transaction() as transaction:
            claimed_rows = await store.state_store.durable_events.claim_outbox(
                destinations=("atlas.lifecycle",),
                owner="webhook-test",
                now=NOW,
                lease_seconds=30,
                limit=1,
                transaction=transaction,
            )
            claimed = claimed_rows[0]
        report = await dispatcher.dispatch_event(claimed, now=NOW)
        assert report.delivered == 1
        assert len(client.calls) == 1
        call = client.calls[0]
        assert verify_webhook_signature(
            (ROTATED_SECRET, SECRET),
            call["body"],
            call["headers"],
            delivery_id=call["headers"]["X-Atlas-Delivery-Id"],
            event_id=call["headers"]["X-Atlas-Event-Id"],
            local_sequence=1,
            now=NOW,
        )
        delivery = await store.state_store.webhooks.get_delivery(call["headers"]["X-Atlas-Delivery-Id"])
        assert delivery is not None and delivery.status == WebhookDeliveryStatus.DELIVERED.value
        attempts = await store.state_store.webhooks.list_attempts(delivery.delivery_id)
        assert len(attempts) == 1 and attempts[0].response_status == 204
        duplicate = await dispatcher.dispatch_event(claimed, now=NOW)
        assert duplicate.duplicate == 1
        assert len(client.calls) == 1
        assert len(await store.state_store.durable_events.list()) == 1
        assert record["event_id"] == claimed.event_id
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_receiver_outage_retries_same_delivery_then_succeeds() -> None:
    store = await _store()
    client = FakeHttpClient(responses=[WebhookResponse(503), WebhookResponse(204)])
    clock = Clock()
    dispatcher = _dispatcher(store, client, clock)
    try:
        await dispatcher.register(_subscription())
        await store.store_event("job-webhook-retry", "atlas.lifecycle.running", {"value": 1}, "atlas.lifecycle")
        async with store.state_store.transaction() as transaction:
            claimed = (
                await store.state_store.durable_events.claim_outbox(
                    destinations=("atlas.lifecycle",), owner="webhook-test", now=NOW,
                    lease_seconds=30, limit=1, transaction=transaction,
                )
            )[0]
        first = await dispatcher.dispatch_event(claimed, now=NOW)
        assert first.results[0].status == WebhookDeliveryStatus.UNKNOWN.value
        second = await dispatcher.dispatch_event(claimed, now=NOW)
        assert second.results[0].status == WebhookDeliveryStatus.DELIVERED.value
        assert second.results[0].attempt_number == 2
        delivery = await store.state_store.webhooks.get_delivery(first.results[0].delivery_id)
        assert delivery is not None
        assert [item.status for item in await store.state_store.webhooks.list_attempts(delivery.delivery_id)] == ["unknown", "delivered"]
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_repeated_permanent_failure_disables_subscription_without_erasing_evidence() -> None:
    store = await _store()
    client = FakeHttpClient(responses=[WebhookResponse(400), WebhookResponse(400), WebhookResponse(204)])
    clock = Clock()
    audit_events: list[dict[str, object]] = []
    dispatcher = _dispatcher(store, client, clock, audit_events=audit_events)
    try:
        await dispatcher.register(_subscription(disable_after_failures=2))
        for value in (1, 2):
            await store.store_event(f"job-webhook-disable-{value}", "atlas.lifecycle.failed", {"value": value}, "atlas.lifecycle")
        rows = await store.state_store.durable_events.list_outbox()
        for row in rows:
            async with store.state_store.transaction() as transaction:
                claimed = (
                    await store.state_store.durable_events.claim_outbox(
                        destinations=("atlas.lifecycle",), owner="webhook-test", now=NOW,
                        lease_seconds=30, limit=1, transaction=transaction,
                    )
                )[0]
            await dispatcher.dispatch_event(claimed, now=NOW)
        subscription = await store.state_store.webhooks.get_subscription("subscription-1")
        assert subscription is not None and subscription.status == WebhookSubscriptionStatus.DISABLED.value
        for row in rows:
            attempts = await store.state_store.webhooks.list_attempts(
                delivery_id_for("subscription-1", row["event_id"])
            )
            assert len(attempts) == 1
        retried = await dispatcher.retry_delivery(
            delivery_id_for("subscription-1", rows[0]["event_id"]),
            now=NOW + timedelta(seconds=1),
        )
        assert retried is not None and retried.status == WebhookDeliveryStatus.RETRY.value
        reenabled = await dispatcher.reenable("subscription-1", now=NOW + timedelta(seconds=1))
        assert reenabled.status == WebhookSubscriptionStatus.ACTIVE.value
        assert reenabled.consecutive_failures == 0
        await store.store_event("job-webhook-reenabled", "atlas.lifecycle.failed", {"value": 3}, "atlas.lifecycle")
        async with store.state_store.transaction() as transaction:
            claimed = (
                await store.state_store.durable_events.claim_outbox(
                    destinations=("atlas.lifecycle",), owner="webhook-test", now=NOW,
                    lease_seconds=30, limit=1, transaction=transaction,
                )
            )[0]
        result = await dispatcher.dispatch_event(claimed, now=NOW + timedelta(seconds=1))
        assert result.results[0].status == WebhookDeliveryStatus.DELIVERED.value
        assert len(client.calls) == 3
        assert any(event["event_type"] == "webhook.subscription.reenabled" for event in audit_events)
        assert all("secret" not in event and "body" not in event for event in audit_events)
    finally:
        await store.close()


def test_endpoint_policy_blocks_scheme_and_dns_rebinding(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(WebhookEndpointPolicyError, match="scheme_not_allowed"):
        WebhookEndpointPolicy().resolve("http://127.0.0.1:8080/hooks")

    def private_resolution(*args: Any, **kwargs: Any) -> list[tuple[Any, Any, Any, Any, tuple[str, int]]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", private_resolution)
    with pytest.raises(WebhookEndpointPolicyError, match="loopback_blocked"):
        WebhookEndpointPolicy().resolve("https://public.example/hooks")


@pytest.mark.asyncio
async def test_timeout_partial_response_and_dns_admission_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    store = await _store()
    client = FakeHttpClient(responses=[TimeoutError(), WebhookResponse(503, "text/plain", 17)])
    clock = Clock()
    audit_events: list[dict[str, object]] = []
    dispatcher = _dispatcher(store, client, clock, audit_events=audit_events)
    try:
        await dispatcher.register(_subscription())
        await store.store_event("job-webhook-timeout", "atlas.lifecycle.running", {"value": 1}, "atlas.lifecycle")
        async with store.state_store.transaction() as transaction:
            claimed = (
                await store.state_store.durable_events.claim_outbox(
                    destinations=("atlas.lifecycle",), owner="webhook-test", now=NOW,
                    lease_seconds=30, limit=1, transaction=transaction,
                )
            )[0]
        first = await dispatcher.dispatch_event(claimed, now=NOW)
        second = await dispatcher.dispatch_event(claimed, now=NOW)
        assert first.results[0].status == WebhookDeliveryStatus.UNKNOWN.value
        assert second.results[0].status == WebhookDeliveryStatus.UNKNOWN.value
        attempts = await store.state_store.webhooks.list_attempts(first.results[0].delivery_id)
        assert [attempt.response_length for attempt in attempts] == [None, 17]
        assert all("body" not in event and "secret" not in event for event in audit_events)

        monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))])
        resolved = await WebhookEndpointPolicy(
            allowed_schemes=("https",), allow_loopback=True, allow_private=True, dns_timeout_seconds=0.1
        ).resolve_async("https://public.example/hooks")
        assert resolved.addresses == ("127.0.0.1",)
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_concurrency_policy_applies_backpressure_without_changing_delivery_identity() -> None:
    store = await _store()
    client = FakeHttpClient(delay_seconds=0.01)
    clock = Clock()
    dispatcher = _dispatcher(store, client, clock, policy=WebhookPolicy(concurrency=2, base_backoff_seconds=0, max_backoff_seconds=0))
    try:
        for index in range(4):
            await dispatcher.register(_subscription(subscription_id=f"subscription-{index}"))
        await store.store_event("job-webhook-concurrency", "atlas.lifecycle.running", {"value": 1}, "atlas.lifecycle")
        async with store.state_store.transaction() as transaction:
            claimed = (
                await store.state_store.durable_events.claim_outbox(
                    destinations=("atlas.lifecycle",), owner="webhook-test", now=NOW,
                    lease_seconds=30, limit=1, transaction=transaction,
                )
            )[0]
        report = await dispatcher.dispatch_event(claimed, now=NOW)
        assert report.delivered == 4
        assert client.max_active_calls == 2
        assert len({result.delivery_id for result in report.results}) == 4
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_expired_attempt_lease_is_settled_before_retry() -> None:
    store = await _store()
    gate = asyncio.Event()
    client = FakeHttpClient(gate=gate)
    clock = Clock()
    dispatcher = _dispatcher(store, client, clock)
    try:
        await dispatcher.register(_subscription())
        await store.store_event("job-webhook-lease", "atlas.lifecycle.running", {"value": 1}, "atlas.lifecycle")
        async with store.state_store.transaction() as transaction:
            claimed = (
                await store.state_store.durable_events.claim_outbox(
                    destinations=("atlas.lifecycle",), owner="webhook-test", now=NOW,
                    lease_seconds=30, limit=1, transaction=transaction,
                )
            )[0]
        task = asyncio.create_task(dispatcher.dispatch_event(claimed, now=NOW))
        while not client.calls:
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        client.gate = None
        client.responses.append(WebhookResponse(204))
        retry = await dispatcher.dispatch_event(claimed, now=NOW + timedelta(seconds=121))
        assert retry.results[0].status == WebhookDeliveryStatus.DELIVERED.value
        attempts = await store.state_store.webhooks.list_attempts(retry.results[0].delivery_id)
        assert [attempt.status for attempt in attempts] == ["unknown", "delivered"]
        assert attempts[0].error_code == "attempt_lease_expired"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_redirect_response_is_not_followed() -> None:
    store = await _store()
    client = FakeHttpClient(responses=[WebhookResponse(302)])
    clock = Clock()
    dispatcher = _dispatcher(store, client, clock)
    try:
        await dispatcher.register(_subscription())
        await store.store_event("job-webhook-redirect", "atlas.lifecycle.running", {"value": 1}, "atlas.lifecycle")
        async with store.state_store.transaction() as transaction:
            claimed = (
                await store.state_store.durable_events.claim_outbox(
                    destinations=("atlas.lifecycle",), owner="webhook-test", now=NOW,
                    lease_seconds=30, limit=1, transaction=transaction,
                )
            )[0]
        result = await dispatcher.dispatch_event(claimed, now=NOW)
        assert result.results[0].status == WebhookDeliveryStatus.DEAD_LETTER.value
        assert len(client.calls) == 1
    finally:
        await store.close()
