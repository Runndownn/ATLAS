"""Scheduler admission, concurrency, lifecycle acceptance, and close tests."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from atlas.core.job_store import JobRecord
from atlas.core.lifecycle import LifecycleCoordinator
from atlas.core.work_planner import PhaseWorkPlan, WorkPlanner
from atlas.core.work_scheduler import SchedulerLimits, WorkScheduler
from atlas.execution import (
    BackendCapabilities,
    BackendHealth,
    BackendHealthStatus,
    BackendNegotiation,
    CancelRequest,
    CancellationResult,
    CancellationStatus,
    ExecutionResourceBudget,
    WorkInputRef,
    WorkResult,
    WorkResultStatus,
    WorkSpec,
    WorkUsage,
)
from atlas.models import AttemptRecord, AttemptState, PhaseRunRecord, PhaseState, StateEntity, TransitionCommand, TransitionReason
from atlas.models.work_items import WorkItemState
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.resources import BudgetLimit, BudgetPolicy, BudgetScope, ResourceBudgetManager


CREATED = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)


class _FakeBackend:
    backend_id = "in_process"
    backend_version = "1.0"

    def __init__(self) -> None:
        self.active = 0
        self.max_active = 0
        self._capabilities = BackendCapabilities(
            backend_id=self.backend_id,
            backend_version=self.backend_version,
            max_resource_budget=ExecutionResourceBudget(
                max_cpu_seconds=60,
                max_wall_seconds=300,
                max_memory_bytes=512 * 1024 * 1024,
                max_output_bytes=64 * 1024 * 1024,
                max_temp_bytes=64 * 1024 * 1024,
                max_processes=0,
                max_findings=4096,
                max_diagnostics=64,
            ),
        )

    def capabilities(self) -> BackendCapabilities:
        return self._capabilities

    def negotiate(self, spec: WorkSpec) -> BackendNegotiation:
        return self._capabilities.negotiate(spec)

    async def submit(self, spec: WorkSpec) -> WorkResult:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(0.005)
            return WorkResult(
                work_id=spec.work_id,
                spec_digest=spec.spec_digest,
                operation_id=spec.operation_id,
                operation_version=spec.operation_version,
                handler_id=spec.handler_id,
                handler_version=spec.handler_version,
                attempt_id=spec.attempt_id,
                fencing_token=spec.fencing_token,
                config_digest=spec.config_digest,
                policy_digest=spec.policy_digest,
                registry_digest=spec.registry_digest,
                status=WorkResultStatus.SUCCEEDED,
                backend_id=self.backend_id,
                backend_version=self.backend_version,
                usage=WorkUsage(cpu_seconds=0.01, wall_seconds=0.01),
                started_at=spec.created_at + timedelta(seconds=1),
                ended_at=spec.created_at + timedelta(seconds=2),
                registry_version=spec.registry_version,
                policy_version=spec.policy_version,
            )
        finally:
            self.active -= 1

    async def cancel(self, request: CancelRequest) -> CancellationResult:
        return CancellationResult(
            work_id=request.work_id,
            spec_digest=request.spec_digest,
            fencing_token=request.fencing_token,
            backend_id=self.backend_id,
            backend_version=self.backend_version,
            status=CancellationStatus.ACCEPTED,
        )

    async def health(self) -> BackendHealth:
        return BackendHealth(
            backend_id=self.backend_id,
            backend_version=self.backend_version,
            status=BackendHealthStatus.READY,
        )


async def _fixture(count: int = 4) -> tuple[SQLiteStateStore, PhaseRunRecord, PhaseWorkPlan, dict[str, AttemptRecord]]:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    job = JobRecord(job_id="job-scheduler", root_id="root-scheduler", source_path="./source")
    phase = PhaseRunRecord(
        phase_run_id="phase-scheduler",
        job_id=job.job_id,
        phase="reconnaissance",
        ordinal=0,
        input_digest="a" * 64,
        config_digest="b" * 64,
        policy_digest="c" * 64,
    )
    async with store.transaction() as transaction:
        await store.jobs.create(job, transaction=transaction)
        await store.phase_runs.create(phase, transaction=transaction)
    await LifecycleCoordinator(store).transition(
        TransitionCommand(
            entity=StateEntity.PHASE,
            entity_id=phase.phase_run_id,
            current=PhaseState.PENDING,
            requested=PhaseState.RUNNING,
            reason=TransitionReason.WORKER_CLAIMED,
            correlation_id="scheduler:phase-start",
        )
    )
    refs = tuple(
        WorkInputRef(
            reference_id=f"input:{index}",
            identity_kind="content",
            identity_digest=(("d", "e", "a", "b")[index] * 64),
            size_bytes=1,
            content_type="text/plain",
        )
        for index in range(count)
    )
    plan = WorkPlanner(max_items=16, max_concurrency=2).plan_phase(
        phase_run_id=phase.phase_run_id,
        job_id=phase.job_id,
        phase=phase.phase,
        operation_id="inspect",
        operation_version="1.0",
        plugin_id="bundled.inspector",
        plugin_version="1.0.0",
        input_refs=refs,
    )
    attempts: dict[str, AttemptRecord] = {}
    coordinator = LifecycleCoordinator(store)
    for index, item in enumerate(plan.items, start=1):
        attempt = AttemptRecord(
            attempt_id=f"attempt:{index}",
            phase_run_id=phase.phase_run_id,
            job_id=phase.job_id,
            ordinal=index,
            backend_id="in_process",
            plugin_id="bundled.inspector",
            plugin_version="1.0.0",
            fencing_token=f"fence:{index}",
            input_digest=phase.input_digest,
            config_digest=phase.config_digest,
            policy_digest=phase.policy_digest,
        )
        async with store.transaction() as transaction:
            await store.attempts.create(attempt, transaction=transaction)
        current_phase = await store.phase_runs.get(phase.phase_run_id)
        await coordinator.transition_attempt(
            TransitionCommand(
                entity=StateEntity.ATTEMPT,
                entity_id=attempt.attempt_id,
                current=AttemptState.READY,
                requested=AttemptState.RUNNING,
                reason=TransitionReason.WORKER_CLAIMED,
                correlation_id=f"scheduler:attempt-start:{index}",
                evidence_refs=(item.work_item_id,),
                fencing_token=attempt.fencing_token,
                expected_fencing_epoch=current_phase.fencing_epoch,
            ),
            outcome_class="execution_started",
        )
        attempts[item.work_item_id] = await store.attempts.get(attempt.attempt_id)
    return store, phase, plan, attempts


def _spec(record: object, attempts: dict[str, AttemptRecord], plan: PhaseWorkPlan) -> WorkSpec:
    item = record.item
    attempt = attempts[item.work_item_id]
    return WorkSpec(
        operation_id=plan.operation_id,
        operation_version=plan.operation_version,
        handler_id=plan.plugin_id or "bundled.inspector",
        handler_version=plan.plugin_version or "1.0.0",
        input_refs=item.input_refs,
        config_digest=attempt.config_digest,
        policy_digest=attempt.policy_digest,
        registry_digest="e" * 64,
        resource_budget=ExecutionResourceBudget(
            max_cpu_seconds=1,
            max_wall_seconds=60,
            max_memory_bytes=1024 * 1024,
            max_output_bytes=1024,
            max_temp_bytes=1024,
            max_processes=0,
            max_findings=10,
            max_diagnostics=10,
        ),
        deadline=CREATED + timedelta(seconds=20),
        idempotency_key=f"idempotency:{item.work_item_id}",
        attempt_id=attempt.attempt_id,
        work_id=item.work_item_id,
        fencing_token=attempt.fencing_token,
        created_at=CREATED,
    )


@pytest.mark.asyncio
async def test_scheduler_enforces_phase_concurrency_and_closes_only_after_acceptance() -> None:
    store, _, plan, attempts = await _fixture()
    backend = _FakeBackend()
    try:
        scheduler = WorkScheduler(
            store,
            backend,
            LifecycleCoordinator(store),
            owner="scheduler-test",
            limits=SchedulerLimits(max_concurrency=4, per_phase_concurrency=2, max_ready_batch=4),
        )
        result = await scheduler.run(
            plan,
            lambda record: _spec(record, attempts, plan),
            close_barrier=True,
        )
        assert result.submitted == 4
        assert result.accepted == 4
        assert result.rejected == 0
        assert result.max_observed_concurrency <= 2
        assert backend.max_active <= 2
        assert result.barrier_validation.accepted is True
        assert result.barrier_validation.closed is True
        assert all(
            item.item.state == WorkItemState.SUCCEEDED.value
            for item in await store.work_items.list_phase(plan.phase_run_id, limit=16)
        )
        replay = await scheduler.run(
            plan,
            lambda record: _spec(record, attempts, plan),
            close_barrier=True,
        )
        assert replay.submitted == 0
        assert replay.barrier_validation.accepted is True
        assert replay.barrier_validation.closed is True
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_scheduler_uses_scoped_budget_handle_for_shared_concurrency() -> None:
    store, _, plan, attempts = await _fixture(count=2)
    backend = _FakeBackend()
    scope = BudgetScope("job", "job-scheduler")
    manager = ResourceBudgetManager(store, clock=lambda: CREATED)
    await manager.register_policy(BudgetPolicy(scope, (BudgetLimit("concurrency", hard_limit=1),)))
    try:
        scheduler = WorkScheduler(
            store,
            backend,
            LifecycleCoordinator(store),
            owner="scheduler-budget-test",
            limits=SchedulerLimits(max_concurrency=2, per_phase_concurrency=2, max_ready_batch=2),
            budget_handle_factory=lambda record, spec: manager.handle(
                (scope,), owner_id="scheduler-budget-owner", operation_id=spec.work_id
            ),
        )
        result = await scheduler.run(plan, lambda record: _spec(record, attempts, plan), close_barrier=True)
        assert result.accepted == 2
        assert backend.max_active == 1
        status = await manager.status((scope,))
        concurrency = next(item for item in status if item.dimension == "concurrency")
        assert concurrency.reserved == 0
        assert concurrency.reservation_count == 0
    finally:
        await store.close()
