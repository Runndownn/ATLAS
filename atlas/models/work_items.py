"""Phase-scoped work-item and barrier contracts.

Work items are deliberately smaller than a general workflow graph.  They are
immutable records inside one canonical phase run; the lifecycle coordinator
still owns attempts, phase transitions, and barrier closure.  The planner can
fan out bounded units and add verified same-phase children, but it cannot add
another phase, an arbitrary operation, or a lifecycle transition.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

from atlas.execution.base import WorkInputRef
from atlas.models.contracts import (
    bounded_text,
    document_digest,
    nonnegative_integer,
    sha256_digest,
)
from atlas.models.states import CANONICAL_PHASES, PipelinePhase


WORK_ITEM_SCHEMA_VERSION = "1.0"
PHASE_BARRIER_SCHEMA_VERSION = "1.0"
MAX_WORK_ITEMS_PER_PLAN = 100_000
MAX_WORK_ITEM_INPUTS = 256
MAX_WORK_ITEM_DEPENDENCIES = 256
MAX_WORK_ITEM_PARTITION_LENGTH = 256

_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,127}$")
_OPAQUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,255}$")
_VERSION_RE = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){1,2}$")


class WorkItemState(str, Enum):
    """Planner-visible work state; lifecycle transitions remain elsewhere."""

    PENDING = "pending"
    READY = "ready"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"
    BLOCKED = "blocked"


WORK_ITEM_TERMINAL_STATES = frozenset({
    WorkItemState.SUCCEEDED.value,
    WorkItemState.FAILED.value,
    WorkItemState.TIMED_OUT.value,
    WorkItemState.CANCELLED.value,
    WorkItemState.SKIPPED.value,
    WorkItemState.BLOCKED.value,
})
WORK_ITEM_SUCCESS_STATES = frozenset({WorkItemState.SUCCEEDED.value})


class WorkItemPlanningError(ValueError):
    """A bounded, deterministic work-item or plan validation failure."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def _token(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=128)
    if _TOKEN_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be a lowercase contract token")
    return normalized


def _version(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=32)
    if _VERSION_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be a numeric version")
    return normalized


def _opaque(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=256)
    if _OPAQUE_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be an opaque scoped reference")
    return normalized


def _phase(value: object) -> str:
    normalized = getattr(value, "value", value)
    allowed = {item.value for item in CANONICAL_PHASES}
    if normalized not in allowed:
        raise ValueError(f"phase must be one of the canonical A-F phases, got {normalized!r}")
    return str(normalized)


def _digest(value: object, *, field_name: str) -> str:
    return sha256_digest(value, field_name=field_name)


def _sorted_unique(values: Iterable[object], *, field_name: str, maximum: int) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)):
        raise ValueError(f"{field_name} must be a collection")
    materialized = tuple(values)
    if len(materialized) > maximum:
        raise ValueError(f"{field_name} exceeds its item bound")
    normalized = tuple(sorted(_opaque(value, field_name=f"{field_name}[]") for value in materialized))
    if len(set(normalized)) != len(normalized):
        raise ValueError(f"{field_name} must not contain duplicates")
    return normalized


def _work_item_sort_key(item: "WorkItem") -> tuple[int, str]:
    return item.ordinal, item.work_item_id or ""


def _input_sort_key(ref: WorkInputRef) -> tuple[str, str, int, str]:
    return ref.reference_id, ref.identity_digest, ref.size_bytes, ref.content_type or ""


@dataclass(frozen=True)
class WorkItem:
    """One immutable unit of work bound to exactly one phase run.

    ``work_item_id`` is derived from the immutable planning identity.  State,
    attempts, and result references are observations layered onto that
    identity and therefore do not change it.
    """

    phase_run_id: str
    job_id: str
    phase: PipelinePhase | str
    operation_id: str
    operation_version: str
    input_refs: tuple[WorkInputRef, ...]
    ordinal: int
    work_item_id: str | None = None
    plugin_id: str | None = None
    plugin_version: str | None = None
    parent_item_id: str | None = None
    partition_key: str | None = None
    dependency_ids: tuple[str, ...] = ()
    required: bool = True
    expansion_depth: int = 0
    state: WorkItemState | str = WorkItemState.PENDING
    attempt_id: str | None = None
    result_ref: str | None = None
    result_digest: str | None = None
    schema_version: str = WORK_ITEM_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "phase_run_id", _opaque(self.phase_run_id, field_name="phase_run_id"))
        object.__setattr__(self, "job_id", _opaque(self.job_id, field_name="job_id"))
        object.__setattr__(self, "phase", _phase(self.phase))
        object.__setattr__(self, "operation_id", _token(self.operation_id, field_name="operation_id"))
        object.__setattr__(self, "operation_version", _version(self.operation_version, field_name="operation_version"))
        if isinstance(self.input_refs, (str, bytes)) or not isinstance(self.input_refs, (tuple, list)):
            raise ValueError("input_refs must be a tuple or list of WorkInputRef records")
        if len(self.input_refs) > MAX_WORK_ITEM_INPUTS:
            raise ValueError("input_refs exceeds its item bound")
        if any(not isinstance(item, WorkInputRef) for item in self.input_refs):
            raise TypeError("input_refs must contain WorkInputRef records")
        normalized_inputs = tuple(sorted(self.input_refs, key=_input_sort_key))
        if len({item.reference_id for item in normalized_inputs}) != len(normalized_inputs):
            raise ValueError("input_refs must not contain duplicate reference IDs")
        object.__setattr__(self, "input_refs", normalized_inputs)
        object.__setattr__(self, "ordinal", nonnegative_integer(self.ordinal, field_name="ordinal"))
        if self.plugin_id is None and self.plugin_version is not None:
            raise ValueError("plugin_version requires plugin_id")
        if self.plugin_id is not None:
            object.__setattr__(self, "plugin_id", _token(self.plugin_id, field_name="plugin_id"))
            if self.plugin_version is None:
                raise ValueError("plugin_id requires plugin_version")
            object.__setattr__(self, "plugin_version", _version(self.plugin_version, field_name="plugin_version"))
        if self.parent_item_id is not None:
            object.__setattr__(self, "parent_item_id", _opaque(self.parent_item_id, field_name="parent_item_id"))
        if self.partition_key is not None:
            object.__setattr__(
                self,
                "partition_key",
                _opaque(self.partition_key, field_name="partition_key"),
            )
        dependencies = _sorted_unique(
            self.dependency_ids,
            field_name="dependency_ids",
            maximum=MAX_WORK_ITEM_DEPENDENCIES,
        )
        object.__setattr__(self, "dependency_ids", dependencies)
        if not isinstance(self.required, bool):
            raise TypeError("required must be a boolean")
        object.__setattr__(self, "expansion_depth", nonnegative_integer(self.expansion_depth, field_name="expansion_depth"))
        if self.expansion_depth > 0 and self.parent_item_id is None:
            raise ValueError("expanded work items require a parent_item_id")
        state = getattr(self.state, "value", self.state)
        if state not in {item.value for item in WorkItemState}:
            raise ValueError(f"unsupported work-item state {state!r}")
        object.__setattr__(self, "state", state)
        for field_name in ("attempt_id", "result_ref"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _opaque(value, field_name=field_name))
        if self.result_digest is not None:
            object.__setattr__(self, "result_digest", _digest(self.result_digest, field_name="result_digest"))
        if (self.result_ref is None) != (self.result_digest is None):
            raise ValueError("result_ref and result_digest must be supplied together")
        if state == WorkItemState.RUNNING.value and self.attempt_id is None:
            raise ValueError("running work items require an attempt_id")
        if self.schema_version != WORK_ITEM_SCHEMA_VERSION:
            raise ValueError(f"unsupported work-item schema version {self.schema_version!r}")
        expected_id = self._expected_work_item_id()
        supplied_id = None if self.work_item_id is None else _opaque(self.work_item_id, field_name="work_item_id")
        if supplied_id is not None and supplied_id != expected_id:
            raise WorkItemPlanningError("work_item_id_mismatch", "work_item_id does not match the immutable planning identity")
        object.__setattr__(self, "work_item_id", expected_id)
        if self.work_item_id in self.dependency_ids:
            raise WorkItemPlanningError("self_dependency", "a work item cannot depend on itself")

    def _identity_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "phase_run_id": self.phase_run_id,
            "job_id": self.job_id,
            "phase": self.phase,
            "operation_id": self.operation_id,
            "operation_version": self.operation_version,
            "plugin_id": self.plugin_id,
            "plugin_version": self.plugin_version,
            "input_refs": [item.to_dict() for item in self.input_refs],
            "ordinal": self.ordinal,
            "parent_item_id": self.parent_item_id,
            "partition_key": self.partition_key,
            "dependency_ids": list(self.dependency_ids),
            "required": self.required,
            "expansion_depth": self.expansion_depth,
        }

    def _expected_work_item_id(self) -> str:
        return f"wi:{document_digest(self._identity_dict())}"

    @property
    def item_digest(self) -> str:
        """Digest of the immutable planning identity."""

        return self._expected_work_item_id()[3:]

    def planning_dict(self) -> dict[str, Any]:
        """Return only the immutable identity used by a phase plan digest.

        Execution observations (state, attempt, and result references) are
        intentionally excluded.  A persisted plan must remain the same plan
        while its work-item observations advance through execution.
        """

        return {**self._identity_dict(), "item_digest": self.item_digest}

    @property
    def terminal(self) -> bool:
        return self.state in WORK_ITEM_TERMINAL_STATES

    @property
    def successful(self) -> bool:
        return self.state in WORK_ITEM_SUCCESS_STATES

    def to_dict(self) -> dict[str, Any]:
        return {
            **self._identity_dict(),
            "work_item_id": self.work_item_id,
            "state": self.state,
            "attempt_id": self.attempt_id,
            "result_ref": self.result_ref,
            "result_digest": self.result_digest,
            "item_digest": self.item_digest,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "WorkItem":
        if not isinstance(payload, Mapping):
            raise ValueError("work item must be an object")
        allowed = {
            "schema_version", "phase_run_id", "job_id", "phase", "operation_id", "operation_version",
            "plugin_id", "plugin_version", "input_refs", "ordinal", "work_item_id", "parent_item_id",
            "partition_key", "dependency_ids", "required", "expansion_depth", "state", "attempt_id",
            "result_ref", "result_digest", "item_digest",
        }
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"unknown work-item fields: {unknown}")
        item = cls(
            phase_run_id=payload["phase_run_id"],
            job_id=payload["job_id"],
            phase=payload["phase"],
            operation_id=payload["operation_id"],
            operation_version=payload["operation_version"],
            input_refs=tuple(WorkInputRef.from_dict(value) for value in payload.get("input_refs", ())),
            ordinal=payload["ordinal"],
            work_item_id=payload.get("work_item_id"),
            plugin_id=payload.get("plugin_id"),
            plugin_version=payload.get("plugin_version"),
            parent_item_id=payload.get("parent_item_id"),
            partition_key=payload.get("partition_key"),
            dependency_ids=tuple(payload.get("dependency_ids", ())),
            required=payload.get("required", True),
            expansion_depth=payload.get("expansion_depth", 0),
            state=payload.get("state", WorkItemState.PENDING.value),
            attempt_id=payload.get("attempt_id"),
            result_ref=payload.get("result_ref"),
            result_digest=payload.get("result_digest"),
            schema_version=payload.get("schema_version", WORK_ITEM_SCHEMA_VERSION),
        )
        if payload.get("item_digest") != item.item_digest:
            raise WorkItemPlanningError("item_digest_mismatch", "serialized item digest does not match the planning identity")
        return item


@dataclass(frozen=True)
class BarrierValidation:
    """Non-mutating evidence for whether a phase barrier may close."""

    accepted: bool
    code: str
    issues: tuple[str, ...] = ()
    aggregate_digest: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "code", _token(self.code, field_name="barrier_code"))
        normalized = tuple(bounded_text(value, field_name="barrier_issue", maximum=256) for value in self.issues)
        object.__setattr__(self, "issues", normalized)
        if self.accepted and normalized:
            raise ValueError("accepted barrier validation cannot carry issues")
        if not self.accepted and not normalized:
            raise ValueError("rejected barrier validation requires issues")
        if self.aggregate_digest is not None:
            object.__setattr__(self, "aggregate_digest", _digest(self.aggregate_digest, field_name="aggregate_digest"))


@dataclass(frozen=True)
class PhaseBarrier:
    """Declared membership and closure policy for one phase run."""

    phase_run_id: str
    job_id: str
    phase: PipelinePhase | str
    item_ids: tuple[str, ...]
    required_item_ids: tuple[str, ...] = ()
    allow_empty: bool = True
    schema_version: str = PHASE_BARRIER_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "phase_run_id", _opaque(self.phase_run_id, field_name="phase_run_id"))
        object.__setattr__(self, "job_id", _opaque(self.job_id, field_name="job_id"))
        object.__setattr__(self, "phase", _phase(self.phase))
        item_ids = _sorted_unique(self.item_ids, field_name="item_ids", maximum=MAX_WORK_ITEMS_PER_PLAN)
        required_ids = _sorted_unique(self.required_item_ids, field_name="required_item_ids", maximum=MAX_WORK_ITEMS_PER_PLAN)
        if not set(required_ids).issubset(item_ids):
            raise WorkItemPlanningError("required_item_not_declared", "required barrier item is not in barrier membership")
        if not isinstance(self.allow_empty, bool):
            raise TypeError("allow_empty must be a boolean")
        object.__setattr__(self, "item_ids", item_ids)
        object.__setattr__(self, "required_item_ids", required_ids)
        if self.schema_version != PHASE_BARRIER_SCHEMA_VERSION:
            raise ValueError(f"unsupported phase-barrier schema version {self.schema_version!r}")

    @classmethod
    def from_items(
        cls,
        items: Iterable[WorkItem],
        *,
        allow_empty: bool = True,
    ) -> "PhaseBarrier":
        materialized = tuple(items)
        if any(not isinstance(item, WorkItem) for item in materialized):
            raise TypeError("barrier items must contain WorkItem records")
        ordered = tuple(sorted(materialized, key=_work_item_sort_key))
        if not ordered:
            raise WorkItemPlanningError("barrier_context_required", "an empty barrier needs explicit phase context")
        first = ordered[0]
        if any(item.job_id != first.job_id or item.phase_run_id != first.phase_run_id or item.phase != first.phase for item in ordered):
            raise WorkItemPlanningError("mixed_phase_items", "a phase barrier cannot contain items from different phase runs")
        return cls(
            phase_run_id=first.phase_run_id,
            job_id=first.job_id,
            phase=first.phase,
            item_ids=tuple(item.work_item_id for item in ordered),
            required_item_ids=tuple(item.work_item_id for item in ordered if item.required),
            allow_empty=allow_empty,
        )

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "PhaseBarrier":
        if not isinstance(payload, Mapping):
            raise ValueError("phase barrier must be an object")
        allowed = {
            "schema_version",
            "phase_run_id",
            "job_id",
            "phase",
            "item_ids",
            "required_item_ids",
            "allow_empty",
        }
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"unknown phase-barrier fields: {unknown}")
        return cls(
            phase_run_id=payload["phase_run_id"],
            job_id=payload["job_id"],
            phase=payload["phase"],
            item_ids=tuple(payload.get("item_ids", ())),
            required_item_ids=tuple(payload.get("required_item_ids", ())),
            allow_empty=payload.get("allow_empty", True),
            schema_version=payload.get("schema_version", PHASE_BARRIER_SCHEMA_VERSION),
        )

    def _aggregate_digest(self, items_by_id: Mapping[str, WorkItem]) -> str:
        return document_digest({
            "schema_version": self.schema_version,
            "phase_run_id": self.phase_run_id,
            "job_id": self.job_id,
            "phase": self.phase,
            "items": [
                {
                    "work_item_id": item_id,
                    "state": items_by_id[item_id].state,
                    "result_ref": items_by_id[item_id].result_ref,
                    "result_digest": items_by_id[item_id].result_digest,
                }
                for item_id in self.item_ids
            ],
        })

    def evaluate(self, items: Iterable[WorkItem]) -> BarrierValidation:
        """Validate terminal membership without closing or mutating the barrier."""

        materialized = tuple(items)
        if not materialized and self.allow_empty and not self.item_ids:
            digest = document_digest({
                "schema_version": self.schema_version,
                "phase_run_id": self.phase_run_id,
                "job_id": self.job_id,
                "phase": self.phase,
                "items": [],
            })
            return BarrierValidation(True, "barrier_ready", aggregate_digest=digest)
        if not materialized and not self.allow_empty:
            return BarrierValidation(False, "empty_barrier_not_allowed", ("the phase declared that an empty workset is not valid",))
        if any(not isinstance(item, WorkItem) for item in materialized):
            return BarrierValidation(False, "invalid_work_item", ("barrier input contains a non-work-item record",))
        by_id = {item.work_item_id: item for item in materialized}
        if len(by_id) != len(materialized):
            return BarrierValidation(False, "duplicate_work_item", ("duplicate work-item IDs were supplied",))
        if set(by_id) != set(self.item_ids):
            return BarrierValidation(False, "barrier_membership_mismatch", ("supplied items do not match declared barrier membership",))
        for item in materialized:
            if item.job_id != self.job_id or item.phase_run_id != self.phase_run_id or item.phase != self.phase:
                return BarrierValidation(False, "item_scope_mismatch", ("item is outside the declared phase run",))
            if not item.terminal:
                return BarrierValidation(False, "item_not_terminal", (f"work item {item.work_item_id} is not terminal",))
            if item.state == WorkItemState.SUCCEEDED.value and (item.result_ref is None or item.result_digest is None):
                return BarrierValidation(False, "result_missing", (f"successful work item {item.work_item_id} has no result evidence",))
        failed_required = [
            item_id
            for item_id in self.required_item_ids
            if by_id[item_id].state not in WORK_ITEM_SUCCESS_STATES
        ]
        if failed_required:
            return BarrierValidation(False, "required_item_unsuccessful", tuple(failed_required))
        return BarrierValidation(True, "barrier_ready", aggregate_digest=self._aggregate_digest(by_id))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "phase_run_id": self.phase_run_id,
            "job_id": self.job_id,
            "phase": self.phase,
            "item_ids": list(self.item_ids),
            "required_item_ids": list(self.required_item_ids),
            "allow_empty": self.allow_empty,
        }


__all__ = [
    "BarrierValidation",
    "MAX_WORK_ITEM_DEPENDENCIES",
    "MAX_WORK_ITEM_INPUTS",
    "MAX_WORK_ITEMS_PER_PLAN",
    "PHASE_BARRIER_SCHEMA_VERSION",
    "PhaseBarrier",
    "WORK_ITEM_SCHEMA_VERSION",
    "WORK_ITEM_SUCCESS_STATES",
    "WORK_ITEM_TERMINAL_STATES",
    "WorkItem",
    "WorkItemPlanningError",
    "WorkItemState",
]
