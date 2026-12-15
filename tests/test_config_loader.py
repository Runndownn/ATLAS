"""Safe loading, merge, digest, and preflight tests for v1 configuration."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from atlas.config.loader import ConfigurationError, ConfigurationResolver


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"


def _write(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    return path


@pytest.mark.parametrize("name", ["ctfd_pipeline.yaml", "doc_processing.yaml"])
def test_migrated_examples_resolve_to_v1(name: str):
    resolved = ConfigurationResolver(environment={}).resolve(EXAMPLES / name)
    assert resolved.definition.schema_version == "1.0"
    assert len(resolved.definition.phases) == 6
    assert len(resolved.digest) == 64


def test_equivalent_normalized_documents_have_identical_digests(tmp_path: Path):
    first = _write(
        tmp_path / "first.yaml",
        """schema_version: '1.0'\nname: same\nsource_ref: ./inputs\nmetadata: {}\nfailure_policy: abort\nphases:\n  - {phase: reconnaissance, mode: enabled, required: true}\n  - {phase: fingerprinting, mode: enabled, required: true}\n  - {phase: structural_discovery, mode: enabled, required: true}\n  - {phase: controlled_extraction, mode: enabled, required: true}\n  - {phase: deep_understanding, mode: enabled, required: true}\n  - {phase: review_promotion, mode: enabled, required: true}\n""",
    )
    second = _write(
        tmp_path / "second.yaml",
        """failure_policy: abort\nphases:\n  - {required: true, mode: enabled, phase: reconnaissance}\n  - {required: true, mode: enabled, phase: fingerprinting}\n  - {required: true, mode: enabled, phase: structural_discovery}\n  - {required: true, mode: enabled, phase: controlled_extraction}\n  - {required: true, mode: enabled, phase: deep_understanding}\n  - {required: true, mode: enabled, phase: review_promotion}\nmetadata: {}\nsource_ref: ./inputs\nname: same\nschema_version: '1.0'\n""",
    )
    assert ConfigurationResolver(environment={}).resolve(first).digest == ConfigurationResolver(environment={}).resolve(second).digest


def test_merge_precedence_is_defaults_file_environment_then_cli(tmp_path: Path):
    path = _write(
        tmp_path / "definition.json",
        json.dumps(
            {
                "schema_version": "1.0",
                "name": "file-name",
                "source_ref": "./inputs",
                "metadata": {},
                "failure_policy": "abort",
                "phases": [
                    {"phase": phase, "mode": "enabled", "required": True}
                    for phase in (
                        "reconnaissance",
                        "fingerprinting",
                        "structural_discovery",
                        "controlled_extraction",
                        "deep_understanding",
                        "review_promotion",
                    )
                ],
            }
        ),
    )
    resolved = ConfigurationResolver(environment={
        "ATLAS__NAME": "environment-name",
        "ATLAS__FAILURE_POLICY": "continue",
    }).resolve(
        path,
        defaults={"metadata": {"default": True}},
        cli_overrides={"name": "cli-name"},
    )
    assert resolved.definition.name == "cli-name"
    assert resolved.definition.failure_policy.value == "continue"
    assert resolved.definition.metadata["default"] is True


def test_duplicate_keys_aliases_and_unsafe_tags_fail_closed(tmp_path: Path):
    resolver = ConfigurationResolver(environment={})
    duplicate = _write(tmp_path / "duplicate.yaml", "name: one\nname: two\n")
    duplicate_json = _write(tmp_path / "duplicate.json", '{"name":"one","name":"two"}')
    alias = _write(tmp_path / "alias.yaml", "name: &name one\nsource_ref: *name\n")
    unsafe = _write(tmp_path / "unsafe.yaml", "name: !!python/object:builtins.str one\n")
    for path, code in (
        (duplicate, "E_DUPLICATE_KEY"),
        (duplicate_json, "E_DUPLICATE_KEY"),
        (alias, "E_UNSAFE_YAML"),
        (unsafe, "E_UNSAFE_YAML"),
    ):
        with pytest.raises(ConfigurationError) as error:
            resolver.resolve(path)
        assert error.value.code == code
        assert str(error.value).startswith(code)


def test_secret_references_are_digest_safe_and_raw_values_are_rejected(tmp_path: Path):
    source = EXAMPLES / "pipelines" / "pipeline-v1-valid.json"
    payload = json.loads(source.read_text(encoding="utf-8"))
    payload["metadata"] = {"api_token": "${SECRET:ATLAS_TOKEN}"}
    reference_path = _write(tmp_path / "reference.json", json.dumps(payload))
    resolved = ConfigurationResolver(environment={}).resolve(reference_path)
    assert resolved.definition.metadata["api_token"] == "<SECRET_REF:ATLAS_TOKEN>"
    assert "ATLAS_TOKEN" in resolved.definition.canonical_json()
    assert "real-secret" not in resolved.definition.canonical_json()

    payload["metadata"]["api_token"] = "real-secret"
    raw_path = _write(tmp_path / "raw-secret.json", json.dumps(payload))
    with pytest.raises(ConfigurationError, match="E_SECRET_VALUE"):
        ConfigurationResolver(environment={}).resolve(raw_path)


def test_invalid_configuration_has_no_state_store_side_effect(tmp_path: Path):
    invalid = _write(tmp_path / "invalid.json", '{"schema_version":"1.0","name":"bad"}')
    with pytest.raises(ConfigurationError):
        ConfigurationResolver(environment={}).resolve(invalid)
    assert not (tmp_path / "atlas_jobs.db").exists()


def test_invalid_typed_phase_configuration_has_stable_schema_diagnostic(tmp_path: Path):
    payload = json.loads((EXAMPLES / "pipelines" / "pipeline-v1-valid.json").read_text(encoding="utf-8"))
    payload["phase_configs"]["fingerprinting"]["chunk_size"] = 0
    path = _write(tmp_path / "invalid-phase-config.json", json.dumps(payload))

    with pytest.raises(ConfigurationError) as error:
        ConfigurationResolver(environment={}).resolve(path)

    assert error.value.code == "E_SCHEMA"
    assert error.value.source == str(path)
    assert error.value.expected == "PipelineDefinitionV1"
    assert "fingerprinting.chunk_size" in str(error.value)


def test_cli_preflight_returns_digest_without_creating_a_job(tmp_path: Path):
    pipeline = EXAMPLES / "pipelines" / "pipeline-v1-skipped.json"
    completed = subprocess.run(
        [sys.executable, "-c", "from atlas.cli import app; app()", "pipeline", "preflight", str(pipeline)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr
    output = json.loads(completed.stdout)
    assert output["valid"] is True
    assert len(output["digest"]) == 64
    assert not list(tmp_path.iterdir())
