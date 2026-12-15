"""Compatibility, migration, and deprecation-contract tests for v0.1 inputs."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from atlas.config.legacy import DeprecationTelemetry, LegacyMigrationError, LegacyPipelineLoader
from atlas.config.loader import ConfigurationResolver


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "v0_1" / "legacy"
V1_EXAMPLE = ROOT / "examples" / "pipelines" / "pipeline-v1-valid.json"


def test_ctfd_legacy_fixture_migrates_to_deterministic_typed_definition():
    telemetry = DeprecationTelemetry()
    loader = LegacyPipelineLoader(telemetry=telemetry)
    first = loader.load_file(FIXTURES / "ctfd_pipeline.yaml")
    second = loader.load_file(FIXTURES / "ctfd_pipeline.yaml")

    assert first.legacy is True
    assert first.digest == second.digest
    assert first.definition.pipeline_id is None
    assert first.definition.source_ref == "./challenge_artifacts"
    assert first.definition.phase_configs.reconnaissance.max_depth == 16
    assert first.definition.phase_configs.controlled_extraction.max_uncompressed_bytes == 1024 * 1024 * 1024
    assert all(policy.mode.value == "enabled" for policy in first.definition.phases)
    assert first.telemetry_event["sensitive_values_logged"] is False
    assert telemetry.snapshot()["counts"]["migrate"] == 2
    assert "do-not-log-me" not in json.dumps(first.report(), sort_keys=True)


def test_legacy_subset_becomes_explicit_disabled_slots_when_safe():
    result = LegacyPipelineLoader(telemetry=DeprecationTelemetry()).normalize(
        {
            "name": "partial",
            "source_path": "./inputs",
            "phases": ["reconnaissance", "fingerprinting"],
        },
        source_path="partial.yaml",
    )

    assert [policy.phase.value for policy in result.definition.phases] == [
        "reconnaissance",
        "fingerprinting",
        "structural_discovery",
        "controlled_extraction",
        "deep_understanding",
        "review_promotion",
    ]
    assert [policy.mode.value for policy in result.definition.phases[2:]] == ["disabled"] * 4
    assert result.diff["disabled_phase_slots"] == [
        "structural_discovery",
        "controlled_extraction",
        "deep_understanding",
        "review_promotion",
    ]


def test_legacy_extraction_without_structure_is_rejected():
    with pytest.raises(LegacyMigrationError) as error:
        LegacyPipelineLoader(telemetry=DeprecationTelemetry()).load_file(FIXTURES / "doc_processing.yaml")

    assert error.value.code == "E_LEGACY_PHASE_DEPENDENCY"
    assert "controlled_extraction" in str(error.value)
    assert "structural_discovery" in error.value.expected


@pytest.mark.parametrize(
    ("continue_value", "abort_value"),
    [(True, True), (False, False)],
)
def test_contradictory_legacy_failure_flags_fail_closed(continue_value: bool, abort_value: bool):
    with pytest.raises(LegacyMigrationError) as error:
        LegacyPipelineLoader(telemetry=DeprecationTelemetry()).normalize(
            {
                "source_path": "./inputs",
                "continue_on_phase_error": continue_value,
                "abort_on_error": abort_value,
            },
            source_path="flags.yaml",
        )
    assert error.value.code == "E_LEGACY_CONFLICT"
    assert "contradictory" in str(error.value)


def test_unknown_keys_and_raw_secret_values_are_never_silently_dropped():
    loader = LegacyPipelineLoader(telemetry=DeprecationTelemetry())
    with pytest.raises(LegacyMigrationError) as unknown:
        loader.normalize({"source_path": "./inputs", "future_mode": True}, source_path="unknown.yaml")
    assert unknown.value.code == "E_LEGACY_UNSUPPORTED"
    assert unknown.value.unsupported_keys == ("future_mode",)

    with pytest.raises(LegacyMigrationError) as secret:
        loader.normalize(
            {"source_path": "./inputs", "metadata": {"api_token": "do-not-log-me"}},
            source_path="secret.yaml",
        )
    assert secret.value.code == "E_SECRET_VALUE"
    assert "do-not-log-me" not in str(secret.value)


def test_versioned_input_is_idempotent_and_not_counted_as_legacy():
    telemetry = DeprecationTelemetry()
    loader = LegacyPipelineLoader(telemetry=telemetry)
    migrated = loader.load_file(V1_EXAMPLE)
    resolved = ConfigurationResolver(environment={}).resolve(V1_EXAMPLE)

    assert migrated.legacy is False
    assert migrated.digest == resolved.digest
    assert migrated.definition.to_dict() == resolved.definition.to_dict()
    assert telemetry.snapshot()["counts"] == {}


def test_cli_migrate_supports_dry_run_and_atomic_new_output(tmp_path: Path):
    output_path = tmp_path / "migrated.json"
    command = [sys.executable, "-c", "from atlas.cli import app; app()", "pipeline", "migrate", str(FIXTURES / "ctfd_pipeline.yaml"), "--output", str(output_path)]
    completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False, timeout=15)

    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    assert report["valid"] is True
    assert report["dry_run"] is False
    assert report["written_to"] == str(output_path)
    assert output_path.exists()
    canonical = json.loads(output_path.read_text(encoding="utf-8"))
    assert canonical["schema_version"] == "1.0"
    assert canonical["phases"][0]["phase"] == "reconnaissance"

    dry_run = subprocess.run(
        [sys.executable, "-c", "from atlas.cli import app; app()", "pipeline", "migrate", str(FIXTURES / "ctfd_pipeline.yaml")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert dry_run.returncode == 0, dry_run.stderr
    assert json.loads(dry_run.stdout)["dry_run"] is True
