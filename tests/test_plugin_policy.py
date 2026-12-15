"""T14.1.3 trust-tier, capability, and policy-drift tests."""

from __future__ import annotations

from dataclasses import replace

import pytest

from atlas.config.phases import PhaseConfigSet
from atlas.plugins.contracts import (
    PluginCapability,
    PluginDescriptor,
    PluginProvenance,
    PluginResourceLimits,
)
from atlas.plugins.discovery import PluginCandidate
from atlas.plugins.policy import (
    CapabilityDeniedError,
    PluginTrustPolicy,
    PolicyState,
    TrustTier,
)
from atlas.plugins.registry import PluginLookupError, PluginRegistry, PluginState, RegistrySnapshot
from atlas.core.event_bus import InMemoryEventBus
from atlas.core.job_store import JobRecord, JobStore
from atlas.core.orchestrator import PipelineConfig, PipelineOrchestrator, PipelinePhase


BUILD_DIGEST = "d" * 64


def _descriptor(
    plugin_id: str,
    *,
    capabilities: frozenset[str] = frozenset(),
    backends: tuple[str, ...] = ("in_process", "isolated_process"),
) -> PluginDescriptor:
    process_budget = 1 if {
        PluginCapability.SUBPROCESS.value,
        PluginCapability.TOOL.value,
    } & capabilities else 0
    return PluginDescriptor(
        plugin_id=plugin_id,
        plugin_version="1.0.0",
        api_min_version="1.0",
        api_max_version="1.1",
        input_content_types=("application/octet-stream",),
        input_artifact_types=("file",),
        output_schema_versions=("1.0",),
        resources=PluginResourceLimits(
            max_cpu_seconds=3,
            max_memory_bytes=8 * 1024 * 1024,
            max_temp_bytes=1024,
            max_processes=process_budget,
            timeout_seconds=10,
        ),
        provenance=PluginProvenance(
            publisher="atlas-test",
            source_ref=f"builtin://{plugin_id}",
            build_digest=BUILD_DIGEST,
        ),
        supported_backends=backends,
        capabilities=capabilities,
        deterministic=True,
        cacheable=True,
    )


def _policy(
    plugin_id: str,
    *,
    capabilities: frozenset[str] = frozenset(),
    bundled: bool = True,
    backends: frozenset[str] = frozenset({"in_process", "isolated_process"}),
) -> PluginTrustPolicy:
    return PluginTrustPolicy(
        approved_plugin_ids={plugin_id},
        bundled_plugin_ids={plugin_id} if bundled else set(),
        trusted_build_digests={BUILD_DIGEST},
        allowed_capabilities=capabilities,
        available_backends=backends,
    )


def _candidate(descriptor: PluginDescriptor) -> PluginCandidate:
    descriptor_value = descriptor

    class _Plugin:
        descriptor = descriptor_value

        async def analyze(self, context):
            return ()

    return PluginCandidate.builtin(descriptor, _Plugin)


def test_trusted_bundled_plugin_is_in_process_with_exact_capabilities() -> None:
    descriptor = _descriptor("trusted.plugin")
    decision = _policy("trusted.plugin").evaluate(descriptor)

    assert decision.state == PolicyState.ENABLED.value
    assert decision.trust_tier == TrustTier.BUNDLED_TRUSTED.value
    assert decision.required_backend == "in_process"
    assert decision.effective_capabilities == frozenset()
    assert decision.denied_capabilities == frozenset()


def test_high_risk_capability_requires_isolation_even_for_bundled_plugin() -> None:
    capabilities = frozenset({PluginCapability.NETWORK.value})
    descriptor = _descriptor("network.plugin", capabilities=capabilities)
    decision = _policy("network.plugin", capabilities=capabilities).evaluate(descriptor)

    assert decision.state == PolicyState.ENABLED.value
    assert decision.required_backend == "isolated_process"
    assert decision.effective_capabilities == capabilities


def test_unapproved_plugin_is_blocked_and_cannot_become_in_process() -> None:
    descriptor = _descriptor("unknown.plugin")
    decision = PluginTrustPolicy().evaluate(descriptor)

    assert decision.state == PolicyState.BLOCKED.value
    assert decision.trust_tier == TrustTier.DENIED.value
    assert "provenance_not_approved" in decision.denied_reasons
    assert decision.effective_capabilities == frozenset()


def test_approved_external_plugin_is_isolated_and_registry_checks_deployed_backend() -> None:
    descriptor = _descriptor("external.plugin", backends=("isolated_process",))
    policy = _policy("external.plugin", bundled=False)
    decision = policy.evaluate(descriptor)
    assert decision.state == PolicyState.ENABLED.value
    assert decision.trust_tier == TrustTier.APPROVED_ISOLATED.value
    assert decision.required_backend == "isolated_process"

    factory_called = False

    def isolated_factory():
        nonlocal factory_called
        factory_called = True
        raise AssertionError("isolated plugins must not be instantiated in the registry process")

    available = PluginRegistry.build(
        (PluginCandidate.builtin(descriptor, isolated_factory),),
        available_backends=("isolated_process",),
        trust_policy=policy,
    )
    assert available.state("external.plugin").state == PluginState.AVAILABLE.value
    assert available.snapshot.policy_digest == policy.policy_digest
    assert factory_called is False
    with pytest.raises(PluginLookupError, match="requires backend isolated_process"):
        available.get("external.plugin")

    unavailable = PluginRegistry.build(
        (_candidate(descriptor),),
        available_backends=("in_process",),
        trust_policy=policy,
    )
    state = unavailable.state("external.plugin")
    assert state.state == PluginState.UNAVAILABLE.value
    assert state.diagnostic_code == "backend_unavailable"


def test_policy_and_policy_version_changes_produce_new_decision_identity() -> None:
    descriptor = _descriptor("versioned.plugin")
    first_policy = _policy("versioned.plugin")
    second_policy = replace(first_policy, policy_version="1.1")

    first = first_policy.evaluate(descriptor)
    second = second_policy.evaluate(descriptor)
    assert first.policy_digest != second.policy_digest
    assert first.policy_version != second.policy_version

    changed_provenance = replace(
        descriptor.provenance,
        build_digest="e" * 64,
    )
    changed_descriptor = replace(descriptor, provenance=changed_provenance)
    changed = first_policy.evaluate(changed_descriptor)
    assert changed.state == PolicyState.BLOCKED.value
    assert "provenance_not_approved" in changed.denied_reasons


def test_denied_capability_attempt_is_observable_before_exception() -> None:
    decision = _policy("gate.plugin").evaluate(_descriptor("gate.plugin"))
    observed = []
    gate = decision.capability_gate(observed.append)

    with pytest.raises(CapabilityDeniedError, match="network"):
        gate.require(PluginCapability.NETWORK, operation="open_socket")

    assert len(gate.events) == 1
    assert gate.events[0].allowed is False
    assert gate.events[0].reason == "capability_not_granted"
    assert observed == list(gate.events)


def test_allowed_capability_is_still_limited_to_the_declared_set() -> None:
    capability = frozenset({PluginCapability.DERIVED_CONTENT_WRITE.value})
    decision = _policy("writer.plugin", capabilities=capability).evaluate(
        _descriptor("writer.plugin", capabilities=capability)
    )
    gate = decision.capability_gate()
    gate.require(PluginCapability.DERIVED_CONTENT_WRITE, operation="write_derived")
    assert gate.events[0].allowed is True


@pytest.mark.parametrize(
    "capability",
    [
        PluginCapability.FILESYSTEM_WRITE,
        PluginCapability.NETWORK,
        PluginCapability.SUBPROCESS,
        PluginCapability.TOOL,
    ],
)
def test_undeclared_high_authority_capabilities_are_denied(capability: PluginCapability) -> None:
    decision = _policy("authority.plugin").evaluate(_descriptor("authority.plugin"))
    gate = decision.capability_gate()

    with pytest.raises(CapabilityDeniedError):
        gate.require(capability)

    assert gate.events[-1].capability == capability.value
    assert gate.events[-1].allowed is False


def test_model_inference_is_isolated_and_has_no_lifecycle_authority() -> None:
    capability = frozenset({PluginCapability.MODEL_INFERENCE.value})
    decision = _policy("model.plugin", capabilities=capability).evaluate(
        _descriptor("model.plugin", capabilities=capability)
    )

    assert decision.required_backend == "isolated_process"
    assert not hasattr(decision, "approve")
    assert not hasattr(decision, "publish")
    assert not hasattr(decision, "transition_job")


def test_policy_decisions_and_blocked_registry_states_round_trip() -> None:
    descriptor = _descriptor("blocked.plugin")
    registry = PluginRegistry.build(
        (_candidate(descriptor),),
        trust_policy=PluginTrustPolicy(),
    )
    assert registry.state("blocked.plugin").state == PluginState.BLOCKED.value
    restored = RegistrySnapshot.from_dict(registry.snapshot.to_dict())
    assert restored == registry.snapshot
    assert restored.plugins[0].policy_decision is not None


def test_policy_binding_changes_phase_run_identity_for_queued_work() -> None:
    orchestrator = PipelineOrchestrator(JobStore(":memory:"), InMemoryEventBus())
    config = PipelineConfig(
        pipeline_id="policy-bound-job",
        name="policy-bound-job",
        phases=[PipelinePhase.RECONNAISSANCE],
        source_path="/tmp/input",
    )
    first_policy = _policy("identity.plugin")
    second_policy = replace(first_policy, policy_version="1.1")
    first_job = JobRecord.create(
        "/tmp/input",
        metadata={
            "plugin_registry_digest": "a" * 64,
            "plugin_policy_version": first_policy.policy_version,
            "plugin_policy_digest": first_policy.policy_digest,
        },
    )
    second_job = JobRecord.create(
        "/tmp/input",
        metadata={
            "plugin_registry_digest": "a" * 64,
            "plugin_policy_version": second_policy.policy_version,
            "plugin_policy_digest": second_policy.policy_digest,
        },
    )

    first_run = orchestrator._phase_run_record(
        first_job,
        config=config,
        phase=PipelinePhase.RECONNAISSANCE,
        ordinal=0,
        state="pending",
        policy={"mode": "enabled"},
    )
    second_run = orchestrator._phase_run_record(
        second_job,
        config=config,
        phase=PipelinePhase.RECONNAISSANCE,
        ordinal=0,
        state="pending",
        policy={"mode": "enabled"},
    )
    assert first_run.config_digest != second_run.config_digest
    assert first_run.policy_digest != second_run.policy_digest


@pytest.mark.asyncio
async def test_resume_rejects_a_job_created_under_a_different_registry_policy() -> None:
    policy = PluginTrustPolicy()
    registry = PluginRegistry.build((), trust_policy=policy)
    orchestrator = PipelineOrchestrator(
        JobStore(":memory:"),
        InMemoryEventBus(),
        registry_snapshot=registry.snapshot,
    )
    job = JobRecord.create(
        "/tmp/input",
        metadata={
            "pipeline_phases": [PipelinePhase.RECONNAISSANCE.value],
            "pipeline_name": "drifted-job",
            "plugin_registry_digest": "a" * 64,
            "plugin_policy_version": policy.policy_version,
            "plugin_policy_digest": "b" * 64,
        },
    )
    job.phase = PipelinePhase.RECONNAISSANCE.value
    orchestrator._jobs[job.job_id] = job

    assert await orchestrator.resume_pipeline(job.job_id) is False


@pytest.mark.asyncio
async def test_admission_rejects_phase_config_for_a_different_policy_version() -> None:
    policy = PluginTrustPolicy(policy_version="1.1")
    registry = PluginRegistry.build((), trust_policy=policy)
    orchestrator = PipelineOrchestrator(
        JobStore(":memory:"),
        InMemoryEventBus(),
        registry_snapshot=registry.snapshot,
    )
    config = PipelineConfig(
        pipeline_id="mismatched-policy-job",
        name="mismatched-policy-job",
        phases=[PipelinePhase.RECONNAISSANCE],
        source_path="/tmp/input",
        phase_configs=PhaseConfigSet.from_dict({
            "deep_understanding": {"plugin_policy_version": "1.0"},
        }),
    )

    with pytest.raises(ValueError, match="plugin_policy_version"):
        # Admission fails before any durable job is created.
        await orchestrator.start_pipeline(config)
