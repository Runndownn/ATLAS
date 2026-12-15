"""Reusable backend conformance and deterministic fault cases."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from atlas.execution import (
    BackendCapabilities,
    BackendHealth,
    CancelRequest,
    CancellationResult,
    ExecutionResourceBudget,
    InProcessBackend,
    WorkResultStatus,
)
from atlas.execution.testing import UnsupportedControlClaimError, run_backend_conformance
from atlas.execution.base import ExecutionBackend

from .conformance import ConformanceTarget, run_target
from .fixtures import FaultAnalyzer, SlowAnalyzer, build_registry, build_spec


def _target() -> tuple[ExecutionBackend, object]:
    registry = build_registry()
    return InProcessBackend(registry), build_spec(registry)


@pytest.mark.asyncio
async def test_inprocess_passes_backend_neutral_mandatory_conformance() -> None:
    report = await run_target(ConformanceTarget("in_process", _target))

    assert report.mandatory_passed is True
    assert set(report.cases) == {
        "negotiation",
        "result_schema",
        "resource_reporting",
        "result_binding",
        "wire_round_trip",
        "duplicate_submission",
        "health_identity",
    }
    assert report.unsupported_controls == (
        "cpu_budget_enforcement",
        "memory_budget_enforcement",
        "progress",
    )


class _CapabilityClaimBackend:
    """Delegating backend used to prove unsupported controls cannot be claimed."""

    def __init__(self, inner: InProcessBackend) -> None:
        self._inner = inner
        self.backend_id = inner.backend_id
        self.backend_version = inner.backend_version

    def capabilities(self) -> BackendCapabilities:
        original = self._inner.capabilities()
        return replace(original, supports_cancel=False)

    def negotiate(self, spec):
        return self._inner.negotiate(spec)

    async def submit(self, spec):
        return await self._inner.submit(spec)

    async def cancel(self, request: CancelRequest) -> CancellationResult:
        return await self._inner.cancel(request)

    async def health(self) -> BackendHealth:
        return await self._inner.health()


@pytest.mark.asyncio
async def test_unsupported_capability_is_reported_and_not_claimable() -> None:
    registry = build_registry()
    backend = _CapabilityClaimBackend(InProcessBackend(registry))
    report = await run_backend_conformance(backend, build_spec(registry))

    assert report.unsupported_controls == (
        "cancel",
        "cpu_budget_enforcement",
        "memory_budget_enforcement",
        "progress",
    )
    with pytest.raises(UnsupportedControlClaimError, match="cancel"):
        report.claim_control("cancel")
    report.claim_control("deadline")
    report.claim_control("fencing")
    for control in ("progress", "cpu_budget_enforcement", "memory_budget_enforcement"):
        with pytest.raises(UnsupportedControlClaimError, match=control):
            report.claim_control(control)


@pytest.mark.asyncio
async def test_concurrent_duplicate_submission_returns_one_result_identity() -> None:
    registry = build_registry()
    backend = InProcessBackend(registry)
    spec = build_spec(registry, work_id="work-concurrent-duplicate")

    results = await asyncio.gather(backend.submit(spec), backend.submit(spec))

    assert results[0].result_digest == results[1].result_digest
    assert results[0].spec_digest == spec.spec_digest


@pytest.mark.asyncio
async def test_cpu_and_memory_capacity_rejection_is_explicit_before_execution() -> None:
    registry = build_registry()
    spec = build_spec(registry, work_id="work-capacity-rejection")

    cpu_backend = InProcessBackend(
        registry,
        max_resource_budget=replace(
            spec.resource_budget,
            max_cpu_seconds=1,
        ),
    )
    cpu_result = await cpu_backend.submit(spec)
    assert cpu_result.status == WorkResultStatus.REJECTED.value
    assert cpu_result.error_code == "cpu_budget_unsupported"

    memory_backend = InProcessBackend(
        registry,
        max_resource_budget=ExecutionResourceBudget(
            max_cpu_seconds=2,
            max_wall_seconds=5,
            max_memory_bytes=512 * 1024,
            max_output_bytes=1024,
            max_temp_bytes=1024,
            max_processes=0,
            max_findings=10,
            max_diagnostics=10,
        ),
    )
    memory_result = await memory_backend.submit(spec)
    assert memory_result.status == WorkResultStatus.REJECTED.value
    assert memory_result.error_code == "memory_budget_unsupported"


@pytest.mark.asyncio
async def test_malformed_handler_output_has_deterministic_failure_result() -> None:
    registry = build_registry(FaultAnalyzer)
    backend = InProcessBackend(registry)
    spec = build_spec(registry, work_id="work-fault-output")
    result = await backend.submit(spec)

    assert result.status == WorkResultStatus.FAILED.value
    assert result.error_code == "handler_output_invalid"
    assert result.findings == ()
    assert result.result_digest == (await backend.submit(spec)).result_digest


@pytest.mark.asyncio
async def test_deadline_and_cancellation_faults_are_explicit() -> None:
    slow_registry = build_registry(SlowAnalyzer)
    slow_backend = InProcessBackend(slow_registry)
    timed_out = await slow_backend.submit(build_spec(slow_registry, work_id="work-fault-timeout", seconds=0.03))
    assert timed_out.status == WorkResultStatus.TIMED_OUT.value
    assert timed_out.error_code == "deadline_exceeded"

    cancel_registry = build_registry(SlowAnalyzer)
    cancel_backend = InProcessBackend(cancel_registry)
    cancel_spec = build_spec(cancel_registry, work_id="work-fault-cancel")
    submitted = asyncio.create_task(cancel_backend.submit(cancel_spec))
    await asyncio.sleep(0.01)
    acknowledgement = await cancel_backend.cancel(
        CancelRequest(
            work_id=cancel_spec.work_id,
            spec_digest=cancel_spec.spec_digest,
            fencing_token=cancel_spec.fencing_token,
            reason="operator_requested",
            idempotency_key="cancel:fault",
        )
    )
    cancelled = await submitted
    assert acknowledgement.status == "accepted"
    assert cancelled.status == WorkResultStatus.CANCELLED.value

    # A lost first acknowledgement is safe to reconcile: the terminal replay
    # is fenced and reports the already-terminal outcome explicitly.
    replay_acknowledgement = await cancel_backend.cancel(
        CancelRequest(
            work_id=cancel_spec.work_id,
            spec_digest=cancel_spec.spec_digest,
            fencing_token=cancel_spec.fencing_token,
            reason="operator_requested",
            idempotency_key="cancel:fault",
        )
    )
    assert replay_acknowledgement.status == "already_terminal"


@pytest.mark.asyncio
async def test_stale_fencing_result_is_rejected_by_the_shared_contract() -> None:
    registry = build_registry()
    backend = InProcessBackend(registry)
    spec = build_spec(registry, work_id="work-stale-fence")
    result = await backend.submit(spec)

    stale = replace(result, fencing_token="fence:stale")
    validation = stale.validate_against(spec, expected_backend_id=backend.backend_id)

    assert validation.accepted is False
    assert validation.code == "fencing_token_mismatch"


@pytest.mark.asyncio
async def test_registry_identity_fault_is_rejected_before_handler_execution() -> None:
    registry = build_registry()
    backend = InProcessBackend(registry)
    spec = build_spec(registry, work_id="work-fault-registry")
    changed = replace(spec, registry_digest="f" * 64)

    result = await backend.submit(changed)

    assert result.status == WorkResultStatus.REJECTED.value
    assert result.error_code == "registry_digest_mismatch"


def test_conformance_harness_is_backend_neutral() -> None:
    import ast
    from pathlib import Path

    source = Path(__file__).with_name("conformance.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert not any(name.startswith("atlas.execution.inprocess") for name in imported)
