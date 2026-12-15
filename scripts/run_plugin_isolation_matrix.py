#!/usr/bin/env python3
"""Run and receipt the bounded ATLAS plugin-isolation conformance matrix.

The report is intentionally useful in report-only mode.  ``--run-tests`` adds
the bounded pytest lane for the current host, while unsupported operating
system controls remain explicit reduced-assurance evidence instead of being
represented as successful enforcement.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

_IMPORT_ERROR: str | None = None
try:
    from atlas.execution import (  # noqa: E402
        ExecutionResourceBudget,
        ProcessEnforcementPolicy,
        tree_termination_capability,
    )
    from tests.execution.hostile_plugins.child import SUPPORTED_BEHAVIORS  # noqa: E402
except Exception as exc:  # pragma: no cover - platform import boundary
    _IMPORT_ERROR = f"{type(exc).__name__}: {str(exc)[:128]}"
    SUPPORTED_BEHAVIORS = ()


REPORT_SCHEMA_VERSION = "1.0"
FIXTURE_PATH = Path("tests/execution/hostile_plugins/child.py")
MATRIX_LANES = ("linux", "macos", "windows")

_FIXTURE_METADATA: dict[str, dict[str, Any]] = {
    "crash": {
        "threat": "early_process_exit",
        "assertions": ("terminal_failure", "reaped_process"),
        "platforms": MATRIX_LANES,
    },
    "noise": {
        "threat": "unframed_stdout",
        "assertions": ("protocol_rejection", "bounded_error"),
        "platforms": MATRIX_LANES,
    },
    "echo": {
        "threat": "reference_valid_transport",
        "assertions": ("strict_framing", "reaped_process"),
        "platforms": MATRIX_LANES,
    },
    "forged_hello": {
        "threat": "identity_forgery",
        "assertions": ("identity_rejection", "tree_cleanup"),
        "platforms": MATRIX_LANES,
    },
    "valid_hang": {
        "threat": "protocol_timeout",
        "assertions": ("bounded_termination", "tree_cleanup"),
        "platforms": MATRIX_LANES,
    },
    "stderr_flood": {
        "threat": "stderr_resource_exhaustion",
        "assertions": ("bounded_stderr_drain", "tree_cleanup"),
        "platforms": MATRIX_LANES,
    },
    "stdout_flood": {
        "threat": "stdout_resource_exhaustion",
        "assertions": ("bounded_output", "tree_cleanup"),
        "platforms": MATRIX_LANES,
    },
    "fork": {
        "threat": "process_tree_escape",
        "assertions": ("group_termination", "no_orphan"),
        "platforms": ("linux", "macos"),
    },
    "ignore_term": {
        "threat": "termination_resistance",
        "assertions": ("kill_escalation", "reaped_process"),
        "platforms": MATRIX_LANES,
    },
    "hang": {
        "threat": "lifecycle_hang",
        "assertions": ("bounded_termination", "resource_receipt"),
        "platforms": MATRIX_LANES,
    },
    "memory_flood": {
        "threat": "memory_budget_exhaustion",
        "assertions": ("memory_measurement", "exceeded_control"),
        "platforms": ("linux", "macos"),
    },
    "temp_flood": {
        "threat": "temporary_storage_exhaustion",
        "assertions": ("temp_measurement", "exceeded_control"),
        "platforms": MATRIX_LANES,
    },
    "network_probe": {
        "threat": "undeclared_network_access",
        "assertions": ("capability_matrix", "bounded_probe"),
        "platforms": MATRIX_LANES,
    },
    "secret_probe": {
        "threat": "secret_environment_inheritance",
        "assertions": ("secret_noninheritance", "clean_exit"),
        "platforms": MATRIX_LANES,
    },
}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical_digest(document: object) -> str:
    encoded = json.dumps(
        document,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _bounded_text(value: object, *, maximum: int = 256) -> str:
    text = " ".join(str(value).split())
    return text[:maximum] or "unknown"


def _current_lane(system: str) -> str:
    return {
        "Linux": "linux",
        "Darwin": "macos",
        "Windows": "windows",
    }.get(system, "other")


def _platform_record() -> dict[str, str]:
    system = _bounded_text(platform.system())
    return {
        "system": system,
        "lane": _current_lane(system),
        "os_name": _bounded_text(os.name),
        "sys_platform": _bounded_text(sys.platform),
        "kernel_release": _bounded_text(platform.release()),
        "kernel_version": _bounded_text(platform.version(), maximum=512),
        "machine": _bounded_text(platform.machine()),
        "python_version": _bounded_text(platform.python_version()),
        "python_implementation": _bounded_text(platform.python_implementation()),
        "python_build": _bounded_text(" ".join(platform.python_build())),
        "python_executable": Path(sys.executable).name,
    }


def _pytest_version() -> str:
    try:
        return importlib.metadata.version("pytest")
    except importlib.metadata.PackageNotFoundError:
        return "unavailable"


def _fixture_corpus(fixture_digest: str) -> list[dict[str, Any]]:
    corpus: list[dict[str, Any]] = []
    for behavior in SUPPORTED_BEHAVIORS:
        metadata = _FIXTURE_METADATA.get(behavior)
        if metadata is None:
            raise RuntimeError(f"fixture {behavior!r} is missing matrix metadata")
        corpus.append({
            "fixture_id": behavior,
            "source_path": FIXTURE_PATH.as_posix(),
            "fixture_sha256": fixture_digest,
            "bounded": True,
            "threat": metadata["threat"],
            "assertions": list(metadata["assertions"]),
            "platforms": list(metadata["platforms"]),
            "test_surface": "tests/execution/test_process_supervisor.py",
        })
    return corpus


def _control_matrix() -> dict[str, Any]:
    budget = ExecutionResourceBudget(
        max_cpu_seconds=2,
        max_wall_seconds=10,
        max_memory_bytes=1024 * 1024,
        max_output_bytes=4096,
        max_temp_bytes=1024,
        max_processes=1,
        max_findings=10,
        max_diagnostics=10,
    )
    tree = tree_termination_capability()
    declared_capabilities = frozenset({"network", "tool", "secret_reference"})
    plan = ProcessEnforcementPolicy(
        required_controls=frozenset({"wall_seconds", "output_bytes", "process_tree"}),
    ).plan(
        budget,
        declared_capabilities=declared_capabilities,
        trust_tier="untrusted",
        tree_termination_enforced=bool(tree["tree_termination_guaranteed"]),
    )
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "budget": budget.to_dict(),
        "declared_capabilities": sorted(declared_capabilities),
        "tree_termination": tree,
        "plan": plan.to_dict(),
        "claimable_controls": {
            item.name: item.status
            for item in plan.controls
            if item.requested
        },
    }


def _test_paths() -> tuple[list[str], list[dict[str, str]]]:
    common = [
        "tests/execution/test_backend_conformance.py",
        "tests/execution/test_conformance.py",
        "tests/execution/test_limits_capabilities.py",
        "tests/execution/test_artifact_access.py",
    ]
    if sys.platform == "linux":
        return common + ["tests/execution/test_process_supervisor.py"], []
    if os.name == "posix":
        return common, [{
            "scope": "tests/execution/test_process_supervisor.py",
            "control": "process_observation",
            "status": "reduced_assurance",
            "reason": "hostile process and /proc resource probes are Linux-specific; the portable conformance lane remains explicit",
        }]
    return common, [{
        "scope": "tests/execution/test_process_supervisor.py",
        "control": "process_tree",
        "status": "reduced_assurance",
        "reason": "platform process-tree controls are unavailable on this host; hostile tree tests are not silently treated as passed",
    }]


def _runner_environment() -> dict[str, str]:
    temporary_directory = tempfile.gettempdir()
    environment = {
        "PATH": os.environ.get("PATH", os.defpath),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONUNBUFFERED": "1",
        "NO_COLOR": "1",
    }
    if os.name == "posix":
        environment["TMPDIR"] = temporary_directory
    else:  # pragma: no cover - exercised on Windows CI
        environment["TEMP"] = temporary_directory
        environment["TMP"] = temporary_directory
        for name in ("SYSTEMROOT", "WINDIR"):
            value = os.environ.get(name)
            if value:
                environment[name] = value
    return environment


def _output_digest(value: bytes | str | None) -> tuple[int, str]:
    if value is None:
        data = b""
    elif isinstance(value, bytes):
        data = value
    else:
        data = value.encode("utf-8", errors="replace")
    return len(data), hashlib.sha256(data).hexdigest()


def _output_tail(value: bytes | str | None, *, maximum: int = 4096) -> str:
    """Return a bounded diagnostic tail without treating it as control text."""

    if value is None:
        return ""
    if isinstance(value, bytes):
        text = value.decode("utf-8", errors="replace")
    else:
        text = value
    return text[-maximum:].replace("\x00", "�")


def _run_test_lane(root: Path, *, run_tests: bool, timeout_seconds: int) -> dict[str, Any]:
    paths, skipped = _test_paths()
    command = [sys.executable, "-m", "pytest", "-q", *paths]
    display_command = [Path(sys.executable).name, "-m", "pytest", "-q", *paths]
    lane = "full_posix_hostile" if os.name == "posix" else "reduced_non_posix"
    result: dict[str, Any] = {
        "status": "not_run" if not run_tests else "failed",
        "assurance": "report_only" if not run_tests else lane,
        "command": display_command,
        "mandatory_tests": paths,
        "skipped": skipped,
        "timeout_seconds": timeout_seconds,
        "returncode": None,
        "elapsed_seconds": 0.0,
        "stdout_bytes": 0,
        "stdout_sha256": hashlib.sha256(b"").hexdigest(),
        "stdout_tail": "",
        "stderr_bytes": 0,
        "stderr_sha256": hashlib.sha256(b"").hexdigest(),
        "stderr_tail": "",
    }
    if not run_tests:
        return result

    started = time.monotonic()
    try:
        completed = subprocess.run(
            command,
            cwd=root,
            env=_runner_environment(),
            capture_output=True,
            check=False,
            timeout=timeout_seconds,
        )
        stdout_bytes, stdout_digest = _output_digest(completed.stdout)
        stderr_bytes, stderr_digest = _output_digest(completed.stderr)
        result.update({
            "status": "passed" if completed.returncode == 0 else "failed",
            "returncode": completed.returncode,
            "stdout_bytes": stdout_bytes,
            "stdout_sha256": stdout_digest,
            "stdout_tail": _output_tail(completed.stdout) if completed.returncode != 0 else "",
            "stderr_bytes": stderr_bytes,
            "stderr_sha256": stderr_digest,
            "stderr_tail": _output_tail(completed.stderr) if completed.returncode != 0 else "",
        })
    except subprocess.TimeoutExpired as exc:
        stdout_bytes, stdout_digest = _output_digest(exc.stdout)
        stderr_bytes, stderr_digest = _output_digest(exc.stderr)
        result.update({
            "status": "failed",
            "returncode": 124,
            "timeout": True,
            "stdout_bytes": stdout_bytes,
            "stdout_sha256": stdout_digest,
            "stdout_tail": _output_tail(exc.stdout),
            "stderr_bytes": stderr_bytes,
            "stderr_sha256": stderr_digest,
            "stderr_tail": _output_tail(exc.stderr),
        })
    except OSError as exc:
        result.update({
            "status": "failed",
            "returncode": 127,
            "runner_error": type(exc).__name__,
        })
    finally:
        result["elapsed_seconds"] = round(time.monotonic() - started, 3)
    return result


def _file_records(root: Path, paths: list[str]) -> list[dict[str, str]]:
    records = []
    for relative in paths:
        path = root / relative
        records.append({"path": relative, "sha256": _sha256_file(path)})
    return records


def _platform_matrix(
    platform_info: dict[str, str],
    test_status: str,
    tree_guaranteed: bool,
    skipped: list[dict[str, str]],
) -> list[dict[str, Any]]:
    current = platform_info["lane"]
    matrix: list[dict[str, Any]] = []
    for lane in MATRIX_LANES:
        if lane != current:
            matrix.append({
                "lane": lane,
                "observed": False,
                "status": "not_observed",
                "reason": "requires execution on the corresponding operating system",
            })
            continue
        if test_status == "failed":
            status = "fail"
        elif test_status == "not_run":
            status = "not_run"
        elif skipped or not tree_guaranteed:
            status = "reduced_assurance"
        else:
            status = "pass"
        matrix.append({
            "lane": lane,
            "observed": True,
            "status": status,
            "tree_termination_guaranteed": tree_guaranteed,
        })
    return matrix


def build_report(root: Path, *, run_tests: bool, timeout_seconds: int) -> dict[str, Any]:
    if _IMPORT_ERROR is not None:
        raise RuntimeError(f"matrix imports unavailable: {_IMPORT_ERROR}")
    platform_info = _platform_record()
    fixture_path = root / FIXTURE_PATH
    fixture_digest = _sha256_file(fixture_path)
    paths, _ = _test_paths()
    report_files = [
        FIXTURE_PATH.as_posix(),
        "scripts/run_plugin_isolation_matrix.py",
        *paths,
    ]
    test_lane = _run_test_lane(root, run_tests=run_tests, timeout_seconds=timeout_seconds)
    control_matrix = _control_matrix()
    tree_guaranteed = bool(control_matrix["tree_termination"]["tree_termination_guaranteed"])
    if test_lane["status"] == "failed":
        overall_status = "fail"
    elif test_lane["status"] == "not_run":
        overall_status = "not_run"
    elif test_lane["skipped"] or platform_info["lane"] not in MATRIX_LANES or not tree_guaranteed:
        overall_status = "reduced_assurance"
    else:
        overall_status = "pass"
    report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "generated_at": datetime.now(UTC).isoformat(),
        "overall_status": overall_status,
        "platform": platform_info,
        "platform_matrix": _platform_matrix(
            platform_info,
            test_lane["status"],
            tree_guaranteed,
            test_lane["skipped"],
        ),
        "runtime": {
            "pytest_version": _pytest_version(),
            "python_version": platform_info["python_version"],
            "python_implementation": platform_info["python_implementation"],
        },
        "plugin": {
            "plugin_id": "tests.execution.hostile_plugins.child",
            "plugin_version": "fixture-catalog-1",
            "source_path": FIXTURE_PATH.as_posix(),
            "fixture_sha256": fixture_digest,
            "behaviors": list(SUPPORTED_BEHAVIORS),
        },
        "hostile_fixture_corpus": _fixture_corpus(fixture_digest),
        "control_matrix": control_matrix,
        "test_suite": {
            "runner": "pytest",
            "pytest_version": _pytest_version(),
            "files": _file_records(root, report_files),
        },
        "test_lane": test_lane,
    }
    report["report_digest"] = _canonical_digest(report)
    return report


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--run-tests",
        action="store_true",
        help="run the bounded conformance lane for the current host",
    )
    parser.add_argument(
        "--output",
        default="-",
        help="write JSON to this path, or '-' for stdout",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=300,
        help="maximum test-lane runtime in seconds (30-900)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if not 30 <= args.timeout <= 900:
        raise SystemExit("--timeout must be between 30 and 900 seconds")
    try:
        report = build_report(REPOSITORY_ROOT, run_tests=args.run_tests, timeout_seconds=args.timeout)
    except Exception as exc:  # pragma: no cover - platform runner boundary
        report = {
            "schema_version": REPORT_SCHEMA_VERSION,
            "overall_status": "fail",
            "runner_error": _IMPORT_ERROR or type(exc).__name__,
        }
    encoded = json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    if args.output == "-":
        sys.stdout.write(encoded)
    else:
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(encoded, encoding="utf-8")
        print(f"plugin isolation matrix: {report['overall_status']} ({output})")
    return 1 if report["overall_status"] == "fail" else 0


if __name__ == "__main__":
    raise SystemExit(main())
