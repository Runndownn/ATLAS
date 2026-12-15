"""Attempt workspace and temporary-file boundary tests."""

from __future__ import annotations

import errno
import stat
from pathlib import Path

import pytest

from atlas.artifacts.workspace_paths import (
    WorkspaceManager,
    WorkspacePathError,
    WorkspaceStatusCode,
)
from atlas.safety.tempfiles import TempFileError, TempFileService, TempFileStatusCode


def _workspace(tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir()
    manager = WorkspaceManager(tmp_path / "workspaces")
    return manager, manager.create("job-1", "phase-1", "attempt-1", source_root=source)


def test_workspace_is_attempt_owned_restrictive_and_idempotently_cleaned(tmp_path: Path) -> None:
    manager, workspace = _workspace(tmp_path)

    assert stat.S_IMODE(workspace.root.stat().st_mode) == 0o700
    assert stat.S_IMODE(workspace.marker_path.stat().st_mode) == 0o600
    staged = workspace.child("nested/result.bin")
    staged.ensure_parent()
    staged.path.write_bytes(b"result")
    staged.path.chmod(0o600)

    manager.cleanup(workspace)
    manager.cleanup(workspace)
    assert not workspace.root.exists()


def test_fresh_manager_can_clean_an_orphaned_workspace_after_owner_process_exit(tmp_path: Path) -> None:
    manager, workspace = _workspace(tmp_path)
    (workspace.root / "orphaned-output.tmp").write_bytes(b"left by interrupted attempt")

    WorkspaceManager(manager.base_dir).cleanup(workspace)
    assert not workspace.root.exists()


def test_workspace_rejects_traversal_absolute_paths_and_source_overlap(tmp_path: Path) -> None:
    manager, workspace = _workspace(tmp_path)

    with pytest.raises(WorkspacePathError) as traversal:
        workspace.child("../outside")
    assert traversal.value.code is WorkspaceStatusCode.TRAVERSAL

    with pytest.raises(WorkspacePathError) as absolute:
        workspace.child("/outside")
    assert absolute.value.code is WorkspaceStatusCode.ABSOLUTE_PATH

    with pytest.raises(WorkspacePathError) as overlap:
        manager.create("job-1", "phase-1", "attempt-2", source_root=manager.base_dir / "source")
    assert overlap.value.code is WorkspaceStatusCode.SOURCE_OVERLAP


def test_workspace_cleanup_fails_closed_on_tampered_marker(tmp_path: Path) -> None:
    manager, workspace = _workspace(tmp_path)
    workspace.marker_path.write_text('{"owner_key":"other"}\n', encoding="utf-8")

    with pytest.raises(WorkspacePathError) as failure:
        manager.cleanup(workspace)
    assert failure.value.code is WorkspaceStatusCode.MARKER_INVALID
    assert workspace.root.exists()


def test_temp_file_and_directory_modes_and_idempotent_cleanup(tmp_path: Path) -> None:
    manager, workspace = _workspace(tmp_path)
    service = TempFileService(workspace)

    temporary = service.create_file(prefix="stage")
    assert stat.S_IMODE(temporary.path.path.stat().st_mode) == 0o600
    with temporary.open() as stream:
        stream.write(b"staged bytes")
        stream.flush()
    temporary.close()
    temporary.close()
    assert temporary.removed
    assert not temporary.path.path.exists()

    directory = service.create_directory(prefix="extract")
    assert stat.S_IMODE(directory.path.path.stat().st_mode) == 0o700
    (directory.path.path / "member.bin").write_bytes(b"member")
    directory.cleanup()
    directory.cleanup()
    assert directory.removed

    manager.cleanup(workspace)


def test_temp_service_rejects_untrusted_names_and_maps_allocation_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, workspace = _workspace(tmp_path)
    service = TempFileService(workspace)

    with pytest.raises(TempFileError) as invalid:
        service.create_file(prefix="../escape")
    assert invalid.value.code is TempFileStatusCode.INVALID_NAME

    def no_space(*_args: object, **_kwargs: object) -> tuple[int, str]:
        raise OSError(errno.ENOSPC, "no space")

    monkeypatch.setattr("atlas.safety.tempfiles.tempfile.mkstemp", no_space)
    with pytest.raises(TempFileError) as exhausted:
        service.create_file()
    assert exhausted.value.code is TempFileStatusCode.ALLOCATION_FAILED

    manager.cleanup(workspace)
