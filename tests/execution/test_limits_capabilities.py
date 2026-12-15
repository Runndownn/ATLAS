"""T22.1.3 resource-control and mediated-capability tests."""

from __future__ import annotations

import hashlib
import os
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from atlas.execution import (
    CapabilityPolicy,
    CapabilityPolicyError,
    ExecutionResourceBudget,
    ProcessEnforcementPolicy,
    ProcessLaunchSpec,
    ProcessSupervisor,
    ProcessSupervisorError,
    ResourceUsageSnapshot,
    SecretReference,
    ToolSpec,
    build_process_limit_plan,
)
from atlas.plugins.contracts import PluginCapability
from atlas.plugins.policy import PluginTrustPolicy

from .test_subprocess import _descriptor, _registry, _spec


NOW = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)


def _budget() -> ExecutionResourceBudget:
    return ExecutionResourceBudget(
        max_cpu_seconds=2,
        max_wall_seconds=10,
        max_memory_bytes=1024 * 1024,
        max_output_bytes=4096,
        max_temp_bytes=1024,
        max_processes=1,
        max_findings=10,
        max_diagnostics=10,
    )


def _decision(capability: str):
    descriptor = replace(_descriptor(), capabilities=frozenset({capability}))
    policy = PluginTrustPolicy(
        approved_plugin_ids={descriptor.plugin_id},
        trusted_build_digests={descriptor.provenance.build_digest},
        allowed_capabilities={capability},
        available_backends={"isolated_process"},
    )
    decision = policy.evaluate(descriptor)
    assert decision.state == "enabled"
    return descriptor, decision


def test_limit_plan_accounts_for_every_control_and_projects_usage() -> None:
    plan = build_process_limit_plan(_budget(), tree_termination_enforced=True)

    assert plan.admitted is True
    assert plan.control("wall_seconds").status == "enforced"
    assert plan.control("output_bytes").status == "enforced"
    assert plan.control("process_tree").status == "enforced"
    expected_observation = "monitored" if os.name == "posix" else "unavailable"
    assert plan.control("cpu_seconds").status == expected_observation
    assert plan.control("memory_bytes").status == expected_observation
    assert plan.control("threads").status == "not_requested"
    assert plan.control("opened_files").status == "not_requested"
    assert len(plan.controls) == 13

    usage = ResourceUsageSnapshot(
        wall_seconds=1.5,
        cpu_seconds=0.25,
        memory_bytes=128,
        output_bytes=64,
        temp_bytes=32,
        processes=2,
        threads=3,
        file_descriptors=7,
        opened_files=4,
    )
    assert usage.to_budget_amounts() == {
        "wall_seconds": 1.5,
        "cpu_seconds": 0.25,
        "memory_bytes": 128.0,
        "bytes_written": 64.0,
        "temp_bytes": 32.0,
        "files": 4.0,
        "processes": 2.0,
    }


def test_required_unavailable_network_control_blocks_untrusted_and_allows_explicit_reduction() -> None:
    policy = ProcessEnforcementPolicy()
    blocked = policy.plan(
        _budget(),
        declared_capabilities={PluginCapability.NETWORK.value},
        trust_tier="untrusted",
        tree_termination_enforced=True,
    )
    assert blocked.admitted is False
    assert "network_isolation" in blocked.unavailable_required
    assert blocked.reduced_assurance is False

    reduced_policy = ProcessEnforcementPolicy(allow_reduced_assurance=True)
    reduced = reduced_policy.plan(
        _budget(),
        declared_capabilities={PluginCapability.NETWORK.value},
        trust_tier="approved_isolated",
        tree_termination_enforced=True,
    )
    assert reduced.admitted is True
    assert reduced.reduced_assurance is True
    assert reduced.control("network_isolation").status == "unavailable"


@pytest.mark.skipif(os.name != "posix", reason="the process supervisor requires POSIX process-group controls")
def test_supervisor_admission_applies_the_reduced_assurance_policy() -> None:
    registry, _ = _registry()
    spec = _spec(registry)
    descriptor = replace(_descriptor(), capabilities=frozenset({PluginCapability.NETWORK.value}))
    launch = ProcessLaunchSpec(
        plugin_id=descriptor.plugin_id,
        plugin_version=descriptor.plugin_version,
        command=(sys.executable,),
        descriptor_digest=descriptor.descriptor_digest,
        build_digest=descriptor.provenance.build_digest,
    )

    strict = ProcessSupervisor({descriptor.plugin_id: launch}, source_environment={})
    with pytest.raises(ProcessSupervisorError, match="control_unavailable"):
        strict.prepare_with_policy(spec, descriptor, trust_tier="approved_isolated")

    reduced = ProcessSupervisor(
        {descriptor.plugin_id: launch},
        source_environment={},
        enforcement_policy=ProcessEnforcementPolicy(allow_reduced_assurance=True),
    )
    reduced.prepare_with_policy(spec, descriptor, trust_tier="approved_isolated")


def test_network_policy_is_default_deny_and_normalizes_explicit_origins() -> None:
    descriptor, decision = _decision(PluginCapability.NETWORK.value)
    capability_policy = CapabilityPolicy(allowed_network_endpoints=frozenset({"https://api.example"}))

    grant = capability_policy.resolve(
        descriptor,
        decision,
        network_endpoints=("https://API.example/",),
    )
    assert grant.network_endpoints == ("https://api.example",)

    with pytest.raises(CapabilityPolicyError, match="network_endpoint_denied"):
        capability_policy.resolve(descriptor, decision, network_endpoints=("https://other.example",))

    with pytest.raises(CapabilityPolicyError, match="network_not_granted"):
        capability_policy.resolve(
            replace(descriptor, capabilities=frozenset()),
            replace(decision, requested_capabilities=frozenset(), effective_capabilities=frozenset(), denied_capabilities=frozenset()),
            network_endpoints=("https://api.example",),
        )


def test_tool_identity_and_arguments_are_host_owned_and_shell_text_is_not_accepted(tmp_path: Path) -> None:
    executable = tmp_path / "approved-tool"
    executable.write_bytes(b"#!/bin/sh\nexit 0\n")
    executable.chmod(0o700)
    digest = hashlib.sha256(executable.read_bytes()).hexdigest()
    tool = ToolSpec(
        tool_id="safe.tool",
        executable=str(executable),
        executable_digest=digest,
        allowed_argument_prefixes=(("--safe",),),
    )
    descriptor, decision = _decision(PluginCapability.TOOL.value)
    capability_policy = CapabilityPolicy(tools={tool.tool_id: tool})

    grant = capability_policy.resolve(
        descriptor,
        decision,
        tool_requests={tool.tool_id: ("--safe", "$(touch SHOULD_NOT_EXIST)")},
    )
    assert grant.tool_grants[0].tool_id == "safe.tool"
    assert grant.tool_grants[0].executable_digest == digest
    assert not (tmp_path / "SHOULD_NOT_EXIST").exists()

    with pytest.raises(CapabilityPolicyError, match="tool_arguments_denied"):
        capability_policy.resolve(descriptor, decision, tool_requests={tool.tool_id: ("--unsafe",)})
    with pytest.raises(CapabilityPolicyError, match="tool_argument_invalid"):
        capability_policy.resolve(descriptor, decision, tool_requests={tool.tool_id: "--safe"})

    executable.write_bytes(b"#!/bin/sh\nexit 42\n")
    executable.chmod(0o700)
    with pytest.raises(CapabilityPolicyError, match="tool_digest_mismatch"):
        capability_policy.resolve(descriptor, decision, tool_requests={tool.tool_id: ("--safe",)})


def test_secret_references_are_short_lived_and_never_values() -> None:
    descriptor, decision = _decision(PluginCapability.SECRET_REFERENCE.value)
    capability_policy = CapabilityPolicy(allow_secret_references=True)
    reference = SecretReference("secret:one", NOW + timedelta(seconds=30), max_reads=1)

    grant = capability_policy.resolve(descriptor, decision, secret_refs=(reference,), now=NOW)
    assert grant.secret_refs[0].reference_id == "secret:one"
    assert "value" not in grant.secret_refs[0].to_dict()

    with pytest.raises(CapabilityPolicyError, match="secret_reference_expired"):
        capability_policy.resolve(descriptor, decision, secret_refs=(reference,), now=NOW + timedelta(seconds=31))

    with pytest.raises(CapabilityPolicyError, match="secret_reference_denied"):
        CapabilityPolicy().resolve(descriptor, decision, secret_refs=(reference,), now=NOW)


def test_capability_decision_rejects_a_forged_undeclared_effective_capability() -> None:
    descriptor, decision = _decision(PluginCapability.NETWORK.value)
    forged = replace(
        decision,
        effective_capabilities=frozenset({PluginCapability.NETWORK.value, PluginCapability.TOOL.value}),
        denied_capabilities=frozenset(),
    )
    with pytest.raises(CapabilityPolicyError, match="decision_capability_mismatch"):
        CapabilityPolicy().resolve(descriptor, forged)
