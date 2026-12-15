"""Durable control-request, idempotency, and safe-point contract tests."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

from atlas.core.control_service import ControlAuthorizationError, ControlRequestService
from atlas.core.job_store import JobRecord, JobStore, PhaseRecord
from atlas.core.lifecycle import LifecycleCoordinator
from atlas.core.runtime import AtlasRuntime
from atlas.models.attempts import AttemptRecord, PhaseRunRecord
from atlas.models.states import AttemptState, PhaseState, PipelinePhase, StateEntity, TransitionCommand, TransitionReason


def test_built_in_phases_declare_a_bounded_control_latency():
    runtime = AtlasRuntime()
    for phase, handler in runtime.phase_handlers.items():
        policy = getattr(handler, "control_policy", None)
        assert policy is not None, phase
        assert 0.0 <= policy.max_control_latency_seconds <= 30.0, phase
        assert policy.pauseable is True
        assert policy.cancellable is True


async def _running_job(store: JobStore, job_id: str = "control-job") -> JobRecord:
    job = JobRecord(
        job_id=job_id,
        root_id=str(uuid4()),
        source_path="/tmp/atlas-control-fixture",
    )
    await store.create_job(job)
    lifecycle = LifecycleCoordinator(store.state_store)
    await lifecycle.transition_job(
        TransitionCommand(
            entity=StateEntity.JOB,
            entity_id=job.job_id,
            current="pending",
            requested="running",
            reason=TransitionReason.WORKER_CLAIMED,
            expected_version=job.state_version,
            correlation_id=str(uuid4()),
        ),
        job=job,
    )
    return job


@pytest.mark.asyncio
async def test_duplicate_controls_are_idempotent_and_conflicts_are_rejected():
    store = JobStore(":memory:")
    await store.connect()
    await _running_job(store)
    service = ControlRequestService(store.state_store, job_id="control-job")

    first = await service.submit(
        action="pause",
        actor="operator",
        reason="hold for review",
        idempotency_key="operator-pause-1",
        correlation_id="correlation-a",
    )
    replay = await service.submit(
        action="pause",
        actor="operator",
        reason="hold for review",
        idempotency_key="operator-pause-1",
        correlation_id="correlation-b",
    )

    assert replay.request_id == first.request_id
    assert replay.record_digest == first.record_digest
    with pytest.raises(ValueError, match="idempotency key conflicts"):
        await service.submit(
            action="pause",
            actor="operator",
            reason="different operation",
            idempotency_key="operator-pause-1",
        )
    await store.close()


@pytest.mark.asyncio
async def test_pause_is_pending_until_safe_point_then_visible_to_second_store(tmp_path: Path):
    database = tmp_path / "controls.sqlite3"
    owner_store = JobStore(str(database))
    await owner_store.connect()
    job = await _running_job(owner_store, "cross-process-control")

    controller_store = JobStore(str(database))
    await controller_store.connect()
    controller = ControlRequestService(controller_store.state_store, job_id=job.job_id)
    request = await controller.submit(
        action="pause",
        actor="cli.operator",
        reason="pause at the next safe point",
        idempotency_key="cross-process-pause",
    )
    assert request.state == "pending"
    assert (await owner_store.get_job(job.job_id)).lifecycle_state == "running"

    owner = ControlRequestService(owner_store.state_store, job_id=job.job_id, job_record=job)
    applied = await owner.control_point()
    assert applied is not None
    assert applied.request_id == request.request_id
    assert applied.state == "applied"

    observed = await controller_store.state_store.controls.get(request.request_id)
    observed_job = await controller_store.get_job(job.job_id)
    assert observed is not None and observed.state == "applied"
    assert observed_job is not None and observed_job.lifecycle_state == "paused"
    durable_events = await controller_store.state_store.durable_events.list(stream_key=f"job:{job.job_id}")
    assert any(event["event_class"] == "control" for event in durable_events)
    await controller_store.close()
    await owner_store.close()


@pytest.mark.asyncio
async def test_phase_safe_point_reconciles_phase_and_attempt_atomically():
    store = JobStore(":memory:")
    await store.connect()
    job = await _running_job(store, "phase-safe-point")
    phase_run = PhaseRunRecord(
        phase_run_id="phase-safe-point-run",
        job_id=job.job_id,
        phase=PipelinePhase.RECONNAISSANCE.value,
        ordinal=0,
        input_digest="input-digest",
        config_digest="config-digest",
        policy_digest="policy-digest",
    )
    attempt = AttemptRecord(
        attempt_id="phase-safe-point-attempt",
        phase_run_id=phase_run.phase_run_id,
        job_id=job.job_id,
        ordinal=1,
        backend_id="test",
        fencing_token="safe-point-fence",
        input_digest=phase_run.input_digest,
        config_digest=phase_run.config_digest,
        policy_digest=phase_run.policy_digest,
    )
    await store.create_phase_execution(
        phase=PhaseRecord(
            phase_id="phase-safe-point-legacy",
            job_id=job.job_id,
            phase=PipelinePhase.RECONNAISSANCE.value,
        ),
        phase_run=phase_run,
        attempt=attempt,
    )
    lifecycle = LifecycleCoordinator(store.state_store)
    await lifecycle.transition_phase(
        TransitionCommand(
            entity=StateEntity.PHASE,
            entity_id=phase_run.phase_run_id,
            current=PhaseState.PENDING,
            requested=PhaseState.RUNNING,
            reason=TransitionReason.WORKER_CLAIMED,
            expected_version=phase_run.state_version,
            correlation_id=str(uuid4()),
        )
    )
    started = await lifecycle.transition_attempt(
        TransitionCommand(
            entity=StateEntity.ATTEMPT,
            entity_id=attempt.attempt_id,
            current=AttemptState.READY,
            requested=AttemptState.RUNNING,
            reason=TransitionReason.WORKER_CLAIMED,
            expected_version=attempt.state_version,
            correlation_id=str(uuid4()),
            evidence_refs=(phase_run.phase_run_id,),
            fencing_token=attempt.fencing_token,
            expected_fencing_epoch=0,
        ),
        outcome_class="test_started",
    )
    assert started.requested == AttemptState.RUNNING.value
    service = ControlRequestService(
        store.state_store,
        job_id=job.job_id,
        phase_run_id=phase_run.phase_run_id,
        attempt_id=attempt.attempt_id,
        job_record=job,
    )
    request = await service.submit(action="pause", actor="operator", reason="safe point")
    applied = await service.apply_at_safe_point(request.request_id)
    assert applied is not None and applied.state == "applied"
    current_phase = await store.state_store.phase_runs.get(phase_run.phase_run_id)
    current_attempt = await store.state_store.attempts.get(attempt.attempt_id)
    current_job = await store.state_store.jobs.get(job.job_id)
    assert current_phase is not None and current_phase.state == PhaseState.RETRY_WAIT.value
    assert current_attempt is not None and current_attempt.state == AttemptState.CANCELLED.value
    assert current_job is not None and current_job.lifecycle_state == "paused"
    await store.close()


@pytest.mark.asyncio
async def test_unauthorized_request_is_not_persisted_and_terminal_cancel_is_rejected():
    store = JobStore(":memory:")
    await store.connect()
    job = await _running_job(store, "authorization-control")
    unauthorized = ControlRequestService(
        store.state_store,
        job_id=job.job_id,
        authorizer=lambda actor, action, target: actor == "trusted-operator",
    )
    with pytest.raises(ControlAuthorizationError):
        await unauthorized.submit(action="cancel", actor="untrusted", reason="no")
    assert await store.state_store.controls.list_pending(job_id=job.job_id) == []

    lifecycle = LifecycleCoordinator(store.state_store)
    await lifecycle.transition_job(
        TransitionCommand(
            entity=StateEntity.JOB,
            entity_id=job.job_id,
            current="running",
            requested="succeeded",
            reason=TransitionReason.SUCCESS,
            expected_version=job.state_version,
            correlation_id=str(uuid4()),
            evidence_refs=(job.job_id,),
        ),
        job=job,
    )
    service = ControlRequestService(store.state_store, job_id=job.job_id)
    rejected = await service.submit(action="cancel", actor="trusted-operator", reason="late cancel")
    assert rejected.state == "rejected"
    assert "terminal" in (rejected.decision_reason or "")
    assert (await store.state_store.jobs.get(job.job_id)).lifecycle_state == "succeeded"
    await store.close()
