"""T22.1.1 protocol-bound subprocess backend tests."""

from __future__ import annotations

import asyncio
import hashlib
from collections import deque
from datetime import UTC, datetime, timedelta

import pytest

from atlas.execution import (
    ArtifactAccessBroker,
    ExecutionResourceBudget,
    ProtocolMessage,
    SubprocessBackend,
    WorkInputRef,
    WorkResult,
    WorkResultStatus,
    WorkSpec,
    WorkUsage,
    decode_frame,
    encode_frame,
    sanitize_environment,
)
from atlas.execution.protocol import ExecutionRequest, SUPPORTED_PROTOCOL_VERSION
from atlas.plugins.contracts import (
    PluginCapability,
    PluginDescriptor,
    PluginProvenance,
    PluginResourceLimits,
)
from atlas.plugins.discovery import PluginCandidate
from atlas.plugins.policy import PluginTrustPolicy
from atlas.plugins.registry import PluginRegistry


DATA = b"subprocess input"
BUILD_DIGEST = "a" * 64


def _descriptor() -> PluginDescriptor:
    return PluginDescriptor(
        plugin_id="external.analyzer",
        plugin_version="1.0.0",
        api_min_version="1.0",
        api_max_version="1.0",
        input_content_types=("text/plain",),
        input_artifact_types=("content",),
        output_schema_versions=("1.0",),
        resources=PluginResourceLimits(5, 8 * 1024 * 1024, 1024, 1, 30),
        provenance=PluginProvenance("trusted-test", "test://analyzer", BUILD_DIGEST),
        supported_backends=("isolated_process",),
        capabilities={PluginCapability.FILESYSTEM_READ.value},
    )


def _registry() -> tuple[PluginRegistry, PluginDescriptor]:
    descriptor = _descriptor()
    policy = PluginTrustPolicy(
        approved_plugin_ids={descriptor.plugin_id},
        trusted_build_digests={BUILD_DIGEST},
        allowed_capabilities={PluginCapability.FILESYSTEM_READ.value},
        available_backends={"isolated_process"},
    )

    def must_not_load() -> object:
        raise AssertionError("isolated plugin factories must not load in the parent")

    registry = PluginRegistry.build(
        (PluginCandidate.builtin(descriptor, must_not_load),),
        available_backends=("isolated_process",),
        trust_policy=policy,
    )
    return registry, descriptor


def _spec(registry: PluginRegistry) -> WorkSpec:
    policy = registry.trust_policy
    assert policy is not None
    created = datetime.now(UTC)
    return WorkSpec(
        operation_id="analyze",
        operation_version="1.0",
        handler_id="external.analyzer",
        handler_version="1.0.0",
        input_refs=(WorkInputRef("input:one", "content", hashlib.sha256(DATA).hexdigest(), len(DATA), "text/plain"),),
        config_digest="c" * 64,
        policy_digest=policy.policy_digest,
        registry_digest=registry.snapshot.registry_digest,
        resource_budget=ExecutionResourceBudget(
            max_cpu_seconds=2,
            max_wall_seconds=10,
            max_memory_bytes=1024 * 1024,
            max_output_bytes=4096,
            max_temp_bytes=1024,
            max_processes=1,
            max_findings=10,
            max_diagnostics=10,
        ),
        deadline=created + timedelta(seconds=10),
        idempotency_key="idempotency:one",
        attempt_id="attempt:one",
        work_id="work:one",
        fencing_token="fence:one",
        created_at=created,
        registry_version=registry.snapshot.schema_version,
        policy_version=policy.policy_version,
    )


class ScriptedChannel:
    def __init__(self, descriptor: PluginDescriptor, *, forged_result: bool = False, include_finding: bool = False) -> None:
        self.descriptor = descriptor
        self.forged_result = forged_result
        self.include_finding = include_finding
        self.sent: list[ProtocolMessage] = []
        self.incoming: deque[bytes] = deque()
        self.closed = False

    async def send(self, frame: bytes) -> None:
        message = decode_frame(frame)
        self.sent.append(message)
        if message.message_type == "host_hello":
            self.incoming.append(encode_frame(ProtocolMessage(
                "plugin_hello",
                0,
                {
                    "plugin_id": self.descriptor.plugin_id,
                    "plugin_version": self.descriptor.plugin_version,
                    "descriptor_digest": self.descriptor.descriptor_digest,
                    "supported_protocols": [SUPPORTED_PROTOCOL_VERSION.to_dict()],
                    "supported_operations": ["analyze"],
                    "declared_capabilities": sorted(self.descriptor.capabilities),
                },
            )))
        elif message.message_type == "request":
            request = ExecutionRequest.from_payload(message.payload)
            spec = request.work_spec
            result_work_id = "other-work" if self.forged_result else spec.work_id
            result = WorkResult(
                work_id=result_work_id,
                spec_digest=spec.spec_digest,
                operation_id=spec.operation_id,
                operation_version=spec.operation_version,
                handler_id=spec.handler_id,
                handler_version=spec.handler_version,
                attempt_id=spec.attempt_id,
                fencing_token=spec.fencing_token,
                config_digest=spec.config_digest,
                policy_digest=spec.policy_digest,
                registry_digest=spec.registry_digest,
                status=WorkResultStatus.SUCCEEDED,
                backend_id="isolated_process",
                backend_version="1.0",
                findings=({"observation": "same normalized finding"},) if self.include_finding else (),
                usage=WorkUsage(findings=1 if self.include_finding else 0),
                started_at=spec.created_at,
                ended_at=spec.created_at + timedelta(milliseconds=1),
                registry_version=spec.registry_version,
                policy_version=spec.policy_version,
                operation_semantics_id=spec.operation_semantics_id,
                operation_semantics_version=spec.operation_semantics_version,
                operation_semantics_digest=spec.operation_semantics_digest,
            )
            self.incoming.append(encode_frame(ProtocolMessage(
                "result",
                1,
                {
                    "work_id": result.work_id,
                    "spec_digest": result.spec_digest,
                    "attempt_id": result.attempt_id,
                    "fencing_token": result.fencing_token,
                    "result": result.to_dict(),
                    "evidence": [],
                },
            )))

    async def receive(self) -> bytes | None:
        for _ in range(100):
            if self.incoming:
                return self.incoming.popleft()
            await asyncio.sleep(0)
        return None

    async def close(self) -> None:
        self.closed = True


class ScriptedTransport:
    def __init__(self, channel: ScriptedChannel) -> None:
        self.channel = channel

    async def open(self, spec: WorkSpec) -> ScriptedChannel:
        del spec
        return self.channel


def _backend(*, forged_result: bool = False, include_finding: bool = False) -> tuple[SubprocessBackend, WorkSpec, ScriptedChannel]:
    registry, descriptor = _registry()

    async def reader(reference_id: str, limit: int) -> bytes:
        assert reference_id == "input:one"
        return DATA[:limit]

    broker = ArtifactAccessBroker(reader=reader)
    channel = ScriptedChannel(descriptor, forged_result=forged_result, include_finding=include_finding)
    backend = SubprocessBackend(registry, transport=ScriptedTransport(channel), artifact_broker=broker)
    return backend, _spec(registry), channel


@pytest.mark.asyncio
async def test_isolated_backend_normalizes_valid_typed_result_and_is_idempotent() -> None:
    backend, spec, channel = _backend()
    result = await backend.submit(spec)
    assert result.status == WorkResultStatus.SUCCEEDED.value
    assert result.backend_id == "isolated_process"
    assert [message.message_type for message in channel.sent] == ["host_hello", "accept", "request"]
    assert "capability_grant" in channel.sent[-1].payload
    assert "root_path" not in str(channel.sent[-1].payload)
    assert await backend.submit(spec) is result


@pytest.mark.asyncio
async def test_forged_result_identity_is_rejected_without_authoritative_result() -> None:
    backend, spec, _ = _backend(forged_result=True)
    result = await backend.submit(spec)
    assert result.status == WorkResultStatus.REJECTED.value
    assert result.error_code == "protocol_result_identity_mismatch"


@pytest.mark.asyncio
async def test_isolated_findings_use_the_same_typed_normalization_boundary() -> None:
    backend, spec, _ = _backend(include_finding=True)
    result = await backend.submit(spec)
    assert result.status == WorkResultStatus.SUCCEEDED.value
    assert result.findings[0]["plugin_id"] == spec.handler_id
    assert result.findings[0]["source_ref"] == spec.input_refs[0].reference_id
    assert result.usage.findings == 1


def test_environment_projection_drops_secrets_python_injection_and_control_text() -> None:
    projected = sanitize_environment(
        {
            "PATH": "/host/private/bin",
            "API_TOKEN": "secret",
            "PYTHONPATH": "/host/private/modules",
            "SAFE_TEST_FLAG": "enabled",
            "BAD_CONTROL": "ok\nnot-a-value",
        },
        safe_path="/usr/bin:/bin",
        allowlist=("API_TOKEN", "PYTHONPATH", "SAFE_TEST_FLAG", "BAD_CONTROL"),
    )
    assert projected == {
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONUNBUFFERED": "1",
        "SAFE_TEST_FLAG": "enabled",
    }


@pytest.mark.asyncio
async def test_backend_without_transport_or_artifact_broker_fails_closed() -> None:
    registry, _ = _registry()
    spec = _spec(registry)
    backend = SubprocessBackend(registry)
    result = await backend.submit(spec)
    assert result.status == WorkResultStatus.REJECTED.value
    assert result.error_code == "transport_unavailable"

    backend_with_transport = SubprocessBackend(registry, transport=lambda _: None)  # type: ignore[arg-type]
    assert (await backend_with_transport.submit(spec)).error_code == "artifact_access_unavailable"
