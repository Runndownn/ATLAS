"""Static and mediated filesystem-authority tests."""

from __future__ import annotations

import asyncio
from pathlib import Path
import zipfile

import pytest

from atlas.core.orchestrator import PipelineConfig, PipelinePhase
from atlas.core.runtime import AtlasRuntime
from atlas.safety.guardrails import FilesystemAuthorityError, FilesystemAuthorityGuard


def test_builtin_phases_have_no_unapproved_low_level_filesystem_authority() -> None:
    report = FilesystemAuthorityGuard().assert_clean("atlas/phases")

    assert report.passed
    assert report.scanned_files
    assert {item.path for item in report.approved_exceptions} <= {"legacy_compat.py"}


def test_guard_rejects_direct_filesystem_calls_without_disclosing_source_content(tmp_path: Path) -> None:
    phase = tmp_path / "phase.py"
    phase.write_text(
        "from pathlib import Path\n"
        "def bypass(path):\n"
        "    return Path(path).read_bytes()\n",
        encoding="utf-8",
    )

    guard = FilesystemAuthorityGuard()
    report = guard.scan(tmp_path)
    assert not report.passed
    assert any(item.symbol == "Path.read_bytes" for item in report.violations)
    assert all("read_bytes" not in item.reason for item in report.violations)
    with pytest.raises(FilesystemAuthorityError):
        guard.assert_clean(tmp_path)


@pytest.mark.asyncio
async def test_composed_pipeline_extracts_accepted_archive_into_attempt_workspace(tmp_path: Path) -> None:
    archive = tmp_path / "input.zip"
    with zipfile.ZipFile(archive, "w") as writer:
        writer.writestr("nested/item.txt", "mediated archive bytes")

    runtime = AtlasRuntime(db_path=":memory:")
    await runtime.connect()
    try:
        job = await runtime.orchestrator.start_pipeline(
            PipelineConfig(
                pipeline_id="filesystem-authority-route",
                name="filesystem-authority-route",
                phases=list(PipelinePhase),
                source_path=str(tmp_path),
            )
        )
        for _ in range(100):
            await asyncio.sleep(0.1)
            current = await runtime.orchestrator.get_job(job.job_id)
            assert current is not None
            if current.status in {"completed", "error", "cancelled"}:
                break
        assert current.status == "completed"
        assert current.metadata["extraction"]["extracted_count"] == 1
        extracted = list(runtime.workspace_manager.base_dir.rglob("nested/item.txt"))
        assert extracted
        assert extracted[-1].read_text(encoding="utf-8") == "mediated archive bytes"
    finally:
        await runtime.close()
