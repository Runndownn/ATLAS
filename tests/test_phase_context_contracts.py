"""Contract and least-authority tests for T9.1.1."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

import pytest

from atlas.core.context import (
    ExecutionKind,
    PhaseContext,
    PhaseControlPolicy,
    PhaseServices,
)
from atlas.core.job_store import JobRecord, PhaseRecord
from atlas.core.orchestrator import PipelineConfig, PipelinePhase
from atlas.models import (
    Checkpoint,
    ControlAction,
    ControlRequest,
    ControlRequestState,
    ControlTarget,
    ControlTargetScope,
    ProgressAggregation,
    ProgressHistorySample,
    ProgressSnapshot,
    ProgressUpdate,
    ResumeDecision,
    ResumeDecisionKind,
    SafePointClass,
    safe_point_at_least,
)


NOW = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _checkpoint() -> Checkpoint:
    return Checkpoint(
        checkpoint_id="checkpoint-1",
        job_id="job-1",
        phase_run_id="phase-run-1",
        attempt_id="attempt-1",
        phase="fingerprinting",
        operation="hash-file-batch",
        phase_version="fingerprinting/1.0",
        operation_version="hash-file-batch/1.0",
        input_version="intake-generation/1",
        config_version="pipeline-config/1.0",
        policy_version="policy/1.0",
        input_digest=_digest("input"),
        config_digest=_digest("config"),
        policy_digest=_digest("policy"),
        cursor={"relative_path": "items/a.txt", "offset": 128},
        output_refs=("cas:sha256:" + "a" * 64,),
        safe_point_class=SafePointClass.BATCH,
        created_at=NOW,
    )


class _Progress:
    def __init__(self) -> None:
        self.updates: list[ProgressUpdate] = []

    async def report(self, update: ProgressUpdate, *, cancellation=None) -> ProgressSnapshot:
        self.updates.append(update)
        return ProgressSnapshot(
            job_id="job-1",
            phase_run_id="phase-run-1",
            attempt_id="attempt-1",
            sequence=len(self.updates),
            percent=update.percent,
            processed=update.processed,
            total=update.total,
            message=update.message,
            aggregation=update.aggregation,
            history_sample_ref=update.history_sample_ref,
            observed_at=update.reported_at,
        )


class _Controls:
    async def poll(self, *, cancellation=None):
        return ()

    async def control_point(self, *, cancellation=None):
        return None


class _Checkpoints:
    def __init__(self) -> None:
        self.values: list[Checkpoint] = []

    async def create(self, checkpoint: Checkpoint, *, cancellation=None) -> Checkpoint:
        self.values.append(checkpoint)
        return checkpoint


class _Results:
    def __init__(self) -> None:
        self.values: list[tuple[str, str]] = []

    async def write(self, *, output_ref: str, output_digest: str, cancellation=None) -> None:
        self.values.append((output_ref, output_digest))


class _Telemetry:
    def __init__(self) -> None:
        self.values: list[tuple[str, dict[str, object]]] = []

    async def emit(self, name, fields, *, cancellation=None) -> None:
        self.values.append((name, dict(fields)))


def test_progress_contract_separates_current_state_from_sampled_history() -> None:
    update = ProgressUpdate(
        percent=25,
        processed=1,
        total=4,
        message="token=not-a-secret-in-test",
        history_sample_ref="sample-1",
        reported_at=NOW,
    )
    assert update.message == "token=<REDACTED>"
    assert update.to_dict()["schema_version"] == "1.0"
    assert ProgressUpdate.from_dict(update.to_dict()) == update

    first = ProgressSnapshot(
        job_id="job-1",
        phase_run_id="phase-run-1",
        attempt_id="attempt-1",
        sequence=1,
        percent=25,
        processed=1,
        total=4,
        aggregation=ProgressAggregation.MONOTONIC_MAX,
        observed_at=NOW,
    )
    second = ProgressSnapshot(
        job_id="job-1",
        phase_run_id="phase-run-1",
        attempt_id="attempt-1",
        sequence=2,
        percent=50,
        processed=2,
        total=4,
        aggregation=ProgressAggregation.MONOTONIC_MAX,
        observed_at=NOW + timedelta(seconds=1),
    )
    second.validate_monotonic_successor(first)
    assert ProgressSnapshot.from_dict(second.to_dict()) == second

    sample = ProgressHistorySample(
        sample_id="sample-1",
        job_id="job-1",
        phase_run_id="phase-run-1",
        attempt_id="attempt-1",
        source_sequence=second.sequence,
        snapshot_digest=second.record_digest,
        sampled_at=NOW + timedelta(seconds=1),
        event_id="event-1",
    )
    assert ProgressHistorySample.from_dict(sample.to_dict()) == sample
    with pytest.raises(ValueError, match="must not move backward"):
        ProgressSnapshot(
            job_id="job-1",
            phase_run_id="phase-run-1",
            attempt_id="attempt-1",
            sequence=3,
            percent=10,
            processed=2,
            total=4,
            observed_at=NOW + timedelta(seconds=2),
        ).validate_monotonic_successor(second)


def test_control_request_has_typed_scope_idempotency_and_acknowledgement() -> None:
    target = ControlTarget(job_id="job-1", scope=ControlTargetScope.PHASE, phase_run_id="phase-run-1")
    request = ControlRequest(
        request_id="request-1",
        action=ControlAction.PAUSE,
        target=target,
        actor="operator-1",
        correlation_id="correlation-1",
        idempotency_key="pause-job-1-1",
        reason="operator requested a safe pause",
        requested_at=NOW,
    )
    assert request.requested is True
    assert ControlRequest.from_dict(request.to_dict()) == request

    applied = request.acknowledge(
        ControlRequestState.APPLIED,
        decided_by="lifecycle-coordinator",
        reason="checkpoint reached",
        decided_at=NOW + timedelta(seconds=1),
        checkpoint_ref="checkpoint-1",
    )
    assert applied.request_digest == request.request_digest
    assert applied.record_digest != request.record_digest
    assert ControlRequest.from_dict(applied.to_dict()) == applied
    with pytest.raises(ValueError, match="only a pending"):
        applied.acknowledge(ControlRequestState.REJECTED, decided_by="core", reason="duplicate")

    tampered = request.to_dict()
    tampered["reason"] = "different payload"
    with pytest.raises(ValueError, match="record_digest"):
        ControlRequest.from_dict(tampered)
    with pytest.raises(ValueError, match="requires phase_run_id"):
        ControlTarget(job_id="job-1", scope=ControlTargetScope.PHASE)


def test_checkpoint_is_reference_based_versioned_and_tamper_evident() -> None:
    checkpoint = _checkpoint()
    serialized = checkpoint.to_dict()
    assert serialized["schema_version"] == "1.0"
    assert Checkpoint.from_dict(serialized) == checkpoint
    assert safe_point_at_least(SafePointClass.PHASE_BOUNDARY, SafePointClass.BATCH)
    assert not safe_point_at_least(SafePointClass.ITEM, SafePointClass.BATCH)

    tampered = dict(serialized)
    tampered["cursor"] = {"offset": 999}
    with pytest.raises(ValueError, match="integrity_digest"):
        Checkpoint.from_dict(tampered)

    with pytest.raises(ValueError, match="unsupported value type"):
        Checkpoint(
            **{
                **{key: value for key, value in serialized.items() if key != "integrity_digest"},
                "cursor": {"opaque": object()},
            }
        )

    decision = ResumeDecision(
        checkpoint_id=checkpoint.checkpoint_id,
        decision=ResumeDecisionKind.RESUME,
        reason="all phase, input, policy, and schema versions match",
        evaluated_at=NOW,
    )
    assert ResumeDecision.from_dict(decision.to_dict()) == decision


@pytest.mark.asyncio
async def test_phase_context_delegates_only_to_bounded_services() -> None:
    progress = _Progress()
    controls = _Controls()
    checkpoints = _Checkpoints()
    results = _Results()
    telemetry = _Telemetry()
    context = PhaseContext(
        job_id="job-1",
        phase_run_id="phase-run-1",
        attempt_id="attempt-1",
        phase="fingerprinting",
        phase_config={"chunk_size": 1024},
        services=PhaseServices(progress, controls, checkpoints, results, telemetry),
        control_policy=PhaseControlPolicy(
            safe_point_class=SafePointClass.BATCH,
            max_control_latency_seconds=2.5,
        ),
        execution_kind=ExecutionKind.PLUGIN,
    )

    snapshot = await context.report_progress(ProgressUpdate(percent=10, processed=1, total=10, reported_at=NOW))
    assert snapshot.sequence == 1
    assert await context.poll_control() == ()
    assert await context.control_point() is None
    accepted = await context.checkpoint(_checkpoint())
    await context.write_result(output_ref="cas:sha256:" + "b" * 64, output_digest=_digest("output"))
    await context.emit_telemetry("phase.progress", {"sequence": snapshot.sequence})

    assert accepted.checkpoint_id == "checkpoint-1"
    assert context.execution_kind == ExecutionKind.PLUGIN.value
    assert context.control_policy.to_dict()["policy_digest"]
    assert not hasattr(context, "state_store")
    assert not hasattr(context, "job_store")
    assert not hasattr(context, "transition")
    assert not hasattr(context, "job")
    assert not hasattr(context, "phase_record")


def test_for_phase_extracts_identity_without_retaining_mutable_records() -> None:
    job = JobRecord.create(source_path="/tmp/source")
    phase_record = PhaseRecord(phase_id="phase-record-1", job_id=job.job_id, phase=PipelinePhase.RECONNAISSANCE.value)
    config = PipelineConfig.default(source_path="/tmp/source")
    context = PhaseContext.for_phase(job, config, phase_record, PipelinePhase.RECONNAISSANCE)

    assert context.job_id == job.job_id
    assert context.phase_run_id == phase_record.phase_id
    assert context.phase == PipelinePhase.RECONNAISSANCE.value
    assert context.phase_config is not None
    assert not hasattr(context, "config")
    assert not hasattr(context, "phase_record")
