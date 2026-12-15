"""Versioned, secret-reference-only webhook subscription and delivery records."""

from __future__ import annotations

import hashlib
import hmac
import re
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from threading import RLock
from urllib.parse import urlsplit

from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    document_digest,
    finite_number,
    nonnegative_integer,
    optional_bounded_text,
    positive_integer,
    sha256_digest,
    verify_record_digest,
)


WEBHOOK_SCHEMA_VERSION = "1.0"
WEBHOOK_ENVELOPE_SCHEMA_VERSION = "atlas-webhooks/v1"
MAX_WEBHOOK_BODY_BYTES = 256 * 1024
MAX_WEBHOOK_RESPONSE_BYTES = 64 * 1024
_SECRET_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$")
_EVENT_CLASSES = frozenset({"state_transition", "lifecycle", "control", "progress", "diagnostic"})
_WEBHOOK_STATUSES = frozenset({"active", "disabled"})
_DELIVERY_STATUSES = frozenset({"pending", "in_flight", "delivered", "retry", "dead_letter", "unknown", "disabled"})
_ATTEMPT_STATUSES = frozenset({"in_flight", "delivered", "retry", "dead_letter", "unknown", "disabled"})


class WebhookIntegrityError(ValueError):
    """A malformed, conflicting, or unverifiable webhook record."""


class WebhookSubscriptionStatus(str, Enum):
    ACTIVE = "active"
    DISABLED = "disabled"


class WebhookDeliveryStatus(str, Enum):
    PENDING = "pending"
    IN_FLIGHT = "in_flight"
    DELIVERED = "delivered"
    RETRY = "retry"
    DEAD_LETTER = "dead_letter"
    UNKNOWN = "unknown"
    DISABLED = "disabled"


class WebhookAttemptStatus(str, Enum):
    IN_FLIGHT = "in_flight"
    DELIVERED = "delivered"
    RETRY = "retry"
    DEAD_LETTER = "dead_letter"
    UNKNOWN = "unknown"
    DISABLED = "disabled"


def _digest(value: object, *, field_name: str) -> str:
    try:
        return sha256_digest(value, field_name=field_name)
    except ValueError as exc:
        raise WebhookIntegrityError(str(exc)) from exc


def _timestamp(value: object, *, field_name: str) -> datetime:
    try:
        return aware_utc(value, field_name=field_name)
    except ValueError as exc:
        raise WebhookIntegrityError(str(exc)) from exc


def _status(value: object, allowed: frozenset[str], *, field_name: str) -> str:
    normalized = getattr(value, "value", value)
    if normalized not in allowed:
        raise WebhookIntegrityError(f"unsupported {field_name} {normalized!r}")
    return str(normalized)


def _endpoint(value: object) -> str:
    normalized = bounded_text(value, field_name="endpoint_url", maximum=2048)
    if any(character in normalized for character in "\r\n\x00"):
        raise WebhookIntegrityError("endpoint_url contains a control character")
    try:
        parsed = urlsplit(normalized)
        port = parsed.port
    except ValueError as exc:
        raise WebhookIntegrityError("endpoint_url has an invalid port") from exc
    if parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise WebhookIntegrityError("endpoint_url must be an HTTP(S) URL without credentials")
    if parsed.fragment or port is not None and not 1 <= port <= 65_535:
        raise WebhookIntegrityError("endpoint_url contains unsupported URL components")
    return normalized


def _secret_ref(value: object) -> str:
    normalized = bounded_text(value, field_name="secret_ref", maximum=256)
    if _SECRET_REF_RE.fullmatch(normalized) is None:
        raise WebhookIntegrityError("secret_ref is not a valid reference")
    return normalized


def _event_classes(value: Sequence[str] | None) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes)) or len(value) > len(_EVENT_CLASSES):
        raise WebhookIntegrityError("event_classes is outside its bound")
    allowed = _EVENT_CLASSES
    normalized = tuple(sorted({str(item) for item in value}))
    if any(item not in allowed for item in normalized):
        raise WebhookIntegrityError("event_classes contains an unsupported event class")
    return normalized


def delivery_id_for(subscription_id: str, event_id: str) -> str:
    """Return the stable idempotency identity for one subscription/event pair."""

    return hashlib.sha256(f"atlas-webhook/v1\n{subscription_id}\n{event_id}".encode("utf-8")).hexdigest()


def _unsigned_record(record: object) -> dict[str, object]:
    values = dict(record.__dict__)
    values.pop("record_digest", None)
    for key, value in list(values.items()):
        if isinstance(value, Enum):
            values[key] = value.value
        elif isinstance(value, datetime):
            values[key] = value.isoformat()
        elif isinstance(value, tuple):
            values[key] = list(value)
    return values


@dataclass(frozen=True)
class WebhookSubscription:
    """Durable endpoint policy and secret reference; never the secret value."""

    subscription_id: str
    endpoint_url: str
    secret_ref: str
    event_classes: tuple[str, ...] = ()
    status: WebhookSubscriptionStatus | str = WebhookSubscriptionStatus.ACTIVE
    timeout_seconds: float = 10.0
    max_attempts: int = 5
    max_response_bytes: int = MAX_WEBHOOK_RESPONSE_BYTES
    disable_after_failures: int = 5
    consecutive_failures: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    disabled_at: datetime | None = None
    schema_version: str = WEBHOOK_SCHEMA_VERSION
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "subscription_id", bounded_text(self.subscription_id, field_name="subscription_id", maximum=256))
        object.__setattr__(self, "endpoint_url", _endpoint(self.endpoint_url))
        object.__setattr__(self, "secret_ref", _secret_ref(self.secret_ref))
        object.__setattr__(self, "event_classes", _event_classes(self.event_classes))
        normalized_status = _status(self.status, _WEBHOOK_STATUSES, field_name="subscription status")
        object.__setattr__(self, "status", normalized_status)
        try:
            object.__setattr__(self, "timeout_seconds", finite_number(self.timeout_seconds, field_name="timeout_seconds", minimum=0.1))
            if self.timeout_seconds > 120.0:
                raise ValueError("timeout_seconds exceeds the maximum")
            object.__setattr__(self, "max_attempts", positive_integer(self.max_attempts, field_name="max_attempts"))
            if self.max_attempts > 20:
                raise ValueError("max_attempts exceeds the maximum")
            object.__setattr__(self, "max_response_bytes", positive_integer(self.max_response_bytes, field_name="max_response_bytes"))
            if self.max_response_bytes > MAX_WEBHOOK_RESPONSE_BYTES:
                raise ValueError("max_response_bytes exceeds the maximum")
            object.__setattr__(self, "disable_after_failures", positive_integer(self.disable_after_failures, field_name="disable_after_failures"))
            if self.disable_after_failures > 100:
                raise ValueError("disable_after_failures exceeds the maximum")
            object.__setattr__(self, "consecutive_failures", nonnegative_integer(self.consecutive_failures, field_name="consecutive_failures"))
        except ValueError as exc:
            raise WebhookIntegrityError(str(exc)) from exc
        object.__setattr__(self, "created_at", _timestamp(self.created_at, field_name="created_at"))
        object.__setattr__(self, "updated_at", _timestamp(self.updated_at, field_name="updated_at"))
        object.__setattr__(self, "disabled_at", None if self.disabled_at is None else _timestamp(self.disabled_at, field_name="disabled_at"))
        if self.updated_at < self.created_at:
            raise WebhookIntegrityError("updated_at cannot precede created_at")
        if normalized_status == WebhookSubscriptionStatus.DISABLED.value and self.disabled_at is None:
            raise WebhookIntegrityError("disabled subscriptions require disabled_at")
        if normalized_status == WebhookSubscriptionStatus.ACTIVE and self.disabled_at is not None:
            raise WebhookIntegrityError("active subscriptions cannot carry disabled_at")
        if self.schema_version != WEBHOOK_SCHEMA_VERSION:
            raise WebhookIntegrityError(f"unsupported webhook schema {self.schema_version!r}")
        object.__setattr__(self, "record_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, object]:
        return _unsigned_record(self)

    def to_dict(self) -> dict[str, object]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> "WebhookSubscription":
        try:
            verify_record_digest(payload)
            result = cls(
                subscription_id=payload["subscription_id"],
                endpoint_url=payload["endpoint_url"],
                secret_ref=payload["secret_ref"],
                event_classes=tuple(payload.get("event_classes", ())),
                status=payload.get("status", WebhookSubscriptionStatus.ACTIVE.value),
                timeout_seconds=payload.get("timeout_seconds", 10.0),
                max_attempts=payload.get("max_attempts", 5),
                max_response_bytes=payload.get("max_response_bytes", MAX_WEBHOOK_RESPONSE_BYTES),
                disable_after_failures=payload.get("disable_after_failures", 5),
                consecutive_failures=payload.get("consecutive_failures", 0),
                created_at=datetime.fromisoformat(str(payload["created_at"])),
                updated_at=datetime.fromisoformat(str(payload["updated_at"])),
                disabled_at=datetime.fromisoformat(str(payload["disabled_at"])) if payload.get("disabled_at") else None,
                schema_version=payload.get("schema_version", WEBHOOK_SCHEMA_VERSION),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise WebhookIntegrityError("webhook subscription is malformed") from exc
        if result.record_digest != payload.get("record_digest"):
            raise WebhookIntegrityError("webhook subscription digest does not match")
        return result


@dataclass(frozen=True)
class WebhookDelivery:
    """One logical subscription/event delivery with no response body storage."""

    delivery_id: str
    subscription_id: str
    event_id: str
    stream_key: str
    local_sequence: int
    event_schema_version: str
    body_digest: str
    status: WebhookDeliveryStatus | str = WebhookDeliveryStatus.PENDING
    attempt_count: int = 0
    next_attempt_at: datetime | None = None
    last_response_status: int | None = None
    last_response_content_type: str | None = None
    last_response_length: int | None = None
    last_error_code: str | None = None
    last_error_reason: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    delivered_at: datetime | None = None
    dead_lettered_at: datetime | None = None
    schema_version: str = WEBHOOK_SCHEMA_VERSION
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        for field_name in ("delivery_id", "subscription_id", "event_id", "stream_key"):
            object.__setattr__(self, field_name, bounded_text(getattr(self, field_name), field_name=field_name, maximum=256))
        object.__setattr__(self, "event_schema_version", bounded_text(self.event_schema_version, field_name="event_schema_version", maximum=64))
        object.__setattr__(self, "body_digest", _digest(self.body_digest, field_name="body_digest"))
        object.__setattr__(self, "status", _status(self.status, _DELIVERY_STATUSES, field_name="delivery status"))
        try:
            object.__setattr__(self, "local_sequence", positive_integer(self.local_sequence, field_name="local_sequence"))
            object.__setattr__(self, "attempt_count", nonnegative_integer(self.attempt_count, field_name="attempt_count"))
            if self.attempt_count > 20:
                raise ValueError("attempt_count exceeds the maximum")
            if self.last_response_status is not None and not 100 <= self.last_response_status <= 599:
                raise ValueError("last_response_status is outside the HTTP range")
            if self.last_response_length is not None:
                object.__setattr__(self, "last_response_length", nonnegative_integer(self.last_response_length, field_name="last_response_length"))
                if self.last_response_length > MAX_WEBHOOK_RESPONSE_BYTES:
                    raise ValueError("last_response_length exceeds the maximum")
        except ValueError as exc:
            raise WebhookIntegrityError(str(exc)) from exc
        object.__setattr__(self, "last_response_content_type", optional_bounded_text(self.last_response_content_type, field_name="last_response_content_type", maximum=256))
        object.__setattr__(self, "last_error_code", optional_bounded_text(self.last_error_code, field_name="last_error_code", maximum=128))
        object.__setattr__(self, "last_error_reason", optional_bounded_text(self.last_error_reason, field_name="last_error_reason", maximum=512))
        object.__setattr__(self, "created_at", _timestamp(self.created_at, field_name="created_at"))
        object.__setattr__(self, "updated_at", _timestamp(self.updated_at, field_name="updated_at"))
        for field_name in ("next_attempt_at", "delivered_at", "dead_lettered_at"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _timestamp(value, field_name=field_name))
        if self.updated_at < self.created_at:
            raise WebhookIntegrityError("updated_at cannot precede created_at")
        if self.status == WebhookDeliveryStatus.DELIVERED.value and self.delivered_at is None:
            raise WebhookIntegrityError("delivered delivery requires delivered_at")
        if self.status != WebhookDeliveryStatus.DELIVERED.value and self.delivered_at is not None:
            raise WebhookIntegrityError("only delivered delivery may carry delivered_at")
        if self.status == WebhookDeliveryStatus.DEAD_LETTER.value and self.dead_lettered_at is None:
            raise WebhookIntegrityError("dead-letter delivery requires dead_lettered_at")
        if self.status != WebhookDeliveryStatus.DEAD_LETTER.value and self.dead_lettered_at is not None:
            raise WebhookIntegrityError("only dead-letter delivery may carry dead_lettered_at")
        if self.schema_version != WEBHOOK_SCHEMA_VERSION:
            raise WebhookIntegrityError(f"unsupported webhook schema {self.schema_version!r}")
        object.__setattr__(self, "record_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, object]:
        return _unsigned_record(self)

    def to_dict(self) -> dict[str, object]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}


@dataclass(frozen=True)
class WebhookDeliveryAttempt:
    """Append-only request attempt with bounded response metadata only."""

    attempt_id: str
    delivery_id: str
    subscription_id: str
    attempt_number: int
    event_id: str
    local_sequence: int
    event_schema_version: str
    body_digest: str
    signed_at: datetime
    nonce: str
    status: WebhookAttemptStatus | str = WebhookAttemptStatus.IN_FLIGHT
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    finished_at: datetime | None = None
    response_status: int | None = None
    response_content_type: str | None = None
    response_length: int | None = None
    error_code: str | None = None
    error_reason: str | None = None
    schema_version: str = WEBHOOK_SCHEMA_VERSION
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        for field_name in ("attempt_id", "delivery_id", "subscription_id", "event_id", "nonce"):
            object.__setattr__(self, field_name, bounded_text(getattr(self, field_name), field_name=field_name, maximum=256))
        object.__setattr__(self, "event_schema_version", bounded_text(self.event_schema_version, field_name="event_schema_version", maximum=64))
        object.__setattr__(self, "body_digest", _digest(self.body_digest, field_name="body_digest"))
        object.__setattr__(self, "status", _status(self.status, _ATTEMPT_STATUSES, field_name="attempt status"))
        try:
            object.__setattr__(self, "attempt_number", positive_integer(self.attempt_number, field_name="attempt_number"))
            object.__setattr__(self, "local_sequence", positive_integer(self.local_sequence, field_name="local_sequence"))
            if self.attempt_number > 20:
                raise ValueError("attempt_number exceeds the maximum")
            if self.response_status is not None and not 100 <= self.response_status <= 599:
                raise ValueError("response_status is outside the HTTP range")
            if self.response_length is not None:
                object.__setattr__(self, "response_length", nonnegative_integer(self.response_length, field_name="response_length"))
                if self.response_length > MAX_WEBHOOK_RESPONSE_BYTES:
                    raise ValueError("response_length exceeds the maximum")
        except ValueError as exc:
            raise WebhookIntegrityError(str(exc)) from exc
        object.__setattr__(self, "response_content_type", optional_bounded_text(self.response_content_type, field_name="response_content_type", maximum=256))
        object.__setattr__(self, "error_code", optional_bounded_text(self.error_code, field_name="error_code", maximum=128))
        object.__setattr__(self, "error_reason", optional_bounded_text(self.error_reason, field_name="error_reason", maximum=512))
        object.__setattr__(self, "signed_at", _timestamp(self.signed_at, field_name="signed_at"))
        object.__setattr__(self, "started_at", _timestamp(self.started_at, field_name="started_at"))
        object.__setattr__(self, "finished_at", None if self.finished_at is None else _timestamp(self.finished_at, field_name="finished_at"))
        if self.finished_at is not None and self.finished_at < self.started_at:
            raise WebhookIntegrityError("finished_at cannot precede started_at")
        if self.status == WebhookAttemptStatus.IN_FLIGHT.value and self.finished_at is not None:
            raise WebhookIntegrityError("in-flight attempts cannot be finished")
        if self.status != WebhookAttemptStatus.IN_FLIGHT.value and self.finished_at is None:
            raise WebhookIntegrityError("settled attempts require finished_at")
        if self.schema_version != WEBHOOK_SCHEMA_VERSION:
            raise WebhookIntegrityError(f"unsupported webhook schema {self.schema_version!r}")
        object.__setattr__(self, "record_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, object]:
        return _unsigned_record(self)

    def to_dict(self) -> dict[str, object]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}


def webhook_signing_input(
    body: bytes,
    *,
    delivery_id: str,
    event_id: str,
    local_sequence: int,
    signed_at: datetime,
    nonce: str,
    schema_version: str = WEBHOOK_ENVELOPE_SCHEMA_VERSION,
) -> bytes:
    """Build the exact bytes signed by senders and verified by receivers."""

    if not isinstance(body, bytes) or len(body) > MAX_WEBHOOK_BODY_BYTES:
        raise WebhookIntegrityError("webhook body is outside its byte bound")
    timestamp = str(int(_timestamp(signed_at, field_name="signed_at").timestamp()))
    normalized_schema = bounded_text(schema_version, field_name="schema_version", maximum=64)
    return b".".join(
        (
            normalized_schema.encode("utf-8"),
            bounded_text(delivery_id, field_name="delivery_id", maximum=256).encode("utf-8"),
            bounded_text(event_id, field_name="event_id", maximum=256).encode("utf-8"),
            str(positive_integer(local_sequence, field_name="local_sequence")).encode("ascii"),
            timestamp.encode("ascii"),
            bounded_text(nonce, field_name="nonce", maximum=256).encode("utf-8"),
            body,
        )
    )


def sign_webhook(
    secret: bytes,
    body: bytes,
    *,
    delivery_id: str,
    event_id: str,
    local_sequence: int,
    signed_at: datetime,
    nonce: str,
    schema_version: str = WEBHOOK_ENVELOPE_SCHEMA_VERSION,
) -> str:
    if not isinstance(secret, bytes) or len(secret) < 16:
        raise WebhookIntegrityError("webhook signing secret must be at least 16 bytes")
    timestamp = str(int(_timestamp(signed_at, field_name="signed_at").timestamp()))
    digest = hmac.new(
        secret,
        webhook_signing_input(
            body,
            delivery_id=delivery_id,
            event_id=event_id,
            local_sequence=local_sequence,
            signed_at=signed_at,
            nonce=nonce,
            schema_version=schema_version,
        ),
        hashlib.sha256,
    ).hexdigest()
    return f"t={timestamp},v1={digest}"


def verify_webhook_signature(
    secrets: bytes | Sequence[bytes],
    body: bytes,
    headers: Mapping[str, str],
    *,
    delivery_id: str,
    event_id: str,
    local_sequence: int,
    now: datetime,
    replay_window_seconds: int = 300,
    schema_version: str = WEBHOOK_ENVELOPE_SCHEMA_VERSION,
) -> bool:
    """Verify timestamped HMAC identity with constant-time comparison."""

    if isinstance(replay_window_seconds, bool) or not isinstance(replay_window_seconds, int) or not 1 <= replay_window_seconds <= 86_400:
        return False
    normalized = {str(key).casefold(): value for key, value in headers.items()}
    signature = normalized.get("x-atlas-signature")
    received_schema = normalized.get("x-atlas-webhook-version")
    received_delivery = normalized.get("x-atlas-delivery-id")
    received_event = normalized.get("x-atlas-event-id")
    received_sequence = normalized.get("x-atlas-event-sequence")
    received_timestamp = normalized.get("x-atlas-signed-at")
    nonce = normalized.get("x-atlas-nonce")
    if not all(isinstance(value, str) and value for value in (signature, received_schema, received_delivery, received_event, received_sequence, received_timestamp, nonce)):
        return False
    if received_schema != schema_version or received_delivery != delivery_id or received_event != event_id:
        return False
    try:
        if int(received_sequence) != local_sequence or not 0 <= int(received_timestamp) <= 4_102_444_800:
            return False
        current = int(_timestamp(now, field_name="now").timestamp())
        if abs(current - int(received_timestamp)) > replay_window_seconds:
            return False
        pairs: dict[str, str] = {}
        for item in signature.split(","):
            if "=" not in item:
                return False
            key, value = item.split("=", 1)
            if not key or key in pairs:
                return False
            pairs[key] = value
        supplied = pairs.get("v1")
        if set(pairs) != {"t", "v1"} or pairs.get("t") != received_timestamp or supplied is None or len(supplied) != 64:
            return False
        signed_at = datetime.fromtimestamp(int(received_timestamp), UTC)
        candidates = (secrets,) if isinstance(secrets, bytes) else tuple(secrets)
        expected = [
            hmac.new(
                secret,
                webhook_signing_input(
                    body,
                    delivery_id=delivery_id,
                    event_id=event_id,
                    local_sequence=local_sequence,
                    signed_at=signed_at,
                    nonce=nonce,
                    schema_version=schema_version,
                ),
                hashlib.sha256,
            ).hexdigest()
            for secret in candidates
            if isinstance(secret, bytes) and len(secret) >= 16
        ]
    except (TypeError, ValueError, WebhookIntegrityError):
        return False
    return any(hmac.compare_digest(supplied, candidate) for candidate in expected)


class WebhookReplayGuard:
    """Bounded receiver-side nonce replay guard.

    The guard rejects an exact delivery-attempt replay while allowing a later
    retry with a new nonce. Receivers should independently deduplicate the
    stable delivery ID when a logical event must be processed once.
    """

    def __init__(self, *, max_entries: int = 10_000, replay_window_seconds: int = 300) -> None:
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or not 1 <= max_entries <= 1_000_000:
            raise ValueError("max_entries must be between 1 and 1000000")
        if isinstance(replay_window_seconds, bool) or not isinstance(replay_window_seconds, int) or not 1 <= replay_window_seconds <= 86_400:
            raise ValueError("replay_window_seconds must be between 1 and 86400")
        self._max_entries = max_entries
        self._replay_window = timedelta(seconds=replay_window_seconds)
        self._seen: OrderedDict[str, datetime] = OrderedDict()
        self._lock = RLock()

    def observe(self, delivery_id: str, nonce: str, *, now: datetime) -> bool:
        timestamp = _timestamp(now, field_name="now")
        key = "\n".join(
            (
                bounded_text(delivery_id, field_name="delivery_id", maximum=256),
                bounded_text(nonce, field_name="nonce", maximum=256),
            )
        )
        cutoff = timestamp - self._replay_window
        with self._lock:
            for seen_key, seen_timestamp in tuple(self._seen.items()):
                if seen_timestamp < cutoff:
                    self._seen.pop(seen_key, None)
            if key in self._seen:
                self._seen.move_to_end(key)
                return False
            self._seen[key] = timestamp
            while len(self._seen) > self._max_entries:
                self._seen.popitem(last=False)
        return True


__all__ = [
    "MAX_WEBHOOK_BODY_BYTES",
    "MAX_WEBHOOK_RESPONSE_BYTES",
    "WEBHOOK_ENVELOPE_SCHEMA_VERSION",
    "WEBHOOK_SCHEMA_VERSION",
    "WebhookAttemptStatus",
    "WebhookDelivery",
    "WebhookDeliveryAttempt",
    "WebhookDeliveryStatus",
    "WebhookIntegrityError",
    "WebhookReplayGuard",
    "WebhookSubscription",
    "WebhookSubscriptionStatus",
    "delivery_id_for",
    "sign_webhook",
    "verify_webhook_signature",
    "webhook_signing_input",
]
