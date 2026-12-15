"""Golden and negative compatibility tests for legacy analyzers v0.1."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from atlas.core.job_store import JobRecord, PhaseRecord
from atlas.core.orchestrator import PipelineConfig, PipelinePhase
from atlas.config.phases import PhaseConfigSet
from atlas.phases.analysis import AnalysisPhase
from atlas.plugins.contracts import AnalysisContext, AnalysisInputRef
from atlas.plugins.legacy import (
    LegacyAnalyzerAdapter,
    LegacyMigrationError,
    LegacyOutputError,
)


def _context() -> AnalysisContext:
    return AnalysisContext(
        input=AnalysisInputRef(
            source_ref="source-root-1",
            relative_path="docs/report.txt",
            artifact_type="file",
            size_bytes=128,
        ),
        execution_id="execution-1",
        plugin_id="legacy.golden",
        plugin_version="0.1.0",
    )


class _GoldenAnalyzer:
    name = "golden-analyzer-v0"

    async def analyze(self, file_input, job):
        assert file_input.name == "report.txt"
        assert file_input.extension == ".txt"
        assert job.job_id == "execution-1"
        return {
            "severity": "high",
            "confidence": "high",
            "category": "legacy.classification",
            "observation": "legacy observation",
            "custom_field": {"ordinal": 7},
        }


@pytest.mark.asyncio
async def test_golden_legacy_result_is_normalized_without_losing_namespaced_payload() -> None:
    adapter = LegacyAnalyzerAdapter(_GoldenAnalyzer())
    findings = await adapter.analyze(_context())

    assert len(findings) == 1
    finding = findings[0]
    assert finding.plugin_id == "legacy.golden-analyzer-v0"
    assert finding.severity == "high"
    assert finding.confidence == "high"
    assert finding.category == "legacy.classification"
    assert finding.structured_data["legacy"]["custom_field"] == {"ordinal": 7}
    assert finding.structured_data["legacy"]["severity"] == "high"


@pytest.mark.asyncio
async def test_legacy_direct_path_and_job_authority_require_migration() -> None:
    class PathAnalyzer:
        name = "path-analyzer"

        async def analyze(self, file_input, job):
            return {"observation": file_input.path}

    with pytest.raises(LegacyMigrationError, match="direct source path"):
        await LegacyAnalyzerAdapter(PathAnalyzer()).analyze(_context())

    class JobAnalyzer:
        name = "job-analyzer"

        async def analyze(self, file_input, job):
            return {"observation": job.source_path}

    with pytest.raises(LegacyMigrationError, match="job source path"):
        await LegacyAnalyzerAdapter(JobAnalyzer()).analyze(_context())

    class JobMetadataAnalyzer:
        name = "job-metadata-analyzer"

        async def analyze(self, file_input, job):
            return {"observation": str(job.metadata)}

    with pytest.raises(LegacyMigrationError, match="mutable job metadata"):
        await LegacyAnalyzerAdapter(JobMetadataAnalyzer()).analyze(_context())


@pytest.mark.asyncio
async def test_large_legacy_result_remains_individual_and_lossless_within_bounds() -> None:
    class ManyAnalyzer:
        name = "many-analyzer"

        async def analyze(self, file_input, job):
            return [{"id": index, "observation": f"item-{index}"} for index in range(151)]

    findings = await LegacyAnalyzerAdapter(ManyAnalyzer()).analyze(_context())
    assert len(findings) == 151
    assert [item.structured_data["legacy"]["id"] for item in findings] == list(range(151))


@pytest.mark.asyncio
async def test_non_serializable_legacy_output_fails_with_migration_guidance() -> None:
    class OpaqueAnalyzer:
        name = "opaque-analyzer"

        async def analyze(self, file_input, job):
            return {"opaque": object()}

    with pytest.raises(LegacyOutputError, match="JSON-shaped findings"):
        await LegacyAnalyzerAdapter(OpaqueAnalyzer()).analyze(_context())


@pytest.mark.asyncio
async def test_legacy_execution_is_time_bounded() -> None:
    class SlowAnalyzer:
        name = "slow-analyzer"

        async def analyze(self, file_input, job):
            await asyncio.sleep(0.05)
            return {"observation": "late"}

    with pytest.raises(LegacyMigrationError, match="execution time"):
        await LegacyAnalyzerAdapter(SlowAnalyzer()).analyze_with_context(
            _context(),
            timeout_seconds=0.001,
        )


@pytest.mark.asyncio
async def test_analysis_phase_persists_authoritative_findings_and_marks_summary_derived(tmp_path: Path) -> None:
    source = tmp_path / "input.txt"
    source.write_text("legacy input", encoding="utf-8")

    class SummaryAnalyzer:
        name = "summary-analyzer"

        async def analyze(self, file_input, job):
            return [{"id": 1}, {"id": 2}]

    job = JobRecord.create(
        str(source),
        metadata={"discovery": {"risky_files": [str(source)], "total_files": 1}},
    )
    phase_record = PhaseRecord(
        phase_id="phase",
        job_id=job.job_id,
        phase=PipelinePhase.DEEP_UNDERSTANDING.value,
    )
    await AnalysisPhase(plugins=[SummaryAnalyzer()]).execute(
        job,
        PipelineConfig.default(str(source)),
        phase_record,
    )

    assert len(job.metadata["analysis_findings"]) == 2
    assert job.metadata["analysis"]["summary_is_authoritative"] is False
    assert job.metadata["analysis"]["authoritative_findings_key"] == "analysis_findings"
    assert job.metadata["analysis"]["authoritative_findings_count"] == 2
    assert job.metadata["analysis"]["authoritative_findings_digest"]


@pytest.mark.asyncio
async def test_analysis_phase_fails_instead_of_truncating_authoritative_findings(tmp_path: Path) -> None:
    source = tmp_path / "input.txt"
    source.write_text("legacy input", encoding="utf-8")

    class TooManyAnalyzer:
        name = "too-many-analyzer"

        async def analyze(self, file_input, job):
            return [{"id": 1}, {"id": 2}]

    job = JobRecord.create(
        str(source),
        metadata={"discovery": {"risky_files": [str(source)], "total_files": 1}},
    )
    phase_record = PhaseRecord(
        phase_id="phase",
        job_id=job.job_id,
        phase=PipelinePhase.DEEP_UNDERSTANDING.value,
    )
    config = PipelineConfig(
        pipeline_id="bounded-analysis",
        name="bounded-analysis",
        phases=[PipelinePhase.DEEP_UNDERSTANDING],
        source_path=str(source),
        phase_configs=PhaseConfigSet.from_dict({
            "deep_understanding": {"max_findings": 1},
        }),
    )

    with pytest.raises(LegacyOutputError, match="configured bound"):
        await AnalysisPhase(plugins=[TooManyAnalyzer()]).execute(job, config, phase_record)


def test_missing_legacy_identity_is_not_silently_synthesized() -> None:
    class NamelessAnalyzer:
        async def analyze(self, file_input, job):
            return {}

    with pytest.raises(LegacyMigrationError, match="plugin name is missing"):
        LegacyAnalyzerAdapter(NamelessAnalyzer())
