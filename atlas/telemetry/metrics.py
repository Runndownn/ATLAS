"""Bounded, non-authoritative metrics for ATLAS.

The adapter intentionally has no dependency on a metrics vendor.  It keeps a
bounded local aggregate and optionally offers already-normalized samples to
caller-owned sinks.  Invalid labels, cardinality pressure, and sink failures
are observable through bounded adapter state but never raise through a
lifecycle operation.
"""

from __future__ import annotations

import inspect
import json
import math
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from io import TextIOBase
from types import MappingProxyType
from typing import Any, Callable, Protocol

from atlas.models.contracts import aware_utc, bounded_text, document_digest
from atlas.telemetry.errors import DEFAULT_ERROR_CATALOG


METRICS_SCHEMA_VERSION = "1.0"
_MAX_NAME_LENGTH = 128
_MAX_LABELS = 8
_MAX_LABEL_VALUE_LENGTH = 64
_UNSET = "__unset__"
_OTHER = "__other__"
_OVERFLOW = "__overflow__"


class MetricKind(str, Enum):
    COUNTER = "counter"
    GAUGE = "gauge"
    HISTOGRAM = "histogram"


def _name(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=_MAX_NAME_LENGTH).lower()
    if any(character not in "abcdefghijklmnopqrstuvwxyz0123456789._:-" for character in normalized):
        raise ValueError(f"{field_name} contains unsupported metric characters")
    if not normalized[0].isalpha():
        raise ValueError(f"{field_name} must start with a letter")
    return normalized


def _finite(value: object, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be numeric")
    normalized = float(value)
    if not math.isfinite(normalized):
        raise ValueError(f"{field_name} must be finite")
    return normalized


@dataclass(frozen=True)
class LabelDefinition:
    """One allowlisted metric label and optional finite value set."""

    name: str
    allowed_values: tuple[str, ...] = ()
    max_length: int = _MAX_LABEL_VALUE_LENGTH

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _name(self.name, field_name="label name"))
        if isinstance(self.max_length, bool) or not isinstance(self.max_length, int) or not 1 <= self.max_length <= _MAX_LABEL_VALUE_LENGTH:
            raise ValueError("label max_length is outside the bounded range")
        normalized = tuple(sorted({bounded_text(item, field_name="label value", maximum=self.max_length) for item in self.allowed_values}))
        object.__setattr__(self, "allowed_values", normalized)

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "allowed_values": list(self.allowed_values), "max_length": self.max_length}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "LabelDefinition":
        if not isinstance(payload, Mapping):
            raise ValueError("metric label definition must be an object")
        allowed = {"name", "allowed_values", "max_length"}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"unknown metric label fields: {unknown}")
        values = payload.get("allowed_values", ())
        if not isinstance(values, (list, tuple)):
            raise ValueError("metric label allowed_values must be an array")
        return cls(
            name=payload["name"],
            allowed_values=tuple(values),
            max_length=payload.get("max_length", _MAX_LABEL_VALUE_LENGTH),
        )


@dataclass(frozen=True)
class MetricDefinition:
    """Stable metric name, unit, label set, and series bound."""

    name: str
    kind: MetricKind | str
    unit: str
    labels: tuple[LabelDefinition, ...] = ()
    description: str = ""
    max_series: int = 256
    histogram_buckets: tuple[float, ...] = ()
    schema_version: str = METRICS_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _name(self.name, field_name="metric name"))
        kind = getattr(self.kind, "value", self.kind)
        if kind not in {item.value for item in MetricKind}:
            raise ValueError(f"unsupported metric kind {kind!r}")
        object.__setattr__(self, "kind", str(kind))
        object.__setattr__(self, "unit", bounded_text(self.unit, field_name="metric unit", maximum=32))
        if isinstance(self.max_series, bool) or not isinstance(self.max_series, int) or self.max_series < 1:
            raise ValueError("metric max_series must be positive")
        if len(self.labels) > _MAX_LABELS or any(not isinstance(item, LabelDefinition) for item in self.labels):
            raise ValueError("metric labels must be a bounded tuple of LabelDefinition records")
        names = tuple(item.name for item in self.labels)
        if len(set(names)) != len(names):
            raise ValueError("metric labels must be unique")
        object.__setattr__(self, "labels", tuple(sorted(self.labels, key=lambda item: item.name)))
        object.__setattr__(self, "description", bounded_text(self.description, field_name="metric description", maximum=512))
        buckets = tuple(_finite(item, field_name="histogram bucket") for item in self.histogram_buckets)
        if any(item <= 0 for item in buckets) or tuple(sorted(set(buckets))) != buckets:
            raise ValueError("histogram buckets must be sorted, positive, and unique")
        if kind == MetricKind.HISTOGRAM.value and not buckets:
            raise ValueError("histogram metrics require at least one bucket")
        if kind != MetricKind.HISTOGRAM.value and buckets:
            raise ValueError("only histogram metrics may define buckets")
        object.__setattr__(self, "histogram_buckets", buckets)
        if self.schema_version != METRICS_SCHEMA_VERSION:
            raise ValueError(f"unsupported metric definition schema {self.schema_version!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "unit": self.unit,
            "labels": [item.to_dict() for item in self.labels],
            "description": self.description,
            "max_series": self.max_series,
            "histogram_buckets": list(self.histogram_buckets),
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "MetricDefinition":
        if not isinstance(payload, Mapping):
            raise ValueError("metric definition must be an object")
        allowed = {
            "name",
            "kind",
            "unit",
            "labels",
            "description",
            "max_series",
            "histogram_buckets",
            "schema_version",
        }
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"unknown metric definition fields: {unknown}")
        labels = payload.get("labels", ())
        buckets = payload.get("histogram_buckets", ())
        if not isinstance(labels, (list, tuple)) or not isinstance(buckets, (list, tuple)):
            raise ValueError("metric labels and histogram_buckets must be arrays")
        return cls(
            name=payload["name"],
            kind=payload["kind"],
            unit=payload["unit"],
            labels=tuple(LabelDefinition.from_dict(item) for item in labels),
            description=payload.get("description", ""),
            max_series=payload.get("max_series", 256),
            histogram_buckets=tuple(buckets),
            schema_version=payload.get("schema_version", METRICS_SCHEMA_VERSION),
        )


def _label(name: str, *values: str) -> LabelDefinition:
    return LabelDefinition(name=name, allowed_values=values)


_BACKEND_VALUES = ("in_process", "isolated_process", "worker", "remote", "subprocess", "gpu", "unknown")
_ERROR_CODE_VALUES = tuple(item.code for item in DEFAULT_ERROR_CATALOG.definitions)


_DEFAULT_METRICS: tuple[MetricDefinition, ...] = (
    MetricDefinition(
        "atlas.lifecycle.transitions.total",
        MetricKind.COUNTER,
        "count",
        (_label("entity", "job", "phase", "attempt", "work"), _label("backend", *_BACKEND_VALUES), _label("result", "applied", "rejected", "replayed"), _label("reason_code", "accepted", "stale_version", "stale_fence", "policy_denied", "unknown_record")),
        "Lifecycle transition outcomes by bounded state-machine dimensions.",
    ),
    MetricDefinition(
        "atlas.phase.duration",
        MetricKind.HISTOGRAM,
        "seconds",
        (_label("backend", *_BACKEND_VALUES), _label("operation", "phase", "batch", "item"), _label("phase", "reconnaissance", "fingerprinting", "structural_discovery", "controlled_extraction", "deep_understanding", "review_promotion"), _label("result", "success", "failure", "cancelled", "blocked")),
        "Bounded phase or operation duration.",
        histogram_buckets=(0.001, 0.01, 0.1, 1.0, 10.0, 60.0, 300.0),
    ),
    MetricDefinition(
        "atlas.phase.throughput",
        MetricKind.HISTOGRAM,
        "items_per_second",
        (_label("backend", *_BACKEND_VALUES), _label("operation", "phase", "batch", "item"), _label("phase", "reconnaissance", "fingerprinting", "structural_discovery", "controlled_extraction", "deep_understanding", "review_promotion"), _label("result", "success", "failure", "cancelled", "blocked")),
        "Bounded item throughput observations; exporters choose their aggregation window.",
        histogram_buckets=(0.01, 0.1, 1.0, 10.0, 100.0, 1000.0, 10000.0),
    ),
    MetricDefinition(
        "atlas.phase.items.total",
        MetricKind.COUNTER,
        "items",
        (_label("backend", *_BACKEND_VALUES), _label("operation", "phase", "batch", "item"), _label("phase", "reconnaissance", "fingerprinting", "structural_discovery", "controlled_extraction", "deep_understanding", "review_promotion"), _label("result", "observed", "accepted", "excluded", "error")),
        "Bounded phase item counts.",
    ),
    MetricDefinition(
        "atlas.phase.bytes.total",
        MetricKind.COUNTER,
        "bytes",
        (_label("backend", *_BACKEND_VALUES), _label("operation", "phase", "batch", "item"), _label("phase", "reconnaissance", "fingerprinting", "structural_discovery", "controlled_extraction", "deep_understanding", "review_promotion"), _label("result", "read", "written", "rejected")),
        "Bounded byte counts by phase and operation result.",
    ),
    MetricDefinition(
        "atlas.resource.budget.decisions.total",
        MetricKind.COUNTER,
        "count",
        (_label("backend", *_BACKEND_VALUES), _label("outcome", "allowed", "rejected", "committed", "released", "expired"), _label("dimension", "cpu_seconds", "memory_bytes", "bytes_read", "bytes_written", "events", "processes")),
        "Resource reservation and settlement decisions.",
    ),
    MetricDefinition(
        "atlas.retry.decisions.total",
        MetricKind.COUNTER,
        "count",
        (_label("backend", *_BACKEND_VALUES), _label("disposition", "retry", "blocked", "paused", "cancelled", "terminal", "exhausted"), _label("reason_code", "deadline", "dependency", "policy", "unknown_outcome", "budget")),
        "Recovery and retry policy decisions.",
    ),
    MetricDefinition(
        "atlas.checkpoint.operations.total",
        MetricKind.COUNTER,
        "count",
        (_label("backend", *_BACKEND_VALUES), _label("operation", "create", "validate", "resume", "reject"), _label("result", "accepted", "rejected", "missing", "incompatible")),
        "Checkpoint operations and compatibility outcomes.",
    ),
    MetricDefinition(
        "atlas.claim.operations.total",
        MetricKind.COUNTER,
        "count",
        (_label("backend", *_BACKEND_VALUES), _label("operation", "acquire", "heartbeat", "release", "fence", "expire"), _label("result", "accepted", "rejected", "stale", "blocked")),
        "Attempt claim and fencing operations.",
    ),
    MetricDefinition(
        "atlas.outbox.deliveries.total",
        MetricKind.COUNTER,
        "count",
        (_label("destination", "atlas.lifecycle", "atlas.phase", "atlas.status"), _label("result", "delivered", "retried", "dead_lettered", "unknown", "stale")),
        "Outbox delivery results without event or artifact identifiers.",
    ),
    MetricDefinition(
        "atlas.publication.operations.total",
        MetricKind.COUNTER,
        "count",
        (_label("backend", *_BACKEND_VALUES), _label("stage", "validate", "stage", "commit", "rollback"), _label("result", "accepted", "rejected", "failed", "unknown")),
        "Publication adapter outcomes.",
    ),
    MetricDefinition(
        "atlas.errors.total",
        MetricKind.COUNTER,
        "count",
        (_label("backend", *_BACKEND_VALUES), _label("category", "validation", "policy", "resource_limit", "timeout", "cancellation", "dependency", "persistence", "protocol", "plugin", "invariant", "unknown_external_outcome"), _label("error_code", *_ERROR_CODE_VALUES), _label("result", "observed", "handled", "unhandled")),
        "Stable error category counts; detailed codes remain in logs/status.",
    ),
    MetricDefinition(
        "atlas.telemetry.sink_failures.total",
        MetricKind.COUNTER,
        "count",
        (_label("surface", "log", "metric", "trace"), _label("result", "failed", "unsupported")),
        "Exporter failures visible without recursively exporting failure details.",
    ),
    MetricDefinition(
        "atlas.runtime.jobs",
        MetricKind.GAUGE,
        "count",
        (_label("status", "pending", "running", "paused", "succeeded", "failed", "cancelled", "blocked"),),
        "Current job count by bounded lifecycle status.",
    ),
)


class MetricCatalog:
    """Closed immutable metric catalog."""

    def __init__(self, definitions: Iterable[MetricDefinition] | None = None) -> None:
        values = tuple(definitions or _DEFAULT_METRICS)
        mapping: dict[str, MetricDefinition] = {}
        for definition in values:
            if not isinstance(definition, MetricDefinition):
                raise TypeError("metric catalog values must be MetricDefinition records")
            if definition.name in mapping:
                raise ValueError(f"duplicate metric definition {definition.name!r}")
            mapping[definition.name] = definition
        self._definitions = MappingProxyType(mapping)
        self._digest = document_digest(
            {"schema_version": METRICS_SCHEMA_VERSION, "metrics": [item.to_dict() for item in sorted(mapping.values(), key=lambda item: item.name)]}
        )

    @classmethod
    def default(cls) -> "MetricCatalog":
        return cls()

    @property
    def schema_version(self) -> str:
        return METRICS_SCHEMA_VERSION

    @property
    def catalog_digest(self) -> str:
        return self._digest

    @property
    def definitions(self) -> tuple[MetricDefinition, ...]:
        return tuple(sorted(self._definitions.values(), key=lambda item: item.name))

    def get(self, name: str) -> MetricDefinition | None:
        return self._definitions.get(name)

    def require(self, name: str) -> MetricDefinition:
        definition = self.get(name)
        if definition is None:
            raise KeyError(f"unknown metric {name!r}")
        return definition

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": METRICS_SCHEMA_VERSION,
            "catalog_digest": self.catalog_digest,
            "metrics": [item.to_dict() for item in self.definitions],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "MetricCatalog":
        if not isinstance(payload, Mapping):
            raise ValueError("metric catalog must be an object")
        if payload.get("schema_version") != METRICS_SCHEMA_VERSION:
            raise ValueError("unsupported metric catalog schema")
        if set(payload) != {"schema_version", "catalog_digest", "metrics"}:
            raise ValueError("unknown or missing metric catalog fields")
        metrics = payload["metrics"]
        if not isinstance(metrics, (list, tuple)):
            raise ValueError("metric catalog metrics must be an array")
        result = cls(MetricDefinition.from_dict(item) for item in metrics)
        if result.catalog_digest != payload["catalog_digest"]:
            raise ValueError("metric catalog digest does not match its definitions")
        return result


@dataclass(frozen=True)
class MetricSample:
    """One normalized sample delivered to a sink."""

    name: str
    kind: MetricKind | str
    unit: str
    value: float
    labels: Mapping[str, str]
    observed_at: datetime
    count: int | None = None
    buckets: Mapping[str, int] | None = None
    schema_version: str = METRICS_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _name(self.name, field_name="sample name"))
        kind = getattr(self.kind, "value", self.kind)
        if kind not in {item.value for item in MetricKind}:
            raise ValueError("unsupported sample kind")
        object.__setattr__(self, "kind", str(kind))
        object.__setattr__(self, "unit", bounded_text(self.unit, field_name="sample unit", maximum=32))
        object.__setattr__(self, "value", _finite(self.value, field_name="sample value"))
        if not isinstance(self.labels, Mapping) or len(self.labels) > _MAX_LABELS:
            raise ValueError("sample labels are not bounded")
        normalized = {bounded_text(key, field_name="sample label", maximum=_MAX_NAME_LENGTH): bounded_text(value, field_name="sample label value", maximum=_MAX_LABEL_VALUE_LENGTH) for key, value in self.labels.items()}
        object.__setattr__(self, "labels", dict(sorted(normalized.items())))
        object.__setattr__(self, "observed_at", aware_utc(self.observed_at, field_name="sample timestamp"))
        if self.count is not None and (isinstance(self.count, bool) or not isinstance(self.count, int) or self.count < 0):
            raise ValueError("sample count must be non-negative")
        if self.kind == MetricKind.HISTOGRAM.value and self.count is None:
            raise ValueError("histogram samples require count")
        if self.kind != MetricKind.HISTOGRAM.value and (self.count is not None or self.buckets is not None):
            raise ValueError("only histogram samples may define count or buckets")
        if self.buckets is not None:
            if not isinstance(self.buckets, Mapping):
                raise ValueError("sample buckets must be an object")
            normalized_buckets: dict[str, int] = {}
            for key, value in self.buckets.items():
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise ValueError("sample bucket counts must be non-negative integers")
                normalized_buckets[bounded_text(key, field_name="bucket", maximum=32)] = value
            object.__setattr__(self, "buckets", dict(sorted(normalized_buckets.items())))
        if self.schema_version != METRICS_SCHEMA_VERSION:
            raise ValueError(f"unsupported metric sample schema {self.schema_version!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "name": self.name,
            "kind": self.kind,
            "unit": self.unit,
            "value": self.value,
            "labels": dict(self.labels),
            "observed_at": self.observed_at.isoformat(),
            "count": self.count,
            "buckets": dict(self.buckets) if self.buckets is not None else None,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "MetricSample":
        if not isinstance(payload, Mapping):
            raise ValueError("metric sample must be an object")
        allowed = {"schema_version", "name", "kind", "unit", "value", "labels", "observed_at", "count", "buckets"}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"unknown metric sample fields: {unknown}")
        return cls(
            name=payload["name"],
            kind=payload["kind"],
            unit=payload["unit"],
            value=payload["value"],
            labels=payload.get("labels", {}),
            observed_at=datetime.fromisoformat(payload["observed_at"]),
            count=payload.get("count"),
            buckets=payload.get("buckets"),
            schema_version=payload.get("schema_version", METRICS_SCHEMA_VERSION),
        )


@dataclass(frozen=True)
class MetricsSnapshot:
    """Bounded aggregate snapshot independent from exporter state."""

    samples: tuple[MetricSample, ...]
    series_count: int
    overflow_count: int
    sink_failure_count: int
    observed_at: datetime
    schema_version: str = METRICS_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if any(not isinstance(item, MetricSample) for item in self.samples):
            raise TypeError("metrics snapshot samples must be MetricSample records")
        for field_name in ("series_count", "overflow_count", "sink_failure_count"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field_name} must be non-negative")
        object.__setattr__(self, "observed_at", aware_utc(self.observed_at, field_name="snapshot timestamp"))
        if self.schema_version != METRICS_SCHEMA_VERSION:
            raise ValueError("unsupported metrics snapshot schema")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "samples": [item.to_dict() for item in self.samples],
            "series_count": self.series_count,
            "overflow_count": self.overflow_count,
            "sink_failure_count": self.sink_failure_count,
            "observed_at": self.observed_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "MetricsSnapshot":
        if not isinstance(payload, Mapping):
            raise ValueError("metrics snapshot must be an object")
        allowed = {"schema_version", "samples", "series_count", "overflow_count", "sink_failure_count", "observed_at"}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"unknown metrics snapshot fields: {unknown}")
        samples = payload["samples"]
        if not isinstance(samples, (list, tuple)):
            raise ValueError("metrics snapshot samples must be an array")
        return cls(
            samples=tuple(MetricSample.from_dict(item) for item in samples),
            series_count=payload["series_count"],
            overflow_count=payload["overflow_count"],
            sink_failure_count=payload["sink_failure_count"],
            observed_at=datetime.fromisoformat(payload["observed_at"]),
            schema_version=payload.get("schema_version", METRICS_SCHEMA_VERSION),
        )


@dataclass(frozen=True)
class MetricUpdate:
    """Result of a metric mutation; it is never lifecycle authority."""

    accepted: bool
    reason: str | None = None
    sample: MetricSample | None = None


class MetricSink(Protocol):
    def emit(self, sample: MetricSample) -> None:
        """Accept one normalized sample without changing lifecycle state."""


class MemoryMetricSink:
    """Bounded sink for tests and local diagnostics."""

    def __init__(self, *, max_samples: int = 4096) -> None:
        if isinstance(max_samples, bool) or not isinstance(max_samples, int) or max_samples < 1:
            raise ValueError("max_samples must be positive")
        self._max_samples = max_samples
        self._samples: list[MetricSample] = []
        self._lock = threading.Lock()

    def emit(self, sample: MetricSample) -> None:
        with self._lock:
            self._samples.append(sample)
            if len(self._samples) > self._max_samples:
                del self._samples[: len(self._samples) - self._max_samples]

    @property
    def samples(self) -> tuple[MetricSample, ...]:
        with self._lock:
            return tuple(self._samples)


class JsonLinesMetricSink:
    """Serialize normalized samples to a caller-owned stream."""

    def __init__(self, stream: TextIOBase) -> None:
        if not hasattr(stream, "write"):
            raise TypeError("metric stream must provide write")
        self._stream = stream

    def emit(self, sample: MetricSample) -> None:
        self._stream.write(json.dumps(sample.to_dict(), sort_keys=True, separators=(",", ":")) + "\n")
        flush = getattr(self._stream, "flush", None)
        if flush is not None:
            flush()


class MetricsAdapter:
    """Closed-catalog, bounded metric adapter with no exporter dependency."""

    def __init__(
        self,
        *,
        catalog: MetricCatalog | None = None,
        sinks: Iterable[MetricSink] = (),
        enabled: bool = True,
        max_series: int = 4096,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not isinstance(enabled, bool):
            raise TypeError("metrics enabled flag must be boolean")
        if isinstance(max_series, bool) or not isinstance(max_series, int) or max_series < 1:
            raise ValueError("max_series must be positive")
        self._catalog = catalog or MetricCatalog.default()
        self._sinks = tuple(sinks)
        self._enabled = enabled
        self._max_series = max_series
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.RLock()
        self._counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
        self._gauges: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
        self._histograms: dict[tuple[str, tuple[tuple[str, str], ...]], dict[str, Any]] = {}
        self._metric_series: dict[str, int] = {}
        self._overflow_count = 0
        self._sink_failure_count = 0

    @classmethod
    def no_op(cls) -> "MetricsAdapter":
        return cls(enabled=False, sinks=())

    @property
    def catalog(self) -> MetricCatalog:
        return self._catalog

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def sink_failure_count(self) -> int:
        with self._lock:
            return self._sink_failure_count

    @property
    def sinks(self) -> tuple[MetricSink, ...]:
        return self._sinks

    def _now(self) -> datetime:
        return aware_utc(self._clock(), field_name="metrics clock")

    @staticmethod
    def _label_value(definition: LabelDefinition, raw: object) -> str:
        if raw is None:
            return _UNSET
        if not isinstance(raw, str) or not raw or len(raw) > definition.max_length or any(ord(char) < 0x20 or ord(char) == 0x7F for char in raw):
            return _OTHER
        if definition.allowed_values and raw not in definition.allowed_values:
            return _OTHER
        return raw

    def _labels(self, definition: MetricDefinition, labels: Mapping[str, object] | None) -> tuple[tuple[str, str], ...]:
        if labels is not None and not isinstance(labels, Mapping):
            return tuple((item.name, _OTHER) for item in definition.labels)
        supplied = labels or {}
        return tuple((item.name, self._label_value(item, supplied.get(item.name))) for item in definition.labels)

    def _reserve_series(
        self,
        definition: MetricDefinition,
        labels: tuple[tuple[str, str], ...],
    ) -> tuple[tuple[str, tuple[tuple[str, str], ...]], bool]:
        key = (definition.name, labels)
        existing = key in self._counters or key in self._gauges or key in self._histograms
        if existing:
            return key, True
        metric_count = self._metric_series.get(definition.name, 0)
        if metric_count >= definition.max_series or sum(self._metric_series.values()) >= self._max_series:
            self._overflow_count += 1
            overflow_labels = tuple((name, _OVERFLOW) for name, _ in labels)
            overflow_key = (definition.name, overflow_labels)
            overflow_existing = overflow_key in self._counters or overflow_key in self._gauges or overflow_key in self._histograms
            if not overflow_existing:
                if metric_count >= definition.max_series or sum(self._metric_series.values()) >= self._max_series:
                    return overflow_key, False
            return overflow_key, True
        self._metric_series[definition.name] = metric_count + 1
        return key, True

    def _deliver(self, sample: MetricSample) -> None:
        for sink in self._sinks:
            try:
                result = sink.emit(sample)
                if inspect.isawaitable(result):
                    close = getattr(result, "close", None)
                    if close is not None:
                        close()
                    raise TypeError("asynchronous metric sink requires an async adapter")
            except Exception:
                with self._lock:
                    self._sink_failure_count += 1

    def _update(self, name: str, value: float, *, labels: Mapping[str, object] | None, expected_kind: MetricKind) -> MetricUpdate:
        if not self._enabled:
            return MetricUpdate(False, "disabled")
        definition = self._catalog.get(name)
        if definition is None:
            return MetricUpdate(False, "unknown_metric")
        if definition.kind != expected_kind.value:
            return MetricUpdate(False, "metric_kind_mismatch")
        try:
            normalized_value = _finite(value, field_name="metric value")
        except ValueError:
            return MetricUpdate(False, "invalid_value")
        with self._lock:
            normalized_labels = self._labels(definition, labels)
            key, available = self._reserve_series(definition, normalized_labels)
            if not available:
                return MetricUpdate(False, "series_limit")
            if expected_kind is MetricKind.COUNTER:
                if normalized_value < 0:
                    return MetricUpdate(False, "counter_must_be_nonnegative")
                current = self._counters.get(key, 0.0) + normalized_value
                self._counters[key] = current
                sample_value = current
                count = None
                buckets = None
            elif expected_kind is MetricKind.GAUGE:
                self._gauges[key] = normalized_value
                sample_value = normalized_value
                count = None
                buckets = None
            else:
                state = self._histograms.setdefault(
                    key,
                    {"count": 0, "sum": 0.0, "buckets": {str(bucket): 0 for bucket in definition.histogram_buckets}},
                )
                state["count"] += 1
                state["sum"] += normalized_value
                for bucket in definition.histogram_buckets:
                    if normalized_value <= bucket:
                        state["buckets"][str(bucket)] += 1
                sample_value = state["sum"]
                count = state["count"]
                buckets = dict(state["buckets"])
            sample = MetricSample(
                name=definition.name,
                kind=definition.kind,
                unit=definition.unit,
                value=sample_value,
                labels=dict(normalized_labels),
                observed_at=self._now(),
                count=count,
                buckets=buckets,
            )
        self._deliver(sample)
        return MetricUpdate(True, sample=sample)

    def increment(self, name: str, value: float = 1.0, *, labels: Mapping[str, object] | None = None) -> MetricUpdate:
        return self._update(name, value, labels=labels, expected_kind=MetricKind.COUNTER)

    def set_gauge(self, name: str, value: float, *, labels: Mapping[str, object] | None = None) -> MetricUpdate:
        return self._update(name, value, labels=labels, expected_kind=MetricKind.GAUGE)

    def observe(self, name: str, value: float, *, labels: Mapping[str, object] | None = None) -> MetricUpdate:
        return self._update(name, value, labels=labels, expected_kind=MetricKind.HISTOGRAM)

    def snapshot(self) -> MetricsSnapshot:
        with self._lock:
            samples: list[MetricSample] = []
            now = self._now()
            for key, value in self._counters.items():
                name, labels = key
                definition = self._catalog.require(name)
                samples.append(MetricSample(name, definition.kind, definition.unit, value, dict(labels), now))
            for key, value in self._gauges.items():
                name, labels = key
                definition = self._catalog.require(name)
                samples.append(MetricSample(name, definition.kind, definition.unit, value, dict(labels), now))
            for key, state in self._histograms.items():
                name, labels = key
                definition = self._catalog.require(name)
                samples.append(MetricSample(name, definition.kind, definition.unit, state["sum"], dict(labels), now, state["count"], dict(state["buckets"])))
            return MetricsSnapshot(
                samples=tuple(sorted(samples, key=lambda item: (item.name, tuple(item.labels.items())))),
                series_count=sum(self._metric_series.values()),
                overflow_count=self._overflow_count,
                sink_failure_count=self._sink_failure_count,
                observed_at=now,
            )


__all__ = [
    "DEFAULT_METRICS_CATALOG",
    "JsonLinesMetricSink",
    "LabelDefinition",
    "MetricCatalog",
    "MetricDefinition",
    "MetricKind",
    "MetricSample",
    "MetricSink",
    "MetricUpdate",
    "MetricsAdapter",
    "MetricsSnapshot",
    "MemoryMetricSink",
    "METRICS_SCHEMA_VERSION",
]


DEFAULT_METRICS_CATALOG = MetricCatalog.default()
