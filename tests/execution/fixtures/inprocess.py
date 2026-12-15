"""Inert deterministic plugin fixtures shared by conformance and fault tests."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from atlas.execution import ExecutionResourceBudget, WorkInputRef, WorkSpec
from atlas.plugins.contracts import PluginDescriptor, PluginProvenance, PluginResourceLimits
from atlas.plugins.discovery import PluginCandidate
from atlas.plugins.policy import PluginTrustPolicy
from atlas.plugins.registry import PluginRegistry


BUILD_DIGEST = "a" * 64


def descriptor(plugin_id: str = "bundled.conformance") -> PluginDescriptor:
    return PluginDescriptor(
        plugin_id=plugin_id,
        plugin_version="1.0.0",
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
            publisher="atlas-tests",
            source_ref=f"builtin://{plugin_id}",
            build_digest=BUILD_DIGEST,
        ),
        supported_backends=("in_process",),
        deterministic=True,
        cacheable=True,
    )


def policy(plugin_id: str = "bundled.conformance", *, supports_cancel: bool = True) -> PluginTrustPolicy:
    # supports_cancel is retained as a fixture argument for capability tests;
    # the plugin policy itself remains an execution admission policy.
    del supports_cancel
    return PluginTrustPolicy(
        approved_plugin_ids={plugin_id},
        bundled_plugin_ids={plugin_id},
        trusted_build_digests={BUILD_DIGEST},
        available_backends={"in_process"},
    )


class DeterministicAnalyzer:
    descriptor = descriptor()

    async def analyze(self, context):
        return ()


class FaultAnalyzer:
    descriptor = descriptor("bundled.fault")

    async def analyze(self, context):
        return object()


class SlowAnalyzer:
    descriptor = descriptor("bundled.slow")

    async def analyze(self, context):
        await asyncio.sleep(0.2)
        return ()


def build_registry(factory: object = DeterministicAnalyzer, *, plugin_descriptor: PluginDescriptor | None = None) -> PluginRegistry:
    selected = plugin_descriptor or getattr(factory, "descriptor")
    return PluginRegistry.build(
        (PluginCandidate.builtin(selected, factory),),
        trust_policy=policy(selected.plugin_id),
    )


def build_spec(
    registry: PluginRegistry,
    *,
    attempt_id: str = "attempt-conformance",
    work_id: str = "work-conformance",
    seconds: float = 5,
) -> WorkSpec:
    selected = registry.snapshot.plugins[0].descriptor
    assert selected is not None
    trust_policy = registry.trust_policy
    assert trust_policy is not None
    # Operational fixtures must be relative to the current clock.  A fixed
    # historical deadline would make an otherwise valid conformance case fail
    # once the wall clock passed the fixture's construction date.
    created = datetime.now(UTC)
    return WorkSpec(
        operation_id="analyze",
        operation_version="1.0",
        handler_id=selected.plugin_id,
        handler_version=selected.plugin_version,
        input_refs=(
            WorkInputRef(
                reference_id="input:conformance",
                identity_kind="content",
                identity_digest="b" * 64,
                size_bytes=4,
                content_type="text/plain",
            ),
        ),
        config_digest="c" * 64,
        policy_digest=trust_policy.policy_digest,
        registry_digest=registry.snapshot.registry_digest,
        resource_budget=ExecutionResourceBudget(
            max_cpu_seconds=2,
            max_wall_seconds=max(seconds, 1),
            max_memory_bytes=1024 * 1024,
            max_output_bytes=1024,
            max_temp_bytes=1024,
            max_processes=0,
            max_findings=10,
            max_diagnostics=10,
        ),
        deadline=created + timedelta(seconds=seconds),
        idempotency_key=f"idempotency:{work_id}",
        attempt_id=attempt_id,
        work_id=work_id,
        fencing_token=f"fence:{attempt_id}",
        created_at=created,
        registry_version=registry.snapshot.schema_version,
        policy_version=trust_policy.policy_version,
    )


__all__ = [
    "BUILD_DIGEST",
    "DeterministicAnalyzer",
    "FaultAnalyzer",
    "SlowAnalyzer",
    "build_registry",
    "build_spec",
    "descriptor",
    "policy",
]
