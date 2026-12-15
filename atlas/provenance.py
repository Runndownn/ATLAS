"""Machine-readable ATLAS execution provenance diagnostics.

This module is intentionally diagnostic only.  The independent pre-execution
boundary lives in ``scripts/atlas_guard.py`` and must not be replaced by this
application-internal report.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any


SCHEMA_VERSION = "atlas-execution-provenance/v1"
DEFAULT_DISTRIBUTION = "atlas-pipeline"
DEFAULT_MODULE = "atlas"


def _python_version() -> str:
    return ".".join(str(part) for part in sys.version_info[:3])


def _python_meets_minimum(minimum: str) -> bool:
    try:
        expected = tuple(int(part) for part in minimum.split(".")[:2])
        actual = sys.version_info[:2]
    except (AttributeError, TypeError, ValueError):
        return False
    return len(expected) == 2 and actual >= expected


def _implementation_digest(package_root: Path) -> str:
    """Hash package content by stable relative names and exact bytes."""

    digest = hashlib.sha256()
    files: list[Path] = []
    for path in package_root.rglob("*"):
        if path.is_symlink():
            raise OSError(f"symlink is not a verifiable package member: {path}")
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


def _git_state(package_root: Path) -> dict[str, Any]:
    """Read Git identity without treating Git as the package identity."""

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
        repository_root = Path(root_result.stdout.strip()).resolve()
        revision_result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repository_root,
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
        )
        relative_package = package_root.resolve().relative_to(repository_root)
        status_result = subprocess.run(
            ["git", "status", "--porcelain=v1", "--untracked-files=all", "--", str(relative_package)],
            cwd=repository_root,
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
        )
        if revision_result.returncode != 0 or status_result.returncode != 0:
            return {"repository_root": str(repository_root), "revision": None, "dirty": None}
        return {
            "repository_root": str(repository_root),
            "revision": revision_result.stdout.strip() or None,
            "dirty": bool(status_result.stdout.strip()),
        }
    except (OSError, subprocess.SubprocessError, ValueError):
        return {"repository_root": None, "revision": None, "dirty": None}


def _package_root(module_name: str) -> tuple[Path | None, str | None, str | None]:
    try:
        spec = importlib.util.find_spec(module_name)
    except (ImportError, ModuleNotFoundError, ValueError) as exc:
        return None, None, f"module_spec_error:{type(exc).__name__}"
    if spec is None or spec.origin is None:
        return None, None, "module_origin_unavailable"
    origin = Path(spec.origin).resolve()
    locations = list(spec.submodule_search_locations or ())
    root = Path(locations[0]).resolve() if locations else origin.parent
    return root, str(origin), None


def _distribution_metadata(distribution_name: str) -> dict[str, Any]:
    try:
        distribution = importlib.metadata.distribution(distribution_name)
    except importlib.metadata.PackageNotFoundError:
        return {"name": None, "version": None, "direct_url": None, "error": "distribution_not_found"}
    direct_url = None
    try:
        raw_direct_url = distribution.read_text("direct_url.json")
        if raw_direct_url:
            direct_url = json.loads(raw_direct_url)
    except (OSError, json.JSONDecodeError):
        direct_url = {"error": "direct_url_unreadable"}
    return {
        "name": distribution.metadata.get("Name") or distribution_name,
        "version": distribution.version,
        "direct_url": direct_url,
        "location": str(Path(distribution.locate_file("")).resolve()),
    }


def _load_expected(path: str | os.PathLike[str] | None) -> tuple[dict[str, Any] | None, str | None]:
    if path is None:
        return None, "expected_identity_missing"
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"expected_identity_unreadable:{type(exc).__name__}"
    if not isinstance(payload, dict) or payload.get("schema_version") != "atlas-execution-identity/v1":
        return None, "expected_identity_schema_invalid"
    expected = payload.get("expected")
    if not isinstance(expected, dict):
        return None, "expected_identity_fields_missing"
    required = {"distribution_name", "distribution_version", "module_name", "implementation_digest"}
    if not required.issubset(expected):
        return None, "expected_identity_fields_missing"
    return payload, None


def build_provenance_report(
    *,
    expected_path: str | os.PathLike[str] | None = None,
    distribution_name: str = DEFAULT_DISTRIBUTION,
    module_name: str = DEFAULT_MODULE,
) -> dict[str, Any]:
    """Return a stable observed/expected provenance report.

    The report never authorizes execution.  ``status=verified`` means the
    supplied expected identity matched the observed package; the independent
    guard remains the enforcement point.
    """

    expected_payload, expected_error = _load_expected(expected_path)
    if expected_payload is not None:
        expected = expected_payload["expected"]
        distribution_name = str(expected["distribution_name"])
        module_name = str(expected["module_name"])
    package_root, module_origin, module_error = _package_root(module_name)
    distribution = _distribution_metadata(distribution_name)
    observed: dict[str, Any] = {
        "interpreter": {
            "path": str(Path(sys.executable).resolve()),
            "version": _python_version(),
        },
        "argv0": str(Path(sys.argv[0]).resolve()) if sys.argv and sys.argv[0] else None,
        "module": {
            "name": module_name,
            "origin": module_origin,
            "package_root": str(package_root) if package_root else None,
            "implementation_digest": None,
        },
        "distribution": distribution,
        "environment": {"pythonpath_present": bool(os.environ.get("PYTHONPATH"))},
        "source": {"repository_root": None, "revision": None, "dirty": None},
    }
    errors: list[str] = []
    if module_error:
        errors.append(module_error)
    if package_root is not None:
        try:
            observed["module"]["implementation_digest"] = _implementation_digest(package_root)
            observed["source"] = _git_state(package_root)
        except (OSError, ValueError) as exc:
            errors.append(f"implementation_digest_unavailable:{type(exc).__name__}")
    if distribution.get("error"):
        errors.append(str(distribution["error"]))

    checks: list[dict[str, str]] = []
    if expected_error:
        checks.append({"name": "expected_identity", "status": "unverifiable", "detail": expected_error})
    elif expected_payload is not None:
        expected = expected_payload["expected"]
        checks.extend(
            [
                {
                    "name": "module_name",
                    "status": "pass" if observed["module"]["name"] == expected["module_name"] else "fail",
                },
                {
                    "name": "distribution_name",
                    "status": "pass" if observed["distribution"]["name"] == expected["distribution_name"] else "fail",
                },
                {
                    "name": "distribution_version",
                    "status": "pass" if observed["distribution"]["version"] == expected["distribution_version"] else "fail",
                },
                {
                    "name": "implementation_digest",
                    "status": "pass"
                    if observed["module"]["implementation_digest"] == expected["implementation_digest"]
                    else "fail",
                },
            ]
        )
        supported_python_minimum = expected.get("supported_python_minimum")
        if supported_python_minimum:
            checks.append(
                {
                    "name": "supported_python_minimum",
                    "status": "pass" if _python_meets_minimum(str(supported_python_minimum)) else "fail",
                }
            )
        source_root = expected.get("source_root")
        source_digest = expected.get("source_content_digest")
        if source_root and source_digest:
            try:
                actual_source_digest = _implementation_digest(Path(source_root).resolve() / module_name)
                checks.append(
                    {
                        "name": "source_content_digest",
                        "status": "pass" if actual_source_digest == source_digest else "fail",
                    }
                )
            except (OSError, ValueError) as exc:
                checks.append(
                    {
                        "name": "source_content_digest",
                        "status": "unverifiable",
                        "detail": type(exc).__name__,
                    }
                )
        if os.environ.get("PYTHONPATH"):
            checks.append({"name": "environment_override", "status": "fail"})

    status = "verified"
    if errors or any(check["status"] in {"fail", "unverifiable"} for check in checks):
        status = "unverifiable" if any(check["status"] == "unverifiable" for check in checks) or errors else "mismatch"
    return {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "diagnostic_only": True,
        "expected_identity_path": str(Path(expected_path).resolve()) if expected_path else None,
        "observed": observed,
        "checks": checks,
        "errors": errors,
    }


def create_expected_identity(
    *,
    source_root: str | os.PathLike[str],
    distribution_name: str = DEFAULT_DISTRIBUTION,
    distribution_version: str = "0.1.0",
    module_name: str = DEFAULT_MODULE,
    supported_python_minimum: str = "3.13",
) -> dict[str, Any]:
    """Create a content-bound identity manifest from a selected source tree."""

    root = Path(source_root).resolve()
    package_root = root / module_name
    if not package_root.is_dir():
        raise ValueError(f"package directory not found: {package_root}")
    git = _git_state(package_root)
    digest = _implementation_digest(package_root)
    return {
        "schema_version": "atlas-execution-identity/v1",
        "expected": {
            "distribution_name": distribution_name,
            "distribution_version": distribution_version,
            "module_name": module_name,
            "implementation_digest": digest,
            "source_root": str(root),
            "source_content_digest": digest,
            "source_git_revision": git["revision"],
            "source_git_dirty": git["dirty"],
            "supported_python_minimum": supported_python_minimum,
        },
    }
