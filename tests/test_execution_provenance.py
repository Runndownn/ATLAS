"""Execution-identity diagnostics and independent guard tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from atlas.provenance import build_provenance_report, create_expected_identity


ROOT = Path(__file__).parents[1]
GUARD = ROOT / "scripts" / "atlas_guard.py"


def _manifest(tmp_path: Path) -> Path:
    path = tmp_path / "expected-identity.json"
    path.write_text(
        json.dumps(create_expected_identity(source_root=ROOT), indent=2) + "\n",
        encoding="utf-8",
    )
    return path


def _run_guard(
    manifest: Path,
    *target: str,
    cwd: Path | None = None,
    extra_environment: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    if extra_environment:
        environment.update(extra_environment)
    return subprocess.run(
        [sys.executable, str(GUARD), "--manifest", str(manifest), "--json", "--", *target],
        cwd=cwd or ROOT,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
    )


def test_internal_diagnostic_is_machine_readable_and_reports_dirty_source(tmp_path: Path) -> None:
    marker = ROOT / "atlas" / f".atlas-provenance-dirty-{os.getpid()}"
    marker.write_text("synthetic dirty-source marker\n", encoding="utf-8")
    try:
        manifest = _manifest(tmp_path)
        report = build_provenance_report(expected_path=manifest)
    finally:
        marker.unlink(missing_ok=True)

    assert report["schema_version"] == "atlas-execution-provenance/v1"
    assert report["diagnostic_only"] is True
    assert report["observed"]["module"]["name"] == "atlas"
    assert report["observed"]["source"]["revision"]
    assert report["observed"]["source"]["dirty"] is True
    assert report["status"] == "verified"


def test_guard_rejects_the_installed_sibling_before_invoking_it(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path)
    marker = tmp_path / "must-not-be-created"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    launcher = bin_dir / "atlas"
    launcher.write_text(
        "#!/usr/bin/env python3\n"
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('executed', encoding='utf-8')\n",
        encoding="utf-8",
    )
    launcher.chmod(0o755)

    result = _run_guard(
        manifest,
        "atlas",
        cwd=tmp_path,
        extra_environment={"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"},
    )
    report = json.loads(result.stdout)

    assert result.returncode == 2
    assert report["status"] == "mismatch"
    assert report["executed"] is False
    assert any(check["name"] == "implementation_digest" and check["status"] == "fail" for check in report["checks"])
    assert not marker.exists()


def test_guard_rejects_missing_expected_identity_without_target_side_effect(tmp_path: Path) -> None:
    marker = tmp_path / "must-not-be-created"
    result = subprocess.run(
        [
            sys.executable,
            str(GUARD),
            "--manifest",
            str(tmp_path / "missing.json"),
            "--",
            sys.executable,
            "-m",
            "atlas",
        ],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
    )
    report = json.loads(result.stdout)

    assert result.returncode == 2
    assert report == {
        "errors": ["expected_identity_unreadable:FileNotFoundError"],
        "executed": False,
        "schema_version": "atlas-execution-guard/v1",
        "status": "unverifiable",
    }
    assert not marker.exists()


def test_guard_rejects_digest_drift_and_duplicate_distribution_identity(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path)
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["expected"]["implementation_digest"] = "0" * 64
    manifest.write_text(json.dumps(payload), encoding="utf-8")

    result = _run_guard(manifest, "atlas", cwd=tmp_path)
    report = json.loads(result.stdout)

    assert result.returncode == 2
    assert report["status"] == "mismatch"
    assert report["observed"]["distribution"]["name"] == "atlas-pipeline"
    assert report["observed"]["distribution"]["version"] == "0.1.0"
    assert report["executed"] is False


def test_guard_reports_unrecognized_or_unverifiable_target_without_execution(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path)
    result = _run_guard(manifest, sys.executable, "-c", "print('side effect')", cwd=tmp_path)
    report = json.loads(result.stdout)

    assert result.returncode == 64
    assert report["status"] == "unverifiable"
    assert report["executed"] is False
    assert "target_not_atlas_entrypoint" in report["errors"]
