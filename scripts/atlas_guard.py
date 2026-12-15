#!/usr/bin/env python3
"""Independent ATLAS execution guard.

This file deliberately imports only the Python standard library.  It is a
trusted launcher-side boundary: it resolves and verifies the target package
before invoking ``atlas`` or ``python -m atlas``.  The ATLAS application may
report provenance, but it cannot make this decision for itself.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


IDENTITY_SCHEMA = "atlas-execution-identity/v1"
REPORT_SCHEMA = "atlas-execution-guard/v1"
MODULE_NAME = "atlas"
DIST_NAME = "atlas-pipeline"


def python_version() -> str:
    return ".".join(str(part) for part in sys.version_info[:3])


def python_meets_minimum(minimum: str) -> bool:
    try:
        expected = tuple(int(part) for part in minimum.split(".")[:2])
        actual = sys.version_info[:2]
    except (AttributeError, TypeError, ValueError):
        return False
    return len(expected) == 2 and actual >= expected


def launcher_contract(path: str | None) -> dict[str, Any]:
    if not path:
        return {"status": "unverifiable", "reason": "launcher_not_found"}
    try:
        content = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {"status": "unverifiable", "reason": type(exc).__name__}
    valid = ("atlas.cli" in content and "app" in content) or "-m atlas" in content
    return {"status": "pass" if valid else "fail", "path": str(Path(path).resolve())}


def implementation_digest(package_root: Path) -> str:
    digest = hashlib.sha256()
    files: list[Path] = []
    for path in package_root.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"symlink is not a verifiable package member: {path}")
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
            files.append(path)
    for path in sorted(files, key=lambda item: item.relative_to(package_root).as_posix()):
        relative = path.relative_to(package_root).as_posix().encode("utf-8")
        data = path.read_bytes()
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def git_state(package_root: Path) -> dict[str, Any]:
    try:
        root_result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=package_root,
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
        )
        if root_result.returncode != 0:
            return {"repository_root": None, "revision": None, "dirty": None}
        root = Path(root_result.stdout.strip()).resolve()
        revision_result = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root, check=False, capture_output=True, text=True, timeout=2
        )
        relative = package_root.resolve().relative_to(root)
        status_result = subprocess.run(
            ["git", "status", "--porcelain=v1", "--untracked-files=all", "--", str(relative)],
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
        )
        if revision_result.returncode or status_result.returncode:
            return {"repository_root": str(root), "revision": None, "dirty": None}
        return {
            "repository_root": str(root),
            "revision": revision_result.stdout.strip() or None,
            "dirty": bool(status_result.stdout.strip()),
        }
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"repository_root": None, "revision": None, "dirty": None}


def load_manifest(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"expected_identity_unreadable:{type(exc).__name__}"
    if not isinstance(payload, dict) or payload.get("schema_version") != IDENTITY_SCHEMA:
        return None, "expected_identity_schema_invalid"
    expected = payload.get("expected")
    required = {"distribution_name", "distribution_version", "module_name", "implementation_digest"}
    if not isinstance(expected, dict) or not required.issubset(expected):
        return None, "expected_identity_fields_missing"
    return payload, None


def observed_identity(expected: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    module_name = str(expected["module_name"])
    distribution_name = str(expected["distribution_name"])
    errors: list[str] = []
    try:
        spec = importlib.util.find_spec(module_name)
    except (ImportError, ModuleNotFoundError, ValueError) as exc:
        spec = None
        errors.append(f"module_spec_error:{type(exc).__name__}")
    origin = str(Path(spec.origin).resolve()) if spec and spec.origin else None
    locations = list(spec.submodule_search_locations or ()) if spec else []
    package_root = Path(locations[0]).resolve() if locations else (Path(origin).parent if origin else None)
    implementation = None
    if package_root is None:
        errors.append("module_origin_unavailable")
    else:
        try:
            implementation = implementation_digest(package_root)
        except (OSError, ValueError) as exc:
            errors.append(f"implementation_digest_unavailable:{type(exc).__name__}")

    try:
        distribution = importlib.metadata.distribution(distribution_name)
        distribution_name_observed = distribution.metadata.get("Name") or distribution_name
        version = distribution.version
        location = str(Path(distribution.locate_file("")).resolve())
        direct_url = None
        try:
            raw_direct_url = distribution.read_text("direct_url.json")
            direct_url = json.loads(raw_direct_url) if raw_direct_url else None
        except (OSError, json.JSONDecodeError):
            errors.append("direct_url_unreadable")
    except importlib.metadata.PackageNotFoundError:
        distribution_name_observed = None
        version = None
        location = None
        direct_url = None
        errors.append("distribution_not_found")

    source = git_state(package_root) if package_root else {"repository_root": None, "revision": None, "dirty": None}
    return {
        "interpreter": {
            "path": str(Path(sys.executable).resolve()),
            "version": python_version(),
        },
        "module": {
            "name": module_name,
            "origin": origin,
            "package_root": str(package_root) if package_root else None,
            "implementation_digest": implementation,
        },
        "distribution": {
            "name": distribution_name_observed,
            "version": version,
            "location": location,
            "direct_url": direct_url,
        },
        "launcher": {
            "argv0": str(Path(sys.argv[0]).resolve()),
            "atlas_path": shutil.which("atlas"),
            "contract": launcher_contract(shutil.which("atlas")),
        },
        "environment": {"pythonpath_present": bool(os.environ.get("PYTHONPATH"))},
        "source": source,
    }, errors


def compare(
    expected: dict[str, Any], observed: dict[str, Any], errors: list[str], *, require_launcher: bool = False
) -> tuple[str, list[dict[str, str]]]:
    checks: list[dict[str, str]] = []
    checks.append({"name": "module_name", "status": "pass" if observed["module"]["name"] == expected["module_name"] else "fail"})
    checks.append({"name": "module_origin", "status": "pass" if observed["module"]["origin"] else "unverifiable"})
    checks.append({"name": "distribution_name", "status": "pass" if observed["distribution"]["name"] == expected["distribution_name"] else "fail"})
    checks.append({"name": "distribution_version", "status": "pass" if observed["distribution"]["version"] == expected["distribution_version"] else "fail"})
    checks.append({"name": "implementation_digest", "status": "pass" if observed["module"]["implementation_digest"] == expected["implementation_digest"] else "fail"})
    supported_python_minimum = expected.get("supported_python_minimum")
    if supported_python_minimum:
        checks.append(
            {
                "name": "supported_python_minimum",
                "status": "pass" if python_meets_minimum(str(supported_python_minimum)) else "fail",
            }
        )
    source_root = expected.get("source_root")
    source_digest = expected.get("source_content_digest")
    if source_root and source_digest:
        try:
            actual = implementation_digest(Path(source_root).resolve() / str(expected["module_name"]))
            checks.append({"name": "source_content_digest", "status": "pass" if actual == source_digest else "fail"})
        except (OSError, ValueError) as exc:
            checks.append({"name": "source_content_digest", "status": "unverifiable", "detail": type(exc).__name__})
    if observed["environment"]["pythonpath_present"]:
        checks.append({"name": "environment_override", "status": "fail"})
    if require_launcher:
        checks.append({"name": "launcher_contract", "status": observed["launcher"]["contract"]["status"]})
    if errors:
        checks.extend({"name": error.split(":", 1)[0], "status": "unverifiable", "detail": error} for error in errors)
    if any(check["status"] == "fail" for check in checks):
        return "mismatch", checks
    if any(check["status"] == "unverifiable" for check in checks):
        return "unverifiable", checks
    return "verified", checks


def validate_target(target: list[str]) -> str | None:
    if not target:
        return None
    if target[0] == "atlas":
        return None
    target_name = Path(target[0]).name
    is_python = target_name in {"python", "python3", Path(sys.executable).name} or target_name.startswith("python3.")
    if is_python and len(target) >= 2 and target[1] == "-m" and len(target) >= 3 and target[2] == MODULE_NAME:
        try:
            if Path(target[0]).is_absolute() and Path(target[0]).resolve() != Path(sys.executable).resolve():
                return "target_interpreter_mismatch"
        except OSError:
            return "target_interpreter_unverifiable"
        return None
    return "target_not_atlas_entrypoint"


def guard(manifest_path: Path, target: list[str] | None) -> tuple[int, dict[str, Any]]:
    manifest, error = load_manifest(manifest_path)
    if error or manifest is None:
        report = {"schema_version": REPORT_SCHEMA, "status": "unverifiable", "executed": False, "errors": [error or "expected_identity_missing"]}
        return 2, report
    expected = manifest["expected"]
    observed, errors = observed_identity(expected)
    target_error = validate_target(target or [])
    status, checks = compare(expected, observed, errors, require_launcher=bool(target and target[0] == "atlas"))
    report = {
        "schema_version": REPORT_SCHEMA,
        "status": status,
        "executed": False,
        "expected_identity_path": str(manifest_path.resolve()),
        "expected": expected,
        "observed": observed,
        "checks": checks,
        "errors": errors,
    }
    if target_error:
        report["errors"].append(target_error)
        report["status"] = "unverifiable"
        return 64, report
    if status != "verified":
        return 2, report
    if not target:
        return 0, report
    completed = subprocess.run(target, check=False)
    report["executed"] = True
    report["child_returncode"] = completed.returncode
    return completed.returncode, report


def write_manifest(source_root: Path, output: Path, distribution: str, version: str, module: str) -> int:
    package_root = source_root / module
    payload = {
        "schema_version": IDENTITY_SCHEMA,
        "expected": {
            "distribution_name": distribution,
            "distribution_version": version,
            "module_name": module,
            "implementation_digest": implementation_digest(package_root),
            "source_root": str(source_root),
            "source_content_digest": implementation_digest(package_root),
            "source_git_revision": git_state(package_root)["revision"],
            "source_git_dirty": git_state(package_root)["dirty"],
            "supported_python_minimum": "3.13",
        },
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(payload, sort_keys=True))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Independent ATLAS execution provenance guard")
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--json", action="store_true", help="emit only the JSON guard report")
    parser.add_argument("--write-manifest", type=Path)
    parser.add_argument("--source-root", type=Path, default=Path.cwd())
    parser.add_argument("--distribution", default=DIST_NAME)
    parser.add_argument("--version", default="0.1.0")
    parser.add_argument("--module", default=MODULE_NAME)
    parser.add_argument("target", nargs=argparse.REMAINDER, help="target after --")
    args = parser.parse_args()
    if args.write_manifest:
        return write_manifest(args.source_root.resolve(), args.write_manifest.resolve(), args.distribution, args.version, args.module)
    if args.manifest is None:
        report = {"schema_version": REPORT_SCHEMA, "status": "unverifiable", "executed": False, "errors": ["expected_identity_missing"]}
        print(json.dumps(report, sort_keys=True))
        return 2
    target = list(args.target)
    if target and target[0] == "--":
        target = target[1:]
    code, report = guard(args.manifest.resolve(), target)
    print(json.dumps(report, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
