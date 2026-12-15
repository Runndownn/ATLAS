"""Streaming work aggregation and lifecycle-owned barrier closure tests."""

from __future__ import annotations

import pytest

from atlas.core.job_store import JobRecord
from atlas.core.lifecycle import LifecycleCoordinator
from atlas.core.work_aggregator import WorkAggregator
from atlas.core.work_planner import PhaseWorkPlan, WorkPlanner
from atlas.execution import WorkInputRef
from atlas.models import PhaseRunRecord, PhaseState, StateEntity, TransitionCommand, TransitionReason
from atlas.models.work_items import WorkItemState
from atlas.persistence.sqlite import SQLiteStateStore


async def _fixture() -> tuple[SQLiteStateStore, PhaseRunRecord, PhaseWorkPlan]:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    job = JobRecord(job_id="job-aggregate", root_id="root-aggregate", source_path="./source")
    phase = PhaseRunRecord(
        phase_run_id="phase-aggregate",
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
    refs = tuple(
        WorkInputRef(
            reference_id=f"input:{index}",
            identity_kind="content",
            identity_digest=(chr(ord("d") + index) * 64),
            size_bytes=1,
            content_type="text/plain",
        )
        for index in range(2)
    )
    plan = WorkPlanner(max_items=8, max_concurrency=2).plan_phase(
        phase_run_id=phase.phase_run_id,
        job_id=phase.job_id,
        phase=phase.phase,
        operation_id="inspect",
        operation_version="1.0",
        plugin_id="bundled.inspector",
        plugin_version="1.0.0",
        input_refs=refs,
    )
    async with store.transaction() as transaction:
        await store.work_items.create_plan(plan, transaction=transaction)
    return store, phase, plan


async def _finish_all(store: SQLiteStateStore, plan: PhaseWorkPlan, *, failed: bool = False) -> None:
    for item in plan.items:
        async with store.transaction() as transaction:
            claimed = await store.work_items.claim(
                item.work_item_id,
                owner="aggregator-test",
                claim_token=f"claim:{item.ordinal}",
                attempt_id=f"attempt:{item.ordinal}",
                lease_seconds=60,
                transaction=transaction,
            )
        assert claimed is not None
        async with store.transaction() as transaction:
            await store.work_items.finish(
                item.work_item_id,
                owner="aggregator-test",
                claim_token=f"claim:{item.ordinal}",
                state=WorkItemState.FAILED.value if failed and item.ordinal == 1 else WorkItemState.SUCCEEDED.value,
                result_ref=f"evidence:{item.ordinal}",
                result_digest=(chr(ord("e") + item.ordinal) * 64),
                transaction=transaction,
            )


@pytest.mark.asyncio
async def test_aggregation_is_streaming_and_rejects_required_failures() -> None:
    store, _, plan = await _fixture()
    try:
        await _finish_all(store, plan, failed=True)
        result = await WorkAggregator(store, page_size=1).aggregate(plan)
        assert result.accepted is False
        assert result.code == "required_item_unsuccessful"
        assert result.closed is False
        assert result.item_count == 2
        assert result.state_counts[WorkItemState.FAILED.value] == 1
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_only_coordinator_closes_a_valid_phase_barrier_and_replays_safely() -> None:
    store, phase, plan = await _fixture()
    try:
        await _finish_all(store, plan)
        coordinator = LifecycleCoordinator(store)
        await coordinator.transition(
            TransitionCommand(
                entity=StateEntity.PHASE,
                entity_id=phase.phase_run_id,
                current=PhaseState.PENDING,
                requested=PhaseState.RUNNING,
                reason=TransitionReason.WORKER_CLAIMED,
                correlation_id="aggregate:start",
            )
        )
        aggregator = WorkAggregator(store, coordinator, page_size=1)
        result = await aggregator.aggregate(plan, close=True)
        assert result.accepted is True
        assert result.closed is True
        assert (await store.phase_runs.get(phase.phase_run_id)).state == PhaseState.SUCCEEDED.value

        replay = await aggregator.aggregate(plan, close=True)
        assert replay.accepted is True
        assert replay.closed is True
        assert replay.aggregate_digest == result.aggregate_digest
    finally:
        await store.close()
