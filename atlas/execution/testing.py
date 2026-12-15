"""Backend-neutral conformance helpers for execution implementations.

This module is test-only support in the architectural sense: it depends only
on the public execution contracts and never imports a concrete backend. A
subprocess or remote backend can pass the same harness without changing the
cases or their authority assertions.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

from .base import ExecutionBackend, WorkResult, WorkResultStatus, WorkSpec


class BackendConformanceError(AssertionError):
    """A mandatory backend contract case failed."""


class UnsupportedControlClaimError(BackendConformanceError):
    """A caller attempted to claim a control the backend does not advertise."""


_KNOWN_CONTROLS = frozenset({
    "cancel",
    "deadline",
    "fencing",
    "progress",
    "cpu_budget_enforcement",
    "memory_budget_enforcement",
})


@dataclass(frozen=True)
class BackendConformanceReport:
    """Bounded evidence from one backend-neutral conformance run."""

    backend_id: str
    backend_version: str
    cases: Mapping[str, bool]
    unsupported_controls: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.backend_id or not self.backend_version:
            raise ValueError("backend identity is required")
        normalized = {str(key): bool(value) for key, value in self.cases.items()}
        object.__setattr__(self, "cases", MappingProxyType(normalized))
        object.__setattr__(self, "unsupported_controls", tuple(sorted(set(self.unsupported_controls))))

    @property
    def mandatory_passed(self) -> bool:
        return all(self.cases.values())

    def claim_control(self, control: str) -> None:
        """Allow a deployment claim only when capability evidence supports it."""

        if control in self.unsupported_controls:
            raise UnsupportedControlClaimError(
                f"backend {self.backend_id} does not advertise enforcement for {control}"
            )
        if control not in _KNOWN_CONTROLS:
            raise ValueError(f"unknown execution control {control!r}")


async def run_backend_conformance(
    backend: ExecutionBackend,
    spec: WorkSpec,
) -> BackendConformanceReport:
    """Run mandatory protocol cases against any execution backend.

    The harness intentionally does not require cancellation to be supported;
    capability evidence reports that limitation. It does require a supported
    fixture to negotiate, produce a valid result, remain idempotent for an
    identical submission, and report health independently from lifecycle
    state.
    """

    capabilities = backend.capabilities()
    if capabilities.backend_id != backend.backend_id or capabilities.backend_version != backend.backend_version:
        raise BackendConformanceError("capabilities do not echo backend identity")
    negotiation = backend.negotiate(spec)
    if not negotiation.accepted:
        raise BackendConformanceError(f"supported fixture was rejected: {negotiation.reason_code}")

    result = await backend.submit(spec)
    if result.status != WorkResultStatus.SUCCEEDED.value:
        raise BackendConformanceError(f"supported fixture did not succeed: {result.error_code}")
    if not capabilities.reports_resource_usage:
        raise BackendConformanceError("backend did not advertise resource usage reporting")
    if result.usage.findings != len(result.findings):
        raise BackendConformanceError("result finding usage does not match the returned finding count")
    if result.usage.diagnostics != len(result.diagnostics):
        raise BackendConformanceError("result diagnostic usage does not match the returned diagnostic count")
    validation = result.validate_against(spec, expected_backend_id=backend.backend_id)
    if not validation.accepted:
        raise BackendConformanceError(f"backend returned a result that does not validate: {validation.code}")

    parsed = WorkResult.parse(result.to_dict())
    if parsed.result is None or not parsed.validation.accepted:
        raise BackendConformanceError("backend result failed its serialized wire round-trip")
    if parsed.result.result_digest != result.result_digest:
        raise BackendConformanceError("serialized result round-trip changed the result digest")

    replay = await backend.submit(spec)
    if replay.result_digest != result.result_digest:
        raise BackendConformanceError("identical submission was not idempotent")

    health = await backend.health()
    if health.backend_id != backend.backend_id or health.backend_version != backend.backend_version:
        raise BackendConformanceError("health does not echo backend identity")

    unsupported = tuple(
        control
        for control, supported in (
            ("cancel", capabilities.supports_cancel),
            ("deadline", capabilities.supports_deadline),
            ("fencing", capabilities.supports_fencing),
            ("progress", capabilities.supports_progress),
            ("cpu_budget_enforcement", capabilities.enforces_cpu_budget),
            ("memory_budget_enforcement", capabilities.enforces_memory_budget),
        )
        if not supported
    )
    return BackendConformanceReport(
        backend_id=backend.backend_id,
        backend_version=backend.backend_version,
        cases=MappingProxyType({
            "negotiation": True,
            "result_schema": True,
            "resource_reporting": True,
            "result_binding": True,
            "wire_round_trip": True,
            "duplicate_submission": True,
            "health_identity": True,
        }),
        unsupported_controls=unsupported,
    )


__all__ = [
    "BackendConformanceError",
    "BackendConformanceReport",
    "UnsupportedControlClaimError",
    "run_backend_conformance",
]
