"""Explicit subprocess-control plans and measured usage contracts.

This module does not pretend that an operating-system feature exists merely
because a budget field exists.  Every requested control is represented with a
status, an optional measurement, and an exceeded bit.  Callers can therefore
fail closed for controls required by a trust policy or deliberately retain a
reduced-assurance result for an explicitly trusted deployment.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from atlas.models.contracts import document_digest, finite_number, nonnegative_integer, bounded_text

from .base import ExecutionResourceBudget


LIMITS_SCHEMA_VERSION = "1.0"
CONTROL_NAMES = (
    "wall_seconds",
    "cpu_seconds",
    "memory_bytes",
    "processes",
    "threads",
    "file_descriptors",
    "opened_files",
    "output_bytes",
    "temp_bytes",
    "process_tree",
    "network_isolation",
    "tool_isolation",
    "secret_channel",
)


class ControlStatus(str, Enum):
    ENFORCED = "enforced"
    MONITORED = "monitored"
    UNAVAILABLE = "unavailable"
    NOT_REQUESTED = "not_requested"


def _status(value: ControlStatus | str) -> str:
    normalized = getattr(value, "value", value)
    if normalized not in {item.value for item in ControlStatus}:
        raise ValueError("unsupported subprocess control status")
    return str(normalized)


@dataclass(frozen=True)
class ControlObservation:
    """One requested/enforced/unavailable/exceeded control observation."""

    name: str
    requested: bool
    status: ControlStatus | str
    limit: float | int | None = None
    measured: float | int | None = None
    exceeded: bool = False
    reason: str = ""

    def __post_init__(self) -> None:
        if self.name not in CONTROL_NAMES:
            raise ValueError(f"unsupported subprocess control {self.name!r}")
        if not isinstance(self.requested, bool) or not isinstance(self.exceeded, bool):
            raise TypeError("control requested and exceeded fields must be boolean")
        object.__setattr__(self, "status", _status(self.status))
        for field_name in ("limit", "measured"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, finite_number(value, field_name=field_name, minimum=0.0))
        object.__setattr__(self, "reason", bounded_text(self.reason or "unspecified", field_name="control_reason", maximum=512))
        if not self.requested and self.status != ControlStatus.NOT_REQUESTED.value:
            raise ValueError("non-requested controls must be marked not_requested")
        if self.status == ControlStatus.NOT_REQUESTED.value and self.requested:
            raise ValueError("requested controls cannot be marked not_requested")

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "requested": self.requested,
            "status": self.status,
            "limit": self.limit,
            "measured": self.measured,
            "exceeded": self.exceeded,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ResourceUsageSnapshot:
    """Bounded measured usage attached to one process-attempt receipt."""

    wall_seconds: float = 0.0
    cpu_seconds: float = 0.0
    memory_bytes: int = 0
    output_bytes: int = 0
    temp_bytes: int = 0
    processes: int = 1
    threads: int = 1
    file_descriptors: int = 3
    opened_files: int = 0
    network_connections: int = 0
    tool_invocations: int = 0
    secret_reads: int = 0

    def __post_init__(self) -> None:
        for field_name in ("wall_seconds", "cpu_seconds"):
            object.__setattr__(self, field_name, finite_number(getattr(self, field_name), field_name=field_name, minimum=0.0))
        for field_name in (
            "memory_bytes",
            "output_bytes",
            "temp_bytes",
            "processes",
            "threads",
            "file_descriptors",
            "opened_files",
            "network_connections",
            "tool_invocations",
            "secret_reads",
        ):
            object.__setattr__(self, field_name, nonnegative_integer(getattr(self, field_name), field_name=field_name))

    def to_dict(self) -> dict[str, float | int]:
        return {
            "wall_seconds": self.wall_seconds,
            "cpu_seconds": self.cpu_seconds,
            "memory_bytes": self.memory_bytes,
            "output_bytes": self.output_bytes,
            "temp_bytes": self.temp_bytes,
            "processes": self.processes,
            "threads": self.threads,
            "file_descriptors": self.file_descriptors,
            "opened_files": self.opened_files,
            "network_connections": self.network_connections,
            "tool_invocations": self.tool_invocations,
            "secret_reads": self.secret_reads,
        }

    def to_budget_amounts(self) -> dict[str, float]:
        """Project measured usage onto the durable budget-manager dimensions."""

        return {
            "wall_seconds": float(self.wall_seconds),
            "cpu_seconds": float(self.cpu_seconds),
            "memory_bytes": float(self.memory_bytes),
            "bytes_written": float(self.output_bytes),
            "temp_bytes": float(self.temp_bytes),
            "files": float(self.opened_files),
            "processes": float(self.processes),
        }


@dataclass(frozen=True)
class ProcessLimitPlan:
    """Admission and evidence plan for one fenced isolated attempt."""

    controls: tuple[ControlObservation, ...]
    required_controls: frozenset[str] = frozenset()
    trust_tier: str = "approved_isolated"
    allow_reduced_assurance: bool = False
    admitted: bool = field(init=False)
    reduced_assurance: bool = field(init=False)
    plan_digest: str = field(init=False)
    schema_version: str = LIMITS_SCHEMA_VERSION

    def __post_init__(self) -> None:
        normalized = tuple(sorted(self.controls, key=lambda item: item.name))
        if len({item.name for item in normalized}) != len(normalized):
            raise ValueError("control observations must have unique names")
        if set(item.name for item in normalized) != set(CONTROL_NAMES):
            raise ValueError("a process limit plan must account for every control")
        required = frozenset(self.required_controls)
        unknown = sorted(required - set(CONTROL_NAMES))
        if unknown:
            raise ValueError(f"required_controls contains unknown controls: {unknown}")
        object.__setattr__(self, "controls", normalized)
        object.__setattr__(self, "required_controls", required)
        object.__setattr__(self, "trust_tier", bounded_text(self.trust_tier, field_name="trust_tier", maximum=64))
        if not isinstance(self.allow_reduced_assurance, bool):
            raise TypeError("allow_reduced_assurance must be boolean")
        unavailable = {
            item.name
            for item in normalized
            if item.name in required and item.status == ControlStatus.UNAVAILABLE.value
        }
        trusted_reduction = self.trust_tier in {"bundled_trusted", "approved_isolated"} and self.allow_reduced_assurance
        object.__setattr__(self, "admitted", not unavailable or trusted_reduction)
        object.__setattr__(self, "reduced_assurance", bool(unavailable and trusted_reduction))
        if self.schema_version != LIMITS_SCHEMA_VERSION:
            raise ValueError(f"unsupported limits schema {self.schema_version!r}")
        object.__setattr__(self, "plan_digest", document_digest(self._unsigned_dict()))

    @property
    def unavailable_required(self) -> tuple[str, ...]:
        return tuple(sorted(
            item.name
            for item in self.controls
            if item.name in self.required_controls and item.status == ControlStatus.UNAVAILABLE.value
        ))

    @property
    def exceeded_controls(self) -> tuple[str, ...]:
        return tuple(sorted(item.name for item in self.controls if item.exceeded))

    def control(self, name: str) -> ControlObservation:
        return next(item for item in self.controls if item.name == name)

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "controls": [item.to_dict() for item in self.controls],
            "required_controls": sorted(self.required_controls),
            "trust_tier": self.trust_tier,
            "allow_reduced_assurance": self.allow_reduced_assurance,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            **self._unsigned_dict(),
            "admitted": self.admitted,
            "reduced_assurance": self.reduced_assurance,
            "unavailable_required": list(self.unavailable_required),
            "exceeded_controls": list(self.exceeded_controls),
            "plan_digest": self.plan_digest,
        }


@dataclass(frozen=True)
class ProcessEnforcementPolicy:
    """Admission policy for controls that a deployment declares mandatory."""

    required_controls: frozenset[str] = frozenset({"wall_seconds", "output_bytes", "process_tree"})
    allow_reduced_assurance: bool = False

    def __post_init__(self) -> None:
        unknown = sorted(set(self.required_controls) - set(CONTROL_NAMES))
        if unknown:
            raise ValueError(f"required_controls contains unknown controls: {unknown}")
        if not isinstance(self.allow_reduced_assurance, bool):
            raise TypeError("allow_reduced_assurance must be boolean")
        object.__setattr__(self, "required_controls", frozenset(self.required_controls))

    def plan(
        self,
        budget: ExecutionResourceBudget,
        *,
        declared_capabilities: Iterable[str],
        trust_tier: str,
        tree_termination_enforced: bool,
    ) -> ProcessLimitPlan:
        capabilities = frozenset(declared_capabilities)
        normalized_tier = getattr(trust_tier, "value", trust_tier)
        required = set(self.required_controls)
        if "network" in capabilities:
            required.add("network_isolation")
        if {"tool", "subprocess"} & capabilities:
            required.add("tool_isolation")
        if "secret_reference" in capabilities:
            required.add("secret_channel")
        # Reduced assurance is only a policy choice for an explicitly trusted
        # tier. Untrusted isolation never silently downgrades a required
        # control.
        allow_reduced = self.allow_reduced_assurance and normalized_tier in {"bundled_trusted", "approved_isolated"}
        return build_process_limit_plan(
            budget,
            declared_capabilities=capabilities,
            trust_tier=normalized_tier,
            required_controls=required,
            allow_reduced_assurance=allow_reduced,
            output_enforced=True,
            tree_termination_enforced=tree_termination_enforced,
        )


def build_process_limit_plan(
    budget: ExecutionResourceBudget,
    *,
    declared_capabilities: Iterable[str] = (),
    trust_tier: str = "approved_isolated",
    required_controls: Iterable[str] = (),
    allow_reduced_assurance: bool = False,
    output_enforced: bool = True,
    tree_termination_enforced: bool = False,
    network_isolation_enforced: bool = False,
    tool_isolation_enforced: bool = False,
    secret_channel_enforced: bool = False,
) -> ProcessLimitPlan:
    """Build a truthful plan from the WorkSpec budget and platform controls."""

    if not isinstance(budget, ExecutionResourceBudget):
        raise TypeError("budget must be an ExecutionResourceBudget")
    capabilities = frozenset(getattr(item, "value", str(item)) for item in declared_capabilities)
    normalized_tier = getattr(trust_tier, "value", trust_tier)
    required = frozenset(required_controls)
    if not required:
        required = frozenset({"wall_seconds", "output_bytes", "process_tree"})
    requested = {
        "wall_seconds": budget.max_wall_seconds,
        "cpu_seconds": budget.max_cpu_seconds,
        "memory_bytes": budget.max_memory_bytes,
        "processes": budget.max_processes,
        "threads": None,
        "file_descriptors": None,
        "opened_files": None,
        "output_bytes": budget.max_output_bytes,
        "temp_bytes": budget.max_temp_bytes,
        "process_tree": True,
        "network_isolation": "network" in capabilities,
        "tool_isolation": "tool" in capabilities or "subprocess" in capabilities,
        "secret_channel": "secret_reference" in capabilities,
    }
    enforced = {
        "wall_seconds": True,
        "output_bytes": bool(output_enforced),
        "process_tree": bool(tree_termination_enforced),
        "network_isolation": bool(network_isolation_enforced),
        "tool_isolation": bool(tool_isolation_enforced),
        "secret_channel": bool(secret_channel_enforced),
    }
    controls: list[ControlObservation] = []
    for name in CONTROL_NAMES:
        value = requested[name]
        is_requested = bool(value) if isinstance(value, bool) else value is not None and value != 0
        if not is_requested:
            controls.append(ControlObservation(name, False, ControlStatus.NOT_REQUESTED, reason="not requested by the attempt"))
            continue
        if name in {"wall_seconds", "output_bytes", "process_tree", "network_isolation", "tool_isolation", "secret_channel"}:
            status = ControlStatus.ENFORCED if enforced[name] else ControlStatus.UNAVAILABLE
            reason = "supervisor control is active" if status == ControlStatus.ENFORCED else "required operating-system control is not wired"
        elif name in {"cpu_seconds", "memory_bytes"} and os.name == "posix":
            status = ControlStatus.MONITORED
            reason = f"per-child {name.removesuffix('_seconds').removesuffix('_bytes')} accounting is monitored but not an OS hard limit"
        else:
            status = ControlStatus.UNAVAILABLE
            reason = "platform enforcement is not wired"
        controls.append(
            ControlObservation(
                name,
                True,
                status,
                limit=None if isinstance(value, bool) else value,
                reason=reason,
            )
        )
    return ProcessLimitPlan(
        controls=tuple(controls),
        required_controls=required,
        trust_tier=normalized_tier,
        allow_reduced_assurance=allow_reduced_assurance,
    )


__all__ = [
    "CONTROL_NAMES",
    "LIMITS_SCHEMA_VERSION",
    "ControlObservation",
    "ControlStatus",
    "ProcessEnforcementPolicy",
    "ProcessLimitPlan",
    "ResourceUsageSnapshot",
    "build_process_limit_plan",
]
