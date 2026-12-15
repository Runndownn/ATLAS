"""Explicit plugin trust, capability, and backend policy.

Descriptor declarations are requests, never grants.  This policy evaluates
provenance, risk, resources, and deployed backends into one immutable decision
that the registry can bind to a job snapshot.  A separate capability gate
turns denied runtime attempts into bounded observable records.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    document_digest,
    optional_bounded_text,
    sha256_digest,
)
from atlas.plugins.contracts import (
    PluginCapability,
    PluginDescriptor,
    PluginResourceLimits,
)


PLUGIN_POLICY_SCHEMA_VERSION = "1.0"
_VERSION_RE = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){1,2}$")
_HIGH_RISK_CAPABILITIES = frozenset({
    PluginCapability.FILESYSTEM_WRITE.value,
    PluginCapability.NETWORK.value,
    PluginCapability.SUBPROCESS.value,
    PluginCapability.TOOL.value,
    PluginCapability.ACTIVE_CONTENT.value,
    PluginCapability.MODEL_INFERENCE.value,
    PluginCapability.SECRET_REFERENCE.value,
})


class TrustTier(str, Enum):
    """Trust classification used to choose in-process or isolated execution."""

    BUNDLED_TRUSTED = "bundled_trusted"
    APPROVED_ISOLATED = "approved_isolated"
    UNTRUSTED = "untrusted"
    DENIED = "denied"


class PolicyState(str, Enum):
    ENABLED = "enabled"
    BLOCKED = "blocked"


class CapabilityDeniedError(PermissionError):
    """Raised after a denied capability attempt has been observed."""

    def __init__(self, plugin_id: str, capability: str, reason: str) -> None:
        self.plugin_id = plugin_id
        self.capability = capability
        self.reason = reason
        super().__init__(f"plugin capability denied: {capability} ({reason})")


def _version(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=32)
    if _VERSION_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be a numeric version")
    return normalized


def _strings(values: Iterable[object], *, field_name: str, maximum: int = 256) -> frozenset[str]:
    if isinstance(values, (str, bytes)):
        raise ValueError(f"{field_name} must be a collection")
    normalized = frozenset(bounded_text(value, field_name=field_name, maximum=maximum) for value in values)
    return normalized


def _capabilities(values: Iterable[PluginCapability | str], *, field_name: str) -> frozenset[str]:
    normalized = _strings((getattr(value, "value", value) for value in values), field_name=field_name, maximum=64)
    allowed = {item.value for item in PluginCapability}
    unknown = sorted(normalized - allowed)
    if unknown:
        raise ValueError(f"{field_name} contains unsupported capabilities: {unknown}")
    return normalized


def _digest_set(values: Iterable[object], *, field_name: str) -> frozenset[str]:
    return frozenset(
        sha256_digest(value, field_name=f"{field_name}[]")
        for value in values
    )


@dataclass(frozen=True)
class PluginTrustDecision:
    """Immutable policy result bound to one plugin descriptor."""

    plugin_id: str
    state: PolicyState | str
    trust_tier: TrustTier | str
    requested_capabilities: frozenset[str]
    effective_capabilities: frozenset[str]
    denied_capabilities: frozenset[str]
    required_backend: str | None
    resource_limits: PluginResourceLimits
    policy_version: str
    policy_digest: str
    denied_reasons: tuple[str, ...] = ()
    schema_version: str = PLUGIN_POLICY_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "plugin_id", bounded_text(self.plugin_id, field_name="plugin_id", maximum=256))
        state = getattr(self.state, "value", self.state)
        if state not in {item.value for item in PolicyState}:
            raise ValueError("unsupported plugin policy state")
        object.__setattr__(self, "state", state)
        tier = getattr(self.trust_tier, "value", self.trust_tier)
        if tier not in {item.value for item in TrustTier}:
            raise ValueError("unsupported plugin trust tier")
        object.__setattr__(self, "trust_tier", tier)
        for field_name in ("requested_capabilities", "effective_capabilities", "denied_capabilities"):
            object.__setattr__(self, field_name, _capabilities(getattr(self, field_name), field_name=field_name))
        if not isinstance(self.resource_limits, PluginResourceLimits):
            raise TypeError("resource_limits must be PluginResourceLimits")
        object.__setattr__(self, "required_backend", optional_bounded_text(self.required_backend, field_name="required_backend", maximum=64))
        object.__setattr__(self, "policy_version", _version(self.policy_version, field_name="policy_version"))
        object.__setattr__(self, "policy_digest", sha256_digest(self.policy_digest, field_name="policy_digest"))
        object.__setattr__(self, "denied_reasons", tuple(bounded_text(reason, field_name="denied_reason", maximum=256) for reason in self.denied_reasons))
        if self.schema_version != PLUGIN_POLICY_SCHEMA_VERSION:
            raise ValueError(f"unsupported plugin policy schema {self.schema_version!r}")
        if state == PolicyState.ENABLED.value and self.denied_capabilities:
            raise ValueError("enabled policy decisions cannot retain denied capabilities")
        if state == PolicyState.BLOCKED.value and not self.denied_reasons:
            raise ValueError("blocked policy decisions require denied reasons")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "plugin_id": self.plugin_id,
            "state": self.state,
            "trust_tier": self.trust_tier,
            "requested_capabilities": sorted(self.requested_capabilities),
            "effective_capabilities": sorted(self.effective_capabilities),
            "denied_capabilities": sorted(self.denied_capabilities),
            "required_backend": self.required_backend,
            "resource_limits": self.resource_limits.to_dict(),
            "policy_version": self.policy_version,
            "policy_digest": self.policy_digest,
            "denied_reasons": list(self.denied_reasons),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "PluginTrustDecision":
        if not isinstance(payload, Mapping):
            raise ValueError("plugin trust decision must be an object")
        allowed = {
            "schema_version",
            "plugin_id",
            "state",
            "trust_tier",
            "requested_capabilities",
            "effective_capabilities",
            "denied_capabilities",
            "required_backend",
            "resource_limits",
            "policy_version",
            "policy_digest",
            "denied_reasons",
        }
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"unknown plugin trust decision fields: {unknown}")
        return cls(
            schema_version=payload.get("schema_version", PLUGIN_POLICY_SCHEMA_VERSION),
            plugin_id=payload["plugin_id"],
            state=payload["state"],
            trust_tier=payload["trust_tier"],
            requested_capabilities=payload["requested_capabilities"],
            effective_capabilities=payload["effective_capabilities"],
            denied_capabilities=payload["denied_capabilities"],
            required_backend=payload.get("required_backend"),
            resource_limits=PluginResourceLimits.from_dict(payload["resource_limits"]),
            policy_version=payload["policy_version"],
            policy_digest=payload["policy_digest"],
            denied_reasons=payload.get("denied_reasons", ()),
        )

    def capability_gate(self, observer: Callable[["CapabilityAttempt"], None] | None = None) -> "CapabilityGate":
        return CapabilityGate(self, observer=observer)


@dataclass(frozen=True)
class PluginTrustPolicy:
    """Deployment-owned allow-list and resource ceilings for plugin execution."""

    policy_version: str = PLUGIN_POLICY_SCHEMA_VERSION
    approved_plugin_ids: frozenset[str] = frozenset()
    bundled_plugin_ids: frozenset[str] = frozenset()
    trusted_publishers: frozenset[str] = frozenset()
    trusted_build_digests: frozenset[str] = frozenset()
    allowed_capabilities: frozenset[str] = frozenset()
    available_backends: frozenset[str] = frozenset({"in_process", "isolated_process"})
    resource_ceiling: PluginResourceLimits = field(
        default_factory=lambda: PluginResourceLimits(
            max_cpu_seconds=300,
            max_memory_bytes=1 << 30,
            max_temp_bytes=1 << 30,
            max_processes=16,
            timeout_seconds=300,
        )
    )
    require_build_digest: bool = True
    allow_untrusted_isolated: bool = False
    isolation_backend_preference: tuple[str, ...] = ("isolated_process", "worker", "remote")

    def __post_init__(self) -> None:
        object.__setattr__(self, "policy_version", _version(self.policy_version, field_name="policy_version"))
        object.__setattr__(self, "approved_plugin_ids", _strings(self.approved_plugin_ids, field_name="approved_plugin_ids"))
        object.__setattr__(self, "bundled_plugin_ids", _strings(self.bundled_plugin_ids, field_name="bundled_plugin_ids"))
        object.__setattr__(self, "trusted_publishers", _strings(self.trusted_publishers, field_name="trusted_publishers"))
        object.__setattr__(self, "trusted_build_digests", _digest_set(self.trusted_build_digests, field_name="trusted_build_digest"))
        object.__setattr__(self, "allowed_capabilities", _capabilities(self.allowed_capabilities, field_name="allowed_capabilities"))
        object.__setattr__(self, "available_backends", _strings(self.available_backends, field_name="available_backends", maximum=64))
        if not self.available_backends:
            raise ValueError("available_backends must not be empty")
        if not isinstance(self.resource_ceiling, PluginResourceLimits):
            raise TypeError("resource_ceiling must be PluginResourceLimits")
        if not isinstance(self.require_build_digest, bool) or not isinstance(self.allow_untrusted_isolated, bool):
            raise TypeError("policy booleans must be booleans")
        if not self.isolation_backend_preference:
            raise ValueError("isolation_backend_preference must not be empty")
        object.__setattr__(
            self,
            "isolation_backend_preference",
            tuple(bounded_text(value, field_name="isolation_backend", maximum=64) for value in self.isolation_backend_preference),
        )

    @property
    def policy_digest(self) -> str:
        """Digest that binds queued work and reuse decisions to this policy."""

        return document_digest(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": PLUGIN_POLICY_SCHEMA_VERSION,
            "policy_version": self.policy_version,
            "approved_plugin_ids": sorted(self.approved_plugin_ids),
            "bundled_plugin_ids": sorted(self.bundled_plugin_ids),
            "trusted_publishers": sorted(self.trusted_publishers),
            "trusted_build_digests": sorted(self.trusted_build_digests),
            "allowed_capabilities": sorted(self.allowed_capabilities),
            "available_backends": sorted(self.available_backends),
            "resource_ceiling": self.resource_ceiling.to_dict(),
            "require_build_digest": self.require_build_digest,
            "allow_untrusted_isolated": self.allow_untrusted_isolated,
            "isolation_backend_preference": list(self.isolation_backend_preference),
        }

    def _provenance_approved(self, descriptor: PluginDescriptor) -> bool:
        if descriptor.plugin_id not in self.approved_plugin_ids:
            return False
        if self.trusted_publishers and descriptor.provenance.publisher not in self.trusted_publishers:
            return False
        if self.require_build_digest and descriptor.provenance.build_digest not in self.trusted_build_digests:
            return False
        if self.trusted_build_digests and descriptor.provenance.build_digest not in self.trusted_build_digests:
            return False
        return True

    def _within_resources(self, descriptor: PluginDescriptor) -> bool:
        resources = descriptor.resources
        ceiling = self.resource_ceiling
        return (
            resources.max_cpu_seconds <= ceiling.max_cpu_seconds
            and resources.max_memory_bytes <= ceiling.max_memory_bytes
            and resources.max_temp_bytes <= ceiling.max_temp_bytes
            and resources.max_processes <= ceiling.max_processes
            and resources.timeout_seconds <= ceiling.timeout_seconds
        )

    def evaluate(self, descriptor: PluginDescriptor) -> PluginTrustDecision:
        """Evaluate one descriptor without granting any undeclared capability."""

        if not isinstance(descriptor, PluginDescriptor):
            raise TypeError("descriptor must be a PluginDescriptor")
        requested = descriptor.capabilities
        denied = requested - self.allowed_capabilities
        reasons: list[str] = []
        provenance_approved = self._provenance_approved(descriptor)
        bundled_trusted = descriptor.plugin_id in self.bundled_plugin_ids and provenance_approved
        if bundled_trusted:
            tier = TrustTier.BUNDLED_TRUSTED
        elif provenance_approved:
            tier = TrustTier.APPROVED_ISOLATED
        elif self.allow_untrusted_isolated:
            tier = TrustTier.UNTRUSTED
        else:
            tier = TrustTier.DENIED
        if denied:
            reasons.extend(f"capability_not_allowed:{capability}" for capability in sorted(denied))
        if not provenance_approved and tier is TrustTier.DENIED:
            reasons.append("provenance_not_approved")
        if not self._within_resources(descriptor):
            reasons.append("resource_ceiling_exceeded")
        high_risk = bool(requested & _HIGH_RISK_CAPABILITIES)
        required_backend: str | None = None
        if not reasons:
            if tier is TrustTier.BUNDLED_TRUSTED and not high_risk and "in_process" in descriptor.supported_backends and "in_process" in self.available_backends:
                required_backend = "in_process"
            else:
                for backend in self.isolation_backend_preference:
                    if backend in descriptor.supported_backends and backend in self.available_backends:
                        required_backend = backend
                        break
                if required_backend is None:
                    reasons.append("required_isolation_backend_unavailable")
                elif tier is TrustTier.DENIED:
                    reasons.append("untrusted_plugin_not_approved_for_isolation")
        if reasons:
            state = PolicyState.BLOCKED
            trust_tier = TrustTier.DENIED if tier is TrustTier.DENIED else tier
            effective = frozenset()
            denied_capabilities = frozenset(requested | denied)
        else:
            state = PolicyState.ENABLED
            trust_tier = tier
            effective = frozenset(requested)
            denied_capabilities = frozenset()
        return PluginTrustDecision(
            plugin_id=descriptor.plugin_id,
            state=state,
            trust_tier=trust_tier,
            requested_capabilities=frozenset(requested),
            effective_capabilities=effective,
            denied_capabilities=denied_capabilities,
            required_backend=required_backend,
            resource_limits=descriptor.resources,
            policy_version=self.policy_version,
            policy_digest=self.policy_digest,
            denied_reasons=tuple(dict.fromkeys(reasons)),
        )


@dataclass(frozen=True)
class CapabilityAttempt:
    """Redaction-safe record of one runtime capability check."""

    plugin_id: str
    capability: str
    operation: str
    allowed: bool
    policy_digest: str
    reason: str
    observed_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        object.__setattr__(self, "plugin_id", bounded_text(self.plugin_id, field_name="plugin_id", maximum=256))
        object.__setattr__(self, "capability", bounded_text(self.capability, field_name="capability", maximum=64))
        object.__setattr__(self, "operation", bounded_text(self.operation, field_name="operation", maximum=128))
        object.__setattr__(self, "policy_digest", sha256_digest(self.policy_digest, field_name="policy_digest"))
        object.__setattr__(self, "reason", bounded_text(self.reason, field_name="reason", maximum=256))
        if not isinstance(self.allowed, bool):
            raise TypeError("allowed must be boolean")
        object.__setattr__(self, "observed_at", aware_utc(self.observed_at, field_name="observed_at"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "capability": self.capability,
            "operation": self.operation,
            "allowed": self.allowed,
            "policy_digest": self.policy_digest,
            "reason": self.reason,
            "observed_at": self.observed_at.isoformat(),
        }


class CapabilityGate:
    """Enforce one decision and retain bounded capability-attempt evidence."""

    def __init__(self, decision: PluginTrustDecision, *, observer: Callable[[CapabilityAttempt], None] | None = None) -> None:
        if not isinstance(decision, PluginTrustDecision):
            raise TypeError("decision must be a PluginTrustDecision")
        self._decision = decision
        self._observer = observer
        self._events: list[CapabilityAttempt] = []

    @property
    def decision(self) -> PluginTrustDecision:
        return self._decision

    @property
    def events(self) -> tuple[CapabilityAttempt, ...]:
        return tuple(self._events)

    def require(self, capability: PluginCapability | str, *, operation: str = "use") -> None:
        normalized = getattr(capability, "value", capability)
        reason = "granted" if normalized in self._decision.effective_capabilities else "capability_not_granted"
        attempt = CapabilityAttempt(
            plugin_id=self._decision.plugin_id,
            capability=bounded_text(normalized, field_name="capability", maximum=64),
            operation=operation,
            allowed=reason == "granted",
            policy_digest=self._decision.policy_digest,
            reason=reason,
        )
        self._events.append(attempt)
        if self._observer is not None:
            self._observer(attempt)
        if not attempt.allowed:
            raise CapabilityDeniedError(self._decision.plugin_id, attempt.capability, reason)


__all__ = [
    "CapabilityAttempt",
    "CapabilityDeniedError",
    "CapabilityGate",
    "PLUGIN_POLICY_SCHEMA_VERSION",
    "PluginTrustDecision",
    "PluginTrustPolicy",
    "PolicyState",
    "TrustTier",
]
