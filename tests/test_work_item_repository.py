"""Durable work-plan, dependency, claim, and lease-recovery tests."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from atlas.core.job_store import JobRecord
from atlas.core.work_planner import PhaseWorkPlan, WorkPlanner
from atlas.execution import WorkInputRef
from atlas.models import PhaseRunRecord
from atlas.models.work_items import WorkItemState
from atlas.persistence.sqlite import SQLiteStateStore


async def _store_and_phase() -> tuple[SQLiteStateStore, PhaseRunRecord]:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    job = JobRecord(job_id="job-work-items", root_id="root-work-items", source_path="./source")
    phase = PhaseRunRecord(
        phase_run_id="phase-work-items",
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
    return store, phase


def _plan(phase: PhaseRunRecord, count: int = 2) -> PhaseWorkPlan:
    refs = tuple(
        WorkInputRef(
            reference_id=f"input:{index}",
            identity_kind="content",
            identity_digest=(chr(ord("d") + index) * 64),
            size_bytes=index + 1,
            content_type="text/plain",
        )
        for index in range(count)
    )
    return WorkPlanner(max_items=16, max_concurrency=2).plan_phase(
        phase_run_id=phase.phase_run_id,
        job_id=phase.job_id,
        phase=phase.phase,
        operation_id="inspect",
        operation_version="1.0",
        plugin_id="bundled.inspector",
        plugin_version="1.0.0",
        input_refs=refs,
    )


@pytest.mark.asyncio
async def test_plan_and_claims_are_idempotent_and_compare_and_set() -> None:
    store, phase = await _store_and_phase()
    try:
        plan = _plan(phase)
        async with store.transaction() as transaction:
            assert await store.work_items.create_plan(plan, transaction=transaction) is True
        async with store.transaction() as transaction:
            assert await store.work_items.create_plan(plan, transaction=transaction) is False

        ready = await store.work_items.list_ready(phase.phase_run_id, limit=10)
        assert [item.item.ordinal for item in ready] == [0, 1]
        first = ready[0]
        async with store.transaction() as transaction:
            claimed = await store.work_items.claim(
                first.item.work_item_id,
                owner="scheduler-a",
                claim_token="claim:a",
                attempt_id="attempt:a",
                lease_seconds=60,
                expected_state_version=first.state_version,
                transaction=transaction,
            )
        assert claimed is not None
        assert claimed.item.state == WorkItemState.RUNNING.value
        assert claimed.fencing_epoch == 1
        async with store.transaction() as transaction:
            assert await store.work_items.claim(
                first.item.work_item_id,
                owner="scheduler-b",
                claim_token="claim:b",
                attempt_id="attempt:b",
                lease_seconds=60,
                expected_state_version=first.state_version,
                transaction=transaction,
            ) is None

        async with store.transaction() as transaction:
            completed = await store.work_items.finish(
                first.item.work_item_id,
                owner="scheduler-a",
                claim_token="claim:a",
                state=WorkItemState.SUCCEEDED.value,
                result_ref="evidence:a",
                result_digest="e" * 64,
                expected_state_version=claimed.state_version,
                transaction=transaction,
            )
        assert completed is not None
        assert completed.item.successful
        assert completed.item.result_ref == "evidence:a"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_dependency_readiness_and_expired_claim_recovery_are_bounded() -> None:
    store, phase = await _store_and_phase()
    try:
        original = _plan(phase)
        dependent = replace(original.items[1], work_item_id=None, dependency_ids=(original.items[0].work_item_id,))
        plan = replace(original, items=(original.items[0], dependent))
        async with store.transaction() as transaction:
            await store.work_items.create_plan(plan, transaction=transaction)
        ready = await store.work_items.list_ready(phase.phase_run_id, limit=10)
        assert [record.item.work_item_id for record in ready] == [original.items[0].work_item_id]

        first = ready[0]
        async with store.transaction() as transaction:
            claimed = await store.work_items.claim(
                first.item.work_item_id,
                owner="scheduler-a",
                claim_token="claim:expired",
                attempt_id="attempt:expired",
                lease_seconds=1,
                transaction=transaction,
            )
        assert claimed is not None
        async with store.transaction() as transaction:
            assert await store.work_items.reclaim_expired(
                phase_run_id=phase.phase_run_id,
                now=datetime.now(UTC) + timedelta(seconds=2),
                limit=1,
                transaction=transaction,
            ) == 1
        recovered = await store.work_items.get(first.item.work_item_id)
        assert recovered is not None
        assert recovered.item.state == WorkItemState.READY.value
        assert recovered.claimed is False
        async with store.transaction() as transaction:
            assert await store.work_items.finish(
                first.item.work_item_id,
                owner="scheduler-a",
                claim_token="claim:expired",
                state=WorkItemState.SUCCEEDED.value,
                result_ref="evidence:late",
                result_digest="a" * 64,
                transaction=transaction,
            ) is None

        async with store.transaction() as transaction:
            await store.work_items.claim(
                first.item.work_item_id,
                owner="scheduler-a",
                claim_token="claim:dependency",
                attempt_id="attempt:dependency",
                lease_seconds=60,
                transaction=transaction,
            )
        async with store.transaction() as transaction:
            await store.work_items.finish(
                first.item.work_item_id,
                owner="scheduler-a",
                claim_token="claim:dependency",
                state=WorkItemState.SUCCEEDED.value,
                result_ref="evidence:dependency",
                result_digest="f" * 64,
                transaction=transaction,
            )
        ready_after = await store.work_items.list_ready(phase.phase_run_id, limit=10)
        assert [record.item.work_item_id for record in ready_after] == [dependent.work_item_id]
    finally:
        await store.close()
