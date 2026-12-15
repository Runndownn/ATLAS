"""Exact-report-bound materialization tests."""

from __future__ import annotations

import hashlib
from pathlib import Path
from uuid import uuid4
import zipfile

import pytest

import atlas.artifacts.materialization as materialization_module
from atlas.artifacts.materialization import (
    MaterializationCode,
    MaterializationError,
    MaterializationPlan,
    MaterializationService,
)
from atlas.artifacts.workspace import WorkspaceManager
from atlas.core.job_store import JobRecord
from atlas.models.attempts import AttemptRecord, PhaseRunRecord
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.safety.archive_safety import ArchiveSafetyService


def _write_zip(path: Path, members: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, payload in members.items():
            archive.writestr(name, payload)


async def _workspace(tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir()
    store = SQLiteStateStore(":memory:")
    await store.connect()
    job = JobRecord.create(str(source))
    async with store.transaction() as transaction:
        await store.jobs.create(job, transaction=transaction)
    phase = PhaseRunRecord(
        phase_run_id=f"phase-{uuid4().hex}",
        job_id=job.job_id,
        phase="controlled_extraction",
        ordinal=0,
        input_digest="a" * 64,
        config_digest="b" * 64,
        policy_digest="c" * 64,
    )
    async with store.transaction() as transaction:
        await store.phase_runs.create(phase, transaction=transaction)
    attempt = AttemptRecord(
        attempt_id=f"attempt-{uuid4().hex}",
        phase_run_id=phase.phase_run_id,
        job_id=job.job_id,
        ordinal=1,
        backend_id="builtin",
        fencing_token=f"fence-{uuid4().hex}",
        input_digest="a" * 64,
        config_digest="b" * 64,
        policy_digest="c" * 64,
    )
    async with store.transaction() as transaction:
        await store.attempts.create(attempt, transaction=transaction)
    manager = WorkspaceManager(tmp_path / "workspaces", store=store)
    workspace = await manager.create_for_attempt(
        job.job_id,
        "controlled_extraction",
        attempt.attempt_id,
        phase_run_id=phase.phase_run_id,
        source_root=source,
    )
    return store, source, workspace


def _plan(archive: Path, *, expected_content_id: str | None = None, report=None, max_bytes: int = 1 << 20, max_files: int = 32):
    structural = report or ArchiveSafetyService().inspect_archive(archive)
    return MaterializationPlan(
        report=structural,
        expected_report_id=structural.report_id,
        expected_config_digest="config-digest",
        expected_policy_digest="policy-digest",
        archive_name=archive.name,
        expected_content_id=expected_content_id,
        max_output_bytes=max_bytes,
        max_output_files=max_files,
    )


@pytest.mark.asyncio
async def test_materialization_preflights_and_writes_only_inside_owned_workspace(tmp_path: Path):
    store, source, workspace = await _workspace(tmp_path)
    try:
        archive = source / "input.zip"
        _write_zip(archive, {"nested/item.txt": b"materialized"})
        content_id = "sha256:" + hashlib.sha256(archive.read_bytes()).hexdigest()
        plan = _plan(archive, expected_content_id=content_id)

        result = MaterializationService().materialize(plan, workspace, archive_path=archive)

        assert result.status == "complete"
        assert result.files_written == 1
        assert result.bytes_written == len(b"materialized")
        assert result.outputs[0].sha256 == hashlib.sha256(b"materialized").hexdigest()
        output = workspace.root / "archives/000000/nested/item.txt"
        assert output.read_bytes() == b"materialized"
        assert not (source / "nested").exists()
        accounted = await workspace.manager.account(workspace)
        assert accounted.record.usage_files == 1
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_report_replay_and_content_mismatch_happen_before_any_output(tmp_path: Path):
    store, source, workspace = await _workspace(tmp_path)
    try:
        archive = source / "input.zip"
        _write_zip(archive, {"original.txt": b"original"})
        structural = ArchiveSafetyService().inspect_archive(archive)
        plan = _plan(archive, report=structural, expected_content_id="sha256:" + "0" * 64)
        _write_zip(archive, {"changed.txt": b"changed"})

        with pytest.raises(MaterializationError) as failure:
            MaterializationService().materialize(plan, workspace, archive_path=archive)
        assert failure.value.code is MaterializationCode.CONTENT_MISMATCH
        assert list(workspace.root.rglob("*")) == [workspace.marker_path]
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_config_and_policy_mismatch_are_rejected_before_workspace_writes(tmp_path: Path):
    store, source, workspace = await _workspace(tmp_path)
    try:
        archive = source / "input.zip"
        _write_zip(archive, {"file.txt": b"payload"})
        plan = _plan(archive)
        service = MaterializationService()

        with pytest.raises(MaterializationError) as config_failure:
            service.materialize(plan, workspace, archive_path=archive, config_digest="different")
        assert config_failure.value.code is MaterializationCode.CONFIG_MISMATCH
        with pytest.raises(MaterializationError) as policy_failure:
            service.materialize(plan, workspace, archive_path=archive, policy_digest="different")
        assert policy_failure.value.code is MaterializationCode.POLICY_MISMATCH
        assert list(workspace.root.rglob("*")) == [workspace.marker_path]
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_collision_and_budget_are_rejected_without_overwrite(tmp_path: Path):
    store, source, workspace = await _workspace(tmp_path)
    try:
        archive = source / "input.zip"
        _write_zip(archive, {"file.txt": b"payload"})
        target = workspace.child("archives/000000/file.txt")
        target.ensure_parent()
        target.path.write_bytes(b"operator-data")
        with pytest.raises(MaterializationError) as collision:
            MaterializationService().materialize(_plan(archive), workspace, archive_path=archive)
        assert collision.value.code is MaterializationCode.COLLISION
        assert target.path.read_bytes() == b"operator-data"

        target.path.unlink()
        with pytest.raises(MaterializationError) as budget:
            MaterializationService().materialize(_plan(archive, max_bytes=1), workspace, archive_path=archive)
        assert budget.value.code is MaterializationCode.OUTPUT_BUDGET
        assert not target.path.exists()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_cancelled_materialization_retains_deterministic_empty_evidence(tmp_path: Path):
    store, source, workspace = await _workspace(tmp_path)
    try:
        archive = source / "input.zip"
        _write_zip(archive, {"file.txt": b"payload"})
        plan = _plan(archive)

        class Cancelled:
            is_cancelled = True

        result = MaterializationService().materialize(plan, workspace, archive_path=archive, cancellation=Cancelled())

        assert result.status == "cancelled"
        assert result.files_written == 0
        assert result.plan_digest == plan.plan_digest
        assert list(workspace.root.rglob("*")) == [workspace.marker_path]
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_cancellation_after_a_member_retains_partial_evidence(tmp_path: Path):
    store, source, workspace = await _workspace(tmp_path)
    try:
        archive = source / "input.zip"
        _write_zip(archive, {"first.txt": b"first", "second.txt": b"second"})
        plan = _plan(archive)

        class CancelAfterFirst:
            checks = 0

            @property
            def is_cancelled(self):
                self.checks += 1
                return self.checks > 2

        result = MaterializationService().materialize(
            plan,
            workspace,
            archive_path=archive,
            cancellation=CancelAfterFirst(),
        )

        assert result.status == "cancelled"
        assert result.files_written == 1
        assert result.members_seen == 1
        assert result.manifest_digest
        assert (workspace.root / "archives/000000/first.txt").read_bytes() == b"first"
        assert not (workspace.root / "archives/000000/second.txt").exists()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_fsync_failure_returns_partial_evidence_and_removes_current_output(tmp_path: Path, monkeypatch):
    store, source, workspace = await _workspace(tmp_path)
    try:
        archive = source / "input.zip"
        _write_zip(archive, {"file.txt": b"payload"})
        plan = _plan(archive)

        def fail_fsync(_descriptor):
            raise OSError("synthetic fsync failure")

        monkeypatch.setattr(materialization_module.os, "fsync", fail_fsync)
        result = MaterializationService().materialize(plan, workspace, archive_path=archive)

        assert result.status == "partial"
        assert result.error_code == MaterializationCode.WRITE.value
        assert result.files_written == 0
        assert not (workspace.root / "archives/000000/file.txt").exists()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_short_write_returns_partial_evidence_without_publishing_truncated_output(tmp_path: Path, monkeypatch):
    store, source, workspace = await _workspace(tmp_path)
    try:
        archive = source / "input.zip"
        _write_zip(archive, {"file.txt": b"payload"})
        plan = _plan(archive)
        real_fdopen = materialization_module.os.fdopen

        def short_fdopen(*args, **kwargs):
            handle = real_fdopen(*args, **kwargs)

            class ShortWriter:
                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc_value, traceback):
                    return handle.__exit__(exc_type, exc_value, traceback)

                def write(self, data):
                    return max(0, len(data) - 1)

                def __getattr__(self, name):
                    return getattr(handle, name)

            return ShortWriter()

        monkeypatch.setattr(materialization_module.os, "fdopen", short_fdopen)
        result = MaterializationService().materialize(plan, workspace, archive_path=archive)

        assert result.status == "partial"
        assert result.error_code == MaterializationCode.WRITE.value
        assert result.files_written == 0
        assert not (workspace.root / "archives/000000/file.txt").exists()
    finally:
        await store.close()
