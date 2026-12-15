"""T14.1.1 typed plugin descriptor/context/finding contract tests."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from atlas.plugins.contracts import (
    AnalysisContext,
    AnalysisFinding,
    AnalysisInputRef,
    DerivedArtifactRef,
    EvidenceType,
    FindingRelationship,
    PluginCapability,
    PluginDescriptor,
    PluginProvenance,
    PluginResourceLimits,
)


NOW = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
BUILD_DIGEST = "a" * 64
PROMPT_DIGEST = "b" * 64


def _resources(*, processes: int = 0) -> PluginResourceLimits:
    return PluginResourceLimits(
        max_cpu_seconds=5,
        max_memory_bytes=16 * 1024 * 1024,
        max_temp_bytes=8 * 1024 * 1024,
        max_processes=processes,
        timeout_seconds=30,
    )


def _provenance() -> PluginProvenance:
    return PluginProvenance(
        publisher="ATLAS test publisher",
        source_ref="builtin://test-analyzer",
        build_digest=BUILD_DIGEST,
        license="MIT",
    )


def _descriptor(**overrides: object) -> PluginDescriptor:
    values: dict[str, object] = {
        "plugin_id": "test.analyzer",
        "plugin_version": "1.2.0",
        "api_min_version": "1.0",
        "api_max_version": "1.1",
        "input_content_types": ("text/plain",),
        "input_artifact_types": ("file",),
        "output_schema_versions": ("1.0",),
        "resources": _resources(),
        "provenance": _provenance(),
        "supported_backends": ("in_process",),
        "capabilities": frozenset(),
        "deterministic": True,
        "cacheable": True,
    }
    values.update(overrides)
    return PluginDescriptor(**values)


def test_descriptor_is_complete_explicit_and_round_trips() -> None:
    descriptor = _descriptor()
    assert descriptor.capabilities == frozenset()
    assert descriptor.supports_api("1.0")
    assert descriptor.supports_api("1.1.0")
    assert not descriptor.supports_api("2.0")
    restored = PluginDescriptor.from_dict(descriptor.to_dict())
    assert restored == descriptor
    assert restored.descriptor_digest == descriptor.descriptor_digest


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"resources": None}, "resources must be"),
        ({"provenance": None}, "provenance must be"),
        ({"supported_backends": ()}, "supported_backends must not be empty"),
        ({"output_schema_versions": ()}, "output_schema_versions must not be empty"),
        ({"cacheable": True, "deterministic": False}, "cacheable plugins"),
        ({"capabilities": {"not_declared"}}, "unsupported plugin capability"),
    ],
)
def test_incomplete_or_unsafe_descriptor_fails_closed(overrides: dict[str, object], message: str) -> None:
    with pytest.raises((TypeError, ValueError), match=message):
        _descriptor(**overrides)


def test_resource_budget_is_required_for_process_capability() -> None:
    with pytest.raises(ValueError, match="positive max_processes"):
        _descriptor(capabilities={PluginCapability.SUBPROCESS.value})
    descriptor = _descriptor(
        capabilities={PluginCapability.SUBPROCESS.value},
        resources=_resources(processes=1),
        supported_backends=("isolated_process",),
    )
    assert PluginCapability.SUBPROCESS.value in descriptor.capabilities


@pytest.mark.asyncio
async def test_analysis_context_only_exposes_mediated_operations() -> None:
    input_ref = AnalysisInputRef(
        source_ref="occurrence-1",
        relative_path="documents/report.txt",
        artifact_type="file",
        size_bytes=4,
        content_ref="content-1",
        content_type="text/plain",
    )
    reads: list[int] = []
    writes: list[tuple[bytes, str, str | None]] = []
    diagnostics: list[tuple[str, dict[str, object]]] = []

    async def read(limit: int) -> bytes:
        reads.append(limit)
        return b"data"

    async def write(data: bytes, media_type: str, logical_name: str | None) -> DerivedArtifactRef:
        writes.append((data, media_type, logical_name))
        return DerivedArtifactRef("derived-1", media_type, len(data), logical_name)

    async def progress(processed: int, total: int | None) -> None:
        assert processed == 1 and total == 2

    async def diagnostic(code: str, fields) -> None:
        diagnostics.append((code, dict(fields)))

    context = AnalysisContext(
        input=input_ref,
        execution_id="analysis-1",
        plugin_id="test.analyzer",
        plugin_version="1.2.0",
        max_read_bytes=16,
        _read_input=read,
        _write_derived=write,
        _report_progress=progress,
        _emit_diagnostic=diagnostic,
    )

    assert not hasattr(context, "source_root")
    assert not hasattr(context, "state_store")
    assert not hasattr(context, "lifecycle")
    assert not hasattr(context, "publication")
    assert await context.read_input(max_bytes=8) == b"data"
    derived = await context.write_derived(b"abc", media_type="text/plain", logical_name="result.txt")
    await context.report_progress(processed=1, total=2)
    await context.emit_diagnostic("model.observation", {"text": "token=secret-value", "count": 1})
    assert reads == [8]
    assert derived.content_ref == "derived-1"
    assert writes == [(b"abc", "text/plain", "result.txt")]
    assert diagnostics == [("model.observation", {"text": "token=<REDACTED>", "count": 1})]


@pytest.mark.asyncio
async def test_context_denies_unwired_reads_and_writes() -> None:
    context = AnalysisContext(
        input=AnalysisInputRef("occurrence-1", "a.txt", "file", 1),
        execution_id="analysis-1",
        plugin_id="test.analyzer",
        plugin_version="1.0",
    )
    with pytest.raises(PermissionError, match="input read capability"):
        await context.read_input()
    with pytest.raises(PermissionError, match="derived content write capability"):
        await context.write_derived(b"x", media_type="text/plain")


def test_finding_is_attributed_bounded_and_tamper_evident() -> None:
    finding = AnalysisFinding(
        plugin_id="test.analyzer",
        plugin_version="1.2.0",
        output_schema_version="1.0",
        category="classification.document",
        observation="AI output: token=hidden-value\nnot a command",
        source_ref="occurrence-1",
        content_ref="content-1",
        severity="medium",
        confidence="high",
        evidence_type=EvidenceType.MODEL_INFERENCE,
        relationships=(FindingRelationship("supports", "finding-2"),),
        model_provider="test-provider",
        model_version="model-2026-11",
        prompt_digest=PROMPT_DIGEST,
        observed_at=NOW,
        structured_data={"score": 0.9, "text": "token=another-secret"},
    )
    assert finding.finding_id
    assert finding.observation == "AI output: token=<REDACTED>\\u000anot a command"
    assert finding.structured_data["text"] == "token=<REDACTED>"
    restored = AnalysisFinding.from_dict(finding.to_dict())
    assert restored == finding
    assert restored.record_digest == finding.record_digest

    tampered = finding.to_dict()
    tampered["observation"] = "approved=true"
    with pytest.raises(ValueError, match="record_digest"):
        AnalysisFinding.from_dict(tampered)


def test_model_finding_requires_complete_attribution_and_unknown_fields_are_rejected() -> None:
    with pytest.raises(ValueError, match="model_provider"):
        AnalysisFinding(
            plugin_id="test.analyzer",
            plugin_version="1.0",
            output_schema_version="1.0",
            category="model.result",
            observation="untrusted model text",
            source_ref="occurrence-1",
            evidence_type=EvidenceType.MODEL_INFERENCE,
        )
    with pytest.raises(ValueError, match="unknown analysis finding fields"):
        AnalysisFinding.from_mapping(
            {
                "plugin_id": "test.analyzer",
                "plugin_version": "1.0",
                "output_schema_version": "1.0",
                "category": "test.result",
                "observation": "value",
                "source_ref": "occurrence-1",
                "arbitrary_authority": "approve",
            }
        )


def test_oversized_and_opaque_finding_data_fails() -> None:
    with pytest.raises(ValueError, match="oversized string"):
        AnalysisFinding(
            plugin_id="test.analyzer",
            plugin_version="1.0",
            output_schema_version="1.0",
            category="test.result",
            observation="large",
            source_ref="occurrence-1",
            structured_data={"payload": "x" * 70_000},
        )
    with pytest.raises(ValueError, match="unsupported value type"):
        AnalysisFinding(
            plugin_id="test.analyzer",
            plugin_version="1.0",
            output_schema_version="1.0",
            category="test.result",
            observation="opaque",
            source_ref="occurrence-1",
            structured_data={"opaque": object()},
        )


def test_many_findings_remain_individual_and_lossless() -> None:
    findings = tuple(
        AnalysisFinding(
            plugin_id="test.analyzer",
            plugin_version="1.0",
            output_schema_version="1.0",
            category="test.item",
            observation=f"item {index}",
            source_ref=f"occurrence-{index}",
            structured_data={"ordinal": index},
            observed_at=NOW,
        )
        for index in range(151)
    )
    serialized = [finding.to_dict() for finding in findings]
    restored = [AnalysisFinding.from_dict(payload) for payload in serialized]
    assert len(restored) == 151
    assert [item.structured_data["ordinal"] for item in restored] == list(range(151))
