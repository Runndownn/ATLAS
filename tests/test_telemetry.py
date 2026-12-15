"""Adversarial and compatibility coverage for T20.1.1 telemetry contracts."""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from atlas.core.runtime import AtlasRuntime
from atlas.telemetry import (
    ErrorCatalog,
    FieldClassification,
    JsonLinesTelemetrySink,
    LogEnvelope,
    LogSeverity,
    MemoryTelemetrySink,
    RedactionPolicy,
    Redactor,
    StructuredLogger,
    StructuredTelemetryService,
    TelemetryContext,
)


STAMP = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)


class _FailingSink:
    def emit(self, envelope: LogEnvelope) -> None:
        raise RuntimeError("broker password=do-not-log")


class _AsyncFailingSink:
    async def emit(self, envelope: LogEnvelope) -> None:
        raise RuntimeError("async token=do-not-log")


def _logger(*sinks):
    return StructuredLogger(
        "atlas.test",
        sinks,
        actor="test-runner",
        clock=lambda: STAMP,
        default_context=TelemetryContext(
            correlation_id="corr-1",
            component="atlas.test",
            actor="test-runner",
            job_id="job-1",
            phase_run_id="phase-run-1",
            attempt_id="attempt-1",
        ),
    )


def test_golden_log_envelope_is_versioned_redacted_and_round_trips() -> None:
    sink = MemoryTelemetrySink()
    result = _logger(sink).emit(
        "phase.started",
        "phase started token=secret-value\n",
        severity=LogSeverity.INFO,
        attributes={
            "safe": "value",
            "source_path": "/private/source.bin",
            "token": "secret-value",
            "severity": "critical",
            "unlisted": "must-not-be-sent",
        },
    )

    payload = result.record.to_dict()
    assert set(payload) == {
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
    assert payload["schema_version"] == "1.0"
    assert payload["severity"] == "info"
    assert payload["code"] == "phase.started"
    assert payload["correlation_id"] == "corr-1"
    assert payload["message_template"] == "phase started token=<REDACTED>\\u000a"
    assert payload["attributes"]["token"] == "<REDACTED>"
    assert "/private/source.bin" not in repr(payload)
    assert "unlisted" not in payload["attributes"]
    assert "severity" not in payload["attributes"]
    assert LogEnvelope.from_dict(payload) == result.record


def test_golden_log_envelope_matches_published_json_schema() -> None:
    schema_path = Path(__file__).parents[1] / "atlas" / "schema" / "telemetry-envelope-v1.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    payload = _logger().emit("schema.validated", attributes={"safe": True}).record.to_dict()
    errors = sorted(Draft202012Validator(schema).iter_errors(payload), key=lambda error: list(error.path))
    assert errors == []


def test_context_headers_preserve_explicit_correlation_chain() -> None:
    context = TelemetryContext(
        correlation_id="corr-2",
        component="atlas.worker",
        actor="worker",
        causation_id="event-1",
        job_id="job-1",
        phase_id="fingerprinting",
        phase_run_id="phase-run-1",
        attempt_id="attempt-1",
        work_id="work-1",
        control_id="control-1",
        event_id="event-1",
        request_id="request-1",
    )
    assert TelemetryContext.from_headers(context.to_headers()) == context

    with pytest.raises(ValueError, match="require correlation_id"):
        TelemetryContext.from_headers({})


def test_redactor_rejects_control_injection_and_bounds_nested_values() -> None:
    redactor = Redactor(RedactionPolicy(max_attributes=2, max_collection_items=2, max_string_length=32))
    attributes = redactor.redact_attributes(
        {
            "safe": "line\nnext",
            "password": "secret",
            "source_path": "/private/source",
            "values": [1, 2, 3],
        },
        classifications={"safe": FieldClassification.SAFE},
        allow_unknown=True,
    )
    assert attributes["safe"] == "line\\u000anext"
    assert attributes["password"] == "<REDACTED>"
    assert "source_path" not in attributes  # bounded root attribute count is deterministic
    assert "/private/source" not in repr(attributes)


def test_sink_failures_are_isolated_and_do_not_leak_exception_text() -> None:
    memory = MemoryTelemetrySink()
    report = _logger(_FailingSink(), memory).emit(
        "control.accepted",
        attributes={"safe": "yes"},
    )
    assert report.sinks_attempted == 2
    assert report.sinks_succeeded == 1
    assert len(report.sink_failures) == 1
    assert "password=do-not-log" not in repr(report.sink_failures)
    assert memory.records[0].code == "control.accepted"


@pytest.mark.asyncio
async def test_async_sink_failures_are_isolated_and_service_keeps_context() -> None:
    memory = MemoryTelemetrySink()
    logger = _logger(_AsyncFailingSink(), memory)
    service = StructuredTelemetryService(logger, logger.default_context.child(work_id="work-1"))
    await service.emit("work.observed", {"safe": True})
    assert memory.records[0].work_id == "work-1"
    assert memory.records[0].correlation_id == "corr-1"


def test_error_catalog_is_complete_and_digest_compatible() -> None:
    catalog = ErrorCatalog.default()
    assert catalog.missing_categories() == ()
    restored = ErrorCatalog.from_dict(catalog.to_dict())
    assert restored.catalog_digest == catalog.catalog_digest
    assert catalog.resolve("not.registered") is catalog.require("error.unclassified")


def test_json_lines_sink_receives_only_serialized_redacted_records() -> None:
    stream = io.StringIO()
    report = _logger(JsonLinesTelemetrySink(stream)).emit(
        "diagnostic.exported",
        attributes={"token": "secret", "safe": "yes"},
    )
    assert report.delivered is True
    line = stream.getvalue()
    assert "secret" not in line
    assert "<REDACTED>" in line
    assert line.endswith("\n")


@pytest.mark.asyncio
async def test_runtime_owns_telemetry_without_global_context() -> None:
    sink = MemoryTelemetrySink()
    runtime = AtlasRuntime(":memory:", telemetry_sinks=[sink])
    assert runtime.telemetry.sinks == (sink,)
    await runtime.connect()
    await runtime.close()
    assert [record.code for record in sink.records] == ["runtime.connected", "runtime.closed"]
    assert all(record.correlation_id == "runtime:atlas.runtime" for record in sink.records)
