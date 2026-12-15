"""Atomic lifecycle state, durable-event, and outbox verification."""

from __future__ import annotations

import pytest

from atlas.core.job_store import JobRecord, JobStore
from atlas.core.lifecycle import LifecycleCoordinator
from atlas.events.recorder import DurableEventRecorder
from atlas.models import (
    AttemptRecord,
    AttemptState,
    PhaseRunRecord,
    PhaseState,
    StateEntity,
    TransitionCommand,
    TransitionReason,
)
from atlas.persistence.errors import PersistenceError
from atlas.persistence.sqlite import SQLiteStateStore


async def _seed(store: SQLiteStateStore) -> tuple[JobRecord, PhaseRunRecord, AttemptRecord]:
    job = JobRecord(job_id="job-atomic", root_id="root-atomic", source_path="./source")
    phase_run = PhaseRunRecord(
        phase_run_id="run-atomic",
        job_id=job.job_id,
        phase="reconnaissance",
        ordinal=0,
        input_digest="input",
        config_digest="config",
        policy_digest="policy",
        state=PhaseState.PENDING,
    )
    attempt = AttemptRecord(
        attempt_id="attempt-atomic",
        phase_run_id=phase_run.phase_run_id,
        job_id=job.job_id,
        ordinal=1,
        backend_id="test",
        fencing_token="fence-atomic",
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
    correlation_id: str,
    expected_version: int = 0,
    idempotency_key: str | None = None,
    fencing_token: str | None = None,
    expected_fencing_epoch: int | None = None,
    evidence_refs: tuple[str, ...] = (),
) -> TransitionCommand:
    return TransitionCommand(
        entity=entity,
        entity_id=entity_id,
        current=current,
        requested=requested,
        reason=reason,
        correlation_id=correlation_id,
        expected_version=expected_version,
        idempotency_key=idempotency_key,
        fencing_token=fencing_token,
        expected_fencing_epoch=expected_fencing_epoch,
        evidence_refs=evidence_refs,
    )


@pytest.mark.asyncio
async def test_applied_transition_commits_state_event_and_outbox_together() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    job, _, _ = await _seed(store)
    try:
        result = await LifecycleCoordinator(store).transition(
            _command(
                entity=StateEntity.JOB,
                entity_id=job.job_id,
                current="pending",
                requested="running",
                reason=TransitionReason.WORKER_CLAIMED,
                correlation_id="atomic:start",
            )
        )
        events = await store.durable_events.list(stream_key=f"job:{job.job_id}")
        outbox = await store.durable_events.list_outbox()
        assert result.changed is True
        assert len(events) == 1
        assert len(outbox) == 1
        assert outbox[0]["event_id"] == events[0]["event_id"]
        assert outbox[0]["status"] == "pending"
        assert events[0]["job_id"] == job.job_id
        assert events[0]["payload"]["event_type"] == "job.started"
        assert events[0]["payload"]["transition_id"] == result.transition_id
        assert events[0]["local_sequence"] == 1
        assert len(await LifecycleCoordinator(store).transition_history(job.job_id)) == 1
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_idempotent_replay_does_not_duplicate_durable_event_or_outbox() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    job, _, _ = await _seed(store)
    try:
        command = _command(
            entity=StateEntity.JOB,
            entity_id=job.job_id,
            current="pending",
            requested="running",
            reason=TransitionReason.WORKER_CLAIMED,
            correlation_id="atomic:replay",
            idempotency_key="atomic-replay-key",
        )
        first = await LifecycleCoordinator(store).transition(command)
        replay = await LifecycleCoordinator(store).transition(command)
        assert replay.transition_id == first.transition_id
        assert replay.changed is True
        assert len(await store.durable_events.list(stream_key=f"job:{job.job_id}")) == 1
        assert len(await store.durable_events.list_outbox()) == 1
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_event_append_failure_rolls_back_state_audit_event_and_outbox(monkeypatch: pytest.MonkeyPatch) -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    job, _, _ = await _seed(store)

    async def fail_append(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("injected durable event append failure")

    monkeypatch.setattr(type(store.durable_events), "append", fail_append)
    try:
        with pytest.raises(RuntimeError, match="injected durable event append failure"):
            await LifecycleCoordinator(store).transition(
                _command(
                    entity=StateEntity.JOB,
                    entity_id=job.job_id,
                    current="pending",
                    requested="running",
                    reason=TransitionReason.WORKER_CLAIMED,
                    correlation_id="atomic:rollback",
                )
            )
        persisted = await store.jobs.get(job.job_id)
        assert persisted is not None
        assert (persisted.lifecycle_state, persisted.state_version) == ("pending", 0)
        assert await LifecycleCoordinator(store).transition_history(job.job_id) == []
        assert await store.durable_events.list() == []
        assert await store.durable_events.list_outbox() == []
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_attempt_outcome_and_event_rollback_together_on_outcome_failure(monkeypatch: pytest.MonkeyPatch) -> None:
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
            correlation_id="atomic:phase-start",
        )
    )

    async def fail_outcome(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("injected outcome append failure")

    monkeypatch.setattr(type(store.attempts), "append_outcome", fail_outcome)
    try:
        with pytest.raises(RuntimeError, match="injected outcome append failure"):
            await coordinator.transition_attempt(
                _command(
                    entity=StateEntity.ATTEMPT,
                    entity_id=attempt.attempt_id,
                    current=AttemptState.READY.value,
                    requested=AttemptState.RUNNING.value,
                    reason=TransitionReason.WORKER_CLAIMED,
                    correlation_id="atomic:attempt-start",
                    fencing_token=attempt.fencing_token,
                    expected_fencing_epoch=0,
                    evidence_refs=("attempt:atomic",),
                ),
                outcome_class="execution_started",
            )
        persisted = await store.attempts.get(attempt.attempt_id)
        assert persisted is not None
        assert persisted.state == AttemptState.READY.value
        assert await store.attempts.list_outcomes(attempt.attempt_id) == []
        assert await coordinator.transition_history(attempt.attempt_id) == []
        assert len(await store.durable_events.list()) == 1
        assert len(await store.durable_events.list_outbox()) == 1
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_recorder_rejects_calls_without_the_active_store_transaction() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        recorder = DurableEventRecorder(store)
        command = _command(
            entity=StateEntity.JOB,
            entity_id="job-atomic",
            current="pending",
            requested="running",
            reason=TransitionReason.WORKER_CLAIMED,
            correlation_id="atomic:contract",
        )
        from atlas.persistence.base import TransitionReceipt

        with pytest.raises(PersistenceError, match="active caller transaction"):
            await recorder.record_transition(
                command,
                TransitionReceipt(
                    accepted=True,
                    outcome="applied",
                    transition_id="transition-1",
                    current_state="pending",
                    current_version=0,
                    resulting_version=1,
                ),
                event_type="job.started",
                transaction=object(),  # type: ignore[arg-type]
            )
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_legacy_job_store_event_projects_to_durable_history_and_outbox() -> None:
    job_store = JobStore(":memory:")
    await job_store.connect()
    try:
        legacy_id = await job_store.store_event(
            "job-compat",
            "atlas.test",
            {"ok": True},
            "atlas.test.queue",
        )
        assert [item["event_id"] for item in await job_store.list_events("job-compat")] == [legacy_id]
        durable = await job_store.state_store.durable_events.list(stream_key="job:job-compat")
        outbox = await job_store.state_store.durable_events.list_outbox()
        assert len(durable) == 1
        assert durable[0]["payload"]["legacy_event_id"] == legacy_id
        assert len(outbox) == 1
        assert outbox[0]["destination"] == "atlas.test.queue"
        assert outbox[0]["event_id"] == durable[0]["event_id"]
    finally:
        await job_store.close()
