"""T22.1.4 backend and isolation-matrix conformance gates."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from atlas.execution import InProcessBackend, WorkResultStatus
from atlas.plugins.contracts import AnalysisFinding as PluginFinding

from .conformance import ConformanceTarget, run_target
from .fixtures import build_registry, build_spec, descriptor as fixture_descriptor
from .hostile_plugins.child import SUPPORTED_BEHAVIORS
from .test_subprocess import _backend


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


def _in_process_target() -> tuple[InProcessBackend, object]:
    registry = build_registry()
    return InProcessBackend(registry), build_spec(registry, work_id="work-inprocess-conformance")


def _isolated_target() -> tuple[object, object]:
    backend, spec, _ = _backend()
    return backend, spec


@pytest.mark.asyncio
async def test_trusted_and_isolated_backends_pass_the_same_mandatory_gate() -> None:
    in_process, isolated = await asyncio.gather(
        run_target(ConformanceTarget("in_process", _in_process_target)),
        run_target(ConformanceTarget("isolated_process", _isolated_target)),
    )

    assert in_process.mandatory_passed is True
    assert isolated.mandatory_passed is True
    assert dict(in_process.cases) == dict(isolated.cases)
    assert in_process.backend_id != isolated.backend_id
    assert "cpu_budget_enforcement" in in_process.unsupported_controls
    assert "memory_budget_enforcement" in isolated.unsupported_controls


@pytest.mark.asyncio
async def test_inprocess_and_isolated_results_share_normalized_finding_shape() -> None:
    class FindingAnalyzer:
        descriptor = fixture_descriptor()

        async def analyze(self, context):
            return (
                PluginFinding(
                    plugin_id=context.plugin_id,
                    plugin_version=context.plugin_version,
                    output_schema_version="1.0",
                    category="execution.result",
                    observation="same normalized finding",
                    source_ref=context.input.source_ref,
                ),
            )

    in_registry = build_registry(FindingAnalyzer)
    in_process_result = await InProcessBackend(in_registry).submit(
        build_spec(in_registry, work_id="work-normalized-inprocess")
    )
    isolated_backend, isolated_spec, _ = _backend(include_finding=True)
    isolated_result = await isolated_backend.submit(isolated_spec)

    assert in_process_result.status == WorkResultStatus.SUCCEEDED.value
    assert isolated_result.status == WorkResultStatus.SUCCEEDED.value
    assert len(in_process_result.findings) == len(isolated_result.findings) == 1

    comparable_fields = (
        "output_schema_version",
        "category",
        "observation",
        "severity",
        "confidence",
        "evidence_type",
        "content_ref",
        "relationships",
        "tool_version",
        "model_provider",
        "model_version",
        "prompt_digest",
        "structured_data",
    )
    assert {
        field: in_process_result.findings[0][field]
        for field in comparable_fields
    } == {
        field: isolated_result.findings[0][field]
        for field in comparable_fields
    }
    assert in_process_result.usage.findings == len(in_process_result.findings)
    assert isolated_result.usage.findings == len(isolated_result.findings)


def test_hostile_corpus_is_versioned_by_the_process_supervisor_test_surface() -> None:
    expected = {
        "crash",
        "noise",
        "echo",
        "forged_hello",
        "valid_hang",
        "stderr_flood",
        "stdout_flood",
        "fork",
        "ignore_term",
        "hang",
        "memory_flood",
        "temp_flood",
        "network_probe",
        "secret_probe",
    }
    assert set(SUPPORTED_BEHAVIORS) == expected
    assert len(SUPPORTED_BEHAVIORS) == len(expected)


def test_isolation_matrix_report_is_bounded_and_truthful(tmp_path: Path) -> None:
    output = tmp_path / "plugin-isolation.json"
    completed = subprocess.run(
        [sys.executable, "scripts/run_plugin_isolation_matrix.py", "--output", str(output)],
        cwd=REPOSITORY_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["schema_version"] == "1.0"
    assert report["overall_status"] == "not_run"
    assert report["platform"]["kernel_release"]
    assert len(report["plugin"]["fixture_sha256"]) == 64
    assert len(report["hostile_fixture_corpus"]) == len(SUPPORTED_BEHAVIORS)
    assert report["test_lane"]["status"] == "not_run"
    assert len(report["report_digest"]) == 64
    assert all(
        item["status"] in {"enforced", "monitored", "unavailable", "not_requested"}
        for item in report["control_matrix"]["plan"]["controls"]
    )
