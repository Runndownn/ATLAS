"""Canonical command ledger, client equivalence, and redacted status tests."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from atlas.core.control_service import ControlRequestService
from atlas.core.job_store import JobRecord, JobStore
from atlas.core.lifecycle import LifecycleCoordinator
from atlas.models.commands import CommandConflictError, CommandState, CommandTarget, CommandTargetScope
from atlas.models.states import StateEntity, TransitionCommand, TransitionReason
from atlas.service.commands import CommandService
from atlas.status.service import StatusService


async def _running_job(store: JobStore, job_id: str = "command-job") -> JobRecord:
    job = JobRecord(job_id=job_id, root_id=str(uuid4()), source_path="/private/source/path")
    await store.create_job(job)
    await LifecycleCoordinator(store.state_store).transition_job(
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
async def test_command_controls_are_durable_idempotent_and_owner_settled():
    store = JobStore(":memory:")
    await store.connect()
    job = await _running_job(store)
    service = CommandService(store.state_store)
    target = CommandTarget(job_id=job.job_id, scope=CommandTargetScope.JOB)

    first = await service.submit(
        action="pause",
        actor="python.operator",
        reason="hold",
        target=target,
        idempotency_key="pause-once",
    )
    replay = await service.submit(
        action="pause",
        actor="python.operator",
        reason="hold",
        target=target,
        idempotency_key="pause-once",
    )
    assert first.command_id == replay.command_id
    assert first.state == CommandState.PENDING.value
    with pytest.raises(CommandConflictError):
        await service.submit(
            action="pause",
            actor="python.operator",
            reason="different",
            target=target,
            idempotency_key="pause-once",
        )

    applied_control = await ControlRequestService(store.state_store, job_id=job.job_id).control_point()
    assert applied_control is not None and applied_control.state == "applied"
    applied = await service.get(first.command_id)
    assert applied is not None and applied.state == CommandState.APPLIED.value
    await store.close()


@pytest.mark.asyncio
async def test_submission_command_executes_once_and_replay_does_not_rerun():
    store = JobStore(":memory:")
    await store.connect()
    service = CommandService(store.state_store)
    calls = 0

    async def executor():
        nonlocal calls
        calls += 1
        return SimpleNamespace(job_id="submitted-job")

    first = await service.submit_pipeline(
        payload_digest=service.digest_payload({"pipeline_id": "submitted-job"}),
        actor="python.submit",
        reason="submit fixture",
        idempotency_key="submit-once",
        executor=executor,
    )
    replay = await service.submit_pipeline(
        payload_digest=service.digest_payload({"pipeline_id": "submitted-job"}),
        actor="python.submit",
        reason="submit fixture",
        idempotency_key="submit-once",
        executor=lambda: pytest.fail("replayed submission must not execute"),
    )
    assert calls == 1
    assert first.command_id == replay.command_id
    assert replay.state == CommandState.APPLIED.value
    assert replay.result_ref == "submitted-job"
    await store.close()


@pytest.mark.asyncio
async def test_status_service_is_read_only_and_redacts_source_path():
    store = JobStore(":memory:")
    await store.connect()
    job = await _running_job(store, "status-job")
    service = StatusService(store.state_store)

    public = await service.get_job(job.job_id)
    sensitive = await service.get_job(job.job_id, include_sensitive=True)
    assert public is not None and public.source_path is None
    assert public.source_available is True
    assert sensitive is not None and sensitive.source_path == "/private/source/path"
    assert (await store.get_job(job.job_id)).lifecycle_state == "running"
    await store.close()
