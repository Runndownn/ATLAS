"""T22.1.1 mediated opaque artifact and grant tests."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

import pytest

from atlas.execution import (
    ArtifactAccessBroker,
    ArtifactAccessError,
    CapabilityGrant,
    ExecutionResourceBudget,
    WorkInputRef,
    WorkSpec,
)
from atlas.plugins.contracts import (
    DerivedArtifactRef,
    PluginCapability,
    PluginDescriptor,
    PluginProvenance,
    PluginResourceLimits,
)


NOW = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)
DATA = b"mediated input"


def _spec() -> WorkSpec:
    return WorkSpec(
        operation_id="analyze",
        operation_version="1.0",
        handler_id="external.analyzer",
        handler_version="1.0.0",
        input_refs=(WorkInputRef("input:one", "content", hashlib.sha256(DATA).hexdigest(), len(DATA), "text/plain"),),
        config_digest="c" * 64,
        policy_digest="d" * 64,
        registry_digest="e" * 64,
        resource_budget=ExecutionResourceBudget(
            max_cpu_seconds=5,
            max_wall_seconds=30,
            max_memory_bytes=1024 * 1024,
            max_output_bytes=1024,
            max_temp_bytes=1024,
            max_processes=1,
            max_findings=10,
            max_diagnostics=10,
        ),
        deadline=NOW + timedelta(seconds=30),
        idempotency_key="idempotency:one",
        attempt_id="attempt:one",
        work_id="work:one",
        fencing_token="fence:one",
        created_at=NOW,
        policy_version="1.0",
    )


def _descriptor() -> PluginDescriptor:
    return PluginDescriptor(
        plugin_id="external.analyzer",
        plugin_version="1.0.0",
        api_min_version="1.0",
        api_max_version="1.0",
        input_content_types=("text/plain",),
        input_artifact_types=("content",),
        output_schema_versions=("1.0",),
        resources=PluginResourceLimits(5, 1024 * 1024, 1024, 1, 30),
        provenance=PluginProvenance("trusted-test", "test://analyzer", "a" * 64),
        supported_backends=("isolated_process",),
        capabilities={PluginCapability.FILESYSTEM_READ.value, PluginCapability.DERIVED_CONTENT_WRITE.value},
    )


@pytest.mark.asyncio
async def test_handles_are_opaque_read_only_and_digest_verified() -> None:
    async def reader(reference_id: str, limit: int) -> bytes:
        assert reference_id == "input:one"
        assert limit == len(DATA)
        return DATA

    async def writer(data: bytes, media_type: str, logical_name: str, workspace_id: str) -> DerivedArtifactRef:
        assert (data, media_type, logical_name, workspace_id) == (b"out", "text/plain", "reports/out.txt", "workspace:one")
        return DerivedArtifactRef("sha256:" + hashlib.sha256(data).hexdigest(), media_type, len(data), logical_name)

    broker = ArtifactAccessBroker(reader=reader, writer=writer, token_factory=iter(f"token-{i}" for i in range(3)).__next__)
    bundle = broker.issue(
        _spec(),
        _descriptor(),
        workspace_id="workspace:one",
        granted_capabilities={PluginCapability.FILESYSTEM_READ.value, PluginCapability.DERIVED_CONTENT_WRITE.value},
        now=NOW,
        ttl_seconds=10,
    )
    serialized = str(bundle.to_dict())
    assert "/etc/" not in serialized
    assert "StateStore" not in serialized
    assert "root_path" not in serialized
    assert await broker.read_input(
        bundle.capability_grant,
        bundle.input_handles[0].handle_id,
        attempt_id="attempt:one",
        fencing_token="fence:one",
        max_bytes=len(DATA),
        now=NOW + timedelta(seconds=1),
    ) == DATA
    output = await broker.write_derived(
        bundle.capability_grant,
        b"out",
        attempt_id="attempt:one",
        fencing_token="fence:one",
        media_type="text/plain",
        logical_name="reports/out.txt",
        now=NOW + timedelta(seconds=1),
    )
    assert output.workspace_id == "workspace:one"


@pytest.mark.asyncio
async def test_forged_grant_identity_and_expired_handle_are_denied() -> None:
    async def reader(reference_id: str, limit: int) -> bytes:
        del reference_id, limit
        return DATA

    broker = ArtifactAccessBroker(reader=reader, token_factory=iter(f"grant-{i}" for i in range(3)).__next__)
    bundle = broker.issue(
        _spec(),
        _descriptor(),
        workspace_id="workspace:one",
        granted_capabilities={PluginCapability.FILESYSTEM_READ.value},
        now=NOW,
        ttl_seconds=1,
    )
    with pytest.raises(ArtifactAccessError, match="grant_identity_mismatch"):
        await broker.read_input(
            bundle.capability_grant,
            bundle.input_handles[0].handle_id,
            attempt_id="attempt:other",
            fencing_token="fence:one",
            now=NOW,
        )
    with pytest.raises(ArtifactAccessError, match="grant_expired"):
        await broker.read_input(
            bundle.capability_grant,
            bundle.input_handles[0].handle_id,
            attempt_id="attempt:one",
            fencing_token="fence:one",
            now=NOW + timedelta(seconds=2),
        )
    with pytest.raises(ArtifactAccessError, match="capability_not_declared"):
        broker.issue(
            _spec(),
            _descriptor(),
            workspace_id="workspace:two",
            granted_capabilities={"network"},
            now=NOW,
        )


def test_capability_grant_round_trip_keeps_digest_and_nontransferability() -> None:
    grant = CapabilityGrant(
        grant_id="grant:one",
        attempt_id="attempt:one",
        fencing_token="fence:one",
        plugin_id="external.analyzer",
        capabilities=("filesystem_read",),
        input_handle_ids=("handle:one",),
        output_workspace_id="workspace:one",
        issued_at=NOW,
        expires_at=NOW + timedelta(seconds=1),
    )
    restored = CapabilityGrant.from_dict(grant.to_dict())
    assert restored == grant
    assert restored.grant_digest == grant.grant_digest
    with pytest.raises(ValueError, match="non-transferable"):
        CapabilityGrant(
            grant_id="grant:one",
            attempt_id="attempt:one",
            fencing_token="fence:one",
            plugin_id="external.analyzer",
            capabilities=("filesystem_read",),
            input_handle_ids=("handle:one",),
            output_workspace_id="workspace:one",
            issued_at=NOW,
            expires_at=NOW + timedelta(seconds=1),
            non_transferable=False,
        )


def test_capability_grant_normalizes_mediated_network_tool_and_secret_metadata() -> None:
    grant = CapabilityGrant(
        grant_id="grant:one",
        attempt_id="attempt:one",
        fencing_token="fence:one",
        plugin_id="external.analyzer",
        capabilities=("network", "tool", "secret_reference"),
        input_handle_ids=("handle:one",),
        output_workspace_id="workspace:one",
        issued_at=NOW,
        expires_at=NOW + timedelta(seconds=1),
        network_endpoints=("https://API.example/",),
        tool_grants=("safe.tool",),
        secret_refs=("secret:one",),
    )
    assert grant.network_endpoints == ("https://api.example",)
    assert grant.tool_grants == ("safe.tool",)
    assert grant.secret_refs == ("secret:one",)
    assert CapabilityGrant.from_dict(grant.to_dict()) == grant

    with pytest.raises(ValueError, match="network endpoints"):
        CapabilityGrant(
            grant_id="grant:one",
            attempt_id="attempt:one",
            fencing_token="fence:one",
            plugin_id="external.analyzer",
            capabilities=("network",),
            input_handle_ids=("handle:one",),
            output_workspace_id="workspace:one",
            issued_at=NOW,
            expires_at=NOW + timedelta(seconds=1),
            network_endpoints=("https://api.example/private",),
        )
