"""Deterministic phase-local work-item and barrier contract tests."""

from __future__ import annotations

from dataclasses import replace

import pytest

from atlas.core.work_planner import ExpansionCandidate, PhaseWorkPlan, WorkPlanner
from atlas.execution import WorkInputRef
from atlas.models.states import PipelinePhase
from atlas.models.work_items import (
    WorkItem,
    WorkItemPlanningError,
    WorkItemState,
)


def _ref(name: str, digest_character: str, *, size: int = 4) -> WorkInputRef:
    return WorkInputRef(
        reference_id=f"input:{name}",
        identity_kind="content",
        identity_digest=digest_character * 64,
        size_bytes=size,
        content_type="text/plain",
    )


def _plan(*refs: WorkInputRef, required: bool = True, allow_empty: bool = True) -> PhaseWorkPlan:
    return WorkPlanner(max_items=16, max_concurrency=4, max_expansion_depth=2).plan_phase(
        phase_run_id="phase-run-1",
        job_id="job-1",
        phase=PipelinePhase.STRUCTURAL_DISCOVERY,
        operation_id="inspect",
        operation_version="1.0",
        plugin_id="bundled.inspector",
        plugin_version="1.0.0",
        input_refs=refs,
        required=required,
        allow_empty=allow_empty,
    )


def _completed(item: WorkItem, *, state: WorkItemState = WorkItemState.SUCCEEDED) -> WorkItem:
    return replace(
        item,
        state=state,
        attempt_id=f"attempt:{item.ordinal}",
        result_ref=f"result:{item.ordinal}",
        result_digest=("d" if item.ordinal % 2 == 0 else "e") * 64,
    )


def test_planning_is_order_independent_and_item_records_round_trip() -> None:
    first = _plan(_ref("b", "b"), _ref("a", "a"))
    second = _plan(_ref("a", "a"), _ref("b", "b"))

    assert first.plan_digest == second.plan_digest
    assert first.max_concurrency == 4
    assert [item.partition_key for item in first.items] == ["input:a", "input:b"]
    assert [item.work_item_id for item in first.items] == [item.work_item_id for item in second.items]
    restored = [WorkItem.from_dict(item.to_dict()) for item in first.items]
    assert tuple(restored) == first.items
    assert PhaseWorkPlan.from_dict(first.to_dict()).plan_digest == first.plan_digest
    assert first.barrier.from_dict(first.barrier.to_dict()) == first.barrier


def test_work_item_identity_excludes_execution_observations() -> None:
    item = _plan(_ref("a", "a")).items[0]
    running = replace(item, state=WorkItemState.RUNNING, attempt_id="attempt:1")
    completed = _completed(item)

    assert running.work_item_id == item.work_item_id
    assert completed.work_item_id == item.work_item_id
    assert running.item_digest == item.item_digest


def test_phase_barrier_requires_terminal_valid_required_results() -> None:
    plan = _plan(_ref("a", "a"), _ref("b", "b"))

    pending = plan.evaluate_barrier()
    assert pending.accepted is False
    assert pending.code == "item_not_terminal"

    complete = plan.with_items(tuple(_completed(item) for item in plan.items))
    ready = complete.evaluate_barrier()
    assert ready.accepted is True
    assert ready.code == "barrier_ready"
    assert ready.aggregate_digest is not None

    failed = complete.with_items((
        _completed(complete.items[0], state=WorkItemState.FAILED),
        complete.items[1],
    ))
    rejected = failed.evaluate_barrier()
    assert rejected.accepted is False
    assert rejected.code == "required_item_unsuccessful"


def test_optional_terminal_failure_does_not_block_barrier() -> None:
    required = _plan(_ref("required", "a"), required=True).items[0]
    optional = WorkItem(
        phase_run_id=required.phase_run_id,
        job_id=required.job_id,
        phase=required.phase,
        operation_id=required.operation_id,
        operation_version=required.operation_version,
        plugin_id=required.plugin_id,
        plugin_version=required.plugin_version,
        input_refs=(_ref("optional", "b"),),
        ordinal=1,
        partition_key="input:optional",
        required=False,
    )
    plan = PhaseWorkPlan(
        phase_run_id=required.phase_run_id,
        job_id=required.job_id,
        phase=required.phase,
        operation_id=required.operation_id,
        operation_version=required.operation_version,
        plugin_id=required.plugin_id,
        plugin_version=required.plugin_version,
        items=(required, optional),
        max_items=16,
    )

    result = plan.evaluate_barrier((
        _completed(required),
        _completed(optional, state=WorkItemState.FAILED),
    ))

    assert result.accepted is True


def test_empty_barrier_is_explicitly_policy_controlled() -> None:
    assert _plan(allow_empty=True).evaluate_barrier().accepted is True
    blocked = _plan(allow_empty=False).evaluate_barrier()
    assert blocked.accepted is False
    assert blocked.code == "empty_barrier_not_allowed"


def test_cross_phase_or_unknown_dependencies_are_rejected() -> None:
    item = _plan(_ref("a", "a")).items[0]
    external_dependency = replace(
        item,
        work_item_id=None,
        dependency_ids=("wi:external-phase-item",),
    )
    with pytest.raises(WorkItemPlanningError, match="cross-phase"):
        PhaseWorkPlan(
            phase_run_id=item.phase_run_id,
            job_id=item.job_id,
            phase=item.phase,
            operation_id=item.operation_id,
            operation_version=item.operation_version,
            plugin_id=item.plugin_id,
            plugin_version=item.plugin_version,
            items=(external_dependency,),
            max_items=16,
        )

    other_phase = WorkItem(
        phase_run_id=item.phase_run_id,
        job_id=item.job_id,
        phase=PipelinePhase.FINGERPRINTING,
        operation_id=item.operation_id,
        operation_version=item.operation_version,
        plugin_id=item.plugin_id,
        plugin_version=item.plugin_version,
        input_refs=item.input_refs,
        ordinal=0,
        partition_key=item.partition_key,
    )
    with pytest.raises(WorkItemPlanningError, match="work item does not match"):
        PhaseWorkPlan(
            phase_run_id=item.phase_run_id,
            job_id=item.job_id,
            phase=item.phase,
            operation_id=item.operation_id,
            operation_version=item.operation_version,
            plugin_id=item.plugin_id,
            plugin_version=item.plugin_version,
            items=(other_phase,),
            max_items=16,
        )


def test_verified_dynamic_expansion_is_same_phase_bounded_and_deterministic() -> None:
    planner = WorkPlanner(max_items=8, max_expansion_depth=2, max_expansion_per_parent=2)
    plan = planner.plan_phase(
        phase_run_id="phase-run-1",
        job_id="job-1",
        phase=PipelinePhase.STRUCTURAL_DISCOVERY,
        operation_id="inspect",
        operation_version="1.0",
        plugin_id="bundled.inspector",
        plugin_version="1.0.0",
        input_refs=(_ref("parent", "a"),),
    )
    parent = _completed(plan.items[0])
    plan = plan.with_items((parent,))
    candidates = (
        ExpansionCandidate("input:child-b", (_ref("child-b", "c"),), parent.result_digest),
        ExpansionCandidate("input:child-a", (_ref("child-a", "d"),), parent.result_digest),
    )

    expanded = planner.expand(plan, parent, candidates)
    expanded_again = planner.expand(plan, parent, tuple(reversed(candidates)))

    assert expanded.plan_digest == expanded_again.plan_digest
    children = expanded.items[1:]
    assert all(child.phase == parent.phase for child in children)
    assert all(child.dependency_ids == (parent.work_item_id,) for child in children)
    assert all(child.parent_item_id == parent.work_item_id for child in children)
    assert all(child.operation_id == plan.operation_id for child in children)
    assert [child.partition_key for child in children] == ["input:child-a", "input:child-b"]


def test_dynamic_expansion_rejects_unverified_or_overbound_sources() -> None:
    planner = WorkPlanner(max_items=4, max_expansion_depth=1, max_expansion_per_parent=1)
    plan = _plan(_ref("parent", "a"))
    parent = _completed(plan.items[0])
    plan = plan.with_items((parent,))
    candidate = ExpansionCandidate("input:child", (_ref("child", "b"),), "f" * 64)

    with pytest.raises(WorkItemPlanningError, match="not bound"):
        planner.expand(plan, parent, (candidate,))

    bound = ExpansionCandidate("input:child", (_ref("child", "b"),), parent.result_digest)
    second = ExpansionCandidate("input:child-2", (_ref("child-2", "c"),), parent.result_digest)
    with pytest.raises(WorkItemPlanningError, match="fan-out"):
        planner.expand(plan, parent, (bound, second))


def test_barrier_evaluation_does_not_mutate_items_or_close_phase_state() -> None:
    plan = _plan(_ref("a", "a"))
    original = plan.items[0]
    validation = plan.barrier.evaluate((_completed(original),))

    assert validation.accepted is True
    assert plan.items[0] == original
    assert plan.barrier.item_ids == (original.work_item_id,)
    assert not hasattr(plan.barrier, "close")
