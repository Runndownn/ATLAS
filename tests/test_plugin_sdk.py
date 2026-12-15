"""T23.1.3 public SDK, static validator, fixtures, and CLI tests."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from atlas.plugin_sdk import (
    AnalysisContext,
    AnalysisInputRef,
    PluginCapability,
    PluginDescriptor,
    PluginProvenance,
    PluginResourceLimits,
    build_cancellation,
    build_fixture_manifest,
)
from atlas.plugin_sdk.validation import validate_descriptor, validate_module_file, validate_runtime_plugin


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_DESCRIPTOR = ROOT / "examples" / "plugins" / "minimal_descriptor.json"
EXAMPLE_MODULE = ROOT / "examples" / "plugins" / "minimal_analyzer.py"


def _descriptor(*, capabilities: frozenset[str] = frozenset(), backends: tuple[str, ...] = ("in_process", "isolated_process")) -> PluginDescriptor:
    return PluginDescriptor(
        plugin_id="sdk.test",
        plugin_version="1.0.0",
        api_min_version="1.0",
        api_max_version="1.0",
        input_content_types=("text/plain",),
        input_artifact_types=("file",),
        output_schema_versions=("1.0",),
        resources=PluginResourceLimits(
            max_cpu_seconds=5,
            max_memory_bytes=16 * 1024 * 1024,
            max_temp_bytes=1024,
            max_processes=1 if PluginCapability.SUBPROCESS.value in capabilities else 0,
            timeout_seconds=30,
        ),
        provenance=PluginProvenance("SDK tests", "synthetic://sdk", "d" * 64),
        supported_backends=backends,
        capabilities=capabilities,
        deterministic=True,
        cacheable=True,
    )


def test_public_example_validates_without_importing_plugin_code() -> None:
    report = validate_module_file(EXAMPLE_DESCRIPTOR, EXAMPLE_MODULE)
    assert report.valid is True
    assert report.static_module is not None
    assert report.static_module.imported_modules == ("atlas.plugin_sdk",)
    assert report.static_module.blocked_imports == ()
    assert report.static_module.direct_resource_calls == ()


def test_static_validation_rejects_private_imports_and_direct_resources(tmp_path: Path) -> None:
    module = tmp_path / "hostile.py"
    module.write_text(
        "from atlas.persistence import StateStore\n"
        "import socket\n"
        "descriptor = None\n"
        "async def analyze(context):\n"
        "    open('unsafe.txt')\n",
        encoding="utf-8",
    )
    report = validate_module_file(EXAMPLE_DESCRIPTOR, module)
    codes = {item.code for item in report.issues}
    assert report.valid is False
    assert "private_import" in codes
    assert "direct_resource_access" in codes
    assert "atlas.persistence" in report.issues[0].message or any("atlas.persistence" in item.message for item in report.issues)


def test_static_validation_never_executes_module_top_level_code(tmp_path: Path) -> None:
    marker = tmp_path / "must-not-exist"
    module = tmp_path / "side_effect.py"
    module.write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('executed')\n"
        "descriptor = None\n"
        "async def analyze(context):\n    return ()\n",
        encoding="utf-8",
    )
    report = validate_module_file(EXAMPLE_DESCRIPTOR, module)
    assert report.valid is False
    assert marker.exists() is False


def test_runtime_descriptor_identity_is_checked_without_invoking_analyze() -> None:
    class RuntimePlugin:
        descriptor = _descriptor()

        async def analyze(self, context):
            raise AssertionError("SDK runtime validation must not execute analyze")

    mismatched = _descriptor().to_dict()
    mismatched["plugin_id"] = "other.plugin"
    report = validate_runtime_plugin(RuntimePlugin(), descriptor=mismatched)
    assert report.valid is False
    assert any(item.code == "runtime_descriptor_mismatch" for item in report.issues)


def test_capability_and_compatibility_failures_are_section_specific() -> None:
    network = validate_descriptor(
        _descriptor(
            capabilities=frozenset({PluginCapability.NETWORK.value}),
            backends=("in_process",),
        )
    )
    incompatible_payload = _descriptor().to_dict()
    incompatible_payload["output_schema_versions"] = ["2.0"]
    incompatible = validate_descriptor(incompatible_payload)

    assert any(item.section == "capability.network" and item.code == "capability_requires_isolation" for item in network.issues)
    assert any(item.section == "compatibility" for item in incompatible.issues)
    assert network.valid is False
    assert incompatible.valid is False


def test_fixture_manifest_and_cancellation_are_deterministic() -> None:
    first = build_fixture_manifest()
    second = build_fixture_manifest()
    assert [item.fixture_digest for item in first] == [item.fixture_digest for item in second]
    token = build_cancellation()
    assert token.is_cancelled is False
    token.cancel()
    assert token.is_cancelled is True
    token.reset()
    assert token.is_cancelled is False


@pytest.mark.asyncio
async def test_example_analyzer_uses_only_mediated_context() -> None:
    from examples.plugins.minimal_analyzer import MinimalAnalyzer

    input_ref = AnalysisInputRef(
        source_ref="synthetic://sdk/input",
        relative_path="fixture/input.txt",
        artifact_type="file",
        size_bytes=4,
        content_ref="sha256:" + "a" * 64,
        content_type="text/plain",
    )

    async def read(_: int) -> bytes:
        return b"data"

    findings = await MinimalAnalyzer().analyze(
        AnalysisContext(
            input=input_ref,
            execution_id="sdk-test",
            plugin_id="example.minimal",
            plugin_version="1.0.0",
            _read_input=read,
        )
    )
    assert len(findings) == 1
    assert findings[0].category == "example.input_observed"
    assert not hasattr(findings[0], "approve")


def test_cli_reports_machine_readable_static_validation_and_fixture_test() -> None:
    command = [
        sys.executable,
        "-c",
        "from atlas.cli import app; app()",
        "plugin",
        "test",
        str(EXAMPLE_DESCRIPTOR),
        "--module",
        str(EXAMPLE_MODULE),
        "--json",
    ]
    completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False, timeout=15)
    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    assert report["execution"] == "static_only"
    assert report["valid"] is True
    assert report["fixtures"]["fixture_count"] == 8
    assert report["report"]["report_digest"]


def test_example_passes_the_existing_registry_admission_contract() -> None:
    from atlas.plugins.discovery import PluginCandidate
    from atlas.plugins.registry import PluginRegistry, PluginState
    from examples.plugins.minimal_analyzer import DESCRIPTOR, MinimalAnalyzer

    registry = PluginRegistry.build((PluginCandidate.builtin(DESCRIPTOR, MinimalAnalyzer),))
    assert registry.state(DESCRIPTOR.plugin_id).state == PluginState.AVAILABLE.value
