"""Destination publication and source/destination authority separation tests."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from atlas.artifacts.workspace_paths import WorkspaceManager
from atlas.safety.destination_access import (
    DestinationAccessCapabilities,
    DestinationAccessError,
    DestinationAccessPolicy,
    DestinationAccessService,
    DestinationAccessStatusCode,
    DestinationCommitMode,
)
from atlas.safety.tempfiles import TempFileService


def _services(tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir()
    destination = tmp_path / "destination"
    destination.mkdir()
    (destination / "nested").mkdir()
    manager = WorkspaceManager(tmp_path / "workspaces")
    workspace = manager.create("job-1", "phase-1", "attempt-1", source_root=source)
    destination_service = DestinationAccessService(
        DestinationAccessPolicy(destination),
        source_roots=(source,),
    )
    return manager, workspace, destination_service


def test_no_replace_publication_is_collision_safe_and_restrictive(tmp_path: Path) -> None:
    manager, workspace, destinations = _services(tmp_path)
    temporary = TempFileService(workspace).create_file(prefix="output")
    with temporary.open() as stream:
        stream.write(b"published")
        stream.flush()
    temporary.release()
    target = destinations.target("nested/output.bin")

    result = destinations.commit_no_replace(temporary.path, target)
    assert result.mode is DestinationCommitMode.NO_REPLACE
    assert target.path.read_bytes() == b"published"
    assert stat.S_IMODE(target.path.stat().st_mode) == 0o600
    assert not temporary.path.path.exists()

    collision = TempFileService(workspace).create_file(prefix="collision")
    collision.open().write(b"replacement")
    collision.release()
    with pytest.raises(DestinationAccessError) as failure:
        destinations.commit_no_replace(collision.path, target)
    assert failure.value.code is DestinationAccessStatusCode.TARGET_EXISTS
    assert target.path.read_bytes() == b"published"
    collision.close()
    manager.cleanup(workspace)


def test_destination_rejects_source_overlap_symlinks_and_traversal(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    with pytest.raises(DestinationAccessError) as overlap:
        DestinationAccessService(DestinationAccessPolicy(source), source_roots=(source,))
    assert overlap.value.code is DestinationAccessStatusCode.SOURCE_OVERLAP

    destination = tmp_path / "destination"
    destination.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (destination / "link").symlink_to(outside, target_is_directory=True)
    service = DestinationAccessService(DestinationAccessPolicy(destination))

    with pytest.raises(DestinationAccessError) as traversal:
        service.target("../outside/result.bin")
    assert traversal.value.code is DestinationAccessStatusCode.TRAVERSAL
    with pytest.raises(DestinationAccessError) as symlink:
        service.target("link/result.bin")
    assert symlink.value.code is DestinationAccessStatusCode.SYMLINK


def test_destination_requires_capability_for_no_replace_and_rejects_untyped_staging(tmp_path: Path) -> None:
    manager, workspace, _destinations = _services(tmp_path)
    destination = tmp_path / "destination"
    capabilities = DestinationAccessCapabilities(
        platform="test",
        directory_descriptors=False,
        no_follow_open=False,
        no_replace_commit=False,
        stable_file_ids=True,
    )
    service = DestinationAccessService(DestinationAccessPolicy(destination), capabilities=capabilities)
    target = service.target("nested/unsupported.bin")

    with pytest.raises(DestinationAccessError) as type_failure:
        service.commit_no_replace(object(), target)
    assert type_failure.value.code is DestinationAccessStatusCode.TYPE_MISMATCH

    temporary = TempFileService(workspace).create_file()
    temporary.open().write(b"bytes")
    temporary.release()
    with pytest.raises(DestinationAccessError) as capability:
        service.commit_no_replace(temporary.path, target)
    assert capability.value.code is DestinationAccessStatusCode.CAPABILITY_UNSUPPORTED
    temporary.close()
    manager.cleanup(workspace)


def test_expected_replace_is_fail_closed_without_atomic_platform_adapter(tmp_path: Path) -> None:
    manager, workspace, destinations = _services(tmp_path)
    target = destinations.target("nested/replace.bin")
    target.path.write_bytes(b"old")
    expected = destinations.snapshot(target)
    assert expected is not None
    temporary = TempFileService(workspace).create_file()
    temporary.open().write(b"new")
    temporary.release()

    with pytest.raises(DestinationAccessError) as failure:
        destinations.commit_expected_replace(temporary.path, target, expected)
    assert failure.value.code is DestinationAccessStatusCode.EXPECTED_REPLACE_UNSUPPORTED
    assert target.path.read_bytes() == b"old"
    temporary.close()
    manager.cleanup(workspace)
