"""Daemon drain, restart, fencing, and orphan-containment integration proof."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import json
from pathlib import Path
import subprocess
import sys

import pytest

from atlas.core.job_store import JobRecord
from atlas.models.attempts import AttemptRecord, PhaseRunRecord
from atlas.models.states import PhaseState
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.service.config import DaemonConfig
from atlas.service.daemon import AtlasDaemon, DaemonState
from atlas.service.shutdown import (
    ClaimReleaseResult,
    ProcessDisposition,
    ProcessIdentity,
    ShutdownCoordinator,
    ShutdownPolicy,
    classify_process_identity,
    process_start_token,
)


def _config(tmp_path: Path, *, timeout: float = 0.2) -> DaemonConfig:
    return DaemonConfig(
        db_path=tmp_path / "daemon.sqlite3",
        state_dir=tmp_path / "service-state",
        poll_interval_seconds=0.01,
        shutdown_timeout_seconds=timeout,
        drain_poll_interval_seconds=0.01,
    )


async def _seed_nonterminal_attempt(database: Path) -> None:
    store = SQLiteStateStore(database)
    await store.connect()
    now = datetime(2026, 11, 11, tzinfo=UTC)
    job = JobRecord(
        job_id="restart-job",
        root_id="restart-root",
        source_path="./synthetic-source",
        status="running",
        lifecycle_state="running",
        created_at=now,
        updated_at=now,
    )
    phase = PhaseRunRecord(
        phase_run_id="restart-phase",
        job_id=job.job_id,
        phase="deep_understanding",
        ordinal=0,
        input_digest="a" * 64,
        config_digest="b" * 64,
        policy_digest="c" * 64,
        state=PhaseState.RUNNING,
        created_at=now,
        started_at=now,
    )
    attempt = AttemptRecord(
        attempt_id="restart-attempt",
        phase_run_id=phase.phase_run_id,
        job_id=job.job_id,
        ordinal=1,
        backend_id="synthetic-backend",
        fencing_token="synthetic-fence",
        input_digest=phase.input_digest,
        config_digest=phase.config_digest,
        policy_digest=phase.policy_digest,
        started_at=now,
    )
    async with store.transaction() as transaction:
        await store.jobs.create(job, transaction=transaction)
        await store.phase_runs.create(phase, transaction=transaction)
        await store.attempts.create(attempt, transaction=transaction)
    await store.close()


@pytest.mark.asyncio
async def test_graceful_shutdown_closes_only_after_drain_and_blocks_new_work(tmp_path: Path) -> None:
    daemon = AtlasDaemon(_config(tmp_path))
    await daemon.start()
    assert await daemon.acquire_work() is True

    shutdown_task = asyncio.create_task(daemon.shutdown(actor="integration", reason="graceful"))
    await asyncio.sleep(0.02)
    assert daemon.state is DaemonState.DRAINING
    assert await daemon.acquire_work() is False

    await daemon.release_work()
    assert await shutdown_task is True
    assert daemon.state is DaemonState.STOPPED
    assert daemon.shutdown_report is not None
    assert daemon.shutdown_report.completed is True
    assert daemon.shutdown_report.checkpoint_status == "not_required"
    assert daemon.shutdown_report.claims_seen == 0


@pytest.mark.asyncio
async def test_forced_shutdown_does_not_release_owner_while_work_is_unclassified(tmp_path: Path) -> None:
    daemon = AtlasDaemon(_config(tmp_path, timeout=0.1))
    await daemon.start()
    assert await daemon.acquire_work() is True

    assert await daemon.shutdown(actor="integration", reason="forced", force=True) is False
    assert daemon.state is DaemonState.DRAINING
    assert daemon.owner_id is not None
    assert daemon.shutdown_report is not None
    assert "drain:timeout" in daemon.shutdown_report.blocked_items

    await daemon.release_work()
    assert await daemon.shutdown(actor="integration", reason="safe retry") is True


@pytest.mark.asyncio
async def test_restart_runs_recovery_before_ready_and_retains_one_decision(tmp_path: Path) -> None:
    config = _config(tmp_path)
    await _seed_nonterminal_attempt(config.db_path)
    daemon = AtlasDaemon(config)

    started = await daemon.start()
    assert started.state is DaemonState.READY
    assert daemon.startup_recovery_report is not None
    assert daemon.startup_recovery_report.completed is True
    assert daemon.startup_recovery_report.decision_count == 1
    assert daemon.startup_recovery_report.nonterminal_attempts == 1
    first_decision_digests = daemon.startup_recovery_report.decision_digests
    assert len(first_decision_digests) == 1
    assert await daemon.shutdown(actor="integration", reason="restart boundary") is True

    restarted = AtlasDaemon(config)
    await restarted.start()
    assert restarted.startup_recovery_report is not None
    assert restarted.startup_recovery_report.owner_fenced is True
    assert restarted.startup_recovery_report.decision_count == 1
    assert restarted.startup_recovery_report.decision_digests == first_decision_digests
    assert await restarted.shutdown(actor="integration", reason="complete") is True


@pytest.mark.asyncio
async def test_restart_fences_claims_from_a_lost_prior_owner(tmp_path: Path) -> None:
    config = _config(tmp_path)
    await _seed_nonterminal_attempt(config.db_path)
    crashed = AtlasDaemon(config)
    await crashed.start()
    claim = await crashed.runtime.claim_service.acquire(
        "restart-attempt",
        owner_id=crashed.owner_id or "missing-owner",
        lease_seconds=30,
        now=datetime.now(UTC),
    )
    old_owner = crashed.owner_id
    # Simulate the OS closing the runtime and owner descriptor without running
    # the orderly shutdown path; the diagnostic owner record remains.
    await crashed.runtime.close()
    crashed._owner.release()  # noqa: SLF001 - bounded crash fixture

    restarted = AtlasDaemon(config)
    await restarted.start()
    assert restarted.startup_recovery_report is not None
    assert restarted.startup_recovery_report.owner_fenced is True
    assert restarted.startup_recovery_report.claims_seen == 1
    assert restarted.startup_recovery_report.claims_fenced == 1
    assert old_owner != restarted.owner_id
    persisted = await restarted.runtime.claim_service.get(claim.claim_id)
    assert persisted is not None
    assert persisted.state == "fenced"
    assert await restarted.shutdown(actor="integration", reason="complete") is True


@pytest.mark.asyncio
async def test_protocol_version_change_is_reported_before_readiness(tmp_path: Path) -> None:
    config = _config(tmp_path)
    first = AtlasDaemon(config)
    await first.start()
    assert await first.shutdown(actor="integration", reason="version fixture") is True

    owner_record = json.loads(config.lock_path.read_text(encoding="utf-8"))
    owner_record["protocol_version"] = "0.9"
    config.lock_path.write_text(json.dumps(owner_record) + "\n", encoding="utf-8")
    config.lock_path.chmod(0o600)

    second = AtlasDaemon(config)
    await second.start()
    assert second.startup_recovery_report is not None
    assert second.startup_recovery_report.version_changed is True
    assert any("protocol change" in action for action in second.startup_recovery_report.operator_actions)
    assert await second.shutdown(actor="integration", reason="complete") is True


@pytest.mark.asyncio
async def test_shutdown_database_failure_keeps_runtime_and_owner_authority() -> None:
    coordinator = ShutdownCoordinator(ShutdownPolicy.from_timeout(0.2))
    events: list[str] = []

    async def blocked_claims() -> ClaimReleaseResult:
        return ClaimReleaseResult(blocked_items=("claims:database_unavailable",))

    async def close_runtime() -> None:
        events.append("close")

    report = await coordinator.coordinate(
        forced=True,
        request_drain=lambda: events.append("drain"),
        drain=lambda _timeout: _true(),
        active_operations=lambda: 0,
        release_claims=blocked_claims,
        close_runtime=close_runtime,
        release_authority=lambda: events.append("release"),
    )

    assert report.completed is False
    assert report.phase == "blocked"
    assert report.blocked_items == ("claims:database_unavailable",)
    assert events == ["drain"]


@pytest.mark.asyncio
async def test_checkpoint_timeout_blocks_close_and_owner_release() -> None:
    coordinator = ShutdownCoordinator(ShutdownPolicy.from_timeout(0.05))
    events: list[str] = []

    async def checkpoint_flush() -> None:
        await asyncio.sleep(1)

    async def close_runtime() -> None:
        events.append("close")

    report = await coordinator.coordinate(
        forced=True,
        request_drain=lambda: events.append("drain"),
        drain=lambda _timeout: _true(),
        active_operations=lambda: 0,
        flush_checkpoints=checkpoint_flush,
        close_runtime=close_runtime,
        release_authority=lambda: events.append("release"),
    )

    assert report.completed is False
    assert report.blocked_items == ("checkpointing:timeout",)
    assert events == ["drain"]


async def _true() -> bool:
    return True


@pytest.mark.asyncio
async def test_orphan_containment_rejects_pid_reuse_before_terminator() -> None:
    expected = ProcessIdentity(
        attempt_id="attempt-a",
        owner_id="owner-a",
        pid=4242,
        start_token="kernel-start-a",
    )
    reused_pid = ProcessIdentity(
        attempt_id="attempt-a",
        owner_id="owner-a",
        pid=4242,
        start_token="kernel-start-b",
    )
    assert classify_process_identity(expected, reused_pid).disposition == ProcessDisposition.UNPROVEN.value

    called = False

    def terminator(_identity: ProcessIdentity) -> bool:
        nonlocal called
        called = True
        return True

    result = await ShutdownCoordinator().reconcile_processes(
        [expected],
        [reused_pid],
        terminator=terminator,
    )
    assert called is False
    assert result.terminated == 0
    assert result.blocked_items == ("process:attempt-a:process.identity_mismatch",)


@pytest.mark.asyncio
async def test_exact_process_identity_is_the_only_terminable_observation() -> None:
    expected = ProcessIdentity(
        attempt_id="attempt-b",
        owner_id="owner-b",
        pid=4343,
        start_token="kernel-start-b",
    )
    terminated: list[str] = []

    def terminator(identity: ProcessIdentity) -> bool:
        terminated.append(identity.attempt_id)
        return True

    result = await ShutdownCoordinator().reconcile_processes(
        [expected],
        [expected],
        terminator=terminator,
    )
    assert terminated == ["attempt-b"]
    assert result.terminated == 1
    assert result.reconciled == 1
    assert result.blocked is False


@pytest.mark.asyncio
async def test_registered_owned_child_is_terminated_during_graceful_shutdown(tmp_path: Path) -> None:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    daemon: AtlasDaemon | None = None
    try:
        token = None
        for _ in range(50):
            token = process_start_token(child.pid)
            if token is not None:
                break
            await asyncio.sleep(0.01)
        assert token is not None

        def observe() -> tuple[ProcessIdentity, ...]:
            if child.poll() is not None:
                return ()
            return (identity,)

        def terminate(_identity: ProcessIdentity) -> bool:
            child.terminate()
            child.wait(timeout=2)
            return child.poll() is not None

        daemon = AtlasDaemon(
            _config(tmp_path),
            process_observer=observe,
            process_terminator=terminate,
        )
        await daemon.start()
        identity = ProcessIdentity(
            attempt_id="child-attempt",
            owner_id=daemon.owner_id or "missing-owner",
            pid=child.pid,
            start_token=token,
        )
        daemon.register_child_process(identity)
        assert await daemon.shutdown(actor="integration", reason="child stop") is True
        assert child.poll() is not None
        assert daemon.shutdown_report is not None
        assert daemon.shutdown_report.children_terminated == 1
    finally:
        if daemon is not None and daemon.state is not DaemonState.STOPPED:
            await daemon.shutdown(actor="integration", reason="test cleanup")
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=2)
