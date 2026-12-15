"""Bounded, fair scheduling of persisted phase-local work items."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from atlas.artifacts import DeterministicReuseKey
from atlas.core.lifecycle import LifecycleCoordinator
from atlas.core.work_planner import PhaseWorkPlan
from atlas.execution.base import (
    CancelRequest,
    ExecutionBackend,
    WorkResult,
    WorkResultStatus,
    WorkSpec,
)
from atlas.models.work_items import WorkItemState
from atlas.persistence.base import StateStore
from atlas.persistence.repositories.work_items import WorkItemRecord
from atlas.resources import ResourceBudgetHandle


MAX_SCHEDULER_READY_BATCH = 256
MAX_SCHEDULER_PLANS = 256


def _positive(value: object, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{field_name} must be a positive integer")
    return value


def _optional_positive(value: object, *, field_name: str) -> int | None:
    if value is None:
        return None
    return _positive(value, field_name=field_name)


@dataclass(frozen=True)
class SchedulerLimits:
    """Admission ceilings shared by all plans handled by one scheduler."""

    max_concurrency: int = 8
    per_job_concurrency: int | None = None
    per_phase_concurrency: int | None = None
    per_plugin_concurrency: int | None = None
    max_ready_batch: int = 64
    claim_lease_seconds: int = 300
    max_cpu_seconds_in_flight: float | None = None
    max_memory_bytes_in_flight: int | None = None
    max_attempts: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(self, "max_concurrency", _positive(self.max_concurrency, field_name="max_concurrency"))
        for field_name in ("per_job_concurrency", "per_phase_concurrency", "per_plugin_concurrency"):
            object.__setattr__(self, field_name, _optional_positive(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "max_ready_batch", _positive(self.max_ready_batch, field_name="max_ready_batch"))
        if self.max_ready_batch > MAX_SCHEDULER_READY_BATCH:
            raise ValueError("max_ready_batch exceeds the scheduler bound")
        object.__setattr__(self, "claim_lease_seconds", _positive(self.claim_lease_seconds, field_name="claim_lease_seconds"))
        if self.max_cpu_seconds_in_flight is not None:
            if isinstance(self.max_cpu_seconds_in_flight, bool) or not isinstance(self.max_cpu_seconds_in_flight, (int, float)) or self.max_cpu_seconds_in_flight <= 0:
                raise ValueError("max_cpu_seconds_in_flight must be positive")
        if self.max_memory_bytes_in_flight is not None:
            object.__setattr__(self, "max_memory_bytes_in_flight", _positive(self.max_memory_bytes_in_flight, field_name="max_memory_bytes_in_flight"))
        object.__setattr__(self, "max_attempts", _positive(self.max_attempts, field_name="max_attempts"))


@dataclass(frozen=True)
class SchedulerControl:
    """Bounded safe-point input returned by an optional control poller."""

    stop_submissions: bool = False
    cancel_work_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.stop_submissions, bool):
            raise TypeError("stop_submissions must be a boolean")
        if isinstance(self.cancel_work_ids, (str, bytes)):
            raise ValueError("cancel_work_ids must be a collection")
        normalized = tuple(sorted(set(str(item) for item in self.cancel_work_ids)))
        if len(normalized) > MAX_SCHEDULER_READY_BATCH:
            raise ValueError("cancel_work_ids exceeds the scheduler bound")
        object.__setattr__(self, "cancel_work_ids", normalized)


@dataclass(frozen=True)
class SchedulerRunResult:
    """Bounded evidence from one scheduler drain."""

    plan_digests: tuple[str, ...]
    submitted: int
    accepted: int
    duplicate_acceptances: int
    rejected: int
    retries: int
    terminal_failures: int
    cancelled: int
    stale_results: int
    max_observed_concurrency: int
    barrier_validation: object | None = None
    reused: int = 0

    @property
    def completed(self) -> int:
        return self.accepted + self.duplicate_acceptances


@dataclass(frozen=True)
class _ActiveExecution:
    record: WorkItemRecord
    spec: WorkSpec
    claim_token: str
    cpu_seconds: float
    memory_bytes: int
    reuse_key: DeterministicReuseKey | None = None
    budget_handle: ResourceBudgetHandle | None = None
    budget_reservation_id: str | None = None


@dataclass
class _MutableStats:
    submitted: int = 0
    accepted: int = 0
    duplicate_acceptances: int = 0
    rejected: int = 0
    retries: int = 0
    terminal_failures: int = 0
    cancelled: int = 0
    stale_results: int = 0
    max_observed_concurrency: int = 0
    reused: int = 0


SpecFactory = Callable[[WorkItemRecord], WorkSpec | Awaitable[WorkSpec]]
ControlPoller = Callable[[], SchedulerControl | Awaitable[SchedulerControl | None] | None]
ReuseKeyFactory = Callable[[WorkItemRecord, WorkSpec], DeterministicReuseKey | Awaitable[DeterministicReuseKey]]
BudgetHandleFactory = Callable[[WorkItemRecord, WorkSpec], ResourceBudgetHandle | Awaitable[ResourceBudgetHandle]]


class WorkScheduler:
    """Schedule persisted items with CAS claims and backend-neutral admission.

    The scheduler owns queue admission only.  It never mutates job, phase, or
    attempt lifecycle state directly; terminal backend observations cross the
    :class:`LifecycleCoordinator` before the item row is settled.
    """

    def __init__(
        self,
        state_store: StateStore,
        backend: ExecutionBackend,
        coordinator: LifecycleCoordinator,
        *,
        owner: str,
        limits: SchedulerLimits | None = None,
        clock: Callable[[], datetime] | None = None,
        reuse_service: Any | None = None,
        reuse_key_factory: ReuseKeyFactory | None = None,
        budget_handle_factory: BudgetHandleFactory | None = None,
    ) -> None:
        if not isinstance(owner, str) or not owner or any(character.isspace() for character in owner):
            raise ValueError("scheduler owner must be a non-empty opaque token")
        self._state_store = state_store
        self._backend = backend
        self._coordinator = coordinator
        self._owner = owner
        self._limits = limits or SchedulerLimits()
        self._clock = clock or (lambda: datetime.now(UTC))
        if (reuse_service is None) != (reuse_key_factory is None):
            raise ValueError("reuse_service and reuse_key_factory must be supplied together")
        if reuse_key_factory is not None and not callable(reuse_key_factory):
            raise TypeError("reuse_key_factory must be callable")
        self._reuse_service = reuse_service
        self._reuse_key_factory = reuse_key_factory
        if budget_handle_factory is not None and not callable(budget_handle_factory):
            raise TypeError("budget_handle_factory must be callable")
        self._budget_handle_factory = budget_handle_factory
        self._active: dict[str, _ActiveExecution] = {}
        self._cancelled_ids: set[str] = set()
        self._unschedulable_ids: set[str] = set()
        self._stop_submissions = False

    async def run(
        self,
        plans: PhaseWorkPlan | Sequence[PhaseWorkPlan],
        spec_factory: SpecFactory,
        *,
        control_poller: ControlPoller | None = None,
        aggregate: bool = True,
        close_barrier: bool = False,
    ) -> SchedulerRunResult:
        """Drain one or more plans using a bounded round-robin ready queue."""

        normalized_plans = self._normalize_plans(plans)
        if not callable(spec_factory):
            raise TypeError("spec_factory must be callable")
        for plan in normalized_plans:
            async with self._state_store.transaction() as transaction:
                await self._state_store.work_items.create_plan(plan, transaction=transaction)

        stats = _MutableStats()
        cursor = 0
        try:
            while True:
                if control_poller is not None:
                    await self._poll_control(control_poller)
                await self._reclaim_expired(normalized_plans)
                cursor, admitted = await self._fill(
                    normalized_plans,
                    spec_factory,
                    cursor=cursor,
                    stats=stats,
                )
                if self._active:
                    done, _ = await asyncio.wait(
                        tuple(self._task_map.values()),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in done:
                        await task
                elif self._stop_submissions or not await self._has_ready(normalized_plans) or not admitted:
                    break
                else:
                    # A bounded poll avoids a busy loop when another owner is
                    # holding the only ready claim or a dependency is settling.
                    await asyncio.sleep(0)
        finally:
            # Do not cancel backend-owned work on an external scheduler task
            # cancellation.  Leases are the recovery boundary for a crash.
            if asyncio.current_task() is not None and asyncio.current_task().cancelled():
                self._active.clear()

        barrier_validation = None
        if aggregate:
            from atlas.core.work_aggregator import WorkAggregator

            barrier_validation = await WorkAggregator(self._state_store, self._coordinator).aggregate(
                normalized_plans[0] if len(normalized_plans) == 1 else None,
                close=close_barrier,
            )
        return SchedulerRunResult(
            plan_digests=tuple(plan.plan_digest for plan in normalized_plans),
            submitted=stats.submitted,
            accepted=stats.accepted,
            duplicate_acceptances=stats.duplicate_acceptances,
            rejected=stats.rejected,
            retries=stats.retries,
            terminal_failures=stats.terminal_failures,
            cancelled=stats.cancelled,
            stale_results=stats.stale_results,
            max_observed_concurrency=stats.max_observed_concurrency,
            barrier_validation=barrier_validation,
            reused=stats.reused,
        )

    async def cancel(self, work_id: str, *, reason: str = "operator_cancel") -> bool:
        """Request fenced backend cancellation at the next scheduler safe point."""

        active = self._active.get(work_id)
        if active is None:
            return False
        self._cancelled_ids.add(work_id)
        request = CancelRequest(
            work_id=active.spec.work_id,
            spec_digest=active.spec.spec_digest,
            fencing_token=active.spec.fencing_token,
            reason=reason,
            idempotency_key=f"scheduler-cancel:{work_id}:{active.claim_token}",
            requested_at=self._now(),
        )
        acknowledgement = await self._backend.cancel(request)
        return acknowledgement.status in {"accepted", "already_terminal"}

    @property
    def _tasks(self) -> tuple[asyncio.Task[None], ...]:
        # The task map is kept on the instance only while a run is active.
        return tuple(getattr(self, "_task_map", {}).values())

    def _normalize_plans(self, plans: PhaseWorkPlan | Sequence[PhaseWorkPlan]) -> tuple[PhaseWorkPlan, ...]:
        if isinstance(plans, PhaseWorkPlan):
            normalized = (plans,)
        else:
            if isinstance(plans, (str, bytes)):
                raise TypeError("plans must contain PhaseWorkPlan records")
            normalized = tuple(plans)
        if not normalized or len(normalized) > MAX_SCHEDULER_PLANS:
            raise ValueError("scheduler requires a bounded non-empty plan collection")
        if any(not isinstance(plan, PhaseWorkPlan) for plan in normalized):
            raise TypeError("plans must contain PhaseWorkPlan records")
        if len({plan.phase_run_id for plan in normalized}) != len(normalized):
            raise ValueError("scheduler plans must have distinct phase-run identities")
        return normalized

    async def _fill(
        self,
        plans: tuple[PhaseWorkPlan, ...],
        spec_factory: SpecFactory,
        *,
        cursor: int,
        stats: _MutableStats,
    ) -> tuple[int, bool]:
        if self._stop_submissions:
            return cursor, False
        if not hasattr(self, "_task_map"):
            self._task_map: dict[str, asyncio.Task[None]] = {}
        ready_by_plan: dict[int, list[WorkItemRecord]] = {}
        for index, plan in enumerate(plans):
            ready_by_plan[index] = await self._state_store.work_items.list_ready(
                plan.phase_run_id,
                limit=self._limits.max_ready_batch,
                now=self._now(),
            )
        visited = 0
        admitted = False
        while len(self._task_map) < self._limits.max_concurrency and visited < len(plans) * self._limits.max_ready_batch:
            index = (cursor + visited) % len(plans)
            visited += 1
            candidates = ready_by_plan[index]
            if not candidates:
                continue
            record = candidates.pop(0)
            if record.item.work_item_id in self._task_map:
                continue
            if record.item.work_item_id in self._unschedulable_ids:
                continue
            reuse_key: DeterministicReuseKey | None = None
            try:
                spec = spec_factory(record)
                if inspect.isawaitable(spec):
                    spec = await spec
                self._validate_spec(record, plans[index], spec)
                if self._reuse_key_factory is not None:
                    reuse_key = self._reuse_key_factory(record, spec)
                    if inspect.isawaitable(reuse_key):
                        reuse_key = await reuse_key
                    if not isinstance(reuse_key, DeterministicReuseKey):
                        raise TypeError("reuse_key_factory must return a DeterministicReuseKey")
            except Exception:
                stats.rejected += 1
                self._unschedulable_ids.add(record.item.work_item_id)
                continue
            if not self._backend.negotiate(spec).accepted:
                stats.rejected += 1
                self._unschedulable_ids.add(record.item.work_item_id)
                continue
            if not self._resource_budget_possible(spec):
                stats.rejected += 1
                self._unschedulable_ids.add(record.item.work_item_id)
                continue
            if not self._within_limits(record, spec, plans[index]):
                # Preserve deterministic fairness: rotate this candidate to
                # the tail of this bounded page and inspect another plan.
                candidates.append(record)
                if all(not self._within_limits(item, spec, plans[index]) for item in candidates[:1]):
                    break
                continue
            budget_handle: ResourceBudgetHandle | None = None
            budget_reservation_id: str | None = None
            if self._budget_handle_factory is not None:
                try:
                    budget_handle = self._budget_handle_factory(record, spec)
                    if inspect.isawaitable(budget_handle):
                        budget_handle = await budget_handle
                    if not isinstance(budget_handle, ResourceBudgetHandle):
                        raise TypeError("budget_handle_factory must return a ResourceBudgetHandle")
                    budget_decision = await budget_handle.reserve(
                        self._budget_request(spec),
                        idempotency_key=f"scheduler:{self._owner}:{spec.work_id}:{spec.attempt_id}:{record.attempt_count + 1}",
                        ttl_seconds=self._limits.claim_lease_seconds,
                    )
                    if not budget_decision.allowed:
                        candidates.append(record)
                        continue
                    budget_reservation_id = budget_decision.reservation_id
                    if budget_reservation_id is None:
                        raise RuntimeError("accepted budget reservation did not return an identity")
                except Exception:
                    stats.rejected += 1
                    self._unschedulable_ids.add(record.item.work_item_id)
                    continue
            claim_token = f"claim:{self._owner}:{uuid4()}"
            async with self._state_store.transaction() as transaction:
                claimed = await self._state_store.work_items.claim(
                    record.item.work_item_id,
                    owner=self._owner,
                    claim_token=claim_token,
                    attempt_id=spec.attempt_id,
                    lease_seconds=self._limits.claim_lease_seconds,
                    expected_state_version=record.state_version,
                    transaction=transaction,
                )
            if claimed is None:
                if budget_handle is not None and budget_reservation_id is not None:
                    await self._release_budget(budget_handle, budget_reservation_id)
                continue
            active = _ActiveExecution(
                record=claimed,
                spec=spec,
                claim_token=claim_token,
                cpu_seconds=spec.resource_budget.max_cpu_seconds,
                memory_bytes=spec.resource_budget.max_memory_bytes,
                reuse_key=reuse_key,
                budget_handle=budget_handle,
                budget_reservation_id=budget_reservation_id,
            )
            self._active[spec.work_id] = active
            task = asyncio.create_task(self._execute(active, stats), name=f"atlas-scheduler:{spec.work_id}")
            self._task_map[spec.work_id] = task
            admitted = True
            stats.submitted += 1
            stats.max_observed_concurrency = max(stats.max_observed_concurrency, len(self._task_map))
            cursor = (index + 1) % len(plans)
        return cursor, admitted

    async def _execute(self, active: _ActiveExecution, stats: _MutableStats) -> None:
        work_id = active.spec.work_id
        budget_settled = False
        try:
            reused = False
            if self._reuse_service is not None and active.reuse_key is not None:
                reuse = await self._reuse_service.resolve_and_record(
                    active.reuse_key,
                    job_id=active.record.item.job_id,
                    phase_run_id=active.record.item.phase_run_id,
                    attempt_id=active.spec.attempt_id,
                    work_id=active.spec.work_id,
                    current_config_digest=active.spec.config_digest,
                    current_policy_digest=active.spec.policy_digest,
                    current_registry_digest=active.spec.registry_digest,
                    current_schema_digest=active.reuse_key.schema_digest,
                )
                if reuse.reused:
                    result = await self._reuse_service.materialize_result(active.spec, reuse)
                    reused = True
                else:
                    result = await self._backend.submit(active.spec)
            else:
                result = await self._backend.submit(active.spec)
            if active.budget_handle is not None and active.budget_reservation_id is not None:
                await active.budget_handle.commit(active.budget_reservation_id, self._budget_usage(result))
                budget_settled = True
            acceptance = await self._coordinator.accept_work_result(active.spec, result, now=self._now())
            current = await self._state_store.work_items.get(work_id)
            owns_claim = current is not None and current.claim_owner == self._owner and current.claim_token == active.claim_token
            if not owns_claim:
                stats.stale_results += 1
                return
            if acceptance.accepted or acceptance.duplicate:
                if acceptance.duplicate:
                    stats.duplicate_acceptances += 1
                else:
                    stats.accepted += 1
                if reused:
                    stats.reused += 1
                if (
                    self._reuse_service is not None
                    and active.reuse_key is not None
                    and not reused
                    and result.status == WorkResultStatus.SUCCEEDED.value
                ):
                    try:
                        await self._reuse_service.record_result(
                            active.reuse_key,
                            result,
                            source_attempt_id=active.spec.attempt_id,
                            spec=active.spec,
                        )
                    except Exception:
                        # Lifecycle acceptance is authoritative.  A failed
                        # cache publication must not create a second attempt
                        # transition or turn accepted work into a failure.
                        pass
                terminal_state = self._item_state_for_result(result)
                should_retry = terminal_state in {WorkItemState.FAILED.value, WorkItemState.TIMED_OUT.value} and current.attempt_count < self._limits.max_attempts
                async with self._state_store.transaction() as transaction:
                    settled = await self._state_store.work_items.finish(
                        work_id,
                        owner=self._owner,
                        claim_token=active.claim_token,
                        state=terminal_state,
                        result_ref=acceptance.evidence.evidence_id,
                        result_digest=acceptance.evidence.result_digest,
                        expected_state_version=current.state_version,
                        retry=should_retry,
                        transaction=transaction,
                    )
                if settled is None:
                    stats.stale_results += 1
                elif should_retry:
                    stats.retries += 1
                elif terminal_state == WorkItemState.CANCELLED.value:
                    stats.cancelled += 1
                elif terminal_state != WorkItemState.SUCCEEDED.value:
                    stats.terminal_failures += 1
            else:
                stats.rejected += 1
                if acceptance.code in {"fencing_token_mismatch", "transition_rejected"}:
                    stats.stale_results += 1
                else:
                    async with self._state_store.transaction() as transaction:
                        await self._state_store.work_items.release(
                            work_id,
                            owner=self._owner,
                            claim_token=active.claim_token,
                            expected_state_version=current.state_version,
                            transaction=transaction,
                        )
        except asyncio.CancelledError:
            raise
        except Exception:
            # A scheduler crash after claim but before result admission leaves
            # a recoverable lease.  Release only when this worker still owns
            # it; an expired/reclaimed claim must remain fenced.
            current = await self._state_store.work_items.get(work_id)
            if current is not None and current.claim_owner == self._owner and current.claim_token == active.claim_token:
                async with self._state_store.transaction() as transaction:
                    await self._state_store.work_items.release(
                        work_id,
                        owner=self._owner,
                        claim_token=active.claim_token,
                        expected_state_version=current.state_version,
                        transaction=transaction,
                    )
            stats.rejected += 1
        finally:
            if not budget_settled and active.budget_handle is not None and active.budget_reservation_id is not None:
                await self._release_budget(active.budget_handle, active.budget_reservation_id)
            self._active.pop(work_id, None)
            self._task_map.pop(work_id, None)

    async def _poll_control(self, poller: ControlPoller) -> None:
        value = poller()
        if inspect.isawaitable(value):
            value = await value
        if value is None:
            return
        if not isinstance(value, SchedulerControl):
            raise TypeError("control_poller must return SchedulerControl or None")
        self._stop_submissions = self._stop_submissions or value.stop_submissions
        for work_id in value.cancel_work_ids:
            await self.cancel(work_id)

    async def _reclaim_expired(self, plans: tuple[PhaseWorkPlan, ...]) -> None:
        for plan in plans:
            async with self._state_store.transaction() as transaction:
                await self._state_store.work_items.reclaim_expired(
                    phase_run_id=plan.phase_run_id,
                    now=self._now(),
                    limit=self._limits.max_ready_batch,
                    transaction=transaction,
                )

    async def _has_ready(self, plans: tuple[PhaseWorkPlan, ...]) -> bool:
        for plan in plans:
            ready = await self._state_store.work_items.list_ready(plan.phase_run_id, limit=self._limits.max_ready_batch, now=self._now())
            if any(item.item.work_item_id not in self._unschedulable_ids for item in ready):
                return True
        return False

    def _resource_budget_possible(self, spec: WorkSpec) -> bool:
        if self._limits.max_cpu_seconds_in_flight is not None and spec.resource_budget.max_cpu_seconds > self._limits.max_cpu_seconds_in_flight:
            return False
        if self._limits.max_memory_bytes_in_flight is not None and spec.resource_budget.max_memory_bytes > self._limits.max_memory_bytes_in_flight:
            return False
        return True

    @staticmethod
    def _budget_request(spec: WorkSpec) -> dict[str, float]:
        resource_budget = spec.resource_budget
        return {
            "cpu_seconds": resource_budget.max_cpu_seconds,
            "wall_seconds": resource_budget.max_wall_seconds,
            "memory_bytes": float(resource_budget.max_memory_bytes),
            "bytes_written": float(resource_budget.max_output_bytes),
            "temp_bytes": float(resource_budget.max_temp_bytes),
            "processes": float(resource_budget.max_processes),
            "events": float(resource_budget.max_findings + resource_budget.max_diagnostics),
            "concurrency": 1.0,
        }

    @staticmethod
    def _budget_usage(result: WorkResult) -> dict[str, float]:
        usage = result.usage
        return {
            "cpu_seconds": usage.cpu_seconds,
            "wall_seconds": usage.wall_seconds,
            "memory_bytes": float(usage.memory_bytes),
            "bytes_written": float(usage.output_bytes),
            "temp_bytes": float(usage.temp_bytes),
            "processes": float(usage.processes),
            "events": float(usage.findings + usage.diagnostics),
            "concurrency": 0.0,
        }

    @staticmethod
    async def _release_budget(handle: ResourceBudgetHandle, reservation_id: str) -> None:
        try:
            await handle.release(reservation_id)
        except Exception:
            # The reservation is retained for restart reconciliation if a
            # scheduler-side release cannot be persisted at this boundary.
            pass

    def _within_limits(self, record: WorkItemRecord, spec: WorkSpec, plan: PhaseWorkPlan) -> bool:
        active = tuple(self._active.values())
        if len(active) >= self._limits.max_concurrency:
            return False
        plan_limit = min(self._limits.max_concurrency, plan.max_concurrency)
        phase_count = sum(item.record.item.phase_run_id == record.item.phase_run_id for item in active)
        if self._limits.per_phase_concurrency is not None and phase_count >= self._limits.per_phase_concurrency:
            return False
        if phase_count >= plan_limit:
            return False
        job_count = sum(item.record.item.job_id == record.item.job_id for item in active)
        if self._limits.per_job_concurrency is not None and job_count >= self._limits.per_job_concurrency:
            return False
        plugin_id = record.item.plugin_id
        if self._limits.per_plugin_concurrency is not None:
            plugin_count = sum(item.record.item.plugin_id == plugin_id for item in active)
            if plugin_count >= self._limits.per_plugin_concurrency:
                return False
        cpu = sum(item.cpu_seconds for item in active) + spec.resource_budget.max_cpu_seconds
        if self._limits.max_cpu_seconds_in_flight is not None and cpu > self._limits.max_cpu_seconds_in_flight:
            return False
        memory = sum(item.memory_bytes for item in active) + spec.resource_budget.max_memory_bytes
        if self._limits.max_memory_bytes_in_flight is not None and memory > self._limits.max_memory_bytes_in_flight:
            return False
        return True

    @staticmethod
    def _validate_spec(record: WorkItemRecord, plan: PhaseWorkPlan, spec: object) -> None:
        if not isinstance(spec, WorkSpec):
            raise TypeError("spec_factory must return a WorkSpec")
        item = record.item
        if spec.work_id != item.work_item_id:
            raise ValueError("WorkSpec work_id does not match the claimed item")
        if spec.operation_id != plan.operation_id or spec.operation_version != plan.operation_version:
            raise ValueError("WorkSpec operation does not match the persisted phase plan")
        if (
            spec.operation_semantics_id != plan.operation_semantics_id
            or spec.operation_semantics_version != plan.operation_semantics_version
            or spec.operation_semantics_digest != plan.operation_semantics_digest
        ):
            raise ValueError("WorkSpec operation semantics do not match the persisted phase plan")
        if spec.input_refs != item.input_refs:
            raise ValueError("WorkSpec inputs do not match the persisted work item")
        if plan.plugin_id is not None and (spec.handler_id != plan.plugin_id or spec.handler_version != plan.plugin_version):
            raise ValueError("WorkSpec handler does not match the persisted plugin authority")

    @staticmethod
    def _item_state_for_result(result: WorkResult) -> str:
        mapping = {
            WorkResultStatus.SUCCEEDED.value: WorkItemState.SUCCEEDED.value,
            WorkResultStatus.FAILED.value: WorkItemState.FAILED.value,
            WorkResultStatus.TIMED_OUT.value: WorkItemState.TIMED_OUT.value,
            WorkResultStatus.CANCELLED.value: WorkItemState.CANCELLED.value,
        }
        try:
            return mapping[result.status]
        except KeyError as exc:
            raise ValueError("backend returned a non-terminal result status") from exc

    async def _reconcile_task(self, task: asyncio.Task[None]) -> None:
        await task

    def _now(self) -> datetime:
        return self._clock().astimezone(UTC)


__all__ = [
    "MAX_SCHEDULER_PLANS",
    "MAX_SCHEDULER_READY_BATCH",
    "SchedulerControl",
    "SchedulerLimits",
    "SchedulerRunResult",
    "BudgetHandleFactory",
    "WorkScheduler",
]
