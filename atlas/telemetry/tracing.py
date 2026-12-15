"""Optional, bounded tracing contracts for ATLAS.

Tracing is a diagnostic projection.  The default adapter is disabled and
returns no-op spans; enabling it adds only bounded redacted records and never
changes persistence, lifecycle, or result semantics.  No OpenTelemetry SDK is
required at the core boundary, so deployments may bridge these records to an
approved exporter without making that exporter mandatory.
"""

from __future__ import annotations

import inspect
import json
import re
import threading
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from io import TextIOBase
from typing import Any, Callable, Protocol

from atlas.models.contracts import aware_utc, bounded_text, document_digest, verify_record_digest
from atlas.telemetry.logging import TelemetryContext
from atlas.telemetry.redaction import Redactor


TRACE_SCHEMA_VERSION = "1.0"
_TRACE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SPAN_ID_RE = re.compile(r"^[0-9a-f]{16}$")
_NAME_RE = re.compile(r"^[a-z][a-z0-9._:-]{0,127}$")


class SpanKind(str, Enum):
    INTERNAL = "internal"
    SERVER = "server"
    CLIENT = "client"
    PRODUCER = "producer"
    CONSUMER = "consumer"


class SpanStatus(str, Enum):
    OK = "ok"
    ERROR = "error"
    CANCELLED = "cancelled"
    UNSET = "unset"


def _trace_id(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=32).lower()
    if _TRACE_ID_RE.fullmatch(normalized) is None or normalized == "0" * 32:
        raise ValueError(f"{field_name} must be a non-zero 32-character lowercase hex ID")
    return normalized


def _span_id(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=16).lower()
    if _SPAN_ID_RE.fullmatch(normalized) is None or normalized == "0" * 16:
        raise ValueError(f"{field_name} must be a non-zero 16-character lowercase hex ID")
    return normalized


def _new_trace_id() -> str:
    return uuid.uuid4().hex


@dataclass(frozen=True)
class TraceContext:
    """Immutable W3C-compatible trace identity with explicit header transport."""

    trace_id: str
    span_id: str
    parent_span_id: str | None = None
    correlation_id: str | None = None
    sampled: bool = False
    schema_version: str = TRACE_SCHEMA_VERSION

    @classmethod
    def create(cls, *, sampled: bool = False, correlation_id: str | None = None) -> "TraceContext":
        return cls(trace_id=_new_trace_id(), span_id=uuid.uuid4().hex[:16], correlation_id=correlation_id, sampled=sampled)

    def __post_init__(self) -> None:
        object.__setattr__(self, "trace_id", _trace_id(self.trace_id, field_name="trace_id"))
        object.__setattr__(self, "span_id", _span_id(self.span_id, field_name="span_id"))
        if self.parent_span_id is not None:
            object.__setattr__(self, "parent_span_id", _span_id(self.parent_span_id, field_name="parent_span_id"))
        if self.correlation_id is not None:
            object.__setattr__(self, "correlation_id", bounded_text(self.correlation_id, field_name="correlation_id", maximum=256))
        if not isinstance(self.sampled, bool):
            raise TypeError("trace sampled flag must be boolean")
        if self.schema_version != TRACE_SCHEMA_VERSION:
            raise ValueError(f"unsupported trace context schema {self.schema_version!r}")

    def child(self, *, sampled: bool | None = None) -> "TraceContext":
        return TraceContext(
            trace_id=self.trace_id,
            span_id=uuid.uuid4().hex[:16],
            parent_span_id=self.span_id,
            correlation_id=self.correlation_id,
            sampled=self.sampled if sampled is None else sampled,
        )

    def to_headers(self) -> dict[str, str]:
        flags = "01" if self.sampled else "00"
        result = {
            "traceparent": f"00-{self.trace_id}-{self.span_id}-{flags}",
            "atlas_trace_schema_version": self.schema_version,
            "atlas_trace_id": self.trace_id,
            "atlas_trace_span_id": self.span_id,
            "atlas_trace_sampled": "1" if self.sampled else "0",
        }
        if self.parent_span_id is not None:
            result["atlas_trace_parent_span_id"] = self.parent_span_id
        if self.correlation_id is not None:
            result["atlas_trace_correlation_id"] = self.correlation_id
        return result

    @classmethod
    def from_headers(cls, headers: Mapping[str, object]) -> "TraceContext":
        if not isinstance(headers, Mapping):
            raise TypeError("trace headers must be a mapping")
        traceparent = headers.get("traceparent")
        if traceparent is not None:
            if not isinstance(traceparent, str):
                raise ValueError("traceparent must be text")
            parts = traceparent.split("-")
            if len(parts) != 4 or parts[0] != "00" or not re.fullmatch(r"[0-9a-f]{2}", parts[3]) or int(parts[3], 16) & 0xFE:
                raise ValueError("malformed traceparent")
            try:
                return cls(
                    trace_id=parts[1],
                    span_id=parts[2],
                    parent_span_id=headers.get("atlas_trace_parent_span_id"),
                    correlation_id=headers.get("atlas_trace_correlation_id"),
                    sampled=parts[3] == "01",
                    schema_version=str(headers.get("atlas_trace_schema_version", TRACE_SCHEMA_VERSION)),
                )
            except (TypeError, ValueError) as exc:
                raise ValueError("malformed traceparent") from exc
        trace_id = headers.get("atlas_trace_id")
        span_id = headers.get("atlas_trace_span_id")
        if trace_id is None or span_id is None:
            raise ValueError("trace headers require traceparent or explicit trace IDs")
        sampled_value = headers.get("atlas_trace_sampled", "0")
        if sampled_value not in {"0", "1"}:
            raise ValueError("trace sampled header must be 0 or 1")
        parent = headers.get("atlas_trace_parent_span_id")
        return cls(
            trace_id=trace_id,
            span_id=span_id,
            parent_span_id=parent,
            correlation_id=headers.get("atlas_trace_correlation_id"),
            sampled=sampled_value == "1",
            schema_version=str(headers.get("atlas_trace_schema_version", TRACE_SCHEMA_VERSION)),
        )

    @classmethod
    def from_telemetry_context(cls, context: TelemetryContext, *, sampled: bool = False) -> "TraceContext":
        if not isinstance(context, TelemetryContext):
            raise TypeError("telemetry context must be a TelemetryContext")
        return cls(trace_id=_new_trace_id(), span_id=uuid.uuid4().hex[:16], correlation_id=context.correlation_id, sampled=sampled)


@dataclass(frozen=True)
class SpanRecord:
    """Redacted completed span record with digest-bound serialization."""

    trace_id: str
    span_id: str
    parent_span_id: str | None
    name: str
    kind: SpanKind | str
    status: SpanStatus | str
    started_at: datetime
    ended_at: datetime
    correlation_id: str | None = None
    attributes: Mapping[str, Any] = field(default_factory=dict)
    status_message: str | None = None
    schema_version: str = TRACE_SCHEMA_VERSION
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "trace_id", _trace_id(self.trace_id, field_name="trace_id"))
        object.__setattr__(self, "span_id", _span_id(self.span_id, field_name="span_id"))
        if self.parent_span_id is not None:
            object.__setattr__(self, "parent_span_id", _span_id(self.parent_span_id, field_name="parent_span_id"))
        if self.correlation_id is not None:
            object.__setattr__(self, "correlation_id", bounded_text(self.correlation_id, field_name="correlation_id", maximum=256))
        name = bounded_text(self.name, field_name="span name", maximum=128).lower()
        if _NAME_RE.fullmatch(name) is None:
            raise ValueError("span name must be a lowercase telemetry token")
        object.__setattr__(self, "name", name)
        kind = getattr(self.kind, "value", self.kind)
        if kind not in {item.value for item in SpanKind}:
            raise ValueError("unsupported span kind")
        object.__setattr__(self, "kind", str(kind))
        status = getattr(self.status, "value", self.status)
        if status not in {item.value for item in SpanStatus}:
            raise ValueError("unsupported span status")
        object.__setattr__(self, "status", str(status))
        object.__setattr__(self, "started_at", aware_utc(self.started_at, field_name="span start"))
        object.__setattr__(self, "ended_at", aware_utc(self.ended_at, field_name="span end"))
        if self.ended_at < self.started_at:
            raise ValueError("span end cannot precede start")
        redactor = Redactor()
        object.__setattr__(self, "attributes", redactor.redact_attributes(self.attributes))
        if self.status_message is not None:
            object.__setattr__(self, "status_message", redactor.redact_text(self.status_message, field_name="span status message", maximum=512))
        if self.schema_version != TRACE_SCHEMA_VERSION:
            raise ValueError(f"unsupported span schema {self.schema_version!r}")
        object.__setattr__(self, "record_digest", document_digest(self._unsigned_dict()))

    @property
    def duration_seconds(self) -> float:
        return max(0.0, (self.ended_at - self.started_at).total_seconds())

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "correlation_id": self.correlation_id,
            "name": self.name,
            "kind": self.kind,
            "status": self.status,
            "started_at": self.started_at.isoformat(),
            "ended_at": self.ended_at.isoformat(),
            "duration_seconds": self.duration_seconds,
            "attributes": dict(self.attributes),
            "status_message": self.status_message,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "SpanRecord":
        if not isinstance(payload, Mapping):
            raise ValueError("span record must be an object")
        verify_record_digest(payload)
        allowed = {
            "schema_version", "trace_id", "span_id", "parent_span_id", "correlation_id", "name", "kind", "status",
            "started_at", "ended_at", "duration_seconds", "attributes", "status_message", "record_digest",
        }
        if set(payload) - allowed:
            raise ValueError("unknown span record fields")
        result = cls(
            trace_id=payload["trace_id"],
            span_id=payload["span_id"],
            parent_span_id=payload.get("parent_span_id"),
            correlation_id=payload.get("correlation_id"),
            name=payload["name"],
            kind=payload["kind"],
            status=payload["status"],
            started_at=datetime.fromisoformat(payload["started_at"]),
            ended_at=datetime.fromisoformat(payload["ended_at"]),
            attributes=payload.get("attributes", {}),
            status_message=payload.get("status_message"),
            schema_version=payload.get("schema_version", TRACE_SCHEMA_VERSION),
        )
        if result.record_digest != payload["record_digest"]:
            raise ValueError("span record digest does not match content")
        return result


@dataclass(frozen=True)
class TraceEmitReport:
    record: SpanRecord
    sink_failures: tuple[str, ...] = ()


class TraceSink(Protocol):
    def emit(self, record: SpanRecord) -> None:
        """Accept one completed redacted span."""


class MemoryTraceSink:
    def __init__(self, *, max_records: int = 4096) -> None:
        if isinstance(max_records, bool) or not isinstance(max_records, int) or max_records < 1:
            raise ValueError("max_records must be positive")
        self._max_records = max_records
        self._records: list[SpanRecord] = []
        self._lock = threading.Lock()

    def emit(self, record: SpanRecord) -> None:
        with self._lock:
            self._records.append(record)
            if len(self._records) > self._max_records:
                del self._records[: len(self._records) - self._max_records]

    @property
    def records(self) -> tuple[SpanRecord, ...]:
        with self._lock:
            return tuple(self._records)


class JsonLinesTraceSink:
    def __init__(self, stream: TextIOBase) -> None:
        if not hasattr(stream, "write"):
            raise TypeError("trace stream must provide write")
        self._stream = stream

    def emit(self, record: SpanRecord) -> None:
        self._stream.write(json.dumps(record.to_dict(), sort_keys=True, separators=(",", ":")) + "\n")
        flush = getattr(self._stream, "flush", None)
        if flush is not None:
            flush()


class SpanHandle:
    """Context-manager span that is safe to use in no-op mode."""

    def __init__(self, adapter: "TraceAdapter", record_start: tuple[TraceContext, datetime, str, SpanKind, Mapping[str, Any]] | None) -> None:
        self._adapter = adapter
        self._record_start = record_start
        self._finished: TraceEmitReport | None = None

    @property
    def context(self) -> TraceContext | None:
        return None if self._record_start is None else self._record_start[0]

    @property
    def finished(self) -> bool:
        return self._record_start is None or self._finished is not None

    def finish(
        self,
        *,
        status: SpanStatus | str = SpanStatus.OK,
        attributes: Mapping[str, Any] | None = None,
        status_message: str | None = None,
    ) -> TraceEmitReport | None:
        if self._record_start is None:
            return None
        if self._finished is not None:
            return self._finished
        context, started_at, name, kind, initial_attributes = self._record_start
        ended_at = self._adapter._now()
        if ended_at < started_at:
            self._adapter._record_clock_skew()
            ended_at = started_at
        record = SpanRecord(
            trace_id=context.trace_id,
            span_id=context.span_id,
            parent_span_id=context.parent_span_id,
            correlation_id=context.correlation_id,
            name=name,
            kind=kind,
            status=status,
            started_at=started_at,
            ended_at=ended_at,
            attributes={**dict(initial_attributes), **dict(attributes or {})},
            status_message=status_message,
        )
        self._finished = self._adapter._deliver(record)
        return self._finished

    def __enter__(self) -> "SpanHandle":
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        if exc_type is None:
            self.finish()
        elif exc_type.__name__ == "CancelledError":
            self.finish(status=SpanStatus.CANCELLED)
        else:
            self.finish(status=SpanStatus.ERROR, status_message=type(exc_value).__name__ if exc_value else "span failed")

    async def __aenter__(self) -> "SpanHandle":
        return self

    async def __aexit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.__exit__(exc_type, exc_value, traceback)


class TraceAdapter:
    """Optional trace adapter with explicit context and isolated sinks."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        sinks: Iterable[TraceSink] = (),
        default_context: TraceContext | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not isinstance(enabled, bool):
            raise TypeError("trace enabled flag must be boolean")
        self._enabled = enabled
        self._sinks = tuple(sinks)
        self._default_context = default_context or TraceContext.create()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()
        self._sink_failure_count = 0
        self._clock_skew_count = 0

    @classmethod
    def no_op(cls) -> "TraceAdapter":
        return cls(enabled=False)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def sinks(self) -> tuple[TraceSink, ...]:
        return self._sinks

    @property
    def sink_failure_count(self) -> int:
        with self._lock:
            return self._sink_failure_count

    @property
    def clock_skew_count(self) -> int:
        with self._lock:
            return self._clock_skew_count

    def with_context(self, context: TraceContext) -> "TraceAdapter":
        if not isinstance(context, TraceContext):
            raise TypeError("trace context must be a TraceContext")
        return TraceAdapter(enabled=self._enabled, sinks=self._sinks, default_context=context, clock=self._clock)

    for_context = with_context

    def _now(self) -> datetime:
        return aware_utc(self._clock(), field_name="trace clock")

    def _record_clock_skew(self) -> None:
        with self._lock:
            self._clock_skew_count += 1

    def start_span(
        self,
        name: str,
        *,
        kind: SpanKind | str = SpanKind.INTERNAL,
        context: TraceContext | None = None,
        telemetry_context: TelemetryContext | None = None,
        attributes: Mapping[str, Any] | None = None,
    ) -> SpanHandle:
        if not self._enabled:
            return SpanHandle(self, None)
        try:
            normalized_name = bounded_text(name, field_name="span name", maximum=128).lower()
            if _NAME_RE.fullmatch(normalized_name) is None:
                raise ValueError("span name must be a lowercase telemetry token")
            normalized_kind = SpanKind(getattr(kind, "value", kind))
            if context is not None and telemetry_context is not None:
                raise ValueError("provide either trace context or telemetry context, not both")
            parent = context or (
                TraceContext.from_telemetry_context(telemetry_context) if telemetry_context is not None else self._default_context
            )
            if not isinstance(parent, TraceContext):
                raise TypeError("span context must be a TraceContext")
            child = parent.child()
            return SpanHandle(self, (child, self._now(), normalized_name, normalized_kind, dict(attributes or {})))
        except (TypeError, ValueError):
            # Optional telemetry is fail-safe at the operation boundary.  A
            # malformed untrusted trace request becomes a no-op span.
            return SpanHandle(self, None)

    def _deliver(self, record: SpanRecord) -> TraceEmitReport:
        failures: list[str] = []
        for sink in self._sinks:
            try:
                result = sink.emit(record)
                if inspect.isawaitable(result):
                    close = getattr(result, "close", None)
                    if close is not None:
                        close()
                    raise TypeError("asynchronous trace sink is not supported by this adapter")
            except Exception as exc:
                with self._lock:
                    self._sink_failure_count += 1
                failures.append(f"{type(sink).__module__}.{type(sink).__qualname__}:{type(exc).__name__}"[:256])
        return TraceEmitReport(record, tuple(failures))


__all__ = [
    "JsonLinesTraceSink",
    "MemoryTraceSink",
    "SpanHandle",
    "SpanKind",
    "SpanRecord",
    "SpanStatus",
    "TRACE_SCHEMA_VERSION",
    "TraceAdapter",
    "TraceContext",
    "TraceEmitReport",
    "TraceSink",
]
