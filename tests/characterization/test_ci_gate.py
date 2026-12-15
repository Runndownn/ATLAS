"""Self-tests for the characterization correction gate."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from .ci_gate import BaselineGateError, build_report, validate_baseline


ROOT = Path(__file__).resolve().parents[2]
BASELINE = ROOT / "tests" / "fixtures" / "characterization-baseline.json"


def test_baseline_validates_hashes_bounds_and_case_coverage():
    validated = validate_baseline(BASELINE)
    assert validated["baseline_id"] == "atlas-public-characterization-v0.1"
    assert validated["required_case_count"] == 21
    assert validated["fixture_bounds"]["max_bytes"] == 1 << 20
    assert validated["policy"]["allow_unapproved_skips"] is False


def test_ci_report_is_bounded_and_contains_capability_and_artifact_contract():
    report = build_report(BASELINE)
    assert report["report_schema"] == "characterization-ci-report-v0.1"
    assert report["capabilities"]["network_probe"] == "not-performed-by-design"
    assert report["artifacts"]["retention_policy"].startswith("failure-only")
    assert len(json.dumps(report, sort_keys=True).encode("utf-8")) <= 65536


def test_baseline_rejects_changed_source_hash(tmp_path: Path):
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    baseline["source_hashes"]["tests/characterization/faults.py"] = "0" * 64
    changed = tmp_path / "baseline.json"
    changed.write_text(json.dumps(baseline), encoding="utf-8")
    with pytest.raises(BaselineGateError, match="baseline hash mismatch"):
        validate_baseline(changed)


def test_workflow_has_read_only_permissions_and_failure_artifacts():
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8"))
    assert workflow["permissions"]["contents"] == "read"
    characterization = workflow["jobs"]["characterization"]
    assert characterization["permissions"]["contents"] == "read"
    steps = characterization["steps"]
    assert any(step.get("if") == "always()" for step in steps if isinstance(step, dict))
    assert any("test-artifacts" in str(step) for step in steps if isinstance(step, dict))


def test_required_test_modules_are_not_vacuous_or_skip_based():
    validated = validate_baseline(BASELINE)
    for relative_path in validated["required_test_paths"]:
        source = (ROOT / relative_path).read_text(encoding="utf-8")
        assert "assert " in source
        assert "pytest.skip(" not in source
        assert "pytest.importorskip(" not in source
