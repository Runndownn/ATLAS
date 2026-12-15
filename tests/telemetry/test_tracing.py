"""Optional trace context, redaction, sink isolation, and no-op tests."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from atlas.telemetry import (
    MemoryTraceSink,
    SpanStatus,
    TraceAdapter,
    TraceContext,
    TelemetryContext,
)


STAMP = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)


class _FailingTraceSink:
    def emit(self, record: object) -> None:
        raise RuntimeError("trace exporter password=must-not-escape")


def test_trace_context_headers_round_trip_correlation_and_malformed_rejection() -> None:
    context = TraceContext.create(sampled=True, correlation_id="corr-trace-1").child()
    restored = TraceContext.from_headers(context.to_headers())

    assert restored == context
    assert restored.to_headers()["traceparent"].startswith("00-")
    assert restored.to_headers()["atlas_trace_correlation_id"] == "corr-trace-1"

    with pytest.raises(ValueError, match="malformed traceparent"):
        TraceContext.from_headers({"traceparent": "00-00000000000000000000000000000000-0000000000000000-01"})
    with pytest.raises(ValueError, match="malformed traceparent"):
        TraceContext.from_headers({"traceparent": "ff-0123456789abcdef0123456789abcdef-0123456789abcdef-01"})

    telemetry_context = TelemetryContext(correlation_id="corr-from-log")
    propagated = TraceContext.from_telemetry_context(telemetry_context)
    assert propagated.correlation_id == telemetry_context.correlation_id


def test_span_is_redacted_digest_bound_and_links_platform_correlation() -> None:
    sink = MemoryTraceSink()
    times = iter((STAMP, STAMP + timedelta(seconds=1.25)))
    adapter = TraceAdapter(enabled=True, sinks=(sink,), clock=lambda: next(times))
    telemetry_context = TelemetryContext(correlation_id="corr-span-1")

    with adapter.start_span(
        "command.execute",
        telemetry_context=telemetry_context,
        attributes={
            "safe": "yes",
            "source_path": "/private/source.bin",
            "token": "secret-token-value",
            "unlisted": "not-retained",
        },
    ) as span:
        assert span.context is not None
        assert span.context.correlation_id == "corr-span-1"

    record = sink.records[0]
    assert record.correlation_id == "corr-span-1"
    assert record.duration_seconds == 1.25
    assert record.status == SpanStatus.OK.value
    assert "/private/source.bin" not in repr(record)
    assert "secret-token-value" not in repr(record)
    assert "unlisted" not in record.attributes
    assert type(record).from_dict(record.to_dict()) == record


def test_trace_sink_failure_and_clock_skew_are_isolated() -> None:
    sink = MemoryTraceSink()
    times = iter((STAMP + timedelta(seconds=2), STAMP))
    adapter = TraceAdapter(enabled=True, sinks=(_FailingTraceSink(), sink), clock=lambda: next(times))

    handle = adapter.start_span("backend.submit", attributes={"safe": "yes"})
    report = handle.finish(status=SpanStatus.ERROR, status_message="password=do-not-retain")

    assert report is not None
    assert len(report.sink_failures) == 1
    assert "password=do-not-retain" not in repr(report)
    assert report.record.duration_seconds == 0.0
    assert report.record.status == SpanStatus.ERROR.value
    assert adapter.clock_skew_count == 1
    assert adapter.sink_failure_count == 1
    assert len(sink.records) == 1


def test_trace_memory_sink_and_no_op_mode_are_bounded_and_semantically_inert() -> None:
    sink = MemoryTraceSink(max_records=3)
    adapter = TraceAdapter(enabled=True, sinks=(sink,), clock=lambda: STAMP)
    for index in range(100):
        adapter.start_span("event.publish", attributes={"sequence": index}).finish()
    assert len(sink.records) == 3

    no_op = TraceAdapter.no_op()
    authoritative = {"state": "succeeded", "version": 11, "result": {"entries": [1, 2, 3]}}
    before = json.dumps(authoritative, sort_keys=True, separators=(",", ":"))
    handle = no_op.start_span("publication.commit", attributes={"token": "secret"})
    assert handle.context is None
    assert handle.finish() is None
    after = json.dumps(authoritative, sort_keys=True, separators=(",", ":"))
    assert before == after


def test_invalid_untrusted_span_request_becomes_no_op() -> None:
    adapter = TraceAdapter(enabled=True)
    handle = adapter.start_span("../untrusted")
    assert handle.context is None
    assert handle.finish() is None
