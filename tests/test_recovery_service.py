"""Startup recovery decision-table, persistence, and convergence tests."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from atlas.core.job_store import JobRecord
from atlas.models.attempts import AttemptRecord, AttemptState, PhaseRunRecord
from atlas.models.checkpoints import Checkpoint, PhaseCheckpointPolicy, SafePointClass
from atlas.models.states import PhaseState
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.recovery.models import RecoveryDisposition
from atlas.recovery.registry import OperationSemanticsRegistry
from atlas.recovery.service import RecoveryService


NOW = datetime(2026, 1, 1, tzinfo=UTC)
INPUT_DIGEST = "a" * 64
CONFIG_DIGEST = "b" * 64
POLICY_DIGEST = "c" * 64


async def _seed(
    store: SQLiteStateStore,
    *,
    phase: str = "reconnaissance",
    semantics: bool = True,
    job_state: str = "running",
    phase_state: str = PhaseState.RUNNING.value,
    attempt_state: str = AttemptState.RUNNING.value,
    attempt_id: str = "attempt-1",
    checkpoint_ref: str | None = None,
) -> tuple[JobRecord, PhaseRunRecord, AttemptRecord]:
    now = NOW
    job = JobRecord(
        job_id=f"job-{attempt_id}",
        root_id=f"root-{attempt_id}",
        source_path="./source",
        status=job_state,
        lifecycle_state=job_state,
    )
    phase_semantics = OperationSemanticsRegistry.builtins().require(f"phase:{phase}")
    phase_values = {
        "phase_run_id": f"run-{attempt_id}",
        "job_id": job.job_id,
        "phase": phase,
        "ordinal": 0,
        "input_digest": INPUT_DIGEST,
        "config_digest": CONFIG_DIGEST,
        "policy_digest": POLICY_DIGEST,
        "state": phase_state,
        "started_at": now,
        "checkpoint_ref": checkpoint_ref,
    }
    attempt_values = {
        "attempt_id": attempt_id,
        "phase_run_id": phase_values["phase_run_id"],
        "job_id": job.job_id,
        "ordinal": 1,
        "backend_id": "test-backend",
        "fencing_token": f"fence-{attempt_id}",
        "input_digest": INPUT_DIGEST,
        "config_digest": CONFIG_DIGEST,
        "policy_digest": POLICY_DIGEST,
        "state": attempt_state,
        "started_at": now,
    }
    if semantics:
        phase_values.update(
            operation_semantics_id=phase_semantics.semantics_id,
            operation_semantics_version=phase_semantics.semantics_version,
            operation_semantics_digest=phase_semantics.semantics_digest,
        )
        attempt_values.update(
            operation_semantics_id=phase_semantics.semantics_id,
            operation_semantics_version=phase_semantics.semantics_version,
            operation_semantics_digest=phase_semantics.semantics_digest,
        )
    phase_run = PhaseRunRecord(**phase_values)
    attempt = AttemptRecord(**attempt_values)
    async with store.transaction() as transaction:
        await store.jobs.create(job, transaction=transaction)
        await store.phase_runs.create(phase_run, transaction=transaction)
        await store.attempts.create(attempt, transaction=transaction)
    return job, phase_run, attempt


async def _insert_checkpoint(
    store: SQLiteStateStore,
    phase_run: PhaseRunRecord,
    attempt: AttemptRecord,
    *,
    plugin_version: str = "none",
) -> Checkpoint:
    policy = PhaseCheckpointPolicy()
    checkpoint = Checkpoint(
        checkpoint_id=f"checkpoint-{attempt.attempt_id}",
        job_id=phase_run.job_id,
        phase_run_id=phase_run.phase_run_id,
        attempt_id=attempt.attempt_id,
        phase=phase_run.phase,
        operation=policy.operation,
        phase_version=policy.phase_version,
        operation_version=policy.operation_version,
        input_version=policy.input_version,
        config_version=policy.config_version,
        policy_version=policy.policy_version,
        input_digest=phase_run.input_digest,
        config_digest=phase_run.config_digest,
        policy_digest=phase_run.policy_digest,
        cursor={"ordinal": 1},
        output_refs=(),
        safe_point_class=SafePointClass.BATCH,
        backend_id=attempt.backend_id,
        plugin_version=plugin_version,
        fencing_epoch=attempt.fencing_epoch,
        created_at=NOW,
    )
    async with store.transaction() as transaction:
        await store.checkpoints.create(checkpoint, transaction=transaction)
    return checkpoint


@pytest.mark.asyncio
async def test_recovery_decision_table_is_conservative_across_semantics() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    service = RecoveryService(store)

    await _seed(store, semantics=False, attempt_id="legacy")
    await _seed(store, phase="deep_understanding", attempt_id="pure")
    await _seed(store, phase="controlled_extraction", attempt_id="external")
    summary = await service.reconcile_startup(now=NOW)
    by_attempt = {item.attempt_id: item for item in summary.decisions}

    assert by_attempt["legacy"].disposition == RecoveryDisposition.BLOCKED.value
    assert by_attempt["legacy"].reason_code == "semantics.legacy_unknown"
    assert by_attempt["pure"].disposition == RecoveryDisposition.RESUME.value
    assert by_attempt["pure"].effect_boundary == "none"
    assert by_attempt["external"].disposition == RecoveryDisposition.RECONCILIATION_REQUIRED.value
    assert by_attempt["external"].effect_boundary == "workspace"
    assert all(item.job_id and item.phase and item.attempt_id and item.next_action for item in summary.decisions)
    await store.close()


@pytest.mark.asyncio
async def test_valid_checkpoint_resumes_but_stale_plugin_is_blocked() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    job, phase_run, attempt = await _seed(store, attempt_id="valid", checkpoint_ref="checkpoint-valid")
    checkpoint = await _insert_checkpoint(store, phase_run, attempt)
    valid_summary = await RecoveryService(store).reconcile_startup(now=NOW)
    assert valid_summary.decisions[0].disposition == RecoveryDisposition.RESUME.value
    assert valid_summary.decisions[0].checkpoint_ref == checkpoint.checkpoint_id

    await store.close()

    # A second database proves the plugin binding mismatch is not silently
    # converted into a restart.
    stale = SQLiteStateStore(":memory:")
    await stale.connect()
    _, stale_phase, stale_attempt = await _seed(stale, attempt_id="stale", checkpoint_ref="checkpoint-stale")
    await _insert_checkpoint(stale, stale_phase, stale_attempt, plugin_version="old-plugin")
    stale_summary = await RecoveryService(stale).reconcile_startup(now=NOW)
    assert stale_summary.decisions[0].disposition == RecoveryDisposition.BLOCKED.value
    assert stale_summary.decisions[0].reason_code == "checkpoint.incompatible"
    await stale.close()


@pytest.mark.asyncio
async def test_repeated_startup_and_restart_persist_one_decision(tmp_path: Path) -> None:
    database = tmp_path / "recovery.sqlite3"
    first = SQLiteStateStore(database)
    await first.connect()
    await _seed(first, phase="deep_understanding", attempt_id="restart")
    service = RecoveryService(first)
    initial = await service.reconcile_startup(now=NOW)
    repeated = await service.reconcile_startup(now=NOW)
    assert initial.newly_persisted_decisions == 1
    assert repeated.newly_persisted_decisions == 0
    assert repeated.decisions[0].decision_digest == initial.decisions[0].decision_digest
    await first.close()

    second = SQLiteStateStore(database)
    await second.connect()
    after_restart = await RecoveryService(second).reconcile_startup(now=NOW)
    assert after_restart.newly_persisted_decisions == 0
    assert after_restart.decisions[0].decision_digest == initial.decisions[0].decision_digest
    stored = await second.recovery_decisions.get_for_attempt("restart")
    assert stored is not None
    projection = after_restart.status_projection()
    assert projection.to_dict()["decisions"][0]["attempt_id"] == "restart"
    await second.close()


@pytest.mark.asyncio
async def test_tampered_recovery_decision_fails_closed_on_read() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    await _seed(store, phase="deep_understanding", attempt_id="tampered")
    await RecoveryService(store).reconcile_startup(now=NOW)

    connection = store._read_connection()
    connection.execute(
        "UPDATE atlas_recovery_decisions SET decision_digest = ? WHERE attempt_id = ?",
        ("0" * 64, "tampered"),
    )
    connection.commit()

    with pytest.raises(PersistenceError) as error:
        await store.recovery_decisions.get_for_attempt("tampered")
    assert error.value.code is PersistenceErrorCode.CORRUPTION
    assert error.value.operation == "recovery_decision.read"
    await store.close()


@pytest.mark.asyncio
async def test_pause_and_cancellation_precede_recovery_action() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    await _seed(store, phase="deep_understanding", job_state="paused", attempt_id="paused")
    await _seed(store, phase="deep_understanding", job_state="cancel_requested", attempt_id="cancelled")
    summary = await RecoveryService(store).reconcile_startup(now=NOW)
    by_attempt = {item.attempt_id: item for item in summary.decisions}
    assert by_attempt["paused"].disposition == RecoveryDisposition.PAUSED.value
    assert by_attempt["cancelled"].disposition == RecoveryDisposition.CANCELLED.value
    await store.close()


@pytest.mark.asyncio
async def test_observable_child_process_without_proven_ownership_requires_reconciliation() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    await _seed(store, phase="deep_understanding", attempt_id="process")
    service = RecoveryService(
        store,
        child_process_observer=lambda attempt_id: (
            {"pid": 4242, "attempt_id": attempt_id, "state": "running", "ownership_proven": False},
        ),
    )
    summary = await service.reconcile_startup(now=NOW)
    decision = summary.decisions[0]
    assert decision.disposition == RecoveryDisposition.RECONCILIATION_REQUIRED.value
    assert decision.reason_code == "process.ownership_uncertain"
    assert "process:4242" in decision.evidence_refs
    await store.close()


@pytest.mark.asyncio
async def test_runtime_connect_runs_recovery_before_admission(tmp_path: Path) -> None:
    from atlas.core.runtime import AtlasRuntime

    runtime = AtlasRuntime(tmp_path / "runtime.sqlite3")
    await runtime.connect()
    assert runtime.recovery_summary is not None
    assert runtime.recovery_summary.scanned_jobs == 0
    await runtime.close()
