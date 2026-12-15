"""Deterministic source-provider admission and deferred-provider policy."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from atlas.models.contracts import bounded_text, document_digest
from atlas.sources.provider import (
    STRONG_PROVIDER_CAPABILITIES,
    ProviderAssurance,
    SourceProvider,
    SourceProviderDescriptor,
)


class SourceProviderRegistryError(RuntimeError):
    """A provider cannot enter or mutate the registry."""

    def __init__(self, code: str, reason: str) -> None:
        self.code = bounded_text(code, field_name="registry_error_code", maximum=128)
        self.reason = bounded_text(reason, field_name="registry_error_reason", maximum=512)
        super().__init__(f"{self.code}: {self.reason}")


@dataclass(frozen=True)
class ProviderAdmission:
    """Machine-readable admission result suitable for CI and operator review."""

    provider_id: str
    descriptor_digest: str
    admitted: bool
    assurance: str
    missing_capabilities: tuple[str, ...] = ()
    code: str = "admitted"
    reason: str = "provider satisfies the declared source contract"

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "descriptor_digest": self.descriptor_digest,
            "admitted": self.admitted,
            "assurance": self.assurance,
            "missing_capabilities": list(self.missing_capabilities),
            "code": self.code,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class DeferredProviderRequirement:
    """Measurable evidence gate for a provider not implemented in ATLAS."""

    provider_id: str
    status: str
    admission_criteria: tuple[str, ...]
    non_implementation_reason: str
    schema_version: str = "1.0"

    def __post_init__(self) -> None:
        object.__setattr__(self, "provider_id", bounded_text(self.provider_id, field_name="provider_id", maximum=128))
        object.__setattr__(self, "status", bounded_text(self.status, field_name="status", maximum=64))
        if not self.admission_criteria:
            raise ValueError("deferred providers require measurable admission criteria")
        object.__setattr__(
            self,
            "admission_criteria",
            tuple(bounded_text(item, field_name="admission_criterion", maximum=512) for item in self.admission_criteria),
        )
        object.__setattr__(
            self,
            "non_implementation_reason",
            bounded_text(self.non_implementation_reason, field_name="non_implementation_reason", maximum=512),
        )
        if self.schema_version != "1.0":
            raise ValueError(f"unsupported deferred provider schema version: {self.schema_version!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "provider_id": self.provider_id,
            "status": self.status,
            "admission_criteria": list(self.admission_criteria),
            "non_implementation_reason": self.non_implementation_reason,
        }


DEFERRED_PROVIDER_REQUIREMENTS = (
    DeferredProviderRequirement(
        provider_id="object_storage",
        status="deferred_not_implemented",
        admission_criteria=(
            "A concrete workload names the object-store protocol and version, including immutable object version or equivalent read token.",
            "A bounded listing cursor proves no omission or duplicate across replay, and a read-after-list consistency test passes.",
            "Content reads expose exact-byte verification, size limits, mutation/version mismatch, retry, and unavailable outcomes.",
            "Credentials are supplied only through secret references; redirect, endpoint, TLS, and egress policy tests pass.",
            "Reference, fault, replay, and rollback evidence is reviewed before strong-assurance admission.",
        ),
        non_implementation_reason="No accepted ATLAS requirement currently supplies a versioned consistency and mutation model for object storage.",
    ),
    DeferredProviderRequirement(
        provider_id="http",
        status="deferred_not_implemented",
        admission_criteria=(
            "A concrete source contract defines URL identity, redirect policy, TLS trust, authentication reference, and bounded response size.",
            "The provider supplies a stable version token such as an approved digest or immutable response validator and detects replay drift.",
            "Network, timeout, retry, partial-read, credential-expiry, and content-type confusion tests pass under egress policy.",
            "Exact-byte capture is separated from mutable URL metadata and content identity is verified after the read.",
            "Threat-model, provenance, and rollback evidence is reviewed before admission.",
        ),
        non_implementation_reason="A mutable URL is not an exact source identity and the workspace has no approved HTTP consistency authority.",
    ),
    DeferredProviderRequirement(
        provider_id="repository",
        status="deferred_not_implemented",
        admission_criteria=(
            "A concrete repository type and immutable revision/ref resolution policy are specified.",
            "Listing and file reads bind to one revision and detect force-push, submodule, sparse-checkout, and missing-object drift.",
            "Credential references, host verification, object-size limits, and offline replay fixtures are validated.",
            "Provider output maps to canonical occurrences without making branch names or paths content identity.",
            "Cross-version and rollback evidence is reviewed before strong-assurance admission.",
        ),
        non_implementation_reason="Repository revision and remote-object semantics are not currently an accepted local source authority.",
    ),
    DeferredProviderRequirement(
        provider_id="stream",
        status="deferred_not_implemented",
        admission_criteria=(
            "A bounded framing, ordering, cursor, replay, and end-of-stream contract is versioned.",
            "The provider proves duplicate, gap, truncation, backpressure, cancellation, and reconnect behavior with deterministic fixtures.",
            "Each emitted occurrence has an immutable source sequence and exact-byte boundary before content identity admission.",
            "Resource ceilings and authentication references are enforced without granting lifecycle or publication authority.",
            "Fault-injection and recovery evidence is reviewed before admission.",
        ),
        non_implementation_reason="A stream cannot be admitted without a durable replay and boundary model for accepted generations.",
    ),
    DeferredProviderRequirement(
        provider_id="removable_media",
        status="deferred_not_implemented",
        admission_criteria=(
            "A stable device/volume identity and mount observation contract is available without trusting mutable labels alone.",
            "Unmount, replacement, read-only, filesystem corruption, and cross-device mutation cases are detectable and fail closed.",
            "Native containment and no-follow read primitives pass the local source-access capability gate.",
            "Operator authorization, encryption/key references, size limits, and forensic retention policy are explicit.",
            "Mount/replacement/replay and rollback evidence is reviewed before admission.",
        ),
        non_implementation_reason="Removable-media identity and operator authorization are not established by the current local filesystem authority.",
    ),
)


@dataclass(frozen=True)
class SourceProviderRegistrySnapshot:
    """Frozen descriptor view used to bind provider admission decisions."""

    descriptors: tuple[SourceProviderDescriptor, ...]
    schema_version: str = "1.0"
    registry_digest: str = field(init=False)

    def __post_init__(self) -> None:
        ordered = tuple(sorted(self.descriptors, key=lambda item: item.provider_id))
        if len({item.provider_id for item in ordered}) != len(ordered):
            raise ValueError("registry snapshot contains duplicate provider IDs")
        object.__setattr__(self, "descriptors", ordered)
        if self.schema_version != "1.0":
            raise ValueError(f"unsupported source provider registry schema version: {self.schema_version!r}")
        object.__setattr__(self, "registry_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "descriptors": [descriptor.to_dict() for descriptor in self.descriptors],
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "registry_digest": self.registry_digest}

    def get(self, provider_id: str) -> SourceProviderDescriptor | None:
        return next((item for item in self.descriptors if item.provider_id == provider_id), None)


class SourceProviderRegistry:
    """Deterministic provider admission with explicit reduced-assurance policy."""

    def __init__(self, providers: tuple[SourceProvider, ...] = ()) -> None:
        self._providers: dict[str, SourceProvider] = {}
        self._frozen = False
        for provider in providers:
            self.register(provider)

    @staticmethod
    def assess(provider: SourceProvider, *, allow_reduced_assurance: bool = False) -> ProviderAdmission:
        try:
            descriptor = provider.descriptor
        except Exception as exc:  # pragma: no cover - hostile adapter boundary
            raise SourceProviderRegistryError("descriptor_unavailable", "provider descriptor could not be inspected") from exc
        if not isinstance(descriptor, SourceProviderDescriptor):
            raise SourceProviderRegistryError("invalid_descriptor", "provider descriptor has the wrong contract type")
        missing = tuple(sorted(STRONG_PROVIDER_CAPABILITIES - set(descriptor.capabilities)))
        if descriptor.assurance == ProviderAssurance.STRONG.value and missing:
            return ProviderAdmission(
                provider_id=descriptor.provider_id,
                descriptor_digest=descriptor.descriptor_digest,
                admitted=False,
                assurance=descriptor.assurance,
                missing_capabilities=missing,
                code="missing_strong_capabilities",
                reason="strong-assurance providers must declare every identity and mutation capability",
            )
        if descriptor.assurance == ProviderAssurance.REDUCED.value and not allow_reduced_assurance:
            return ProviderAdmission(
                provider_id=descriptor.provider_id,
                descriptor_digest=descriptor.descriptor_digest,
                admitted=False,
                assurance=descriptor.assurance,
                missing_capabilities=missing,
                code="reduced_assurance_requires_explicit_admission",
                reason="reduced-assurance providers require an explicit admission decision",
            )
        missing_methods = tuple(
            name
            for name in ("register", "observe", "describe_occurrence", "open_content", "verify_mutation")
            if not callable(getattr(provider, name, None))
        )
        if missing_methods:
            return ProviderAdmission(
                provider_id=descriptor.provider_id,
                descriptor_digest=descriptor.descriptor_digest,
                admitted=False,
                assurance=descriptor.assurance,
                missing_capabilities=missing_methods,
                code="provider_methods_missing",
                reason="provider does not implement every source boundary operation",
            )
        return ProviderAdmission(
            provider_id=descriptor.provider_id,
            descriptor_digest=descriptor.descriptor_digest,
            admitted=True,
            assurance=descriptor.assurance,
        )

    def register(self, provider: SourceProvider, *, allow_reduced_assurance: bool = False) -> ProviderAdmission:
        if self._frozen:
            raise SourceProviderRegistryError("registry_frozen", "provider registration is closed after the registry is frozen")
        admission = self.assess(provider, allow_reduced_assurance=allow_reduced_assurance)
        if not admission.admitted:
            raise SourceProviderRegistryError(admission.code, admission.reason)
        if admission.provider_id in self._providers:
            raise SourceProviderRegistryError("duplicate_provider", f"provider is already registered: {admission.provider_id}")
        self._providers[admission.provider_id] = provider
        return admission

    def unregister(self, provider_id: str) -> SourceProvider:
        if self._frozen:
            raise SourceProviderRegistryError("registry_frozen", "provider removal is closed after the registry is frozen")
        try:
            return self._providers.pop(provider_id)
        except KeyError as exc:
            raise SourceProviderRegistryError("provider_not_found", f"provider is not registered: {provider_id}") from exc

    def get(self, provider_id: str) -> SourceProvider:
        try:
            return self._providers[provider_id]
        except KeyError as exc:
            raise SourceProviderRegistryError("provider_not_found", f"provider is not registered: {provider_id}") from exc

    def snapshot(self) -> SourceProviderRegistrySnapshot:
        return SourceProviderRegistrySnapshot(tuple(provider.descriptor for provider in self._providers.values()))

    def freeze(self) -> SourceProviderRegistrySnapshot:
        self._frozen = True
        return self.snapshot()

    @property
    def frozen(self) -> bool:
        return self._frozen


__all__ = [
    "DEFERRED_PROVIDER_REQUIREMENTS",
    "DeferredProviderRequirement",
    "ProviderAdmission",
    "SourceProviderRegistry",
    "SourceProviderRegistryError",
    "SourceProviderRegistrySnapshot",
]
