"""Streaming phase-work aggregation and coordinator-owned barrier closure."""

from __future__ import annotations

from dataclasses import dataclass
from atlas.core.lifecycle import LifecycleCoordinator
from atlas.core.work_planner import PhaseWorkPlan
from atlas.models.contracts import document_digest
from atlas.models.states import PhaseState, TransitionError
from atlas.models.work_items import BarrierValidation, WORK_ITEM_SUCCESS_STATES, WorkItemState
from atlas.persistence.base import StateStore
from atlas.persistence.repositories.work_items import WorkItemRecord


MAX_AGGREGATOR_ISSUES = 128
DEFAULT_AGGREGATION_PAGE_SIZE = 256


@dataclass(frozen=True)
class AggregateResult:
    """Compact barrier evidence; item rows are never retained in the result."""

    phase_run_id: str
    plan_digest: str
    validation: BarrierValidation
    item_count: int
    state_counts: dict[str, int]
    closed: bool = False
    transition_id: str | None = None

    @property
    def accepted(self) -> bool:
        return self.validation.accepted

    @property
    def aggregate_digest(self) -> str | None:
        return self.validation.aggregate_digest

    @property
    def code(self) -> str:
        return self.validation.code


class WorkAggregator:
    """Read item observations in bounded pages and evaluate one phase barrier."""

    def __init__(
        self,
        state_store: StateStore,
        coordinator: LifecycleCoordinator | None = None,
        *,
        page_size: int = DEFAULT_AGGREGATION_PAGE_SIZE,
    ) -> None:
        if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 4096:
            raise ValueError("page_size must be between one and 4096")
        self._state_store = state_store
        self._coordinator = coordinator
        self._page_size = page_size

    async def aggregate(
        self,
        plan: PhaseWorkPlan | None,
        *,
        close: bool = False,
    ) -> AggregateResult:
        if plan is None:
            raise ValueError("aggregate requires one PhaseWorkPlan")
        barrier = plan.barrier
        expected_ids = set(barrier.item_ids)
        observations: dict[str, tuple[str, str | None, str | None]] = {}
        state_counts: dict[str, int] = {}
        issues: list[str] = []
        after_ordinal: int | None = None
        while True:
            page = await self._state_store.work_items.list_phase(
                plan.phase_run_id,
                limit=self._page_size,
                after_ordinal=after_ordinal,
            )
            if not page:
                break
            for record in page:
                self._observe(record, plan, expected_ids, observations, state_counts, issues)
            after_ordinal = page[-1].item.ordinal
            if len(page) < self._page_size:
                break

        if not observations and not expected_ids:
            if not barrier.allow_empty:
                issues.append("the phase declared that an empty workset is not valid")
            else:
                aggregate_digest = document_digest({
                    "schema_version": barrier.schema_version,
                    "phase_run_id": barrier.phase_run_id,
                    "job_id": barrier.job_id,
                    "phase": barrier.phase,
                    "items": [],
                })
                validation = BarrierValidation(True, "barrier_ready", aggregate_digest=aggregate_digest)
                return await self._maybe_close(plan, validation, 0, state_counts, close=close)
        elif not expected_ids:
            issues.append("persisted work items exist for an empty barrier")

        missing = sorted(expected_ids - observations.keys())
        if missing:
            issues.append(f"barrier membership is missing {len(missing)} persisted work item(s)")
        if len(observations) != len(expected_ids):
            issues.append("persisted work-item membership does not match the declared barrier")
        terminal_states = {
            WorkItemState.SUCCEEDED.value,
            WorkItemState.FAILED.value,
            WorkItemState.TIMED_OUT.value,
            WorkItemState.CANCELLED.value,
            WorkItemState.SKIPPED.value,
            WorkItemState.BLOCKED.value,
        }
        for item_id in barrier.item_ids:
            observed = observations.get(item_id)
            if observed is None:
                continue
            state, result_ref, result_digest = observed
            if state not in terminal_states:
                issues.append(f"work item {item_id} is not terminal")
            if state == WorkItemState.SUCCEEDED.value and (result_ref is None or result_digest is None):
                issues.append(f"successful work item {item_id} has no result evidence")
        failed_required = [
            item_id
            for item_id in barrier.required_item_ids
            if item_id not in observations or observations[item_id][0] not in WORK_ITEM_SUCCESS_STATES
        ]
        if failed_required:
            issues.append(f"required work items are not successful: {', '.join(failed_required[:8])}")

        if issues:
            validation = BarrierValidation(False, self._error_code(issues), tuple(issues[:MAX_AGGREGATOR_ISSUES]))
        else:
            aggregate_digest = document_digest({
                "schema_version": barrier.schema_version,
                "phase_run_id": barrier.phase_run_id,
                "job_id": barrier.job_id,
                "phase": barrier.phase,
                "items": [
                    {
                        "work_item_id": item_id,
                        "state": observations[item_id][0],
                        "result_ref": observations[item_id][1],
                        "result_digest": observations[item_id][2],
                    }
                    for item_id in barrier.item_ids
                ],
            })
            validation = BarrierValidation(True, "barrier_ready", aggregate_digest=aggregate_digest)
        return await self._maybe_close(plan, validation, len(observations), state_counts, close=close)

    @staticmethod
    def _observe(
        record: WorkItemRecord,
        plan: PhaseWorkPlan,
        expected_ids: set[str],
        observations: dict[str, tuple[str, str | None, str | None]],
        state_counts: dict[str, int],
        issues: list[str],
    ) -> None:
        item = record.item
        state_counts[item.state] = state_counts.get(item.state, 0) + 1
        if item.work_item_id not in expected_ids:
            if len(issues) < MAX_AGGREGATOR_ISSUES:
                issues.append(f"persisted work item {item.work_item_id} is outside the barrier")
            return
        if item.work_item_id in observations:
            if len(issues) < MAX_AGGREGATOR_ISSUES:
                issues.append(f"work item {item.work_item_id} was observed more than once")
            return
        if item.phase_run_id != plan.phase_run_id or item.job_id != plan.job_id or item.phase != plan.phase:
            if len(issues) < MAX_AGGREGATOR_ISSUES:
                issues.append(f"work item {item.work_item_id} is outside the declared phase scope")
        observations[item.work_item_id] = (item.state, item.result_ref, item.result_digest)

    async def _maybe_close(
        self,
        plan: PhaseWorkPlan,
        validation: BarrierValidation,
        item_count: int,
        state_counts: dict[str, int],
        *,
        close: bool,
    ) -> AggregateResult:
        if not close or not validation.accepted:
            return AggregateResult(plan.phase_run_id, plan.plan_digest, validation, item_count, dict(state_counts))
        if self._coordinator is None:
            raise RuntimeError("phase barrier closure requires a LifecycleCoordinator")
        phase = await self._state_store.phase_runs.get(plan.phase_run_id)
        if phase is None:
            rejected = BarrierValidation(False, "phase_run_not_found", ("phase run was not found",))
            return AggregateResult(plan.phase_run_id, plan.plan_digest, rejected, item_count, dict(state_counts))
        if phase.state == PhaseState.SUCCEEDED.value and phase.result_digest == validation.aggregate_digest:
            return AggregateResult(
                plan.phase_run_id,
                plan.plan_digest,
                validation,
                item_count,
                dict(state_counts),
                closed=True,
            )
        if phase.state != PhaseState.RUNNING.value:
            rejected = BarrierValidation(False, "phase_not_running", ("phase barrier closure requires a running phase",))
            return AggregateResult(plan.phase_run_id, plan.plan_digest, rejected, item_count, dict(state_counts))
        try:
            transition = await self._coordinator.close_phase_from_barrier(
                phase_run_id=phase.phase_run_id,
                expected_version=phase.state_version,
                expected_fencing_epoch=phase.fencing_epoch,
                aggregate_digest=validation.aggregate_digest or "0" * 64,
                plan_digest=plan.plan_digest,
            )
        except TransitionError:
            rejected = BarrierValidation(False, "phase_close_rejected", ("phase compare-and-set rejected barrier closure",))
            return AggregateResult(plan.phase_run_id, plan.plan_digest, rejected, item_count, dict(state_counts))
        return AggregateResult(
            plan.phase_run_id,
            plan.plan_digest,
            validation,
            item_count,
            dict(state_counts),
            closed=transition.changed or transition.requested == PhaseState.SUCCEEDED.value,
            transition_id=transition.transition_id,
        )

    @staticmethod
    def _error_code(issues: list[str]) -> str:
        text = issues[0]
        if "not terminal" in text:
            return "item_not_terminal"
        if "successful" in text:
            return "required_item_unsuccessful"
        if "missing" in text:
            return "barrier_membership_mismatch"
        return "barrier_rejected"
__all__ = [
    "AggregateResult",
    "DEFAULT_AGGREGATION_PAGE_SIZE",
    "MAX_AGGREGATOR_ISSUES",
    "WorkAggregator",
]
