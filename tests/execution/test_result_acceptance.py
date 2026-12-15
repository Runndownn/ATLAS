"""Coordinator-side work-result validation, fencing, and atomicity tests."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from atlas.artifacts import ContentIdentity, ContentIntegrityStatus
from atlas.artifacts.workspace import WorkspaceRecord, WorkspaceStatus
from atlas.core.job_store import JobRecord
from atlas.core.lifecycle import LifecycleCoordinator
from atlas.execution import (
    ExecutionResourceBudget,
    WorkInputRef,
    WorkOutputRef,
    WorkResult,
    WorkResultStatus,
    WorkSpec,
    WorkUsage,
)
from atlas.models import (
    AttemptRecord,
    AttemptState,
    PhaseRunRecord,
    PhaseState,
    StateEntity,
    TransitionCommand,
    TransitionReason,
)
from atlas.persistence.sqlite import SQLiteStateStore


CREATED = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)


async def _running_attempt() -> tuple[SQLiteStateStore, LifecycleCoordinator, AttemptRecord, PhaseRunRecord]:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    job = JobRecord(job_id="job-result", root_id="root-result", source_path="./source")
    phase = PhaseRunRecord(
        phase_run_id="phase-result",
        job_id=job.job_id,
        phase="reconnaissance",
        ordinal=0,
        input_digest="a" * 64,
        config_digest="b" * 64,
        policy_digest="c" * 64,
    )
    attempt = AttemptRecord(
        attempt_id="attempt-result",
        phase_run_id=phase.phase_run_id,
        job_id=job.job_id,
        ordinal=1,
        backend_id="in_process",
        plugin_id="bundled.analyzer",
        plugin_version="1.0.0",
        fencing_token="fence-result",
        input_digest=phase.input_digest,
        config_digest=phase.config_digest,
        policy_digest=phase.policy_digest,
    )
    async with store.transaction() as transaction:
        await store.jobs.create(job, transaction=transaction)
        await store.phase_runs.create(phase, transaction=transaction)
        await store.attempts.create(attempt, transaction=transaction)
    coordinator = LifecycleCoordinator(store)
    await coordinator.transition(
        TransitionCommand(
            entity=StateEntity.PHASE,
            entity_id=phase.phase_run_id,
            current=PhaseState.PENDING,
            requested=PhaseState.RUNNING,
            reason=TransitionReason.WORKER_CLAIMED,
            correlation_id="result:phase-start",
        )
    )
    await coordinator.transition_attempt(
        TransitionCommand(
            entity=StateEntity.ATTEMPT,
            entity_id=attempt.attempt_id,
            current=AttemptState.READY,
            requested=AttemptState.RUNNING,
            reason=TransitionReason.WORKER_CLAIMED,
            correlation_id="result:attempt-start",
            evidence_refs=("claim:result",),
            fencing_token=attempt.fencing_token,
            expected_fencing_epoch=0,
        ),
        outcome_class="execution_started",
    )
    current = await store.attempts.get(attempt.attempt_id)
    assert current is not None
    return store, coordinator, current, phase


def _spec(attempt: AttemptRecord, *, work_id: str = "work-result") -> WorkSpec:
    return WorkSpec(
        operation_id="analyze",
        operation_version="1.0",
        handler_id=attempt.plugin_id or "bundled.analyzer",
        handler_version=attempt.plugin_version or "1.0.0",
        input_refs=(
            WorkInputRef(
                reference_id="input:result",
                identity_kind="content",
                identity_digest="d" * 64,
                size_bytes=12,
                content_type="text/plain",
            ),
        ),
        config_digest=attempt.config_digest,
        policy_digest=attempt.policy_digest,
        registry_digest="e" * 64,
        resource_budget=ExecutionResourceBudget(
            max_cpu_seconds=10,
            max_wall_seconds=60,
            max_memory_bytes=1024 * 1024,
            max_output_bytes=1024,
            max_temp_bytes=1024,
            max_processes=0,
            max_findings=10,
            max_diagnostics=10,
        ),
        deadline=CREATED + timedelta(seconds=30),
        idempotency_key=f"idempotency:{work_id}",
        attempt_id=attempt.attempt_id,
        work_id=work_id,
        fencing_token=attempt.fencing_token,
        created_at=CREATED,
    )


def _result(spec: WorkSpec, **overrides: object) -> WorkResult:
    values: dict[str, object] = {
        "work_id": spec.work_id,
        "spec_digest": spec.spec_digest,
        "operation_id": spec.operation_id,
        "operation_version": spec.operation_version,
        "handler_id": spec.handler_id,
        "handler_version": spec.handler_version,
        "attempt_id": spec.attempt_id,
        "fencing_token": spec.fencing_token,
        "config_digest": spec.config_digest,
        "policy_digest": spec.policy_digest,
        "registry_digest": spec.registry_digest,
        "status": WorkResultStatus.SUCCEEDED,
        "backend_id": "in_process",
        "backend_version": "1.0",
        "findings": ({"category": "accepted"},),
        "usage": WorkUsage(cpu_seconds=1, wall_seconds=2, memory_bytes=512, findings=1),
        "started_at": CREATED + timedelta(seconds=1),
        "ended_at": CREATED + timedelta(seconds=2),
        "registry_version": spec.registry_version,
        "policy_version": spec.policy_version,
    }
    values.update(overrides)
    return WorkResult(**values)


@pytest.mark.asyncio
async def test_valid_result_transitions_attempt_and_is_idempotent() -> None:
    store, coordinator, attempt, _ = await _running_attempt()
    try:
        spec = _spec(attempt)
        result = _result(spec)

        accepted = await coordinator.accept_work_result(spec, result)
        assert accepted.accepted is True
        assert accepted.code == "accepted"
        assert accepted.transition is not None
        assert (await store.attempts.get(attempt.attempt_id)).state == AttemptState.SUCCEEDED.value
        assert len(await store.work_results.list_by_work(spec.work_id)) == 1

        replay = await coordinator.accept_work_result(spec, result)
        assert replay.accepted is True
        assert replay.duplicate is True
        assert replay.evidence.evidence_id == accepted.evidence.evidence_id
        assert len(await store.attempts.list_outcomes(attempt.attempt_id)) == 2
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_stale_fence_is_rejected_and_never_changes_attempt() -> None:
    store, coordinator, attempt, _ = await _running_attempt()
    try:
        spec = _spec(attempt)
        stale = _result(spec, fencing_token="fence-stale")

        rejected = await coordinator.accept_work_result(spec, stale)

        assert rejected.accepted is False
        assert rejected.code == "fencing_token_mismatch"
        assert (await store.attempts.get(attempt.attempt_id)).state == AttemptState.RUNNING.value
        assert len(await store.attempts.list_outcomes(attempt.attempt_id)) == 1
        assert rejected.evidence.accepted is False
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_conflicting_result_with_same_work_id_is_retained_and_rejected() -> None:
    store, coordinator, attempt, _ = await _running_attempt()
    try:
        spec = _spec(attempt)
        first = _result(spec)
        await coordinator.accept_work_result(spec, first)
        conflicting = _result(spec, findings=({"category": "different"},))

        rejected = await coordinator.accept_work_result(spec, conflicting)

        assert rejected.accepted is False
        assert rejected.code == "conflicting_result"
        assert len(await store.work_results.list_by_work(spec.work_id)) == 2
        assert (await store.attempts.get(attempt.attempt_id)).state == AttemptState.SUCCEEDED.value
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_malformed_result_is_retained_and_duplicate_replay_is_idempotent() -> None:
    store, coordinator, attempt, _ = await _running_attempt()
    try:
        spec = _spec(attempt)
        malformed = {"status": "succeeded", "findings": [{"secret": "token=do-not-retain"}]}

        first = await coordinator.accept_work_result(spec, malformed)
        replay = await coordinator.accept_work_result(spec, malformed)

        assert first.accepted is False
        assert first.code == "malformed_result"
        assert replay.duplicate is True
        assert len(await store.work_results.list_by_work(spec.work_id)) == 1
        assert "token=do-not-retain" not in str(first.evidence.to_dict())
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_missing_attempt_is_retained_as_unbound_rejection_evidence() -> None:
    store, coordinator, attempt, _ = await _running_attempt()
    try:
        spec = replace(
            _spec(attempt, work_id="work-missing-attempt"),
            attempt_id="attempt-does-not-exist",
            fencing_token="fence-missing-attempt",
        )
        result = _result(spec)

        rejected = await coordinator.accept_work_result(spec, result)

        assert rejected.accepted is False
        assert rejected.code == "attempt_not_found"
        assert rejected.evidence.attempt_id == spec.attempt_id
        assert rejected.evidence.phase_run_id is None
        assert rejected.evidence.job_id is None
        assert len(await store.work_results.list_by_work(spec.work_id)) == 1
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_output_acceptance_requires_verified_content_and_attempt_workspace(tmp_path) -> None:
    store, coordinator, attempt, phase = await _running_attempt()
    try:
        workspace = WorkspaceRecord(
            workspace_id="workspace-result",
            job_id=attempt.job_id,
            phase_id=phase.phase_run_id,
            phase_run_id=phase.phase_run_id,
            attempt_id=attempt.attempt_id,
            root_path=str(tmp_path / "workspace"),
            quota_bytes=1000,
            quota_files=10,
            status=WorkspaceStatus.ACTIVE,
        )
        identity = ContentIdentity(
            content_id=f"sha256:{'f' * 64}",
            algorithm="sha256",
            digest="f" * 64,
            size_bytes=7,
            first_verified_at=CREATED,
            last_verified_at=CREATED,
            integrity_status=ContentIntegrityStatus.VERIFIED,
        )
        async with store.transaction() as transaction:
            await store.workspaces.create(workspace, transaction=transaction)
            await store.content.create_or_get_identity(identity, transaction=transaction)

        spec = _spec(attempt, work_id="work-output")
        output = WorkOutputRef(
            reference_id="output:result",
            identity_digest="f" * 64,
            size_bytes=7,
            content_type="application/octet-stream",
            workspace_id=workspace.workspace_id,
        )
        result = _result(spec, output_refs=(output,), usage=WorkUsage(output_bytes=7, findings=1))

        accepted = await coordinator.accept_work_result(spec, result)

        assert accepted.accepted is True
        assert (await store.attempts.get(attempt.attempt_id)).state == AttemptState.SUCCEEDED.value
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_unknown_output_content_is_rejected_before_transition() -> None:
    store, coordinator, attempt, _ = await _running_attempt()
    try:
        spec = _spec(attempt, work_id="work-unknown-output")
        output = WorkOutputRef(
            reference_id="output:unknown",
            identity_digest="a" * 64,
            size_bytes=1,
            content_type="application/octet-stream",
            workspace_id="workspace-missing",
        )
        result = _result(spec, output_refs=(output,), usage=WorkUsage(output_bytes=1, findings=1))

        rejected = await coordinator.accept_work_result(spec, result)

        assert rejected.accepted is False
        assert rejected.code == "output_content_unknown"
        assert (await store.attempts.get(attempt.attempt_id)).state == AttemptState.RUNNING.value
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_transition_event_failure_rolls_back_attempt_outcome_and_result_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    store, coordinator, attempt, _ = await _running_attempt()
    try:
        spec = _spec(attempt, work_id="work-rollback")
        result = _result(spec)

        async def fail_append(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("injected result event failure")

        monkeypatch.setattr(type(store.durable_events), "append", fail_append)
        with pytest.raises(RuntimeError, match="injected result event failure"):
            await coordinator.accept_work_result(spec, result)

        assert (await store.attempts.get(attempt.attempt_id)).state == AttemptState.RUNNING.value
        assert len(await store.attempts.list_outcomes(attempt.attempt_id)) == 1
        assert await store.work_results.list_by_work(spec.work_id) == []
    finally:
        await store.close()
