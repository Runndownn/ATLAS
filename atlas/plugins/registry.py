"""Frozen deterministic plugin registry and snapshot contracts."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from atlas.models.contracts import (
    bounded_text,
    document_digest,
    optional_bounded_text,
    sha256_digest,
    verify_record_digest,
)
from atlas.plugins.contracts import (
    PLUGIN_API_VERSION,
    PluginDescriptor,
)
from atlas.plugins.discovery import PluginCandidate, PluginDiscovery
from atlas.plugins.policy import PluginTrustDecision, PluginTrustPolicy
from atlas.recovery.registry import OperationSemanticsRegistry, SemanticsRegistryError


REGISTRY_SCHEMA_VERSION = "1.0"
_VERSION_RE = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){1,2}$")
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,255}$")


class PluginRegistryError(RuntimeError):
    """Base class for fail-closed registry construction and lookup errors."""


class DuplicatePluginError(PluginRegistryError):
    """Raised when more than one provider claims one stable plugin ID."""


class IncompatiblePluginError(PluginRegistryError):
    """Raised before job creation when a plugin cannot satisfy the API."""


class RegistryFrozenError(PluginRegistryError):
    """Raised if a caller attempts to mutate a frozen registry."""


class PluginLookupError(PluginRegistryError):
    """Raised when a plugin is disabled, unavailable, or absent."""


class PluginState(str, Enum):
    """Observable registry state; policy blocks are not load failures."""

    AVAILABLE = "available"
    DISABLED = "disabled"
    UNAVAILABLE = "unavailable"
    INCOMPATIBLE = "incompatible"
    BLOCKED = "blocked"


def _version(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=32)
    if _VERSION_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be a numeric version")
    return normalized


def _state_plugin_id(value: object, *, field_name: str = "plugin_id") -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=256)
    if _ID_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} contains unsafe plugin ID characters")
    return normalized


@dataclass(frozen=True)
class RegistryPluginState:
    """Snapshot-safe state and redaction-safe diagnostic for one candidate."""

    plugin_id: str
    provider_id: str
    source: str
    state: PluginState | str
    descriptor: PluginDescriptor | None = None
    diagnostic_code: str | None = None
    diagnostic_message: str | None = None
    policy_decision: PluginTrustDecision | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "plugin_id", _state_plugin_id(self.plugin_id))
        object.__setattr__(self, "provider_id", bounded_text(self.provider_id, field_name="provider_id", maximum=256))
        object.__setattr__(self, "source", bounded_text(self.source, field_name="source", maximum=64))
        state = getattr(self.state, "value", self.state)
        if state not in {item.value for item in PluginState}:
            raise ValueError(f"unsupported plugin registry state {state!r}")
        object.__setattr__(self, "state", state)
        if self.descriptor is not None and not isinstance(self.descriptor, PluginDescriptor):
            raise TypeError("descriptor must be a PluginDescriptor or None")
        if self.policy_decision is not None and not isinstance(self.policy_decision, PluginTrustDecision):
            raise TypeError("policy_decision must be a PluginTrustDecision or None")
        if self.policy_decision is not None and self.policy_decision.plugin_id != self.plugin_id:
            raise ValueError("policy_decision plugin_id must match registry plugin_id")
        object.__setattr__(self, "diagnostic_code", optional_bounded_text(self.diagnostic_code, field_name="diagnostic_code", maximum=128))
        object.__setattr__(self, "diagnostic_message", optional_bounded_text(self.diagnostic_message, field_name="diagnostic_message", maximum=256))
        if state == PluginState.AVAILABLE.value and self.descriptor is None:
            raise ValueError("available plugin state requires a descriptor")
        if state == PluginState.BLOCKED.value and self.policy_decision is None:
            raise ValueError("blocked plugin state requires a policy decision")

    def to_dict(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "provider_id": self.provider_id,
            "source": self.source,
            "state": self.state,
            "descriptor": None if self.descriptor is None else self.descriptor.to_dict(),
            "diagnostic_code": self.diagnostic_code,
            "diagnostic_message": self.diagnostic_message,
            "policy_decision": None if self.policy_decision is None else self.policy_decision.to_dict(),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "RegistryPluginState":
        if not isinstance(payload, Mapping):
            raise ValueError("registry plugin state must be an object")
        unknown = sorted(set(payload) - {
            "plugin_id",
            "provider_id",
            "source",
            "state",
            "descriptor",
            "diagnostic_code",
            "diagnostic_message",
            "policy_decision",
        })
        if unknown:
            raise ValueError(f"unknown registry plugin state fields: {unknown}")
        descriptor_payload = payload.get("descriptor")
        return cls(
            plugin_id=payload["plugin_id"],
            provider_id=payload["provider_id"],
            source=payload["source"],
            state=payload["state"],
            descriptor=None if descriptor_payload is None else PluginDescriptor.from_dict(descriptor_payload),
            diagnostic_code=payload.get("diagnostic_code"),
            diagnostic_message=payload.get("diagnostic_message"),
            policy_decision=(
                None
                if payload.get("policy_decision") is None
                else PluginTrustDecision.from_dict(payload["policy_decision"])
            ),
        )


@dataclass(frozen=True)
class RegistrySnapshot:
    """Canonical registry projection retained with each submitted job."""

    api_version: str
    plugins: tuple[RegistryPluginState, ...]
    policy_version: str | None = None
    policy_digest: str | None = None
    schema_version: str = REGISTRY_SCHEMA_VERSION
    registry_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "api_version", _version(self.api_version, field_name="api_version"))
        if any(not isinstance(plugin, RegistryPluginState) for plugin in self.plugins):
            raise TypeError("plugins must contain RegistryPluginState records")
        identities = [(plugin.plugin_id, plugin.provider_id) for plugin in self.plugins]
        if identities != sorted(identities):
            raise ValueError("registry plugins must be in deterministic ID/provider order")
        if len({plugin.plugin_id for plugin in self.plugins}) != len(self.plugins):
            raise ValueError("registry snapshot contains duplicate plugin IDs")
        object.__setattr__(self, "policy_version", optional_bounded_text(self.policy_version, field_name="policy_version", maximum=32))
        if self.policy_digest is not None:
            object.__setattr__(self, "policy_digest", sha256_digest(self.policy_digest, field_name="policy_digest"))
        if (self.policy_version is None) != (self.policy_digest is None):
            raise ValueError("policy_version and policy_digest must be supplied together")
        if self.schema_version != REGISTRY_SCHEMA_VERSION:
            raise ValueError(f"unsupported registry schema {self.schema_version!r}")
        object.__setattr__(self, "registry_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "api_version": self.api_version,
            "plugins": [plugin.to_dict() for plugin in self.plugins],
            "policy_version": self.policy_version,
            "policy_digest": self.policy_digest,
        }

    @property
    def snapshot_version(self) -> str:
        """Return the immutable schema version used by this snapshot."""

        return self.schema_version

    def to_dict(self) -> dict[str, Any]:
        result = self._unsigned_dict()
        result["registry_digest"] = self.registry_digest
        return result

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "RegistrySnapshot":
        if not isinstance(payload, Mapping):
            raise ValueError("registry snapshot must be an object")
        verify_record_digest(payload, field_name="registry_digest")
        unknown = sorted(set(payload) - {
            "schema_version",
            "api_version",
            "plugins",
            "policy_version",
            "policy_digest",
            "registry_digest",
        })
        if unknown:
            raise ValueError(f"unknown registry snapshot fields: {unknown}")
        result = cls(
            api_version=payload["api_version"],
            plugins=tuple(RegistryPluginState.from_dict(item) for item in payload["plugins"]),
            policy_version=payload.get("policy_version"),
            policy_digest=payload.get("policy_digest"),
            schema_version=payload.get("schema_version", REGISTRY_SCHEMA_VERSION),
        )
        if result.registry_digest != payload["registry_digest"]:
            raise ValueError("registry_digest does not match the registry snapshot")
        return result


class PluginRegistry:
    """Build once, validate once, and freeze one deterministic plugin view."""

    def __init__(
        self,
        candidates: Iterable[PluginCandidate] = (),
        *,
        api_version: str = PLUGIN_API_VERSION,
        available_backends: Iterable[str] = ("in_process",),
        disabled_plugin_ids: Iterable[str] = (),
        fail_on_incompatible: bool = True,
        trust_policy: PluginTrustPolicy | None = None,
        operation_semantics_registry: OperationSemanticsRegistry | None = None,
    ) -> None:
        self._api_version = _version(api_version, field_name="api_version")
        self._available_backends = frozenset(
            bounded_text(backend, field_name="available_backend", maximum=64)
            for backend in available_backends
        )
        if not self._available_backends:
            raise ValueError("available_backends must not be empty")
        self._disabled_plugin_ids = frozenset(
            _state_plugin_id(plugin_id, field_name="disabled_plugin_id")
            for plugin_id in disabled_plugin_ids
        )
        if trust_policy is not None and not isinstance(trust_policy, PluginTrustPolicy):
            raise TypeError("trust_policy must be a PluginTrustPolicy or None")
        self._trust_policy = trust_policy
        if operation_semantics_registry is not None and not isinstance(operation_semantics_registry, OperationSemanticsRegistry):
            raise TypeError("operation_semantics_registry must be an OperationSemanticsRegistry or None")
        self._operation_semantics_registry = operation_semantics_registry or OperationSemanticsRegistry.builtins()
        self._factories: dict[str, Any] = {}
        self._states: tuple[RegistryPluginState, ...] = ()
        self._snapshot: RegistrySnapshot | None = None
        self._frozen = False
        self._build(tuple(candidates), fail_on_incompatible=fail_on_incompatible)

    @classmethod
    def from_discovery(
        cls,
        discovery: PluginDiscovery,
        **kwargs: Any,
    ) -> "PluginRegistry":
        if not isinstance(discovery, PluginDiscovery):
            raise TypeError("discovery must be a PluginDiscovery")
        return cls(discovery.discover(), **kwargs)

    @classmethod
    def build(cls, candidates: Iterable[PluginCandidate] = (), **kwargs: Any) -> "PluginRegistry":
        """Named constructor used by composition roots and tests."""

        return cls(candidates, **kwargs)

    @staticmethod
    def _unresolved_id(candidate: PluginCandidate) -> str:
        if candidate.declared_plugin_id is not None and _ID_RE.fullmatch(candidate.declared_plugin_id):
            return candidate.declared_plugin_id
        digest = document_digest({"provider_id": candidate.provider_id, "source": candidate.source})[:24]
        return f"unavailable.{digest}"

    @staticmethod
    def _state(
        candidate: PluginCandidate,
        *,
        plugin_id: str,
        state: PluginState,
        descriptor: PluginDescriptor | None = None,
        diagnostic_code: str | None = None,
        diagnostic_message: str | None = None,
        policy_decision: PluginTrustDecision | None = None,
    ) -> RegistryPluginState:
        return RegistryPluginState(
            plugin_id=plugin_id,
            provider_id=candidate.provider_id,
            source=candidate.source,
            state=state,
            descriptor=descriptor,
            diagnostic_code=diagnostic_code,
            diagnostic_message=diagnostic_message,
            policy_decision=policy_decision,
        )

    def _build(self, candidates: tuple[PluginCandidate, ...], *, fail_on_incompatible: bool) -> None:
        if self._frozen:
            raise RegistryFrozenError("plugin registry is already frozen")
        ordered = tuple(sorted(candidates, key=lambda item: (item.source, item.provider_id, item.distribution_version or "")))
        if any(not isinstance(candidate, PluginCandidate) for candidate in ordered):
            raise TypeError("candidates must contain PluginCandidate records")
        provider_ids = [candidate.provider_id for candidate in ordered]
        if len(set(provider_ids)) != len(provider_ids):
            raise DuplicatePluginError("duplicate plugin provider identity in discovery results")
        states: list[RegistryPluginState] = []
        seen_ids: dict[str, str] = {}
        factories: dict[str, Any] = {}
        for candidate in ordered:
            if not candidate.approved:
                plugin_id = self._unresolved_id(candidate)
                states.append(self._state(
                    candidate,
                    plugin_id=plugin_id,
                    state=PluginState.DISABLED,
                    descriptor=candidate.descriptor,
                    diagnostic_code="policy_disabled",
                    diagnostic_message=candidate.approval_reason or "plugin is not approved by discovery policy",
                ))
                if candidate.descriptor is not None:
                    if candidate.descriptor.plugin_id in seen_ids:
                        raise DuplicatePluginError(
                            f"duplicate plugin id {candidate.descriptor.plugin_id} from {candidate.provider_id}"
                        )
                    seen_ids[candidate.descriptor.plugin_id] = candidate.provider_id
                continue
            disabled_id = candidate.declared_plugin_id
            if disabled_id is None and candidate.descriptor is not None:
                disabled_id = candidate.descriptor.plugin_id
            if disabled_id is not None and disabled_id in self._disabled_plugin_ids:
                plugin_id = _state_plugin_id(disabled_id)
                if plugin_id in seen_ids:
                    raise DuplicatePluginError(f"duplicate plugin id {plugin_id} from {candidate.provider_id}")
                seen_ids[plugin_id] = candidate.provider_id
                states.append(self._state(
                    candidate,
                    plugin_id=plugin_id,
                    state=PluginState.DISABLED,
                    descriptor=candidate.descriptor,
                    diagnostic_code="policy_disabled",
                    diagnostic_message="plugin is disabled by runtime policy",
                ))
                continue
            if self._trust_policy is not None and candidate.descriptor is None:
                plugin_id = self._unresolved_id(candidate)
                states.append(self._state(
                    candidate,
                    plugin_id=plugin_id,
                    state=PluginState.UNAVAILABLE,
                    diagnostic_code="descriptor_required_for_trust_evaluation",
                    diagnostic_message="plugin descriptor must be available before trusted loading",
                ))
                continue
            try:
                descriptor, factory = candidate.resolve()
            except Exception:
                plugin_id = self._unresolved_id(candidate)
                states.append(self._state(
                    candidate,
                    plugin_id=plugin_id,
                    state=PluginState.UNAVAILABLE,
                    diagnostic_code="load_failed",
                    diagnostic_message="plugin could not be loaded or did not expose a valid descriptor",
                ))
                continue
            try:
                self._operation_semantics_registry.resolve_reference(
                    descriptor.operation_semantics_id,
                    descriptor.operation_semantics_version,
                    descriptor.operation_semantics_digest,
                )
            except SemanticsRegistryError:
                plugin_id = descriptor.plugin_id
                states.append(self._state(
                    candidate,
                    plugin_id=plugin_id,
                    state=PluginState.INCOMPATIBLE,
                    descriptor=descriptor,
                    diagnostic_code="operation_semantics_unregistered",
                    diagnostic_message="plugin operation semantics are not a current registered declaration",
                ))
                continue
            plugin_id = descriptor.plugin_id
            if plugin_id in seen_ids:
                raise DuplicatePluginError(f"duplicate plugin id {plugin_id} from {candidate.provider_id}")
            seen_ids[plugin_id] = candidate.provider_id
            if not descriptor.supports_api(self._api_version):
                state = self._state(
                    candidate,
                    plugin_id=plugin_id,
                    state=PluginState.INCOMPATIBLE,
                    descriptor=descriptor,
                    diagnostic_code="api_incompatible",
                    diagnostic_message="plugin API range does not include the runtime API",
                )
                if fail_on_incompatible:
                    raise IncompatiblePluginError(
                        f"plugin {plugin_id} is incompatible with API {self._api_version}"
                    )
                states.append(state)
                continue
            if not set(descriptor.supported_backends).intersection(self._available_backends):
                states.append(self._state(
                    candidate,
                    plugin_id=plugin_id,
                    state=PluginState.UNAVAILABLE,
                    descriptor=descriptor,
                    diagnostic_code="backend_unavailable",
                    diagnostic_message="no declared plugin backend is available",
                ))
                continue
            policy_decision = self._trust_policy.evaluate(descriptor) if self._trust_policy is not None else None
            if policy_decision is not None and policy_decision.state == "blocked":
                states.append(self._state(
                    candidate,
                    plugin_id=plugin_id,
                    state=PluginState.BLOCKED,
                    descriptor=descriptor,
                    diagnostic_code="trust_policy_denied",
                    diagnostic_message="plugin execution is denied by the trust policy",
                    policy_decision=policy_decision,
                ))
                continue
            if (
                policy_decision is not None
                and policy_decision.required_backend not in self._available_backends
            ):
                states.append(self._state(
                    candidate,
                    plugin_id=plugin_id,
                    state=PluginState.UNAVAILABLE,
                    descriptor=descriptor,
                    diagnostic_code="policy_backend_unavailable",
                    diagnostic_message="trust policy selected a backend unavailable in this registry",
                    policy_decision=policy_decision,
                ))
                continue
            if policy_decision is None or policy_decision.required_backend == "in_process":
                try:
                    probe = factory()
                    if getattr(probe, "descriptor", None) != descriptor:
                        raise TypeError("factory descriptor mismatch")
                except Exception:
                    states.append(self._state(
                        candidate,
                        plugin_id=plugin_id,
                        state=PluginState.UNAVAILABLE,
                        descriptor=descriptor,
                        diagnostic_code="factory_invalid",
                        diagnostic_message="plugin factory did not produce its declared descriptor",
                        policy_decision=policy_decision,
                    ))
                    continue
            factories[plugin_id] = factory
            states.append(self._state(
                candidate,
                plugin_id=plugin_id,
                state=PluginState.AVAILABLE,
                descriptor=descriptor,
                policy_decision=policy_decision,
            ))
        states.sort(key=lambda item: (item.plugin_id, item.provider_id))
        self._states = tuple(states)
        self._factories = factories
        self._snapshot = RegistrySnapshot(
            api_version=self._api_version,
            plugins=self._states,
            policy_version=None if self._trust_policy is None else self._trust_policy.policy_version,
            policy_digest=None if self._trust_policy is None else self._trust_policy.policy_digest,
        )
        self._frozen = True

    @property
    def frozen(self) -> bool:
        return self._frozen

    @property
    def snapshot(self) -> RegistrySnapshot:
        if self._snapshot is None:  # pragma: no cover - construction is atomic
            raise RegistryFrozenError("plugin registry has no snapshot")
        return self._snapshot

    @property
    def states(self) -> tuple[RegistryPluginState, ...]:
        return self._states

    @property
    def trust_policy(self) -> PluginTrustPolicy | None:
        """Return the immutable policy used while building this registry."""

        return self._trust_policy

    @property
    def policy_digest(self) -> str | None:
        """Return the policy digest bound into the registry snapshot."""

        return self.snapshot.policy_digest

    @property
    def available_plugin_ids(self) -> tuple[str, ...]:
        return tuple(state.plugin_id for state in self._states if state.state == PluginState.AVAILABLE.value)

    def state(self, plugin_id: str) -> RegistryPluginState:
        normalized = _state_plugin_id(plugin_id)
        for state in self._states:
            if state.plugin_id == normalized:
                return state
        raise PluginLookupError(f"plugin {normalized} is not present in the frozen registry")

    def resolve_for_backend(self, plugin_id: str, *, backend_id: str = "in_process") -> object:
        """Instantiate one frozen plugin only for its policy-selected backend."""

        state = self.state(plugin_id)
        if state.state != PluginState.AVAILABLE.value:
            raise PluginLookupError(f"plugin {state.plugin_id} is {state.state}: {state.diagnostic_code or 'no diagnostic'}")
        if (
            state.policy_decision is not None
            and state.policy_decision.required_backend != backend_id
        ):
            raise PluginLookupError(
                f"plugin {state.plugin_id} requires backend "
                f"{state.policy_decision.required_backend}; backend {backend_id} lookup is denied"
            )
        factory = self._factories.get(state.plugin_id)
        if factory is None:
            raise PluginLookupError(f"plugin {state.plugin_id} has no runtime factory")
        instance = factory()
        if getattr(instance, "descriptor", None) != state.descriptor:
            raise PluginLookupError(f"plugin {state.plugin_id} changed descriptor after registry freeze")
        return instance

    def get(self, plugin_id: str) -> object:
        """Instantiate one available in-process plugin after rechecking its descriptor."""

        return self.resolve_for_backend(plugin_id, backend_id="in_process")


__all__ = [
    "DuplicatePluginError",
    "IncompatiblePluginError",
    "PluginLookupError",
    "PluginRegistry",
    "PluginRegistryError",
    "PluginState",
    "RegistryFrozenError",
    "RegistryPluginState",
    "RegistrySnapshot",
    "REGISTRY_SCHEMA_VERSION",
]
