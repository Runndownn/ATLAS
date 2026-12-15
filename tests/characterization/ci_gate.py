"""Validate and publish the ATLAS characterization correction gate."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import platform
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BASELINE = REPOSITORY_ROOT / "tests" / "fixtures" / "characterization-baseline.json"
MAX_REPORT_BYTES = 64 * 1024


class BaselineGateError(ValueError):
    """Raised when the characterization correction gate is not satisfied."""


def _canonical_json(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(64 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _relative_path(repository_root: Path, value: str, *, field: str) -> Path:
    if not isinstance(value, str) or not value or Path(value).is_absolute():
        raise BaselineGateError(f"{field} must be a non-empty relative path")
    candidate = (repository_root / value).resolve(strict=False)
    try:
        candidate.relative_to(repository_root.resolve(strict=False))
    except ValueError as exc:
        raise BaselineGateError(f"{field} escapes the repository root") from exc
    return candidate


def _load_json(path: Path) -> Mapping[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BaselineGateError(f"cannot load JSON {path}: {exc}") from exc
    if not isinstance(value, Mapping):
        raise BaselineGateError(f"JSON root must be an object: {path}")
    return value


def _assert_test_module_has_assertions(path: Path) -> None:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError) as exc:
        raise BaselineGateError(f"cannot inspect characterization module {path}: {exc}") from exc
    if not any(isinstance(node, ast.Assert) for node in ast.walk(tree)):
        raise BaselineGateError(f"characterization module has no assertions: {path}")
    source = path.read_text(encoding="utf-8")
    forbidden_skip_markers = ("pytest.skip(", "pytest.importorskip(", "@pytest.mark.skip")
    if any(marker in source for marker in forbidden_skip_markers):
        raise BaselineGateError(
            f"unapproved skip marker in characterization module: {path}; "
            "record capability-limited investigations in the manifest instead"
        )


def validate_baseline(baseline_path: Path, *, repository_root: Path = REPOSITORY_ROOT) -> dict[str, Any]:
    """Validate baseline lineage, bounds, source hashes, and correction policy."""

    baseline = dict(_load_json(baseline_path))
    if baseline.get("schema_version") != "characterization-baseline-v0.1":
        raise BaselineGateError("unsupported characterization baseline schema")
    if baseline.get("baseline_id") != "atlas-public-characterization-v0.1":
        raise BaselineGateError("unsupported public characterization baseline")

    policy = baseline.get("policy")
    if not isinstance(policy, Mapping):
        raise BaselineGateError("baseline policy is required")
    if policy.get("allow_unapproved_skips") is not False:
        raise BaselineGateError("unapproved characterization skips must be disabled")
    if policy.get("max_report_bytes", 0) > MAX_REPORT_BYTES:
        raise BaselineGateError("report bound exceeds the gate maximum")

    required_paths = baseline.get("required_test_paths")
    if not isinstance(required_paths, list) or not required_paths:
        raise BaselineGateError("required_test_paths must be a non-empty list")
    for index, relative_path in enumerate(required_paths):
        path = _relative_path(repository_root, relative_path, field=f"required_test_paths[{index}]")
        if not path.is_file():
            raise BaselineGateError(f"required characterization path is missing: {relative_path}")
        _assert_test_module_has_assertions(path)

    source_hashes = baseline.get("source_hashes")
    if not isinstance(source_hashes, Mapping) or not source_hashes:
        raise BaselineGateError("source_hashes are required for correction lineage")
    observed_hashes: dict[str, str] = {}
    for relative_path, expected_hash in source_hashes.items():
        path = _relative_path(repository_root, relative_path, field="source_hashes path")
        if not path.is_file():
            raise BaselineGateError(f"hashed baseline path is missing: {relative_path}")
        observed_hash = _sha256(path)
        observed_hashes[relative_path] = observed_hash
        if observed_hash != expected_hash:
            raise BaselineGateError(
                f"baseline hash mismatch for {relative_path}: expected {expected_hash}, observed {observed_hash}"
            )

    manifest_relative = baseline.get("adversarial_manifest")
    manifest_path = _relative_path(repository_root, manifest_relative, field="adversarial_manifest")
    manifest = _load_json(manifest_path)
    cases = manifest.get("cases")
    expected_cases = baseline.get("required_case_ids")
    if not isinstance(cases, list) or not isinstance(expected_cases, list):
        raise BaselineGateError("adversarial case declarations are required")
    observed_cases = [case.get("case_id") for case in cases if isinstance(case, Mapping)]
    if observed_cases != expected_cases:
        raise BaselineGateError("adversarial case ordering or coverage changed without baseline review")
    safety_policy = manifest.get("safety_policy")
    bounds = baseline.get("fixture_bounds")
    if not isinstance(safety_policy, Mapping) or not isinstance(bounds, Mapping):
        raise BaselineGateError("fixture safety bounds are required")
    for key in ("max_bytes", "max_members", "max_depth", "max_runtime_seconds"):
        if safety_policy.get(key) != bounds.get(key):
            raise BaselineGateError(f"fixture bound mismatch for {key}")
    if safety_policy.get("network") != "disabled":
        raise BaselineGateError("characterization fixtures must have network disabled")

    commands = baseline.get("required_commands")
    if not isinstance(commands, list) or not commands:
        raise BaselineGateError("required validation commands are required")
    correction = baseline.get("correction_policy")
    if not isinstance(correction, Mapping) or not correction.get("target_expectation_updates_require"):
        raise BaselineGateError("target expectation correction lineage is required")

    return {
        "schema_version": baseline["schema_version"],
        "baseline_id": baseline["baseline_id"],
        "required_test_paths": required_paths,
        "source_hashes": observed_hashes,
        "adversarial_manifest": manifest_relative,
        "required_case_count": len(observed_cases),
        "required_case_ids": observed_cases,
        "fixture_bounds": dict(bounds),
        "required_commands": commands,
        "policy": dict(policy),
        "correction_policy": dict(correction),
    }


def capability_report() -> dict[str, Any]:
    """Report capabilities without network access or persistent test files."""

    with tempfile.TemporaryDirectory(prefix="atlas-characterization-capability-") as temporary:
        root = Path(temporary)
        link = root / "link"
        try:
            link.symlink_to(root / "target")
        except (OSError, NotImplementedError):
            symlink_supported = False
        else:
            symlink_supported = link.is_symlink()
    return {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "os_name": platform.system(),
        "symlink_supported": symlink_supported,
        "network_probe": "not-performed-by-design",
        "archive_formats": ["zip", "tar"],
    }


def build_report(baseline_path: Path, *, repository_root: Path = REPOSITORY_ROOT) -> dict[str, Any]:
    validated = validate_baseline(baseline_path, repository_root=repository_root)
    report = {
        "report_schema": "characterization-ci-report-v0.1",
        "baseline_path": baseline_path.resolve().relative_to(repository_root.resolve()).as_posix(),
        "baseline_sha256": _sha256(baseline_path),
        "validated": validated,
        "capabilities": capability_report(),
        "artifacts": {
            "junit_xml": "test-artifacts/characterization-junit.xml",
            "normalized_evidence": "test-artifacts/characterization-report.json",
            "retention_policy": "failure-only, bounded, redacted, no secrets",
        },
    }
    encoded = _canonical_json(report)
    max_bytes = int(validated["policy"].get("max_report_bytes", MAX_REPORT_BYTES))
    if len(encoded) > max_bytes:
        raise BaselineGateError(f"characterization report exceeds {max_bytes} bytes")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        report = build_report(args.baseline.resolve(), repository_root=REPOSITORY_ROOT)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_bytes(_canonical_json(report))
    except (BaselineGateError, OSError) as exc:
        print(f"characterization gate failed: {exc}", file=sys.stderr)
        return 1
    print(f"characterization gate passed: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
