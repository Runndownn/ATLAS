"""Deterministic, phase-local work planning for ATLAS.

The planner creates immutable work records and validates their bounded
membership.  It is not a scheduler and it cannot transition a job or phase.
Dynamic expansion accepts only a typed candidate sourced from a successful,
verified parent result; operation and plugin identity remain planner-owned.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from atlas.execution.base import WorkInputRef
from atlas.artifacts import DeterministicReuseKey, ReuseEnvironmentInput, ReuseInputIdentity
from atlas.models.contracts import bounded_text, document_digest, nonnegative_integer, positive_integer, sha256_digest
from atlas.models.states import PipelinePhase
from atlas.recovery.semantics import (
    DEFAULT_OPERATION_SEMANTICS_DIGEST,
    DEFAULT_OPERATION_SEMANTICS_ID,
    DEFAULT_OPERATION_SEMANTICS_VERSION,
    OperationSemanticsRegistry,
)
from atlas.models.work_items import (
    MAX_WORK_ITEM_INPUTS,
    MAX_WORK_ITEMS_PER_PLAN,
    BarrierValidation,
    PhaseBarrier,
    WorkItem,
    WorkItemPlanningError,
)


WORK_PLANNER_SCHEMA_VERSION = "1.0"
MAX_EXPANSION_DEPTH = 32
MAX_EXPANSION_PER_PARENT = 4096


def _opaque(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=256)
    if any(character.isspace() for character in normalized) or "\x00" in normalized:
        raise ValueError(f"{field_name} must be an opaque reference")
    return normalized


def _work_item_sort_key(item: WorkItem) -> tuple[int, str]:
    return item.ordinal, item.work_item_id or ""


@dataclass(frozen=True)
class ExpansionCandidate:
    """A planner-approved shape for one verified same-phase child.

    There is intentionally no operation, plugin, capability, path, or phase
    field here.  Those values are inherited from the plan.  The source result
    digest binds every candidate to the verified parent evidence.
    """

    partition_key: str
    input_refs: tuple[WorkInputRef, ...]
    source_result_digest: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "partition_key", _opaque(self.partition_key, field_name="partition_key"))
        if isinstance(self.input_refs, (str, bytes)) or not isinstance(self.input_refs, (tuple, list)):
            raise ValueError("input_refs must be a tuple or list")
        if not self.input_refs or len(self.input_refs) > MAX_WORK_ITEM_INPUTS:
            raise ValueError("expansion input_refs must contain a bounded non-empty set")
        if any(not isinstance(item, WorkInputRef) for item in self.input_refs):
            raise TypeError("expansion input_refs must contain WorkInputRef records")
        if len({item.reference_id for item in self.input_refs}) != len(self.input_refs):
            raise ValueError("expansion input_refs must not contain duplicate reference IDs")
        object.__setattr__(self, "input_refs", tuple(self.input_refs))
        object.__setattr__(self, "source_result_digest", sha256_digest(self.source_result_digest, field_name="source_result_digest"))

    def sort_key(self) -> tuple[str, tuple[tuple[str, str, int], ...]]:
        return (
            self.partition_key,
            tuple((item.reference_id, item.identity_digest, item.size_bytes) for item in sorted(self.input_refs, key=lambda ref: ref.reference_id)),
        )


@dataclass(frozen=True)
class PhaseWorkPlan:
    """Immutable workset declaration and its phase barrier membership."""

    phase_run_id: str
    job_id: str
    phase: PipelinePhase | str
    operation_id: str
    operation_version: str
    plugin_id: str | None
    plugin_version: str | None
    items: tuple[WorkItem, ...]
    max_items: int = 4096
    max_concurrency: int = 1
    max_expansion_depth: int = 8
    allow_empty: bool = True
    planner_version: str = WORK_PLANNER_SCHEMA_VERSION
    operation_semantics_id: str = DEFAULT_OPERATION_SEMANTICS_ID
    operation_semantics_version: str = DEFAULT_OPERATION_SEMANTICS_VERSION
    operation_semantics_digest: str = DEFAULT_OPERATION_SEMANTICS_DIGEST
    plan_digest: str = field(init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.max_items, int) or isinstance(self.max_items, bool) or not 1 <= self.max_items <= MAX_WORK_ITEMS_PER_PLAN:
            raise ValueError("max_items must be between one and the global work-item bound")
        if not isinstance(self.items, (tuple, list)):
            raise TypeError("items must be a tuple or list")
        if len(self.items) > self.max_items:
            raise WorkItemPlanningError("work_item_limit_exceeded", "phase work plan exceeds its item bound")
        if not isinstance(self.max_concurrency, int) or isinstance(self.max_concurrency, bool) or not 1 <= self.max_concurrency <= self.max_items:
            raise ValueError("max_concurrency must be between one and max_items")
        if not isinstance(self.max_expansion_depth, int) or isinstance(self.max_expansion_depth, bool) or not 0 <= self.max_expansion_depth <= MAX_EXPANSION_DEPTH:
            raise ValueError("max_expansion_depth exceeds its bound")
        if not isinstance(self.allow_empty, bool):
            raise TypeError("allow_empty must be a boolean")
        if self.planner_version != WORK_PLANNER_SCHEMA_VERSION:
            raise ValueError(f"unsupported work-planner schema version {self.planner_version!r}")
        # Constructing a small context item gives the same canonical checks
        # as WorkItem without duplicating phase/token validation here.
        context = WorkItem(
            phase_run_id=self.phase_run_id,
            job_id=self.job_id,
            phase=self.phase,
            operation_id=self.operation_id,
            operation_version=self.operation_version,
            input_refs=(),
            ordinal=0,
            plugin_id=self.plugin_id,
            plugin_version=self.plugin_version,
        )
        object.__setattr__(self, "phase_run_id", context.phase_run_id)
        object.__setattr__(self, "job_id", context.job_id)
        object.__setattr__(self, "phase", context.phase)
        object.__setattr__(self, "operation_id", context.operation_id)
        object.__setattr__(self, "operation_version", context.operation_version)
        object.__setattr__(self, "plugin_id", context.plugin_id)
        object.__setattr__(self, "plugin_version", context.plugin_version)
        for field_name in ("operation_semantics_id", "operation_semantics_version"):
            value = bounded_text(getattr(self, field_name), field_name=field_name, maximum=128 if field_name.endswith("id") else 32)
            if any(character.isspace() for character in value):
                raise ValueError(f"{field_name} must not contain whitespace")
            object.__setattr__(self, field_name, value)
        object.__setattr__(self, "operation_semantics_digest", sha256_digest(self.operation_semantics_digest, field_name="operation_semantics_digest"))
        if any(not isinstance(item, WorkItem) for item in self.items):
            raise TypeError("items must contain WorkItem records")
        normalized = tuple(sorted(self.items, key=_work_item_sort_key))
        ids = [item.work_item_id for item in normalized]
        if len(set(ids)) != len(ids):
            raise WorkItemPlanningError("duplicate_work_item_id", "phase work plan contains duplicate work-item IDs")
        if len({item.ordinal for item in normalized}) != len(normalized):
            raise WorkItemPlanningError("duplicate_work_item_ordinal", "phase work plan contains duplicate deterministic ordinals")
        for item in normalized:
            if (
                item.phase_run_id != self.phase_run_id
                or item.job_id != self.job_id
                or item.phase != self.phase
                or item.operation_id != self.operation_id
                or item.operation_version != self.operation_version
                or item.plugin_id != self.plugin_id
                or item.plugin_version != self.plugin_version
            ):
                raise WorkItemPlanningError("item_plan_mismatch", "work item does not match the phase plan authority")
            if not set(item.dependency_ids).issubset(ids):
                raise WorkItemPlanningError(
                    "cross_phase_dependency",
                    "cross-phase or undeclared dependencies are not allowed in a phase plan",
                )
        self._reject_cycles(normalized)
        object.__setattr__(self, "items", normalized)
        object.__setattr__(self, "plan_digest", document_digest(self._unsigned_dict()))

    @staticmethod
    def _reject_cycles(items: tuple[WorkItem, ...]) -> None:
        dependencies = {item.work_item_id: set(item.dependency_ids) for item in items}
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(item_id: str) -> None:
            if item_id in visiting:
                raise WorkItemPlanningError("dependency_cycle", "phase work-item dependencies must be acyclic")
            if item_id in visited:
                return
            visiting.add(item_id)
            for dependency_id in dependencies[item_id]:
                visit(dependency_id)
            visiting.remove(item_id)
            visited.add(item_id)

        for item_id in sorted(dependencies):
            visit(item_id)

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.planner_version,
            "phase_run_id": self.phase_run_id,
            "job_id": self.job_id,
            "phase": self.phase,
            "operation_id": self.operation_id,
            "operation_version": self.operation_version,
            "plugin_id": self.plugin_id,
            "plugin_version": self.plugin_version,
            "max_items": self.max_items,
            "max_concurrency": self.max_concurrency,
            "max_expansion_depth": self.max_expansion_depth,
            "allow_empty": self.allow_empty,
            "operation_semantics_id": self.operation_semantics_id,
            "operation_semantics_version": self.operation_semantics_version,
            "operation_semantics_digest": self.operation_semantics_digest,
            "items": [item.planning_dict() for item in self.items],
        }

    @property
    def barrier(self) -> PhaseBarrier:
        if self.items:
            return PhaseBarrier.from_items(self.items, allow_empty=self.allow_empty)
        return PhaseBarrier(
            phase_run_id=self.phase_run_id,
            job_id=self.job_id,
            phase=self.phase,
            item_ids=(),
            required_item_ids=(),
            allow_empty=self.allow_empty,
        )

    def evaluate_barrier(self, items: Iterable[WorkItem] | None = None) -> BarrierValidation:
        return self.barrier.evaluate(self.items if items is None else items)

    def with_items(self, items: Iterable[WorkItem]) -> "PhaseWorkPlan":
        """Return a new plan after planner-owned bounded expansion."""

        return PhaseWorkPlan(
            phase_run_id=self.phase_run_id,
            job_id=self.job_id,
            phase=self.phase,
            operation_id=self.operation_id,
            operation_version=self.operation_version,
            plugin_id=self.plugin_id,
            plugin_version=self.plugin_version,
            items=tuple(items),
            max_items=self.max_items,
            max_concurrency=self.max_concurrency,
            max_expansion_depth=self.max_expansion_depth,
            allow_empty=self.allow_empty,
            planner_version=self.planner_version,
            operation_semantics_id=self.operation_semantics_id,
            operation_semantics_version=self.operation_semantics_version,
            operation_semantics_digest=self.operation_semantics_digest,
        )

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "plan_digest": self.plan_digest}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "PhaseWorkPlan":
        if not isinstance(payload, Mapping):
            raise ValueError("phase work plan must be an object")
        allowed = {
            "schema_version", "phase_run_id", "job_id", "phase", "operation_id", "operation_version",
            "plugin_id", "plugin_version", "max_items", "max_concurrency", "max_expansion_depth", "allow_empty", "items",
            "operation_semantics_id", "operation_semantics_version", "operation_semantics_digest", "plan_digest",
        }
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"unknown phase-work-plan fields: {unknown}")
        plan = cls(
            phase_run_id=payload["phase_run_id"],
            job_id=payload["job_id"],
            phase=payload["phase"],
            operation_id=payload["operation_id"],
            operation_version=payload["operation_version"],
            plugin_id=payload.get("plugin_id"),
            plugin_version=payload.get("plugin_version"),
            items=tuple(WorkItem.from_dict(item) for item in payload.get("items", ())),
            max_items=payload.get("max_items", 4096),
            max_concurrency=payload.get("max_concurrency", 1),
            max_expansion_depth=payload.get("max_expansion_depth", 8),
            allow_empty=payload.get("allow_empty", True),
            planner_version=payload.get("schema_version", WORK_PLANNER_SCHEMA_VERSION),
            operation_semantics_id=payload.get("operation_semantics_id", DEFAULT_OPERATION_SEMANTICS_ID),
            operation_semantics_version=payload.get("operation_semantics_version", DEFAULT_OPERATION_SEMANTICS_VERSION),
            operation_semantics_digest=payload.get("operation_semantics_digest", DEFAULT_OPERATION_SEMANTICS_DIGEST),
        )
        supplied_digest = payload.get("plan_digest")
        if supplied_digest != plan.plan_digest:
            raise WorkItemPlanningError("plan_digest_mismatch", "serialized phase-work-plan digest does not match its canonical content")
        return plan


class WorkPlanner:
    """Create and expand one bounded plan for one phase run."""

    def __init__(
        self,
        *,
        max_items: int = 4096,
        max_concurrency: int = 1,
        max_expansion_depth: int = 8,
        max_expansion_per_parent: int = 1024,
    ) -> None:
        self.max_items = positive_integer(max_items, field_name="max_items")
        if self.max_items > MAX_WORK_ITEMS_PER_PLAN:
            raise ValueError("max_items exceeds the global work-item bound")
        self.max_concurrency = positive_integer(max_concurrency, field_name="max_concurrency")
        if self.max_concurrency > self.max_items:
            raise ValueError("max_concurrency must not exceed max_items")
        self.max_expansion_depth = nonnegative_integer(max_expansion_depth, field_name="max_expansion_depth")
        if self.max_expansion_depth > MAX_EXPANSION_DEPTH:
            raise ValueError("max_expansion_depth exceeds its bound")
        self.max_expansion_per_parent = positive_integer(max_expansion_per_parent, field_name="max_expansion_per_parent")
        if self.max_expansion_per_parent > MAX_EXPANSION_PER_PARENT:
            raise ValueError("max_expansion_per_parent exceeds its bound")

    @staticmethod
    def _input_sort_key(ref: WorkInputRef) -> tuple[str, str, int, str]:
        return ref.reference_id, ref.identity_digest, ref.size_bytes, ref.content_type or ""

    def plan_phase(
        self,
        *,
        phase_run_id: str,
        job_id: str,
        phase: PipelinePhase | str,
        operation_id: str,
        operation_version: str,
        input_refs: Iterable[WorkInputRef] = (),
        plugin_id: str | None = None,
        plugin_version: str | None = None,
        required: bool = True,
        allow_empty: bool = True,
        operation_semantics_id: str = DEFAULT_OPERATION_SEMANTICS_ID,
        operation_semantics_version: str = DEFAULT_OPERATION_SEMANTICS_VERSION,
        operation_semantics_digest: str = DEFAULT_OPERATION_SEMANTICS_DIGEST,
    ) -> PhaseWorkPlan:
        if not isinstance(required, bool):
            raise TypeError("required must be a boolean")
        materialized = tuple(input_refs)
        if len(materialized) > self.max_items or len(materialized) > MAX_WORK_ITEM_INPUTS:
            raise WorkItemPlanningError("work_item_limit_exceeded", "phase inputs exceed the planner bound")
        if any(not isinstance(item, WorkInputRef) for item in materialized):
            raise TypeError("input_refs must contain WorkInputRef records")
        ordered = tuple(sorted(materialized, key=self._input_sort_key))
        if len({item.reference_id for item in ordered}) != len(ordered):
            raise WorkItemPlanningError("duplicate_input_reference", "phase inputs contain duplicate reference IDs")
        items = tuple(
            WorkItem(
                phase_run_id=phase_run_id,
                job_id=job_id,
                phase=phase,
                operation_id=operation_id,
                operation_version=operation_version,
                plugin_id=plugin_id,
                plugin_version=plugin_version,
                input_refs=(ref,),
                ordinal=ordinal,
                partition_key=ref.reference_id,
                required=required,
            )
            for ordinal, ref in enumerate(ordered)
        )
        semantics = OperationSemanticsRegistry.builtins().current(operation_id)
        if (
            semantics is not None
            and operation_semantics_id == DEFAULT_OPERATION_SEMANTICS_ID
            and operation_semantics_version == DEFAULT_OPERATION_SEMANTICS_VERSION
            and operation_semantics_digest == DEFAULT_OPERATION_SEMANTICS_DIGEST
        ):
            operation_semantics_id = semantics.semantics_id
            operation_semantics_version = semantics.semantics_version
            operation_semantics_digest = semantics.semantics_digest
        return PhaseWorkPlan(
            phase_run_id=phase_run_id,
            job_id=job_id,
            phase=phase,
            operation_id=operation_id,
            operation_version=operation_version,
            plugin_id=plugin_id,
            plugin_version=plugin_version,
            items=items,
            max_items=self.max_items,
            max_concurrency=self.max_concurrency,
            max_expansion_depth=self.max_expansion_depth,
            allow_empty=allow_empty,
            operation_semantics_id=operation_semantics_id,
            operation_semantics_version=operation_semantics_version,
            operation_semantics_digest=operation_semantics_digest,
        )

    # Short alias for callers that already have a phase-scoped planner.
    plan = plan_phase

    @staticmethod
    def reuse_key_for_item(
        plan: PhaseWorkPlan,
        item: WorkItem,
        *,
        config_digest: str,
        policy_digest: str,
        registry_digest: str,
        schema_digest: str,
        plugin_digest: str | None = None,
        tool_id: str | None = None,
        tool_version: str | None = None,
        tool_digest: str | None = None,
        model_id: str | None = None,
        model_version: str | None = None,
        model_digest: str | None = None,
        prompt_digest: str | None = None,
        environment_inputs: Iterable[ReuseEnvironmentInput] = (),
        deterministic: bool = True,
        reproducibility_contract_digest: str | None = None,
    ) -> DeterministicReuseKey:
        """Build the exact reuse key for one planner-owned work item.

        The planner contributes only immutable operation, plugin, and input
        identity.  Policy/config/schema and environment bindings remain
        explicit caller inputs so a planner cannot silently widen reuse.
        """

        if not isinstance(plan, PhaseWorkPlan) or not isinstance(item, WorkItem):
            raise TypeError("plan and item must be typed work contracts")
        if item not in plan.items:
            raise WorkItemPlanningError("item_not_in_plan", "reuse key requires the exact phase-plan item")
        return DeterministicReuseKey(
            operation_id=plan.operation_id,
            operation_version=plan.operation_version,
            input_identities=tuple(
                ReuseInputIdentity(ref.reference_id, ref.identity_kind, ref.identity_digest)
                for ref in item.input_refs
            ),
            config_digest=config_digest,
            policy_digest=policy_digest,
            registry_digest=registry_digest,
            schema_digest=schema_digest,
            plugin_id=plan.plugin_id,
            plugin_version=plan.plugin_version,
            plugin_digest=plugin_digest,
            tool_id=tool_id,
            tool_version=tool_version,
            tool_digest=tool_digest,
            model_id=model_id,
            model_version=model_version,
            model_digest=model_digest,
            prompt_digest=prompt_digest,
            environment_inputs=tuple(environment_inputs),
            deterministic=deterministic,
            reproducibility_contract_digest=reproducibility_contract_digest,
        )

    def expand(
        self,
        plan: PhaseWorkPlan,
        parent: WorkItem,
        candidates: Iterable[ExpansionCandidate],
    ) -> PhaseWorkPlan:
        """Add bounded same-phase children from one verified parent result."""

        if not isinstance(plan, PhaseWorkPlan) or not isinstance(parent, WorkItem):
            raise TypeError("plan and parent must be typed work contracts")
        existing = {item.work_item_id: item for item in plan.items}
        if existing.get(parent.work_item_id) != parent:
            raise WorkItemPlanningError("parent_not_in_plan", "expansion parent is not the exact plan record")
        if not parent.successful or parent.result_digest is None:
            raise WorkItemPlanningError("parent_result_unverified", "expansion requires a successful parent with result evidence")
        if parent.expansion_depth >= plan.max_expansion_depth:
            raise WorkItemPlanningError("expansion_depth_exceeded", "dynamic expansion exceeded the phase depth bound")
        materialized = tuple(candidates)
        if len(materialized) > self.max_expansion_per_parent:
            raise WorkItemPlanningError("expansion_fanout_exceeded", "dynamic expansion exceeded the per-parent fan-out bound")
        if len(plan.items) + len(materialized) > plan.max_items:
            raise WorkItemPlanningError("work_item_limit_exceeded", "dynamic expansion exceeded the phase item bound")
        if any(not isinstance(candidate, ExpansionCandidate) for candidate in materialized):
            raise TypeError("candidates must contain ExpansionCandidate records")
        ordered = tuple(sorted(materialized, key=ExpansionCandidate.sort_key))
        if len({candidate.partition_key for candidate in ordered}) != len(ordered):
            raise WorkItemPlanningError("duplicate_expansion_partition", "dynamic expansion contains duplicate partition keys")
        for candidate in ordered:
            if candidate.source_result_digest != parent.result_digest:
                raise WorkItemPlanningError("expansion_result_mismatch", "expansion candidate is not bound to the verified parent result")
        children = tuple(
            WorkItem(
                phase_run_id=plan.phase_run_id,
                job_id=plan.job_id,
                phase=plan.phase,
                operation_id=plan.operation_id,
                operation_version=plan.operation_version,
                plugin_id=plan.plugin_id,
                plugin_version=plan.plugin_version,
                input_refs=candidate.input_refs,
                ordinal=plan.max_items + (parent.ordinal * plan.max_items) + index,
                parent_item_id=parent.work_item_id,
                partition_key=candidate.partition_key,
                dependency_ids=(parent.work_item_id,),
                required=parent.required,
                expansion_depth=parent.expansion_depth + 1,
            )
            for index, candidate in enumerate(ordered)
        )
        return plan.with_items((*plan.items, *children))


__all__ = [
    "ExpansionCandidate",
    "MAX_EXPANSION_DEPTH",
    "MAX_EXPANSION_PER_PARENT",
    "PhaseWorkPlan",
    "WORK_PLANNER_SCHEMA_VERSION",
    "WorkPlanner",
]
