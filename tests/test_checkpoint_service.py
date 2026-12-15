"""Immutable checkpoint, compatibility, fencing, and rejection evidence tests."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

import pytest

from atlas.core.checkpoint_service import (
    CheckpointService,
    CheckpointValidationContext,
    CheckpointValidationError,
)
from atlas.core.job_store import JobRecord
from atlas.core.lifecycle import LifecycleCoordinator
from atlas.models.attempts import AttemptRecord, PhaseRunRecord
from atlas.models.checkpoints import Checkpoint, PhaseCheckpointPolicy
from atlas.models.states import AttemptState, PhaseState, StateEntity, TransitionCommand, TransitionReason
from atlas.persistence.sqlite import SQLiteStateStore


NOW = datetime(2026, 11, 10, 14, 0, tzinfo=UTC)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


async def _running_execution(store: SQLiteStateStore) -> tuple[JobRecord, PhaseRunRecord, AttemptRecord]:
    job = JobRecord(job_id="checkpoint-job", root_id="checkpoint-root", source_path="/tmp/checkpoint-source")
    phase_run = PhaseRunRecord(
        phase_run_id="checkpoint-phase-run",
        job_id=job.job_id,
        phase="fingerprinting",
        ordinal=0,
        input_digest="input-identity",
        config_digest="config-identity",
        policy_digest="policy-identity",
    )
    attempt = AttemptRecord(
        attempt_id="checkpoint-attempt",
        phase_run_id=phase_run.phase_run_id,
        job_id=job.job_id,
        ordinal=1,
        backend_id="backend-v1",
        plugin_id="atlas.phase.fingerprinting",
        plugin_version="plugin-v1",
        fencing_token="checkpoint-fence",
        input_digest=phase_run.input_digest,
        config_digest=phase_run.config_digest,
        policy_digest=phase_run.policy_digest,
    )
    async with store.transaction() as transaction:
        await store.jobs.create(job, transaction=transaction)
        await store.phase_runs.create(phase_run, transaction=transaction)
        await store.attempts.create(attempt, transaction=transaction)
    lifecycle = LifecycleCoordinator(store)
    await lifecycle.transition(
        TransitionCommand(
            entity=StateEntity.PHASE,
            entity_id=phase_run.phase_run_id,
            current=PhaseState.PENDING,
            requested=PhaseState.RUNNING,
            reason=TransitionReason.WORKER_CLAIMED,
            correlation_id="checkpoint-phase-start",
        )
    )
    await lifecycle.transition_attempt(
        TransitionCommand(
            entity=StateEntity.ATTEMPT,
            entity_id=attempt.attempt_id,
            current=AttemptState.READY,
            requested=AttemptState.RUNNING,
            reason=TransitionReason.WORKER_CLAIMED,
            correlation_id="checkpoint-attempt-start",
            evidence_refs=(phase_run.phase_run_id,),
            fencing_token=attempt.fencing_token,
            expected_fencing_epoch=0,
        ),
        outcome_class="checkpoint-test-started",
    )
    return (
        job,
        await store.phase_runs.get(phase_run.phase_run_id),
        await store.attempts.get(attempt.attempt_id),
    )


def _policy() -> PhaseCheckpointPolicy:
    return PhaseCheckpointPolicy(
        checkpoint_granularity="batch",
        resume_mode="restart_phase",
        operation="fingerprinting-boundary",
        phase_version="fingerprinting/1",
        operation_version="fingerprinting-boundary/1",
        input_version="intake-generation/1",
        config_version="phase-config/1",
        policy_version="phase-policy/1",
    )


def _checkpoint(phase_run: PhaseRunRecord, attempt: AttemptRecord, *, checkpoint_id: str, created_at: datetime, output_refs=(), predecessor=None) -> Checkpoint:
    policy = _policy()
    return Checkpoint(
        checkpoint_id=checkpoint_id,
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
        input_digest=_digest(phase_run.input_digest),
        config_digest=_digest(phase_run.config_digest),
        policy_digest=_digest(phase_run.policy_digest),
        cursor={"relative_item": "item-1", "offset": 12},
        output_refs=tuple(output_refs),
        safe_point_class=policy.checkpoint_granularity,
        backend_id=attempt.backend_id,
        plugin_version=attempt.plugin_version or "none",
        fencing_epoch=attempt.fencing_epoch,
        predecessor_checkpoint_id=predecessor,
        created_at=created_at,
    )


@pytest.mark.asyncio
async def test_checkpoint_round_trip_and_latest_compatible_restart_decision():
    store = SQLiteStateStore(":memory:")
    await store.connect()
    _, phase_run, attempt = await _running_execution(store)
    policy = _policy()
    context = CheckpointValidationContext.from_records(phase_run, attempt, policy=policy)
    service = CheckpointService(store, validation_context=context, policy=policy)
    first = _checkpoint(phase_run, attempt, checkpoint_id="checkpoint-1", created_at=NOW)
    second = _checkpoint(
        phase_run,
        attempt,
        checkpoint_id="checkpoint-2",
        created_at=NOW + timedelta(seconds=1),
        predecessor="checkpoint-1",
    )

    assert await service.create(first) == first
    assert await service.create(second) == second
    evaluation = await service.latest_compatible(phase_run.job_id, phase=phase_run.phase)
    assert evaluation is not None
    assert evaluation.checkpoint == second
    assert evaluation.decision.decision == "restart_phase"
    assert evaluation.decision.checkpoint_id == second.checkpoint_id
    assert await store.checkpoints.list(phase_run.job_id, phase=phase_run.phase) == [second, first]
    await store.close()


@pytest.mark.asyncio
async def test_superseded_checkpoint_is_not_selected_and_chain_is_retained():
    store = SQLiteStateStore(":memory:")
    await store.connect()
    _, phase_run, attempt = await _running_execution(store)
    policy = _policy()
    context = CheckpointValidationContext.from_records(phase_run, attempt, policy=policy)
    service = CheckpointService(store, validation_context=context, policy=policy)
    first = _checkpoint(phase_run, attempt, checkpoint_id="checkpoint-old", created_at=NOW)
    second = _checkpoint(
        phase_run,
        attempt,
        checkpoint_id="checkpoint-new",
        created_at=NOW + timedelta(seconds=1),
        predecessor="checkpoint-old",
    )
    await service.create(first)
    await service.create(second)
    assert await service.supersede(first.checkpoint_id, second.checkpoint_id, reason="newer boundary is authoritative") is True
    selected = await service.latest_compatible(phase_run.job_id, phase=phase_run.phase)
    assert selected is not None and selected.checkpoint == second
    retained = await store.checkpoints.list(phase_run.job_id, phase=phase_run.phase, include_superseded=True)
    assert [item.checkpoint_id for item in retained] == [second.checkpoint_id, first.checkpoint_id]
    await store.close()


@pytest.mark.asyncio
async def test_mismatch_and_missing_output_reject_without_resume_and_record_diagnostics():
    store = SQLiteStateStore(":memory:")
    await store.connect()
    _, phase_run, attempt = await _running_execution(store)
    policy = _policy()
    context = CheckpointValidationContext.from_records(phase_run, attempt, policy=policy)
    accepting = CheckpointService(store, validation_context=context, policy=policy, output_validator=lambda ref: True)
    checkpoint = _checkpoint(
        phase_run,
        attempt,
        checkpoint_id="checkpoint-output",
        created_at=NOW,
        output_refs=("output:missing-after-crash",),
    )
    await accepting.create(checkpoint)

    rejecting = CheckpointService(store, validation_context=context, policy=policy, output_validator=lambda ref: False)
    evaluation = await rejecting.evaluate_resume(checkpoint.checkpoint_id)
    assert evaluation.decision.decision == "reject"
    assert "referenced output" in evaluation.decision.reason
    decisions = await rejecting.decisions(checkpoint.checkpoint_id)
    assert decisions and decisions[0].decision == "reject"
    events = await store.durable_events.list(stream_key=f"job:{phase_run.job_id}")
    assert any(event["payload"].get("event_type") == "checkpoint.reject" for event in events)

    incompatible = CheckpointValidationContext.from_records(
        phase_run,
        attempt,
        policy=policy,
        config_digest="changed-config",
    )
    mismatch = await rejecting.validate(checkpoint, validation_context=incompatible)
    assert mismatch.decision == "reject"
    await store.close()


@pytest.mark.asyncio
async def test_checkpoint_creation_fails_closed_for_uncontained_path_reference_and_stale_fence():
    store = SQLiteStateStore(":memory:")
    await store.connect()
    _, phase_run, attempt = await _running_execution(store)
    policy = _policy()
    context = CheckpointValidationContext.from_records(phase_run, attempt, policy=policy)
    service = CheckpointService(store, validation_context=context, policy=policy)
    with pytest.raises(CheckpointValidationError, match="referenced output"):
        await service.create(
            _checkpoint(
                phase_run,
                attempt,
                checkpoint_id="checkpoint-path",
                created_at=NOW,
                output_refs=("path:missing-output",),
            )
        )

    stale_context = CheckpointValidationContext.from_records(
        phase_run,
        attempt,
        policy=policy,
    )
    stale_context = CheckpointValidationContext(
        **{
            **stale_context.__dict__,
            "fencing_epoch": stale_context.fencing_epoch + 1,
        }
    )
    compatible = _checkpoint(phase_run, attempt, checkpoint_id="checkpoint-fence", created_at=NOW)
    await service.create(compatible)
    decision = await service.validate(compatible, validation_context=stale_context)
    assert decision.decision == "reject"
    assert "fencing epoch" in decision.reason
    await store.close()
