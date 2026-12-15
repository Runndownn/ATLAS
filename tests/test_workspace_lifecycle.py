"""Durable attempt-owned workspace lifecycle and recovery tests."""

from __future__ import annotations

import asyncio
import shutil
import stat
from pathlib import Path
from uuid import uuid4

import pytest

from atlas.artifacts.workspace import (
    WorkspaceLifecycleError,
    WorkspaceManager,
    WorkspaceQuotaError,
    WorkspaceStatus,
)
from atlas.artifacts.workspace_paths import WorkspacePathError
from atlas.core.job_store import JobRecord
from atlas.models.attempts import AttemptRecord, PhaseRunRecord
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.persistence.sqlite import SQLiteStateStore


async def _seed_attempt(store: SQLiteStateStore, *, source: Path, ordinal: int = 1) -> tuple[JobRecord, PhaseRunRecord, AttemptRecord]:
    job = JobRecord.create(str(source))
    async with store.transaction() as transaction:
        await store.jobs.create(job, transaction=transaction)
    phase = PhaseRunRecord(
        phase_run_id=f"phase-run-{uuid4().hex}",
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
        ordinal=ordinal,
        backend_id="builtin",
        fencing_token=f"fence-{uuid4().hex}",
        input_digest="a" * 64,
        config_digest="b" * 64,
        policy_digest="c" * 64,
    )
    async with store.transaction() as transaction:
        await store.attempts.create(attempt, transaction=transaction)
    return job, phase, attempt


@pytest.mark.asyncio
async def test_workspace_lifecycle_seals_and_cleanup_is_idempotent(tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir()
    store = SQLiteStateStore(tmp_path / "state.sqlite3")
    await store.connect()
    try:
        job, phase, attempt = await _seed_attempt(store, source=source)
        manager = WorkspaceManager(tmp_path / "workspaces", store=store, default_quota_bytes=100, default_quota_files=5)

        workspace = await manager.create_for_attempt(
            job.job_id,
            "controlled_extraction",
            attempt.attempt_id,
            phase_run_id=phase.phase_run_id,
            source_root=source,
        )
        assert workspace.record.status == WorkspaceStatus.ACTIVE.value
        assert stat.S_IMODE(workspace.root.stat().st_mode) == 0o700
        assert stat.S_IMODE(workspace.marker_path.stat().st_mode) == 0o600

        output = workspace.child("archives/000001")
        output.ensure_directory()
        (output.path / "result.bin").write_bytes(b"atlas")
        workspace = await manager.account(workspace)
        assert workspace.record.usage_bytes == 5
        assert workspace.record.usage_files == 1

        workspace = await manager.seal(workspace)
        assert workspace.record.status == WorkspaceStatus.SEALED.value
        assert stat.S_IMODE(workspace.root.stat().st_mode) == 0o500
        with pytest.raises(WorkspaceLifecycleError):
            workspace.child("after-seal").ensure_directory()
        with pytest.raises(PermissionError):
            (output.path / "result.bin").write_bytes(b"mutate")

        workspace = await manager.cleanup(workspace)
        assert workspace.record.status == WorkspaceStatus.CLEANED.value
        assert not workspace.root.exists()
        # The retained row makes cleanup safely idempotent after the root is gone.
        workspace = await manager.cleanup(workspace)
        assert workspace.record.status == WorkspaceStatus.CLEANED.value
        assert (await store.workspaces.get(workspace.record.workspace_id)).status == WorkspaceStatus.CLEANED.value
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_quota_overflow_blocks_and_retains_workspace(tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir()
    store = SQLiteStateStore(tmp_path / "state.sqlite3")
    await store.connect()
    try:
        job, phase, attempt = await _seed_attempt(store, source=source)
        manager = WorkspaceManager(tmp_path / "workspaces", store=store, default_quota_bytes=3, default_quota_files=1)
        workspace = await manager.create_for_attempt(
            job.job_id,
            "controlled_extraction",
            attempt.attempt_id,
            phase_run_id=phase.phase_run_id,
            source_root=source,
        )
        output = workspace.child("output")
        output.ensure_directory()
        (output.path / "too-large").write_bytes(b"1234")
        with pytest.raises(WorkspaceQuotaError):
            await manager.account(workspace)
        record = await store.workspaces.get(workspace.record.workspace_id)
        assert record is not None
        assert record.status == WorkspaceStatus.BLOCKED.value
        assert record.usage_bytes == 4
        assert workspace.root.exists()
        with pytest.raises(WorkspaceLifecycleError):
            await manager.cleanup(workspace)
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_symlink_output_blocks_accounting_and_preserves_root(tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    store = SQLiteStateStore(tmp_path / "state.sqlite3")
    await store.connect()
    try:
        job, phase, attempt = await _seed_attempt(store, source=source)
        manager = WorkspaceManager(tmp_path / "workspaces", store=store)
        workspace = await manager.create_for_attempt(
            job.job_id,
            "controlled_extraction",
            attempt.attempt_id,
            phase_run_id=phase.phase_run_id,
            source_root=source,
        )
        (workspace.root / "link").symlink_to(outside)
        with pytest.raises(WorkspaceLifecycleError):
            await manager.account(workspace)
        record = await store.workspaces.get(workspace.record.workspace_id)
        assert record is not None and record.status == WorkspaceStatus.BLOCKED.value
        assert workspace.root.exists()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_startup_reconciliation_marks_active_root_orphaned_without_deleting(tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir()
    store = SQLiteStateStore(tmp_path / "state.sqlite3")
    await store.connect()
    try:
        job, phase, attempt = await _seed_attempt(store, source=source)
        manager = WorkspaceManager(tmp_path / "workspaces", store=store)
        workspace = await manager.create_for_attempt(
            job.job_id,
            "controlled_extraction",
            attempt.attempt_id,
            phase_run_id=phase.phase_run_id,
            source_root=source,
        )
        (workspace.root / "operator-evidence.txt").write_text("preserve")

        restarted = WorkspaceManager(tmp_path / "workspaces", store=store)
        report = await restarted.reconcile()
        assert workspace.record.workspace_id in report.marked_orphaned
        record = await store.workspaces.get(workspace.record.workspace_id)
        assert record is not None and record.status == WorkspaceStatus.ORPHANED.value
        assert workspace.root.exists()
        assert (workspace.root / "operator-evidence.txt").read_text() == "preserve"
        with pytest.raises(WorkspaceLifecycleError):
            await restarted.cleanup(workspace)
        # Explicit operator-directed recovery can clean only after ownership
        # is still proven; ordinary startup reconciliation never does this.
        cleaned = await restarted.cleanup(workspace, allow_orphaned=True)
        assert cleaned.record.status == WorkspaceStatus.CLEANED.value
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_missing_root_reconciles_to_blocked_and_never_deletes_unknown_data(tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir()
    store = SQLiteStateStore(tmp_path / "state.sqlite3")
    await store.connect()
    try:
        job, phase, attempt = await _seed_attempt(store, source=source)
        manager = WorkspaceManager(tmp_path / "workspaces", store=store)
        workspace = await manager.create_for_attempt(
            job.job_id,
            "controlled_extraction",
            attempt.attempt_id,
            phase_run_id=phase.phase_run_id,
            source_root=source,
        )
        shutil.rmtree(workspace.root)
        report = await manager.reconcile()
        assert workspace.record.workspace_id in report.blocked
        record = await store.workspaces.get(workspace.record.workspace_id)
        assert record is not None and record.status == WorkspaceStatus.BLOCKED.value
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_interrupted_creation_marker_is_recovered_without_deletion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    source = tmp_path / "source"
    source.mkdir()
    store = SQLiteStateStore(tmp_path / "state.sqlite3")
    await store.connect()
    try:
        job, phase, attempt = await _seed_attempt(store, source=source)
        manager = WorkspaceManager(tmp_path / "workspaces", store=store)
        original_create = store.workspaces.create

        async def fail_create(*_args: object, **_kwargs: object) -> None:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="test.workspace.create",
                retryable=False,
                reason="simulated crash after filesystem allocation",
            )

        monkeypatch.setattr(store.workspaces, "create", fail_create)
        with pytest.raises(PersistenceError):
            await manager.create_for_attempt(
                job.job_id,
                "controlled_extraction",
                attempt.attempt_id,
                phase_run_id=phase.phase_run_id,
                source_root=source,
            )
        monkeypatch.setattr(store.workspaces, "create", original_create)

        report = await manager.reconcile()
        assert len(report.recovered_markers) == 1
        recovered = await store.workspaces.get_for_attempt(attempt.attempt_id)
        assert recovered is not None and recovered.status == WorkspaceStatus.ORPHANED.value
        assert Path(recovered.root_path).exists()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_workspace_allocation_is_unique_and_source_overlap_is_rejected(tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir()
    store = SQLiteStateStore(tmp_path / "state.sqlite3")
    await store.connect()
    try:
        job_one, phase_one, attempt_one = await _seed_attempt(store, source=source, ordinal=1)
        job_two, phase_two, attempt_two = await _seed_attempt(store, source=source, ordinal=1)
        manager = WorkspaceManager(tmp_path / "workspaces", store=store)
        first, second = await asyncio.gather(
            manager.create_for_attempt(job_one.job_id, "controlled_extraction", attempt_one.attempt_id, phase_run_id=phase_one.phase_run_id, source_root=source),
            manager.create_for_attempt(job_two.job_id, "controlled_extraction", attempt_two.attempt_id, phase_run_id=phase_two.phase_run_id, source_root=source),
        )
        assert first.root != second.root
        assert first.record.workspace_id != second.record.workspace_id
        with pytest.raises(WorkspacePathError):
            await manager.create_for_attempt(job_one.job_id, "controlled_extraction", attempt_one.attempt_id, phase_run_id=phase_one.phase_run_id, source_root=manager.base_dir)
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_concurrent_allocation_for_one_attempt_is_idempotent(tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir()
    store = SQLiteStateStore(tmp_path / "state.sqlite3")
    await store.connect()
    try:
        job, phase, attempt = await _seed_attempt(store, source=source)
        manager = WorkspaceManager(tmp_path / "workspaces", store=store)
        first, second = await asyncio.gather(
            manager.create_for_attempt(job.job_id, "controlled_extraction", attempt.attempt_id, phase_run_id=phase.phase_run_id, source_root=source),
            manager.create_for_attempt(job.job_id, "controlled_extraction", attempt.attempt_id, phase_run_id=phase.phase_run_id, source_root=source),
        )
        assert first.record.workspace_id == second.record.workspace_id
        assert first.root == second.root
        assert len(await store.workspaces.list()) == 1
    finally:
        await store.close()
