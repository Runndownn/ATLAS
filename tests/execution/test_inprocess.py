"""Trusted in-process backend integration and fault-boundary tests."""

from __future__ import annotations

import ast
import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from atlas.execution import (
    CancelRequest,
    ExecutionResourceBudget,
    InProcessAdmissionError,
    InProcessBackend,
    WorkInputRef,
    WorkResultStatus,
    WorkSpec,
)
from atlas.core.runtime import AtlasRuntime
from atlas.plugins.contracts import (
    AnalysisContext,
    AnalysisFinding,
    AnalysisInputRef,
    PluginDescriptor,
    PluginProvenance,
    PluginResourceLimits,
)
from atlas.plugins.discovery import PluginCandidate
from atlas.plugins.policy import PluginTrustPolicy
from atlas.plugins.registry import PluginRegistry
from atlas.recovery.semantics import OperationSemanticsRegistry


BUILD_DIGEST = "a" * 64


def _descriptor(plugin_id: str = "bundled.analyzer") -> PluginDescriptor:
    return PluginDescriptor(
        plugin_id=plugin_id,
        plugin_version="1.2.0",
        api_min_version="1.0",
        api_max_version="1.1",
        input_content_types=("text/plain",),
        input_artifact_types=("content",),
        output_schema_versions=("1.0",),
        resources=PluginResourceLimits(
            max_cpu_seconds=5,
            max_memory_bytes=8 * 1024 * 1024,
            max_temp_bytes=1024,
            max_processes=0,
            timeout_seconds=10,
        ),
        provenance=PluginProvenance(
            publisher="atlas",
            source_ref=f"builtin://{plugin_id}",
            build_digest=BUILD_DIGEST,
        ),
        supported_backends=("in_process",),
        deterministic=True,
        cacheable=True,
    )


def _policy(plugin_id: str = "bundled.analyzer") -> PluginTrustPolicy:
    return PluginTrustPolicy(
        approved_plugin_ids={plugin_id},
        bundled_plugin_ids={plugin_id},
        trusted_build_digests={BUILD_DIGEST},
        available_backends={"in_process", "isolated_process"},
    )


def _registry(factory, *, descriptor: PluginDescriptor | None = None, policy: PluginTrustPolicy | None = None) -> PluginRegistry:
    descriptor = descriptor or _descriptor()
    return PluginRegistry.build(
        (PluginCandidate.builtin(descriptor, factory),),
        trust_policy=policy or _policy(descriptor.plugin_id),
    )


def _spec(registry: PluginRegistry, *, seconds: float = 5, **overrides: object) -> WorkSpec:
    policy = registry.trust_policy
    assert policy is not None
    created = datetime.now(UTC)
    values: dict[str, object] = {
        "operation_id": "analyze",
        "operation_version": "1.0",
        "handler_id": "bundled.analyzer",
        "handler_version": "1.2.0",
        "input_refs": (
            WorkInputRef(
                reference_id="occurrence-1",
                identity_kind="content",
                identity_digest="b" * 64,
                size_bytes=4,
                content_type="text/plain",
            ),
        ),
        "config_digest": "c" * 64,
        "policy_digest": policy.policy_digest,
        "registry_digest": registry.snapshot.registry_digest,
        "resource_budget": ExecutionResourceBudget(
            max_cpu_seconds=2,
            max_wall_seconds=max(seconds, 1),
            max_memory_bytes=1024 * 1024,
            max_output_bytes=1024 * 1024,
            max_temp_bytes=1024,
            max_processes=0,
            max_findings=10,
            max_diagnostics=10,
        ),
        "deadline": created + timedelta(seconds=seconds),
        "idempotency_key": "attempt-1-analyze",
        "attempt_id": "attempt-1",
        "work_id": "work-1",
        "fencing_token": "fence-1",
        "created_at": created,
        "registry_version": registry.snapshot.schema_version,
        "policy_version": policy.policy_version,
    }
    values.update(overrides)
    return WorkSpec(**values)


def test_builtin_operation_rejects_plugin_semantics_overclaim() -> None:
    semantics = OperationSemanticsRegistry.builtins().require("content:cas_write")
    overclaim = replace(
        _descriptor(),
        operation_semantics_id=semantics.semantics_id,
        operation_semantics_version=semantics.semantics_version,
        operation_semantics_digest=semantics.semantics_digest,
    )

    class OverclaimAnalyzer:
        descriptor = overclaim

        async def analyze(self, context):
            return ()

    registry = _registry(OverclaimAnalyzer, descriptor=overclaim)
    backend = InProcessBackend(registry)
    current = OperationSemanticsRegistry.builtins().require("work:analyze")
    spec = _spec(
        registry,
        operation_id="work:analyze",
        operation_semantics_id=current.semantics_id,
        operation_semantics_version=current.semantics_version,
        operation_semantics_digest=current.semantics_digest,
    )
    admission = backend._admit(spec)
    assert admission[0] is None
    assert admission[1] == "plugin_semantics_overclaim"


def _finding(context: AnalysisContext) -> AnalysisFinding:
    return AnalysisFinding(
        plugin_id=context.plugin_id,
        plugin_version=context.plugin_version,
        output_schema_version="1.0",
        category="bundled.observation",
        observation="same normalized finding",
        source_ref=context.input.source_ref,
        observed_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


@pytest.mark.asyncio
async def test_bundled_analyzer_findings_are_returned_through_work_contract() -> None:
    descriptor = _descriptor()
    descriptor_value = descriptor

    class Analyzer:
        descriptor = descriptor_value

        async def analyze(self, context):
            return (_finding(context),)

    registry = _registry(Analyzer)
    backend = InProcessBackend(registry)
    spec = _spec(registry)

    result = await backend.submit(spec)

    assert result.status == WorkResultStatus.SUCCEEDED.value
    assert result.registry_version == registry.snapshot.schema_version
    assert result.policy_version == registry.trust_policy.policy_version
    assert result.validate_against(spec, expected_backend_id=backend.backend_id).accepted is True
    assert result.findings[0]["category"] == "bundled.observation"


@pytest.mark.asyncio
async def test_mediated_context_can_read_only_through_composition_callback() -> None:
    descriptor = _descriptor()
    descriptor_value = descriptor

    class Analyzer:
        descriptor = descriptor_value

        async def analyze(self, context):
            data = await context.read_input(max_bytes=16)
            return (_finding(context), {"observation": f"read-{len(data)}"})

    async def read_input(max_bytes: int) -> bytes:
        assert max_bytes == 16
        return b"mediated"

    def context_factory(spec: WorkSpec, descriptor: PluginDescriptor) -> AnalysisContext:
        return AnalysisContext(
            input=AnalysisInputRef(
                source_ref=spec.input_refs[0].reference_id,
                relative_path="opaque-input",
                artifact_type="content",
                size_bytes=spec.input_refs[0].size_bytes,
            ),
            execution_id=spec.work_id,
            plugin_id=descriptor.plugin_id,
            plugin_version=descriptor.plugin_version,
            _read_input=read_input,
        )

    registry = _registry(Analyzer)
    result = await InProcessBackend(registry, context_factory=context_factory).submit(_spec(registry))

    assert result.status == WorkResultStatus.SUCCEEDED.value
    assert len(result.findings) == 2
    assert result.findings[1]["observation"].startswith("read-")


@pytest.mark.asyncio
async def test_untrusted_or_isolated_plugins_are_rejected_before_execution() -> None:
    descriptor = _descriptor("external.analyzer")
    isolated_policy = PluginTrustPolicy(
        approved_plugin_ids={descriptor.plugin_id},
        trusted_build_digests={BUILD_DIGEST},
        available_backends={"isolated_process"},
    )
    called = False

    def factory():
        nonlocal called
        called = True
        descriptor_value = descriptor

        class External:
            descriptor = descriptor_value

            async def analyze(self, context):
                return ()

        return External()

    registry = _registry(factory, descriptor=descriptor, policy=isolated_policy)
    backend = InProcessBackend(registry)
    result = await backend.submit(_spec(registry, handler_id=descriptor.plugin_id, handler_version=descriptor.plugin_version))

    assert result.status == WorkResultStatus.REJECTED.value
    assert result.error_code in {"handler_unavailable", "backend_policy_mismatch", "in_process_trust_required"}
    assert called is False


def test_in_process_requires_an_explicit_trust_policy() -> None:
    descriptor = _descriptor()
    descriptor_value = descriptor

    class Analyzer:
        descriptor = descriptor_value

        async def analyze(self, context):
            return ()

    registry = PluginRegistry.build((PluginCandidate.builtin(descriptor, Analyzer),))
    with pytest.raises(InProcessAdmissionError, match="explicit trust policy"):
        InProcessBackend(registry)


@pytest.mark.asyncio
async def test_deadline_returns_explicit_timeout_and_discards_late_output() -> None:
    descriptor = _descriptor()
    descriptor_value = descriptor

    class SlowAnalyzer:
        descriptor = descriptor_value

        async def analyze(self, context):
            await asyncio.sleep(0.2)
            return (_finding(context),)

    registry = _registry(SlowAnalyzer)
    spec = _spec(registry, seconds=0.03)
    result = await InProcessBackend(registry).submit(spec)

    assert result.status == WorkResultStatus.TIMED_OUT.value
    assert result.error_code == "deadline_exceeded"
    assert result.findings == ()
    assert result.validate_against(spec).accepted is True


@pytest.mark.asyncio
async def test_fenced_cancellation_is_explicit_and_idempotent() -> None:
    descriptor = _descriptor()
    descriptor_value = descriptor

    class SlowAnalyzer:
        descriptor = descriptor_value

        async def analyze(self, context):
            await asyncio.sleep(1)
            return (_finding(context),)

    registry = _registry(SlowAnalyzer)
    backend = InProcessBackend(registry)
    spec = _spec(registry, seconds=5)
    submitted = asyncio.create_task(backend.submit(spec))
    await asyncio.sleep(0.01)
    cancellation = await backend.cancel(CancelRequest(
        work_id=spec.work_id,
        spec_digest=spec.spec_digest,
        fencing_token=spec.fencing_token,
        reason="operator_requested",
        idempotency_key="cancel-1",
    ))
    result = await submitted

    assert cancellation.status == "accepted"
    assert result.status == WorkResultStatus.CANCELLED.value
    replay = await backend.submit(spec)
    assert replay.result_digest == result.result_digest


@pytest.mark.asyncio
async def test_handler_base_exception_is_bounded_and_redacted() -> None:
    descriptor = _descriptor()
    descriptor_value = descriptor

    class FatalAnalyzer:
        descriptor = descriptor_value

        async def analyze(self, context):
            raise KeyboardInterrupt("token=do-not-log")

    registry = _registry(FatalAnalyzer)
    result = await InProcessBackend(registry).submit(_spec(registry))

    assert result.status == WorkResultStatus.FAILED.value
    assert result.error_code == "handler_base_exception"
    assert "<REDACTED>" in (result.error_message or "")
    assert "do-not-log" not in (result.error_message or "")


@pytest.mark.asyncio
async def test_backend_health_exposes_frozen_bindings_without_lifecycle_state() -> None:
    descriptor = _descriptor()
    descriptor_value = descriptor

    class Analyzer:
        descriptor = descriptor_value

        async def analyze(self, context):
            return ()

    registry = _registry(Analyzer)
    backend = InProcessBackend(registry)
    health = await backend.health()

    assert health.status == "ready"
    assert health.details["registry_digest"] == registry.snapshot.registry_digest
    assert health.details["policy_digest"] == registry.trust_policy.policy_digest
    assert "StateStore" not in health.to_dict()


def test_in_process_backend_has_no_persistence_or_transition_imports() -> None:
    from atlas.execution import inprocess

    tree = ast.parse(Path(inprocess.__file__).read_text(encoding="utf-8"))
    imports = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    assert not any(module.startswith(("atlas.persistence", "atlas.core")) for module in imports)
    assert not names & {"StateStore", "JobStore", "LifecycleCoordinator", "TransitionCommand"}


def test_runtime_composes_the_backend_from_the_frozen_registry() -> None:
    runtime = AtlasRuntime()

    assert isinstance(runtime.execution_backend, InProcessBackend)
    assert runtime.execution_backend.capabilities().backend_id == "in_process"
