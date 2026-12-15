"""T14.1.2 deterministic discovery, registry, and snapshot tests."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from atlas.core.orchestrator import PipelineConfig, PipelinePhase
from atlas.core.runtime import AtlasRuntime
from atlas.plugins.contracts import PluginDescriptor, PluginProvenance, PluginResourceLimits
from atlas.plugins.discovery import DiscoverySource, PluginCandidate, PluginDiscovery
from atlas.plugins.registry import (
    DuplicatePluginError,
    IncompatiblePluginError,
    PluginRegistry,
    PluginState,
    RegistrySnapshot,
)


BUILD_DIGEST = "c" * 64


def _descriptor(plugin_id: str, *, api_min: str = "1.0", api_max: str = "1.1", backends=("in_process",)) -> PluginDescriptor:
    return PluginDescriptor(
        plugin_id=plugin_id,
        plugin_version="1.0.0",
        api_min_version=api_min,
        api_max_version=api_max,
        input_content_types=("application/octet-stream",),
        input_artifact_types=("file",),
        output_schema_versions=("1.0",),
        resources=PluginResourceLimits(
            max_cpu_seconds=3,
            max_memory_bytes=8 * 1024 * 1024,
            max_temp_bytes=1024,
            max_processes=0,
            timeout_seconds=10,
        ),
        provenance=PluginProvenance(
            publisher="test",
            source_ref=f"builtin://{plugin_id}",
            build_digest=BUILD_DIGEST,
        ),
        supported_backends=backends,
        deterministic=True,
        cacheable=True,
    )


def _candidate(plugin_id: str, *, provider: str | None = None, **kwargs) -> PluginCandidate:
    descriptor = _descriptor(plugin_id, **kwargs)
    descriptor_value = descriptor

    class _Plugin:
        descriptor = descriptor_value

        async def analyze(self, context):
            return ()

    return PluginCandidate.builtin(descriptor, _Plugin, provider_id=provider)


def test_clean_registry_builds_have_identical_order_and_digest() -> None:
    candidates = (_candidate("zeta.plugin"), _candidate("alpha.plugin"))
    first = PluginRegistry.build(candidates)
    second = PluginRegistry.build(tuple(reversed(candidates)))
    assert first.frozen is True
    assert first.available_plugin_ids == ("alpha.plugin", "zeta.plugin")
    assert first.snapshot.registry_digest == second.snapshot.registry_digest
    assert first.snapshot.to_dict() == second.snapshot.to_dict()
    assert RegistrySnapshot.from_dict(first.snapshot.to_dict()) == first.snapshot


def test_duplicate_plugin_ids_fail_before_runtime_job_creation() -> None:
    with pytest.raises(DuplicatePluginError, match="duplicate plugin id"):
        PluginRegistry.build(
            (
                _candidate("same.plugin", provider="builtin.one"),
                _candidate("same.plugin", provider="builtin.two"),
            )
        )


def test_incompatible_api_fails_registry_construction() -> None:
    with pytest.raises(IncompatiblePluginError, match="incompatible"):
        PluginRegistry.build((_candidate("future.plugin", api_min="2.0", api_max="2.1"),))


def test_backend_unavailable_and_policy_disabled_are_distinct() -> None:
    unavailable = _candidate("remote.plugin", backends=("remote",))
    disabled_descriptor = _descriptor("disabled.plugin")
    factory_called = False

    def disabled_factory():
        nonlocal factory_called
        factory_called = True
        raise AssertionError("disabled plugins must not be loaded")

    disabled = PluginCandidate.builtin(disabled_descriptor, disabled_factory)
    registry = PluginRegistry.build((unavailable, disabled), disabled_plugin_ids=("disabled.plugin",))
    assert registry.state("remote.plugin").state == PluginState.UNAVAILABLE.value
    assert registry.state("remote.plugin").diagnostic_code == "backend_unavailable"
    assert registry.state("disabled.plugin").state == PluginState.DISABLED.value
    assert registry.state("disabled.plugin").diagnostic_code == "policy_disabled"
    assert factory_called is False


def test_factory_failure_is_retained_as_unavailable_state() -> None:
    descriptor = _descriptor("broken.plugin")

    def broken_factory():
        raise RuntimeError("private host path and secret must not escape")

    registry = PluginRegistry.build((PluginCandidate.builtin(descriptor, broken_factory),))
    state = registry.state("broken.plugin")
    assert state.state == PluginState.UNAVAILABLE.value
    assert state.diagnostic_code == "factory_invalid"
    assert state.diagnostic_message == "plugin factory did not produce its declared descriptor"


def test_entry_point_discovery_is_allow_listed_and_deterministic() -> None:
    loaded: list[str] = []

    class EntryPoints:
        def select(self, *, group: str):
            assert group == "atlas.plugins"
            return (
                SimpleNamespace(
                    name="not-approved",
                    group=group,
                    dist=SimpleNamespace(name="untrusted-dist", version="9.0"),
                    load=lambda: loaded.append("untrusted") or None,
                ),
            )

    discovery = PluginDiscovery.from_entry_points(
        approved_distributions=("approved-dist",),
        entry_points_provider=lambda: EntryPoints(),
    )
    candidates = discovery.discover()
    assert candidates[0].source == DiscoverySource.ENTRY_POINT.value
    assert candidates[0].approved is False
    registry = PluginRegistry.build(candidates)
    assert loaded == []
    assert registry.states[0].state == PluginState.DISABLED.value
    assert registry.states[0].diagnostic_code == "policy_disabled"


@pytest.mark.asyncio
async def test_runtime_persists_exact_registry_snapshot_with_job(tmp_path) -> None:
    runtime = AtlasRuntime(db_path=":memory:")
    await runtime.connect()
    try:
        job = await runtime.orchestrator.start_pipeline(
            PipelineConfig(
                pipeline_id="registry-snapshot-job",
                name="registry-snapshot-job",
                phases=[PipelinePhase.RECONNAISSANCE],
                source_path=str(tmp_path),
            )
        )
        persisted = await runtime.job_store.get_job(job.job_id)
        assert persisted is not None
        payload = persisted.metadata["plugin_registry_snapshot"]
        snapshot = RegistrySnapshot.from_dict(payload)
        assert snapshot.registry_digest == runtime.plugin_registry.snapshot.registry_digest
        assert persisted.metadata["plugin_registry_digest"] == snapshot.registry_digest
        assert runtime.orchestrator.registry_snapshot == snapshot
    finally:
        await runtime.close()
