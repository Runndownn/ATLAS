"""T23.1.4 source-provider contract and local-adapter tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from atlas.artifacts import (
    SourceAccessPolicy,
    SourceProvider as ArtifactSourceProvider,
    SourceRoot,
)
from atlas.artifacts.identity import ContentIdentityService
from atlas.intake import accept_generation, build_intake_generation
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.sources import (
    DEFERRED_PROVIDER_REQUIREMENTS,
    LocalFileSystemProvider,
    ProviderAssurance,
    ProviderCapability,
    SourceProviderDescriptor,
    SourceProviderRegistry,
    SourceProviderRegistryError,
    SourceRootBinding,
)


def _root(path: Path, *, source_root_id: str = "provider-root") -> SourceRoot:
    return SourceRoot(
        source_root_id=source_root_id,
        provider_type=ArtifactSourceProvider.LOCAL_FILESYSTEM,
        normalized_locator=str(path),
        allowed_root_policy=SourceAccessPolicy(max_entries=32),
    )


def test_provider_registry_requires_strong_identity_and_mutation_capabilities() -> None:
    descriptor = SourceProviderDescriptor(
        provider_id="test.reduced",
        provider_version="1.0",
        capabilities=frozenset({ProviderCapability.STABLE_LOCATOR.value}),
        assurance=ProviderAssurance.REDUCED,
    )

    class ReducedProvider:
        @property
        def descriptor(self):
            return descriptor

        def register(self, root):
            raise AssertionError("admission should happen before provider execution")

        def observe(self, registration, *, cursor=None):
            raise AssertionError("admission should happen before provider execution")

        def describe_occurrence(self, registration, occurrence):
            raise AssertionError("admission should happen before provider execution")

        def open_content(self, registration, occurrence):
            raise AssertionError("admission should happen before provider execution")

        def verify_mutation(self, registration, occurrence, observed):
            raise AssertionError("admission should happen before provider execution")

    provider = ReducedProvider()
    assessment = SourceProviderRegistry.assess(provider)
    assert assessment.admitted is False
    assert assessment.code == "reduced_assurance_requires_explicit_admission"
    assert "mutation_detection" in assessment.missing_capabilities

    registry = SourceProviderRegistry()
    with pytest.raises(SourceProviderRegistryError, match="reduced-assurance"):
        registry.register(provider)
    explicit = registry.register(provider, allow_reduced_assurance=True)
    assert explicit.admitted is True
    assert registry.snapshot().registry_digest == registry.snapshot().registry_digest


def test_source_root_binding_rejects_raw_credentials_and_is_digest_bound(tmp_path: Path) -> None:
    root = _root(tmp_path)
    binding = SourceRootBinding.from_artifact_root(root)
    assert binding.provider_id == ArtifactSourceProvider.LOCAL_FILESYSTEM.value
    assert binding.config_digest == root.policy_digest
    assert binding.auth_reference is None
    assert binding.binding_digest == SourceRootBinding.from_artifact_root(root).binding_digest

    with pytest.raises(ValueError, match="secret://"):
        SourceRootBinding(
            source_root_id="root",
            provider_id="local_filesystem",
            locator=str(tmp_path),
            config_digest="a" * 64,
            auth_reference="raw-password",
        )


@pytest.mark.asyncio
async def test_local_provider_preserves_intake_semantics_and_detects_mutation(tmp_path: Path) -> None:
    target = tmp_path / "input.bin"
    target.write_bytes(b"provider bytes")
    root = _root(tmp_path, source_root_id="provider-local-1")
    provider = LocalFileSystemProvider()
    registry = SourceProviderRegistry((provider,))
    assert provider.descriptor.assurance == ProviderAssurance.STRONG.value
    assert registry.snapshot().get(provider.descriptor.provider_id) == provider.descriptor

    registration = provider.register_source_root(root)
    first_observation = provider.observe(registration)
    second_observation = provider.observe(registration)
    assert first_observation.snapshot.token == second_observation.snapshot.token
    assert first_observation.consistency == "directory_root_state"
    assert first_observation.snapshot.stable is True

    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        built = await build_intake_generation(store, root, generation_id="provider-generation-1")
        accepted = await accept_generation(store, built.generation.generation_id)
        occurrence = next(
            item for item in await store.intake.list_occurrences(accepted.generation_id) if item.relative_path == "input.bin"
        )
        observed = provider.describe_occurrence(registration, occurrence)
        with provider.open_content(registration, occurrence) as handle:
            assert handle.read() == b"provider bytes"
            handle.verify_after_read()
        unchanged = provider.verify_mutation(registration, occurrence, observed)
        assert unchanged.state == "unchanged"

        target.write_bytes(b"changed bytes")
        changed = provider.verify_mutation(registration, occurrence, observed)
        assert changed.state == "changed"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_provider_removal_does_not_remove_persisted_source_or_content_records(tmp_path: Path) -> None:
    target = tmp_path / "persisted.txt"
    target.write_text("persisted source", encoding="utf-8")
    root = _root(tmp_path, source_root_id="provider-removal-root")
    provider = LocalFileSystemProvider()
    registry = SourceProviderRegistry((provider,))
    provider.register_source_root(root)

    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        built = await build_intake_generation(store, root, generation_id="provider-removal-generation")
        accepted = await accept_generation(store, built.generation.generation_id)
        occurrence = next(
            item for item in await store.intake.list_occurrences(accepted.generation_id) if item.relative_path == "persisted.txt"
        )
        outcome = await ContentIdentityService(store).hash_occurrence(
            root,
            occurrence,
            attempt_id="provider-removal-attempt",
            config_digest="provider-removal-config",
        )
        assert outcome.identity is not None
        registry.unregister("local_filesystem")
        assert await store.intake.get_source_root(root.source_root_id) is not None
        assert await store.intake.get_generation(accepted.generation_id) == accepted
        assert await store.intake.get_occurrence(occurrence.occurrence_id) == occurrence
        assert await store.content.get_identity(outcome.identity.content_id) == outcome.identity
    finally:
        await store.close()


def test_deferred_provider_requirements_are_explicit_and_measurable() -> None:
    expected = {"object_storage", "http", "repository", "stream", "removable_media"}
    assert {item.provider_id for item in DEFERRED_PROVIDER_REQUIREMENTS} == expected
    assert all(item.status == "deferred_not_implemented" for item in DEFERRED_PROVIDER_REQUIREMENTS)
    assert all(len(item.admission_criteria) >= 5 for item in DEFERRED_PROVIDER_REQUIREMENTS)
    assert all(item.non_implementation_reason for item in DEFERRED_PROVIDER_REQUIREMENTS)


def test_provider_observation_contract_rejects_unstable_identity_declarations() -> None:
    with pytest.raises(ValueError, match="unsupported capability"):
        SourceProviderDescriptor(
            provider_id="test.invalid",
            provider_version="1.0",
            capabilities=frozenset({"unstable_identity"}),
        )
