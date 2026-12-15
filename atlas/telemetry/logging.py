"""Versioned structured telemetry with explicit context and sink isolation.

The logger in this module is deliberately not lifecycle authority.  It builds
one redacted, bounded envelope and offers it to configured sinks.  Sink
failures are returned as diagnostic metadata and never raised through the
authoritative operation that produced the record.
"""

from __future__ import annotations

import inspect
import json
import logging as stdlib_logging
import re
import threading
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum
from io import TextIOBase
from types import MappingProxyType
from typing import Any, Protocol

from atlas.errors import AtlasError
from atlas.models.contracts import aware_utc, bounded_text, canonical_document, document_digest, verify_record_digest
from atlas.telemetry.errors import DEFAULT_ERROR_CATALOG, ErrorCatalog
from atlas.telemetry.redaction import FieldClassification, Redactor


LOG_ENVELOPE_SCHEMA_VERSION = "1.0"
_TOKEN_RE = re.compile(r"^[a-z][a-z0-9._:-]{0,127}$")


class LogSeverity(str, Enum):
    """Stable envelope severity values."""

    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


def _token(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=128).lower()
    if _TOKEN_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be a lowercase telemetry token")
    return normalized


def _optional_text(value: object, *, field_name: str, maximum: int = 256) -> str | None:
    if value is None:
        return None
    return bounded_text(value, field_name=field_name, maximum=maximum)


def _message(redactor: Redactor, value: object, *, field_name: str = "message_template") -> str:
    return redactor.redact_text(value, field_name=field_name, maximum=512)


@dataclass(frozen=True)
class TelemetryContext:
    """Explicit correlation identity propagated across execution boundaries."""

    correlation_id: str
    component: str = "atlas"
    actor: str | None = None
    causation_id: str | None = None
    job_id: str | None = None
    phase_id: str | None = None
    phase_run_id: str | None = None
    attempt_id: str | None = None
    work_id: str | None = None
    control_id: str | None = None
    event_id: str | None = None
    request_id: str | None = None
    schema_version: str = LOG_ENVELOPE_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "correlation_id", bounded_text(self.correlation_id, field_name="correlation_id"))
        object.__setattr__(self, "component", _token(self.component, field_name="component"))
        for field_name in (
            "actor",
            "causation_id",
            "job_id",
            "phase_id",
            "phase_run_id",
            "attempt_id",
            "work_id",
            "control_id",
            "event_id",
            "request_id",
        ):
            object.__setattr__(self, field_name, _optional_text(getattr(self, field_name), field_name=field_name))
        if self.schema_version != LOG_ENVELOPE_SCHEMA_VERSION:
            raise ValueError(f"unsupported telemetry context schema {self.schema_version!r}")

    def child(self, **changes: object) -> "TelemetryContext":
        """Return a new context; the current context is never mutated."""

        return replace(self, **changes)

    def to_dict(self) -> dict[str, str]:
        return {
            key: value
            for key, value in {
                "schema_version": self.schema_version,
                "correlation_id": self.correlation_id,
                "component": self.component,
                "actor": self.actor,
                "causation_id": self.causation_id,
                "job_id": self.job_id,
                "phase_id": self.phase_id,
                "phase_run_id": self.phase_run_id,
                "attempt_id": self.attempt_id,
                "work_id": self.work_id,
                "control_id": self.control_id,
                "event_id": self.event_id,
                "request_id": self.request_id,
            }.items()
            if value is not None
        }

    def to_headers(self) -> dict[str, str]:
        """Serialize only explicit identity into a subprocess/transport header."""

        return {f"atlas_telemetry_{key}": value for key, value in self.to_dict().items()}

    @classmethod
    def from_headers(cls, headers: Mapping[str, object]) -> "TelemetryContext":
        if not isinstance(headers, Mapping):
            raise TypeError("telemetry headers must be a mapping")
        prefix = "atlas_telemetry_"
        values: dict[str, object] = {}
        for key in (
            "schema_version",
            "correlation_id",
            "component",
            "actor",
            "causation_id",
            "job_id",
            "phase_id",
            "phase_run_id",
            "attempt_id",
            "work_id",
            "control_id",
            "event_id",
            "request_id",
        ):
            value = headers.get(prefix + key)
            if value is not None:
                if not isinstance(value, str):
                    raise ValueError(f"telemetry header {key} must be text")
                values[key] = value
        if "correlation_id" not in values:
            raise ValueError("telemetry headers require correlation_id")
        return cls(**values)


@dataclass(frozen=True)
class LogEnvelope:
    """Canonical redacted structured log record."""

    severity: LogSeverity | str
    code: str
    message_template: str
    component: str
    correlation_id: str
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    actor: str | None = None
    causation_id: str | None = None
    job_id: str | None = None
    phase_id: str | None = None
    phase_run_id: str | None = None
    attempt_id: str | None = None
    work_id: str | None = None
    control_id: str | None = None
    event_id: str | None = None
    request_id: str | None = None
    attributes: Mapping[str, Any] = field(default_factory=dict)
    schema_version: str = LOG_ENVELOPE_SCHEMA_VERSION
    redacted_attributes: bool = field(default=False, repr=False, compare=False)
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        severity = getattr(self.severity, "value", self.severity)
        if severity not in {item.value for item in LogSeverity}:
            raise ValueError(f"unsupported telemetry severity {severity!r}")
        object.__setattr__(self, "severity", str(severity))
        object.__setattr__(self, "code", _token(self.code, field_name="telemetry code"))
        redactor = Redactor()
        object.__setattr__(self, "message_template", _message(redactor, self.message_template))
        object.__setattr__(self, "component", _token(self.component, field_name="component"))
        object.__setattr__(self, "correlation_id", bounded_text(self.correlation_id, field_name="correlation_id"))
        object.__setattr__(self, "timestamp", aware_utc(self.timestamp, field_name="timestamp"))
        for field_name in (
            "actor",
            "causation_id",
            "job_id",
            "phase_id",
            "phase_run_id",
            "attempt_id",
            "work_id",
            "control_id",
            "event_id",
            "request_id",
        ):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, redactor.redact_text(value, field_name=field_name, maximum=256))
        if self.schema_version != LOG_ENVELOPE_SCHEMA_VERSION:
            raise ValueError(f"unsupported telemetry envelope schema {self.schema_version!r}")
        if self.redacted_attributes:
            if not isinstance(self.attributes, Mapping):
                raise TypeError("redacted telemetry attributes must be a mapping")
            attributes = dict(self.attributes)
            canonical_document({"attributes": attributes})
        else:
            attributes = redactor.redact_attributes(self.attributes)
        object.__setattr__(self, "attributes", MappingProxyType(attributes))
        object.__setattr__(self, "record_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "timestamp": self.timestamp.isoformat(),
            "severity": self.severity,
            "code": self.code,
            "message_template": self.message_template,
            "component": self.component,
            "actor": self.actor,
            "correlation_id": self.correlation_id,
            "causation_id": self.causation_id,
            "job_id": self.job_id,
            "phase_id": self.phase_id,
            "phase_run_id": self.phase_run_id,
            "attempt_id": self.attempt_id,
            "work_id": self.work_id,
            "control_id": self.control_id,
            "event_id": self.event_id,
            "request_id": self.request_id,
            "attributes": dict(self.attributes),
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "LogEnvelope":
        if not isinstance(payload, Mapping):
            raise ValueError("telemetry envelope must be an object")
        verify_record_digest(payload)
        allowed = {
            "schema_version",
            "timestamp",
            "severity",
            "code",
            "message_template",
            "component",
            "actor",
            "correlation_id",
            "causation_id",
            "job_id",
            "phase_id",
            "phase_run_id",
            "attempt_id",
            "work_id",
            "control_id",
            "event_id",
            "request_id",
            "attributes",
            "record_digest",
        }
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"unknown telemetry envelope fields: {unknown}")
        result = cls(
            severity=payload["severity"],
            code=payload["code"],
            message_template=payload["message_template"],
            component=payload["component"],
            correlation_id=payload["correlation_id"],
            timestamp=datetime.fromisoformat(payload["timestamp"]),
            actor=payload.get("actor"),
            causation_id=payload.get("causation_id"),
            job_id=payload.get("job_id"),
            phase_id=payload.get("phase_id"),
            phase_run_id=payload.get("phase_run_id"),
            attempt_id=payload.get("attempt_id"),
            work_id=payload.get("work_id"),
            control_id=payload.get("control_id"),
            event_id=payload.get("event_id"),
            request_id=payload.get("request_id"),
            attributes=payload.get("attributes", {}),
            schema_version=payload.get("schema_version", LOG_ENVELOPE_SCHEMA_VERSION),
            redacted_attributes=True,
        )
        if result.record_digest != payload["record_digest"]:
            raise ValueError("telemetry envelope record_digest does not match its content")
        return result


StructuredLogRecord = LogEnvelope
LogContext = TelemetryContext


class TelemetrySink(Protocol):
    """Synchronous or asynchronous sink contract receiving redacted envelopes."""

    def emit(self, envelope: LogEnvelope) -> None | Awaitable[None]:
        """Accept one already-redacted envelope."""


@dataclass(frozen=True)
class TelemetryEmitReport:
    """Non-authoritative delivery result for one envelope."""

    record: LogEnvelope
    sinks_attempted: int
    sinks_succeeded: int
    sink_failures: tuple[str, ...] = ()

    @property
    def delivered(self) -> bool:
        return self.sinks_attempted == self.sinks_succeeded


def _sink_label(sink: object) -> str:
    return f"{type(sink).__module__}.{type(sink).__qualname__}"[:256]


def _call_sink(sink: object, envelope: LogEnvelope) -> object:
    method = getattr(sink, "emit", None) or getattr(sink, "write", None)
    if method is None and callable(sink):
        method = sink
    if method is None:
        raise TypeError("telemetry sink must provide emit, write, or __call__")
    return method(envelope)


class StructuredLogger:
    """Build redacted envelopes and isolate every configured sink failure."""

    def __init__(
        self,
        component: str,
        sinks: Iterable[TelemetrySink] = (),
        *,
        actor: str | None = None,
        redactor: Redactor | None = None,
        error_catalog: ErrorCatalog | None = None,
        clock: Callable[[], datetime] | None = None,
        default_context: TelemetryContext | None = None,
    ) -> None:
        self._component = _token(component, field_name="component")
        self._actor = actor
        self._sinks = tuple(sinks)
        self._redactor = redactor or Redactor()
        self._error_catalog = error_catalog or DEFAULT_ERROR_CATALOG
        self._clock = clock or (lambda: datetime.now(UTC))
        self._default_context = default_context or TelemetryContext(
            correlation_id=f"runtime:{self._component}",
            component=self._component,
            actor=actor,
        )

    @property
    def component(self) -> str:
        return self._component

    @property
    def error_catalog(self) -> ErrorCatalog:
        return self._error_catalog

    @property
    def sinks(self) -> tuple[TelemetrySink, ...]:
        return self._sinks

    @property
    def default_context(self) -> TelemetryContext:
        return self._default_context

    def with_context(self, context: TelemetryContext) -> "StructuredLogger":
        if not isinstance(context, TelemetryContext):
            raise TypeError("telemetry context must be a TelemetryContext")
        return StructuredLogger(
            self._component,
            self._sinks,
            actor=self._actor,
            redactor=self._redactor,
            error_catalog=self._error_catalog,
            clock=self._clock,
            default_context=context,
        )

    for_context = with_context

    def _context(self, context: TelemetryContext | None) -> TelemetryContext:
        if context is None:
            return self._default_context
        if not isinstance(context, TelemetryContext):
            raise TypeError("telemetry context must be a TelemetryContext")
        return context

    def _record(
        self,
        *,
        code: str,
        message_template: str | None,
        severity: LogSeverity | str | None,
        context: TelemetryContext | None,
        attributes: Mapping[str, object] | None,
        classifications: Mapping[str, FieldClassification | str] | None,
        actor: str | None,
    ) -> LogEnvelope:
        current = self._context(context)
        definition = self._error_catalog.get(code)
        selected_severity = severity
        if selected_severity is None:
            selected_severity = LogSeverity.INFO if definition is None else definition.severity
        selected_message = message_template
        if selected_message is None:
            selected_message = definition.safe_message if definition is not None else code
        redacted_attributes = self._redactor.redact_attributes(attributes, classifications=classifications)
        return LogEnvelope(
            severity=selected_severity,
            code=code,
            message_template=selected_message,
            component=current.component,
            correlation_id=current.correlation_id,
            timestamp=self._clock(),
            actor=actor if actor is not None else current.actor,
            causation_id=current.causation_id,
            job_id=current.job_id,
            phase_id=current.phase_id,
            phase_run_id=current.phase_run_id,
            attempt_id=current.attempt_id,
            work_id=current.work_id,
            control_id=current.control_id,
            event_id=current.event_id,
            request_id=current.request_id,
            attributes=redacted_attributes,
            redacted_attributes=True,
        )

    @staticmethod
    def _failure_label(sink: object, exc: BaseException) -> str:
        return f"{_sink_label(sink)}:{type(exc).__module__}.{type(exc).__qualname__}"[:384]

    def emit(
        self,
        code: str,
        message_template: str | None = None,
        *,
        severity: LogSeverity | str | None = None,
        context: TelemetryContext | None = None,
        attributes: Mapping[str, object] | None = None,
        classifications: Mapping[str, FieldClassification | str] | None = None,
        actor: str | None = None,
    ) -> TelemetryEmitReport:
        """Emit synchronously; async sinks are reported as unavailable here."""

        record = self._record(
            code=code,
            message_template=message_template,
            severity=severity,
            context=context,
            attributes=attributes,
            classifications=classifications,
            actor=actor,
        )
        failures: list[str] = []
        succeeded = 0
        for sink in self._sinks:
            try:
                result = _call_sink(sink, record)
                if inspect.isawaitable(result):
                    close = getattr(result, "close", None)
                    if close is not None:
                        close()
                    raise TypeError("asynchronous sink requires aemit")
                succeeded += 1
            except Exception as exc:
                failures.append(self._failure_label(sink, exc))
        return TelemetryEmitReport(record, len(self._sinks), succeeded, tuple(failures))

    async def aemit(
        self,
        code: str,
        message_template: str | None = None,
        *,
        severity: LogSeverity | str | None = None,
        context: TelemetryContext | None = None,
        attributes: Mapping[str, object] | None = None,
        classifications: Mapping[str, FieldClassification | str] | None = None,
        actor: str | None = None,
    ) -> TelemetryEmitReport:
        """Emit to sync or async sinks without allowing sink failures to escape."""

        record = self._record(
            code=code,
            message_template=message_template,
            severity=severity,
            context=context,
            attributes=attributes,
            classifications=classifications,
            actor=actor,
        )
        failures: list[str] = []
        succeeded = 0
        for sink in self._sinks:
            try:
                result = _call_sink(sink, record)
                if inspect.isawaitable(result):
                    await result
                succeeded += 1
            except Exception as exc:
                failures.append(self._failure_label(sink, exc))
        return TelemetryEmitReport(record, len(self._sinks), succeeded, tuple(failures))

    def emit_error(
        self,
        error: AtlasError | str,
        *,
        context: TelemetryContext | None = None,
        attributes: Mapping[str, object] | None = None,
    ) -> TelemetryEmitReport:
        definition = self._error_catalog.resolve(error)
        code = error.code if isinstance(error, AtlasError) else error if self._error_catalog.get(error) else definition.code
        return self.emit(
            code,
            definition.safe_message,
            severity=definition.severity,
            context=context,
            attributes={
                **dict(attributes or {}),
                "error_category": definition.category,
                "unknown": definition.unknown_outcome,
            },
        )

    async def aemit_error(
        self,
        error: AtlasError | str,
        *,
        context: TelemetryContext | None = None,
        attributes: Mapping[str, object] | None = None,
    ) -> TelemetryEmitReport:
        definition = self._error_catalog.resolve(error)
        code = error.code if isinstance(error, AtlasError) else error if self._error_catalog.get(error) else definition.code
        return await self.aemit(
            code,
            definition.safe_message,
            severity=definition.severity,
            context=context,
            attributes={
                **dict(attributes or {}),
                "error_category": definition.category,
                "unknown": definition.unknown_outcome,
            },
        )


class StructuredTelemetryService:
    """PhaseContext adapter that keeps telemetry context explicit."""

    def __init__(self, logger: StructuredLogger, context: TelemetryContext) -> None:
        if not isinstance(logger, StructuredLogger) or not isinstance(context, TelemetryContext):
            raise TypeError("structured telemetry service requires a logger and context")
        self._logger = logger
        self._context = context

    @property
    def context(self) -> TelemetryContext:
        return self._context

    def for_context(self, context: TelemetryContext) -> "StructuredTelemetryService":
        return StructuredTelemetryService(self._logger, context)

    async def emit(
        self,
        name: str,
        fields: Mapping[str, str | int | float | bool],
        *,
        cancellation: Any = None,
    ) -> None:
        if cancellation is not None and getattr(cancellation, "is_cancelled", False):
            return
        await self._logger.aemit(name, name, context=self._context, attributes=fields)


TelemetryService = StructuredTelemetryService


class MemoryTelemetrySink:
    """Bounded in-process sink useful for tests and local diagnostics."""

    def __init__(self, *, max_records: int = 4096) -> None:
        if isinstance(max_records, bool) or not isinstance(max_records, int) or max_records < 1:
            raise ValueError("max_records must be a positive integer")
        self._max_records = max_records
        self._records: list[LogEnvelope] = []
        self._lock = threading.Lock()

    def emit(self, envelope: LogEnvelope) -> None:
        if not isinstance(envelope, LogEnvelope):
            raise TypeError("memory telemetry sink accepts LogEnvelope records")
        with self._lock:
            self._records.append(envelope)
            if len(self._records) > self._max_records:
                del self._records[: len(self._records) - self._max_records]

    @property
    def records(self) -> tuple[LogEnvelope, ...]:
        with self._lock:
            return tuple(self._records)


class JsonLinesTelemetrySink:
    """Write only serialized redacted envelopes to a caller-owned stream."""

    def __init__(self, stream: TextIOBase) -> None:
        if not hasattr(stream, "write"):
            raise TypeError("telemetry stream must provide write")
        self._stream = stream

    def emit(self, envelope: LogEnvelope) -> None:
        self._stream.write(json.dumps(envelope.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
        flush = getattr(self._stream, "flush", None)
        if flush is not None:
            flush()


class StdlibLoggingSink:
    """Bridge redacted envelopes to the standard library logger."""

    def __init__(self, logger: stdlib_logging.Logger | None = None) -> None:
        self._logger = logger or stdlib_logging.getLogger("atlas.telemetry")

    def emit(self, envelope: LogEnvelope) -> None:
        level = {
            LogSeverity.DEBUG.value: stdlib_logging.DEBUG,
            LogSeverity.INFO.value: stdlib_logging.INFO,
            LogSeverity.WARNING.value: stdlib_logging.WARNING,
            LogSeverity.ERROR.value: stdlib_logging.ERROR,
            LogSeverity.CRITICAL.value: stdlib_logging.CRITICAL,
        }[envelope.severity]
        self._logger.log(level, json.dumps(envelope.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")))


__all__ = [
    "JsonLinesTelemetrySink",
    "LOG_ENVELOPE_SCHEMA_VERSION",
    "LogContext",
    "LogEnvelope",
    "LogSeverity",
    "MemoryTelemetrySink",
    "StdlibLoggingSink",
    "StructuredLogRecord",
    "StructuredLogger",
    "StructuredTelemetryService",
    "TelemetryContext",
    "TelemetryEmitReport",
    "TelemetryService",
    "TelemetrySink",
]
