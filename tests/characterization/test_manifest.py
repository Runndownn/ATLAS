"""Contract tests for the versioned characterization fixture manifest."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from .manifest import (
    EXPECTED_GAPS,
    ManifestContractError,
    canonical_manifest_bytes,
    load_schema,
    normalize_for_comparison,
    validate_manifest_contract,
)


def test_schema_validates_all_baseline_fixtures(characterization_manifest):
    schema = load_schema()
    Draft202012Validator.check_schema(schema)
    errors = list(Draft202012Validator(schema).iter_errors(characterization_manifest))
    assert errors == []
    assert {gap for fixture in characterization_manifest["fixtures"] for gap in fixture["gap_ids"]} == EXPECTED_GAPS


def test_missing_gap_or_requirement_lineage_is_rejected(characterization_manifest):
    missing_gap = copy.deepcopy(characterization_manifest)
    missing_gap["fixtures"][0]["gap_ids"] = []
    with pytest.raises(ManifestContractError):
        validate_manifest_contract(missing_gap)

    missing_requirement = copy.deepcopy(characterization_manifest)
    missing_requirement["fixtures"][0]["requirement_ids"] = []
    with pytest.raises(ManifestContractError):
        validate_manifest_contract(missing_requirement)


def test_known_bad_current_expectations_are_not_target_expectations(characterization_manifest):
    for fixture in characterization_manifest["fixtures"]:
        assert fixture["expected_current"]["classification"] == "CURRENT_DEFECT"
        assert fixture["expected_current"]["evidence_status"] == "UNRESOLVED_RUNTIME_EVIDENCE"
        assert fixture["expected_target"]["classification"] == "TARGET_BEHAVIOR"
        assert fixture["change_control"]["approval_required"] is True
        assert fixture["change_control"]["correction_task_ids"]


def test_normalization_is_idempotent_and_preserves_outside_root(tmp_path: Path):
    root = tmp_path / "owned"
    sample = {
        "created_at": "2026-11-10T00:00:00Z",
        "job_id": "123e4567-e89b-12d3-a456-426614174000",
        "paths": [str(root / "inside.txt"), "/etc/atlas-outside.txt"],
        "nested": {"timestamp": "later", "value": "behaviorally significant"},
    }
    once = normalize_for_comparison(sample, temp_root=root)
    twice = normalize_for_comparison(once, temp_root=root)
    assert once == twice
    assert once["paths"] == ["<TEMP_ROOT>/inside.txt", "/etc/atlas-outside.txt"]
    assert once["nested"]["value"] == "behaviorally significant"


def test_path_escape_and_absolute_cleanup_declarations_are_rejected(characterization_manifest):
    escaped = copy.deepcopy(characterization_manifest)
    escaped["fixtures"][0]["cleanup"]["allowed_paths"] = ["../escape"]
    with pytest.raises(ManifestContractError):
        validate_manifest_contract(escaped)

    absolute = copy.deepcopy(characterization_manifest)
    absolute["fixtures"][0]["setup"]["source"]["relative_path"] = "/etc/passwd"
    with pytest.raises(ManifestContractError):
        validate_manifest_contract(absolute)


def test_fixture_provenance_and_secret_scan_are_enforced(characterization_manifest):
    secret = copy.deepcopy(characterization_manifest)
    secret["fixtures"][0]["setup"]["files"][0]["content"] = "token=not-a-real-token\n"
    with pytest.raises(ManifestContractError, match="secret-like"):
        validate_manifest_contract(secret)

    for fixture in characterization_manifest["fixtures"]:
        assert fixture["provenance"]["sanitized"] is True
        assert fixture["setup"]["network"] == "disabled"
        assert fixture["invocation"]["network"] == "disabled"


def test_capability_declarations_are_cross_platform_explicit(characterization_manifest):
    allowed = {"required", "optional", "not-required", "investigate"}
    for fixture in characterization_manifest["fixtures"]:
        capabilities = fixture["capabilities"]
        assert capabilities["platforms"]
        assert capabilities["network"] == "disabled"
        assert capabilities["symlink"] in allowed
        assert capabilities["permission_controls"] in allowed
        assert capabilities["mounts"] in allowed


def test_manifest_canonical_ordering_is_stable(characterization_manifest):
    reordered = copy.deepcopy(characterization_manifest)
    reordered["fixtures"] = list(reversed(reordered["fixtures"]))
    assert canonical_manifest_bytes(characterization_manifest) == canonical_manifest_bytes(reordered)


def test_materialization_stays_bounded_and_cleanup_is_owned(
    characterization_manifest, materialize_characterization_fixture, characterization_root
):
    fixture = characterization_manifest["fixtures"][0]
    case_root = materialize_characterization_fixture(fixture)
    assert case_root.is_dir()
    for path in case_root.rglob("*"):
        assert path.resolve().is_relative_to(case_root.resolve())
    assert (case_root / "inputs/marker.txt").read_text(encoding="utf-8") == "synthetic GAP-001\n"
    assert (characterization_root / ".atlas-characterization-root").is_file()
