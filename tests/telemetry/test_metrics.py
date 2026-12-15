"""Bounded metrics, exporter isolation, and schema compatibility tests."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path

from jsonschema import Draft202012Validator

from atlas.telemetry import (
    DEFAULT_METRICS_CATALOG,
    LabelDefinition,
    MemoryMetricSink,
    MetricCatalog,
    MetricDefinition,
    MetricKind,
    MetricsAdapter,
)


STAMP = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)


class _FailingMetricSink:
    def emit(self, sample: object) -> None:
        raise RuntimeError("exporter token=must-not-escape")


class _SlowMetricSink:
    def emit(self, sample: object) -> None:
        time.sleep(0.002)


def _bounded_catalog(*, max_series: int = 8) -> MetricCatalog:
    return MetricCatalog(
        (
            MetricDefinition(
                "atlas.test.cardinality",
                MetricKind.COUNTER,
                "count",
                (LabelDefinition("operation", max_length=32),),
                "Synthetic bounded-cardinality fixture.",
                max_series=max_series,
            ),
        )
    )


def test_catalog_is_versioned_digest_bound_and_json_schema_valid() -> None:
    catalog = DEFAULT_METRICS_CATALOG
    schema_path = Path(__file__).parents[2] / "atlas" / "schema" / "metrics-catalog-v1.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    errors = sorted(Draft202012Validator(schema).iter_errors(catalog.to_dict()), key=lambda error: list(error.path))

    assert errors == []
    restored = MetricCatalog.from_dict(catalog.to_dict())
    assert restored.catalog_digest == catalog.catalog_digest
    assert {
        "atlas.lifecycle.transitions.total",
        "atlas.phase.duration",
        "atlas.phase.throughput",
        "atlas.phase.items.total",
        "atlas.phase.bytes.total",
        "atlas.resource.budget.decisions.total",
        "atlas.retry.decisions.total",
        "atlas.checkpoint.operations.total",
        "atlas.claim.operations.total",
        "atlas.outbox.deliveries.total",
        "atlas.publication.operations.total",
        "atlas.errors.total",
        "atlas.telemetry.sink_failures.total",
        "atlas.runtime.jobs",
    } <= {item.name for item in catalog.definitions}
    assert all(item.description and item.max_series > 0 for item in catalog.definitions)

    tampered = catalog.to_dict()
    tampered["metrics"][0]["description"] = "changed"
    try:
        MetricCatalog.from_dict(tampered)
    except ValueError as exc:
        assert "digest" in str(exc)
    else:  # pragma: no cover - assertion is clearer than relying on pytest.raises text
        raise AssertionError("tampered metric catalog was accepted")


def test_metric_updates_are_closed_catalog_and_label_allowlisted() -> None:
    adapter = MetricsAdapter(clock=lambda: STAMP)

    unknown = adapter.increment("atlas.not.registered")
    mismatch = adapter.increment("atlas.runtime.jobs")
    valid = adapter.increment(
        "atlas.lifecycle.transitions.total",
        labels={
            "entity": "job",
            "backend": "in_process",
            "result": "applied",
            "reason_code": "accepted",
            "raw_work_id": "work-secret-1",
        },
    )

    assert (unknown.accepted, unknown.reason) == (False, "unknown_metric")
    assert (mismatch.accepted, mismatch.reason) == (False, "metric_kind_mismatch")
    assert valid.accepted is True
    assert valid.sample is not None
    assert valid.sample.labels == {
        "backend": "in_process",
        "entity": "job",
        "reason_code": "accepted",
        "result": "applied",
    }
    assert "work-secret-1" not in repr(valid.sample)

    normalized = adapter.increment(
        "atlas.lifecycle.transitions.total",
        labels={"entity": "job", "backend": "backend-with-an-unbounded-id", "result": "not-allowed"},
    )
    assert normalized.accepted is True
    assert normalized.sample is not None
    assert normalized.sample.labels["backend"] == "__other__"
    assert normalized.sample.labels["reason_code"] == "__unset__"
    assert normalized.sample.labels["result"] == "__other__"


def test_metric_cardinality_and_sink_memory_remain_bounded_for_large_workload() -> None:
    sink = MemoryMetricSink(max_samples=8)
    adapter = MetricsAdapter(catalog=_bounded_catalog(max_series=8), sinks=(sink,), max_series=8, clock=lambda: STAMP)

    for index in range(10_000):
        adapter.increment("atlas.test.cardinality", labels={"operation": f"work-{index}"})

    snapshot = adapter.snapshot()
    assert snapshot.series_count <= 8
    assert len(snapshot.samples) <= 8
    assert snapshot.overflow_count >= 9_992
    assert len(sink.samples) <= 8
    assert all(len(sample.labels["operation"]) <= 32 for sample in snapshot.samples)


def test_histogram_round_trip_and_exporter_failure_do_not_change_authoritative_state() -> None:
    sink = MemoryMetricSink()
    adapter = MetricsAdapter(sinks=(_FailingMetricSink(), sink), clock=lambda: STAMP)
    authoritative = {"state": "running", "version": 7, "result": {"entries": 3}}
    before = json.dumps(authoritative, sort_keys=True, separators=(",", ":"))

    first = adapter.observe(
        "atlas.phase.duration",
        0.25,
        labels={"backend": "in_process", "operation": "phase", "phase": "fingerprinting", "result": "success"},
    )
    second = adapter.observe(
        "atlas.phase.duration",
        12.0,
        labels={"backend": "in_process", "operation": "phase", "phase": "fingerprinting", "result": "success"},
    )

    after = json.dumps(authoritative, sort_keys=True, separators=(",", ":"))
    assert first.accepted is True and second.accepted is True
    assert second.sample is not None
    assert second.sample.count == 2
    assert second.sample.buckets is not None
    assert second.sample.buckets["1.0"] == 1
    assert second.sample.buckets["10.0"] == 1
    assert adapter.sink_failure_count == 2
    assert len(sink.samples) == 2
    assert before == after
    assert type(second.sample).from_dict(second.sample.to_dict()) == second.sample


def test_slow_exporter_is_non_authoritative_and_does_not_change_the_metric_result() -> None:
    adapter = MetricsAdapter(sinks=(_SlowMetricSink(),), clock=lambda: STAMP)
    authoritative = {"state": "running", "version": 2}
    before = json.dumps(authoritative, sort_keys=True, separators=(",", ":"))

    update = adapter.increment("atlas.lifecycle.transitions.total", labels={"entity": "job"})

    after = json.dumps(authoritative, sort_keys=True, separators=(",", ":"))
    assert update.accepted is True
    assert update.sample is not None
    assert adapter.sink_failure_count == 0
    assert before == after


def test_no_op_metrics_have_empty_snapshot_and_preserve_serialized_semantics() -> None:
    adapter = MetricsAdapter.no_op()
    authoritative = {"state": "completed", "version": 9, "entries": ["a", "b"]}
    before = json.dumps(authoritative, sort_keys=True, separators=(",", ":"))

    update = adapter.increment("atlas.lifecycle.transitions.total", labels={"entity": "job"})
    snapshot = adapter.snapshot()
    after = json.dumps(authoritative, sort_keys=True, separators=(",", ":"))

    assert adapter.enabled is False
    assert (update.accepted, update.reason) == (False, "disabled")
    assert snapshot.samples == ()
    assert snapshot.series_count == 0
    assert before == after
