"""Compare-and-set lifecycle and fencing tests."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from atlas.core.job_store import JobRecord
from atlas.core.lifecycle import LifecycleCoordinator
from atlas.models import AttemptRecord, AttemptState, PhaseRunRecord, PhaseState, StateEntity, TransitionCommand, TransitionError, TransitionErrorCode, TransitionReason
from atlas.persistence.sqlite import SQLiteStateStore


async def _seed(store: SQLiteStateStore) -> tuple[JobRecord, PhaseRunRecord, AttemptRecord]:
    job = JobRecord(job_id="job-1", root_id="root-1", source_path="./source")
    phase_run = PhaseRunRecord(
        phase_run_id="run-1",
        job_id=job.job_id,
        phase="reconnaissance",
        ordinal=0,
        input_digest="input",
        config_digest="config",
        policy_digest="policy",
        state=PhaseState.PENDING,
    )
    attempt = AttemptRecord(
        attempt_id="attempt-1",
        phase_run_id=phase_run.phase_run_id,
        job_id=job.job_id,
        ordinal=1,
        backend_id="test",
        fencing_token="token-1",
        input_digest="input",
        config_digest="config",
        policy_digest="policy",
    )
    async with store.transaction() as transaction:
        await store.jobs.create(job, transaction=transaction)
        await store.phase_runs.create(phase_run, transaction=transaction)
        await store.attempts.create(attempt, transaction=transaction)
    return job, phase_run, attempt


def _command(
    *,
    entity: StateEntity,
    entity_id: str,
    current: str,
    requested: str,
    reason: TransitionReason,
    expected_version: int,
    correlation_id: str,
    evidence_refs: tuple[str, ...] = ("evidence:1",),
    idempotency_key: str | None = None,
    fencing_token: str | None = None,
    expected_fencing_epoch: int | None = None,
) -> TransitionCommand:
    return TransitionCommand(
        entity=entity,
        entity_id=entity_id,
        current=current,
        requested=requested,
        reason=reason,
        expected_version=expected_version,
        correlation_id=correlation_id,
        evidence_refs=evidence_refs,
        idempotency_key=idempotency_key,
        fencing_token=fencing_token,
        expected_fencing_epoch=expected_fencing_epoch,
    )


@pytest.mark.asyncio
async def test_coordinator_commits_versioned_transitions_and_fenced_outcomes():
    store = SQLiteStateStore(":memory:")
    await store.connect()
    job, phase_run, attempt = await _seed(store)
    coordinator = LifecycleCoordinator(store)

    job_started = await coordinator.transition_job(
        _command(
            entity=StateEntity.JOB,
            entity_id=job.job_id,
            current="pending",
            requested="running",
            reason=TransitionReason.WORKER_CLAIMED,
            expected_version=0,
            correlation_id="job-start",
            evidence_refs=(),
        ),
        job=job,
    )
    assert job_started.resulting_version == 1
    assert job.lifecycle_state == "running"
    assert job.status.value == "running"

    phase_start = _command(
        entity=StateEntity.PHASE,
        entity_id=phase_run.phase_run_id,
        current=PhaseState.PENDING.value,
        requested=PhaseState.RUNNING.value,
        reason=TransitionReason.WORKER_CLAIMED,
        expected_version=0,
        correlation_id="phase-start",
        evidence_refs=(),
    )
    started = await coordinator.transition(phase_start)
    assert started.resulting_version == 1

    attempt_start = _command(
        entity=StateEntity.ATTEMPT,
        entity_id=attempt.attempt_id,
        current=AttemptState.READY.value,
        requested=AttemptState.RUNNING.value,
        reason=TransitionReason.WORKER_CLAIMED,
        expected_version=0,
        correlation_id="attempt-start",
        fencing_token=attempt.fencing_token,
        expected_fencing_epoch=0,
        idempotency_key="attempt-start-key",
    )
    claimed = await coordinator.transition_attempt(attempt_start, outcome_class="execution_started")
    assert claimed.fencing_epoch == 1
    await coordinator.transition_attempt(attempt_start, outcome_class="execution_started")
    assert len(await store.attempts.list_outcomes(attempt.attempt_id)) == 1

    running = await store.attempts.get(attempt.attempt_id)
    assert running.state == AttemptState.RUNNING.value
    assert running.state_version == 1
    assert running.fencing_epoch == 1

    terminal = _command(
        entity=StateEntity.ATTEMPT,
        entity_id=attempt.attempt_id,
        current=AttemptState.RUNNING.value,
        requested=AttemptState.SUCCEEDED.value,
        reason=TransitionReason.SUCCESS,
        expected_version=1,
        correlation_id="attempt-success",
        fencing_token=attempt.fencing_token,
        expected_fencing_epoch=1,
    )
    await coordinator.transition_attempt(
        terminal,
        outcome_class="execution_succeeded",
        result_digest="result-digest",
    )
    outcomes = await store.attempts.list_outcomes(attempt.attempt_id)
    assert [item.sequence for item in outcomes] == [1, 2]
    assert [item.state for item in outcomes] == [AttemptState.RUNNING.value, AttemptState.SUCCEEDED.value]

    phase_terminal = _command(
        entity=StateEntity.PHASE,
        entity_id=phase_run.phase_run_id,
        current=PhaseState.RUNNING.value,
        requested=PhaseState.SUCCEEDED.value,
        reason=TransitionReason.SUCCESS,
        expected_version=1,
        correlation_id="phase-success",
    )
    await coordinator.transition(phase_terminal)
    assert (await store.phase_runs.get(phase_run.phase_run_id)).state == PhaseState.SUCCEEDED.value
    assert await store.phase_runs.legacy_status(phase_run.phase_run_id) == "completed"
    await store.close()


@pytest.mark.asyncio
async def test_stale_versions_and_fences_are_rejected_and_audited():
    store = SQLiteStateStore(":memory:")
    await store.connect()
    _, phase_run, attempt = await _seed(store)
    coordinator = LifecycleCoordinator(store)
    await coordinator.transition(
        _command(
            entity=StateEntity.PHASE,
            entity_id=phase_run.phase_run_id,
            current=PhaseState.PENDING.value,
            requested=PhaseState.RUNNING.value,
            reason=TransitionReason.WORKER_CLAIMED,
            expected_version=0,
            correlation_id="phase-start",
            evidence_refs=(),
        )
    )
    await coordinator.transition_attempt(
        _command(
            entity=StateEntity.ATTEMPT,
            entity_id=attempt.attempt_id,
            current=AttemptState.READY.value,
            requested=AttemptState.RUNNING.value,
            reason=TransitionReason.WORKER_CLAIMED,
            expected_version=0,
            correlation_id="attempt-start",
            fencing_token=attempt.fencing_token,
            expected_fencing_epoch=0,
        ),
        outcome_class="execution_started",
    )
    with pytest.raises(TransitionError) as stale_version:
        await coordinator.transition(
            _command(
                entity=StateEntity.PHASE,
                entity_id=phase_run.phase_run_id,
                current=PhaseState.PENDING.value,
                requested=PhaseState.RUNNING.value,
                reason=TransitionReason.WORKER_CLAIMED,
                expected_version=0,
                correlation_id="phase-stale",
                evidence_refs=(),
            )
        )
    assert stale_version.value.code is TransitionErrorCode.STALE_VERSION
    history = await coordinator.transition_history(phase_run.phase_run_id)
    assert history[-1]["outcome"] == "rejected"
    assert history[-1]["error_code"] == TransitionErrorCode.STALE_VERSION.value

    second = AttemptRecord(
        attempt_id="attempt-2",
        phase_run_id=phase_run.phase_run_id,
        job_id="job-1",
        ordinal=2,
        backend_id="test",
        fencing_token="token-2",
        input_digest="input",
        config_digest="config",
        policy_digest="policy",
    )
    async with store.transaction() as transaction:
        await store.attempts.create(second, transaction=transaction)
    await coordinator.transition_attempt(
        _command(
            entity=StateEntity.ATTEMPT,
            entity_id=second.attempt_id,
            current=AttemptState.READY.value,
            requested=AttemptState.RUNNING.value,
            reason=TransitionReason.WORKER_CLAIMED,
            expected_version=0,
            correlation_id="attempt-2-start",
            fencing_token=second.fencing_token,
            expected_fencing_epoch=1,
        ),
        outcome_class="execution_started",
    )
    with pytest.raises(TransitionError) as stale_fence:
        await coordinator.transition_attempt(
            _command(
                entity=StateEntity.ATTEMPT,
                entity_id=attempt.attempt_id,
                current=AttemptState.RUNNING.value,
                requested=AttemptState.SUCCEEDED.value,
                reason=TransitionReason.SUCCESS,
                expected_version=1,
                correlation_id="attempt-1-stale-result",
                fencing_token=attempt.fencing_token,
                expected_fencing_epoch=1,
            ),
            outcome_class="late_success",
        )
    assert stale_fence.value.code is TransitionErrorCode.STALE_FENCE
    assert [item.state for item in await store.attempts.list_outcomes(attempt.attempt_id)] == [AttemptState.RUNNING.value]
    await store.close()


@pytest.mark.asyncio
async def test_idempotency_replay_returns_original_transition_without_duplicate_mutation():
    store = SQLiteStateStore(":memory:")
    await store.connect()
    _, phase_run, _ = await _seed(store)
    coordinator = LifecycleCoordinator(store)
    command = _command(
        entity=StateEntity.PHASE,
        entity_id=phase_run.phase_run_id,
        current=PhaseState.PENDING.value,
        requested=PhaseState.RUNNING.value,
        reason=TransitionReason.WORKER_CLAIMED,
        expected_version=0,
        correlation_id="phase-idempotent",
        evidence_refs=(),
        idempotency_key="phase-start-key",
    )
    first = await coordinator.transition(command)
    replay = await coordinator.transition(command)
    assert replay.transition_id == first.transition_id
    assert replay.changed is True
    assert len(await coordinator.transition_history(phase_run.phase_run_id)) == 1
    await store.close()


@pytest.mark.asyncio
async def test_concurrent_compare_and_set_has_one_winner_and_audited_loser(tmp_path: Path):
    db_path = tmp_path / "transition-race.sqlite3"
    setup = SQLiteStateStore(db_path)
    await setup.connect()
    _, phase_run, _ = await _seed(setup)
    await setup.close()
    first_store = SQLiteStateStore(db_path, busy_timeout_ms=500)
    second_store = SQLiteStateStore(db_path, busy_timeout_ms=500)
    await first_store.connect()
    await second_store.connect()

    async def run(store: SQLiteStateStore, correlation_id: str) -> str:
        try:
            await LifecycleCoordinator(store).transition(
                _command(
                    entity=StateEntity.PHASE,
                    entity_id=phase_run.phase_run_id,
                    current=PhaseState.PENDING.value,
                    requested=PhaseState.RUNNING.value,
                    reason=TransitionReason.WORKER_CLAIMED,
                    expected_version=0,
                    correlation_id=correlation_id,
                    evidence_refs=(),
                )
            )
            return "winner"
        except TransitionError as error:
            assert error.code is TransitionErrorCode.STALE_VERSION
            return "loser"

    results = await asyncio.gather(run(first_store, "race-a"), run(second_store, "race-b"))
    assert sorted(results) == ["loser", "winner"]
    history = await LifecycleCoordinator(first_store).transition_history(phase_run.phase_run_id)
    assert [item["outcome"] for item in history] == ["applied", "rejected"]
    await second_store.close()
    await first_store.close()


def test_orchestrator_does_not_assign_authoritative_lifecycle_status_directly():
    source = Path("atlas/core/orchestrator.py").read_text(encoding="utf-8")
    assert "job.status =" not in source
    assert "phase_record.status =" not in source
