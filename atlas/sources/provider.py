"""Provider-neutral source observation and content-read contracts.

The provider boundary describes source observations; it does not own intake
generation acceptance, lifecycle state, content identity, publication, or
credentials.  Providers return bounded evidence that the canonical intake and
content-identity services can validate and persist.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    document_digest,
    json_safe,
    optional_bounded_text,
    sha256_digest,
)

SOURCE_PROVIDER_SCHEMA_VERSION = "1.0"
SOURCE_PROVIDER_API_VERSION = "1.0"
MAX_PROVIDER_ID_LENGTH = 128
MAX_PROVIDER_VERSION_LENGTH = 64
MAX_LOCATOR_LENGTH = 4096
MAX_CURSOR_LENGTH = 4096
MAX_REASON_LENGTH = 512
MAX_METADATA_ITEMS = 64
_HEX_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_PROVIDER_ID = re.compile(r"^[a-z][a-z0-9._-]{0,127}$")
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]{0,31}$")
_SCALAR = (str, bool, int)


class ProviderAssurance(str, Enum):
    """Evidence level available from a provider implementation."""

    STRONG = "strong"
    REDUCED = "reduced"


class ProviderCapability(str, Enum):
    """Capabilities that affect source identity and read safety."""

    STABLE_LOCATOR = "stable_locator"
    SNAPSHOT_TOKEN = "snapshot_token"
    OCCURRENCE_METADATA = "occurrence_metadata"
    SAFE_CONTENT_OPEN = "safe_content_open"
    MUTATION_DETECTION = "mutation_detection"


STRONG_PROVIDER_CAPABILITIES = frozenset(
    {
        capability.value
        for capability in ProviderCapability
    }
)


class ProviderErrorCode(str, Enum):
    """Stable provider-boundary failure categories."""

    INVALID_CONTRACT = "provider.invalid_contract"
    INVALID_LOCATOR = "provider.invalid_locator"
    CAPABILITY_UNSUPPORTED = "provider.capability_unsupported"
    REDUCED_ASSURANCE = "provider.reduced_assurance"
    NOT_REGISTERED = "provider.not_registered"
    SOURCE_UNAVAILABLE = "provider.source_unavailable"
    SOURCE_CHANGED = "provider.source_changed"
    SOURCE_NOT_DIRECTORY = "provider.source_not_directory"
    OCCURRENCE_MISMATCH = "provider.occurrence_mismatch"
    NOT_A_REGULAR_FILE = "provider.not_a_regular_file"
    READ_FAILED = "provider.read_failed"
    CURSOR_UNSUPPORTED = "provider.cursor_unsupported"


class SourceMutationState(str, Enum):
    """Result of comparing a provider observation with current source state."""

    UNCHANGED = "unchanged"
    CHANGED = "changed"
    MISSING = "missing"
    UNAVAILABLE = "unavailable"


class SourceProviderError(RuntimeError):
    """A bounded, machine-readable provider contract failure."""

    def __init__(
        self,
        code: ProviderErrorCode,
        reason: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = ProviderErrorCode(code)
        self.reason = bounded_text(reason, field_name="provider_reason", maximum=MAX_REASON_LENGTH)
        normalized_details: dict[str, Any] = {}
        if details is not None:
            normalized = json_safe(details)
            if not isinstance(normalized, dict):  # pragma: no cover - guarded by Mapping input
                raise ValueError("provider details must be a JSON object")
            normalized_details = normalized
        self.details = normalized_details
        super().__init__(f"{self.code.value}: {self.reason}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "reason": self.reason,
            "details": dict(self.details),
        }


def _enum_value(value: Any, enum_type: type[Enum], *, field_name: str) -> str:
    normalized = getattr(value, "value", value)
    if not isinstance(normalized, str):
        raise ValueError(f"{field_name} must be a supported string value")
    try:
        return enum_type(normalized).value
    except ValueError as exc:
        raise ValueError(f"unsupported {field_name}: {normalized!r}") from exc


def _provider_id(value: Any, *, field_name: str = "provider_id") -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=MAX_PROVIDER_ID_LENGTH)
    if _PROVIDER_ID.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be a lowercase provider identifier")
    return normalized


def _digest(value: Any, *, field_name: str) -> str:
    return sha256_digest(value, field_name=field_name)


def _scalar_metadata_items(value: Mapping[str, Any] | tuple[tuple[str, Any], ...]) -> tuple[tuple[str, str | bool | int | None], ...]:
    source = value.items() if isinstance(value, Mapping) else value
    items: dict[str, str | bool | int | None] = {}
    for key, item in source:
        normalized_key = bounded_text(key, field_name="metadata_key", maximum=128)
        if normalized_key in items:
            raise ValueError(f"duplicate metadata key: {normalized_key}")
        if item is not None and not isinstance(item, _SCALAR):
            raise ValueError("provider occurrence metadata must contain scalar JSON values")
        if isinstance(item, int) and not isinstance(item, bool) and item < 0:
            raise ValueError("provider occurrence metadata integers must be non-negative")
        items[normalized_key] = item
    if len(items) > MAX_METADATA_ITEMS:
        raise ValueError("provider occurrence metadata exceeds the item bound")
    return tuple(sorted(items.items()))


@dataclass(frozen=True)
class SourceProviderDescriptor:
    """Immutable provider identity and capability declaration."""

    provider_id: str
    provider_version: str
    capabilities: frozenset[ProviderCapability | str]
    assurance: ProviderAssurance | str = ProviderAssurance.STRONG
    api_version: str = SOURCE_PROVIDER_API_VERSION
    supported_locator_schemes: tuple[str, ...] = ()
    read_only: bool = True
    secret_reference_only: bool = True
    schema_version: str = SOURCE_PROVIDER_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "provider_id", _provider_id(self.provider_id))
        object.__setattr__(
            self,
            "provider_version",
            bounded_text(self.provider_version, field_name="provider_version", maximum=MAX_PROVIDER_VERSION_LENGTH),
        )
        object.__setattr__(
            self,
            "api_version",
            bounded_text(self.api_version, field_name="api_version", maximum=MAX_PROVIDER_VERSION_LENGTH),
        )
        assurance = _enum_value(self.assurance, ProviderAssurance, field_name="assurance")
        object.__setattr__(self, "assurance", assurance)
        normalized_capabilities: set[str] = set()
        for capability in self.capabilities:
            normalized_capabilities.add(_enum_value(capability, ProviderCapability, field_name="capability"))
        object.__setattr__(self, "capabilities", frozenset(normalized_capabilities))
        schemes = tuple(sorted(set(self.supported_locator_schemes)))
        for scheme in schemes:
            if not isinstance(scheme, str) or _SCHEME.fullmatch(scheme) is None:
                raise ValueError("supported locator schemes must be lowercase URI scheme tokens")
        object.__setattr__(self, "supported_locator_schemes", schemes)
        if not isinstance(self.read_only, bool) or not isinstance(self.secret_reference_only, bool):
            raise ValueError("read_only and secret_reference_only must be booleans")
        if not self.secret_reference_only:
            raise ValueError("providers must use secret references rather than raw credentials")
        if self.schema_version != SOURCE_PROVIDER_SCHEMA_VERSION:
            raise ValueError(f"unsupported source provider schema version: {self.schema_version!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "provider_id": self.provider_id,
            "provider_version": self.provider_version,
            "api_version": self.api_version,
            "assurance": self.assurance,
            "capabilities": sorted(self.capabilities),
            "supported_locator_schemes": list(self.supported_locator_schemes),
            "read_only": self.read_only,
            "secret_reference_only": self.secret_reference_only,
        }

    @property
    def descriptor_digest(self) -> str:
        return document_digest(self.to_dict())


@dataclass(frozen=True)
class SourceRootBinding:
    """Provider-neutral source registration, excluding raw credentials."""

    source_root_id: str
    provider_id: str
    locator: str
    config_digest: str
    configuration: tuple[tuple[str, str | bool | int | None], ...] = ()
    auth_reference: str | None = None
    schema_version: str = SOURCE_PROVIDER_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_root_id", bounded_text(self.source_root_id, field_name="source_root_id", maximum=256))
        object.__setattr__(self, "provider_id", _provider_id(self.provider_id))
        object.__setattr__(self, "locator", bounded_text(self.locator, field_name="locator", maximum=MAX_LOCATOR_LENGTH))
        object.__setattr__(self, "config_digest", _digest(self.config_digest, field_name="config_digest"))
        object.__setattr__(self, "configuration", _scalar_metadata_items(self.configuration))
        reference = optional_bounded_text(self.auth_reference, field_name="auth_reference", maximum=512)
        if reference is not None and not reference.startswith("secret://"):
            raise ValueError("auth_reference must be an opaque secret:// reference")
        object.__setattr__(self, "auth_reference", reference)
        if self.schema_version != SOURCE_PROVIDER_SCHEMA_VERSION:
            raise ValueError(f"unsupported source root binding schema version: {self.schema_version!r}")

    @classmethod
    def from_artifact_root(cls, source_root: Any) -> "SourceRootBinding":
        provider_id = getattr(getattr(source_root, "provider_type", None), "value", getattr(source_root, "provider_type", None))
        policy = getattr(source_root, "allowed_root_policy", None)
        if not isinstance(provider_id, str) or policy is None or not hasattr(policy, "to_dict"):
            raise ValueError("source_root must expose provider_type and allowed_root_policy")
        configuration = policy.to_dict()
        return cls(
            source_root_id=source_root.source_root_id,
            provider_id=provider_id,
            locator=source_root.normalized_locator,
            config_digest=document_digest(configuration),
            configuration=_scalar_metadata_items(configuration),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "source_root_id": self.source_root_id,
            "provider_id": self.provider_id,
            "locator": self.locator,
            "config_digest": self.config_digest,
            "configuration": dict(self.configuration),
            "auth_reference": self.auth_reference,
        }

    @property
    def binding_digest(self) -> str:
        return document_digest(self.to_dict())


@dataclass(frozen=True)
class SourceProviderRegistration:
    """Ephemeral admission result; persistence remains owned by StateStore."""

    registration_id: str
    descriptor_digest: str
    binding: SourceRootBinding
    assurance: ProviderAssurance | str
    registered_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = SOURCE_PROVIDER_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "registration_id", _digest(self.registration_id, field_name="registration_id"))
        object.__setattr__(self, "descriptor_digest", _digest(self.descriptor_digest, field_name="descriptor_digest"))
        object.__setattr__(self, "assurance", _enum_value(self.assurance, ProviderAssurance, field_name="assurance"))
        object.__setattr__(self, "registered_at", aware_utc(self.registered_at, field_name="registered_at"))
        if self.schema_version != SOURCE_PROVIDER_SCHEMA_VERSION:
            raise ValueError(f"unsupported provider registration schema version: {self.schema_version!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "registration_id": self.registration_id,
            "descriptor_digest": self.descriptor_digest,
            "binding": self.binding.to_dict(),
            "assurance": self.assurance,
            "registered_at": self.registered_at.isoformat(),
        }


@dataclass(frozen=True)
class SourceObservationToken:
    """Digest-bound point observation used to detect source drift."""

    provider_id: str
    source_root_id: str
    token: str
    captured_at: datetime
    stable: bool = True
    cursor: str | None = None
    semantics: str = "root_state.v1"
    schema_version: str = SOURCE_PROVIDER_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "provider_id", _provider_id(self.provider_id))
        object.__setattr__(self, "source_root_id", bounded_text(self.source_root_id, field_name="source_root_id", maximum=256))
        object.__setattr__(self, "token", _digest(self.token, field_name="token"))
        object.__setattr__(self, "captured_at", aware_utc(self.captured_at, field_name="captured_at"))
        if not isinstance(self.stable, bool):
            raise ValueError("observation token stable must be boolean")
        object.__setattr__(self, "cursor", optional_bounded_text(self.cursor, field_name="cursor", maximum=MAX_CURSOR_LENGTH))
        object.__setattr__(self, "semantics", bounded_text(self.semantics, field_name="semantics", maximum=128))
        if self.schema_version != SOURCE_PROVIDER_SCHEMA_VERSION:
            raise ValueError(f"unsupported source observation schema version: {self.schema_version!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "provider_id": self.provider_id,
            "source_root_id": self.source_root_id,
            "token": self.token,
            "captured_at": self.captured_at.isoformat(),
            "stable": self.stable,
            "cursor": self.cursor,
            "semantics": self.semantics,
        }


@dataclass(frozen=True)
class SourceObservation:
    """Provider evidence for one source observation pass."""

    registration_id: str
    snapshot: SourceObservationToken
    complete: bool = True
    consistency: str = "root_state"
    next_cursor: str | None = None
    schema_version: str = SOURCE_PROVIDER_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "registration_id", _digest(self.registration_id, field_name="registration_id"))
        if not isinstance(self.complete, bool):
            raise ValueError("observation complete must be boolean")
        object.__setattr__(self, "consistency", bounded_text(self.consistency, field_name="consistency", maximum=128))
        object.__setattr__(self, "next_cursor", optional_bounded_text(self.next_cursor, field_name="next_cursor", maximum=MAX_CURSOR_LENGTH))
        if self.schema_version != SOURCE_PROVIDER_SCHEMA_VERSION:
            raise ValueError(f"unsupported source observation schema version: {self.schema_version!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "registration_id": self.registration_id,
            "snapshot": self.snapshot.to_dict(),
            "complete": self.complete,
            "consistency": self.consistency,
            "next_cursor": self.next_cursor,
        }

    @property
    def observation_digest(self) -> str:
        return document_digest(self.to_dict())


@dataclass(frozen=True)
class SourceOccurrence:
    """Provider-relative occurrence evidence, never an exact content identity."""

    registration_id: str
    source_root_id: str
    occurrence_locator: str
    locator_key: str
    mutation_token: str
    metadata: tuple[tuple[str, str | bool | int | None], ...]
    observed_at: datetime
    schema_version: str = SOURCE_PROVIDER_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "registration_id", _digest(self.registration_id, field_name="registration_id"))
        object.__setattr__(self, "source_root_id", bounded_text(self.source_root_id, field_name="source_root_id", maximum=256))
        object.__setattr__(self, "occurrence_locator", bounded_text(self.occurrence_locator, field_name="occurrence_locator", maximum=MAX_LOCATOR_LENGTH))
        object.__setattr__(self, "locator_key", bounded_text(self.locator_key, field_name="locator_key", maximum=MAX_LOCATOR_LENGTH))
        object.__setattr__(self, "mutation_token", _digest(self.mutation_token, field_name="mutation_token"))
        object.__setattr__(self, "metadata", _scalar_metadata_items(self.metadata))
        object.__setattr__(self, "observed_at", aware_utc(self.observed_at, field_name="observed_at"))
        if self.schema_version != SOURCE_PROVIDER_SCHEMA_VERSION:
            raise ValueError(f"unsupported source occurrence schema version: {self.schema_version!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "registration_id": self.registration_id,
            "source_root_id": self.source_root_id,
            "occurrence_locator": self.occurrence_locator,
            "locator_key": self.locator_key,
            "mutation_token": self.mutation_token,
            "metadata": dict(self.metadata),
            "observed_at": self.observed_at.isoformat(),
        }


@dataclass(frozen=True)
class SourceMutationCheck:
    """Bounded mutation result suitable for occurrence-content evidence."""

    state: SourceMutationState | str
    observed_token: str
    current_token: str | None = None
    reason: str = ""
    checked_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = SOURCE_PROVIDER_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "state", _enum_value(self.state, SourceMutationState, field_name="mutation_state"))
        object.__setattr__(self, "observed_token", _digest(self.observed_token, field_name="observed_token"))
        if self.current_token is not None:
            object.__setattr__(self, "current_token", _digest(self.current_token, field_name="current_token"))
        object.__setattr__(self, "reason", "" if self.reason == "" else bounded_text(self.reason, field_name="mutation_reason", maximum=MAX_REASON_LENGTH))
        object.__setattr__(self, "checked_at", aware_utc(self.checked_at, field_name="checked_at"))
        if self.schema_version != SOURCE_PROVIDER_SCHEMA_VERSION:
            raise ValueError(f"unsupported source mutation schema version: {self.schema_version!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "state": self.state,
            "observed_token": self.observed_token,
            "current_token": self.current_token,
            "reason": self.reason,
            "checked_at": self.checked_at.isoformat(),
        }


@runtime_checkable
class SourceContentHandle(Protocol):
    """Minimum mediated read surface exposed by a provider."""

    def read(self, size: int = -1) -> bytes: ...

    def verify_after_read(self) -> Any: ...

    def close(self) -> None: ...

    def __enter__(self) -> "SourceContentHandle": ...

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None: ...


@runtime_checkable
class SourceProvider(Protocol):
    """Provider adapter contract; lifecycle and persistence remain host-owned."""

    @property
    def descriptor(self) -> SourceProviderDescriptor: ...

    def register(self, root: SourceRootBinding) -> SourceProviderRegistration: ...

    def observe(
        self,
        registration: SourceProviderRegistration,
        *,
        cursor: str | None = None,
    ) -> SourceObservation: ...

    def describe_occurrence(self, registration: SourceProviderRegistration, occurrence: Any) -> SourceOccurrence: ...

    def open_content(self, registration: SourceProviderRegistration, occurrence: Any) -> SourceContentHandle: ...

    def verify_mutation(
        self,
        registration: SourceProviderRegistration,
        occurrence: Any,
        observed: SourceOccurrence,
    ) -> SourceMutationCheck: ...


def registration_id_for(binding: SourceRootBinding, descriptor: SourceProviderDescriptor) -> str:
    """Compute the deterministic ephemeral registration identity."""

    return document_digest(
        {
            "binding": binding.to_dict(),
            "descriptor_digest": descriptor.descriptor_digest,
            "assurance": descriptor.assurance,
        }
    )


def mutation_token_for(
    *,
    source_root_id: str,
    locator_key: str,
    metadata: Mapping[str, str | bool | int | None],
    config_digest: str,
) -> str:
    """Create a stable provider observation token without content bytes."""

    return document_digest(
        {
            "source_root_id": source_root_id,
            "locator_key": locator_key,
            "metadata": dict(_scalar_metadata_items(metadata)),
            "config_digest": config_digest,
        }
    )


__all__ = [
    "MAX_LOCATOR_LENGTH",
    "ProviderAssurance",
    "ProviderCapability",
    "ProviderErrorCode",
    "STRONG_PROVIDER_CAPABILITIES",
    "SOURCE_PROVIDER_API_VERSION",
    "SOURCE_PROVIDER_SCHEMA_VERSION",
    "SourceContentHandle",
    "SourceMutationCheck",
    "SourceMutationState",
    "SourceObservation",
    "SourceObservationToken",
    "SourceOccurrence",
    "SourceProvider",
    "SourceProviderDescriptor",
    "SourceProviderError",
    "SourceProviderRegistration",
    "SourceRootBinding",
    "mutation_token_for",
    "registration_id_for",
]
