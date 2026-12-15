"""Deterministic subprocess capability resolution.

Capability declarations are requests.  This module resolves them against a
host-owned allow-list and returns only opaque endpoint/tool/secret references.
It never carries a secret value and never builds a shell command.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from urllib.parse import urlsplit

from atlas.models.contracts import bounded_text, document_digest, sha256_digest
from atlas.plugins.contracts import PluginDescriptor
from atlas.plugins.policy import PluginTrustDecision


CAPABILITY_POLICY_SCHEMA_VERSION = "1.0"


class CapabilityPolicyError(PermissionError):
    """A deterministic capability admission failure."""

    def __init__(self, code: str, reason: str) -> None:
        self.code = bounded_text(code, field_name="capability_error_code", maximum=128)
        self.reason = bounded_text(reason, field_name="capability_error_reason", maximum=512)
        super().__init__(f"{self.code}: {self.reason}")


def _token(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=128)
    if not normalized or any(char not in "abcdefghijklmnopqrstuvwxyz0123456789._:-" for char in normalized):
        raise ValueError(f"{field_name} must be a lowercase capability token")
    return normalized


def _opaque(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=256)
    if any(character.isspace() for character in normalized) or "\x00" in normalized:
        raise ValueError(f"{field_name} must be an opaque reference")
    return normalized


def _endpoint(value: object) -> str:
    normalized = bounded_text(value, field_name="network_endpoint", maximum=512)
    parsed = urlsplit(normalized)
    if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password or not parsed.hostname:
        raise ValueError("network endpoints must be explicit HTTP(S) origins without credentials")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError("network endpoints must not contain a path, query, or fragment")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("network endpoint port is invalid") from exc
    host = parsed.hostname.lower().rstrip(".")
    if not host or "*" in host:
        raise ValueError("network endpoint host must not contain wildcards")
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    suffix = "" if port is None else f":{port}"
    return f"{parsed.scheme}://{host}{suffix}"


@dataclass(frozen=True)
class ToolSpec:
    """Host-owned immutable executable identity and argument contract."""

    tool_id: str
    executable: str
    executable_digest: str
    allowed_argument_prefixes: tuple[tuple[str, ...], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "tool_id", _token(self.tool_id, field_name="tool_id"))
        executable = bounded_text(self.executable, field_name="tool_executable", maximum=4096)
        if not os.path.isabs(executable) or "\x00" in executable:
            raise ValueError("tool executable must be an absolute path")
        object.__setattr__(self, "executable", executable)
        object.__setattr__(self, "executable_digest", sha256_digest(self.executable_digest, field_name="tool_executable_digest"))
        prefixes: list[tuple[str, ...]] = []
        for prefix in self.allowed_argument_prefixes:
            values = tuple(bounded_text(value, field_name="tool_argument", maximum=4096) for value in prefix)
            if any("\x00" in value for value in values):
                raise ValueError("tool arguments must not contain NUL")
            prefixes.append(values)
        object.__setattr__(self, "allowed_argument_prefixes", tuple(prefixes))

    def verify_executable(self) -> None:
        path = Path(self.executable)
        if not path.is_file() or not os.access(path, os.X_OK):
            raise CapabilityPolicyError("tool_unavailable", "allowlisted tool executable is unavailable")
        try:
            observed = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            raise CapabilityPolicyError("tool_unreadable", "allowlisted tool executable cannot be measured") from exc
        if observed != self.executable_digest:
            raise CapabilityPolicyError("tool_digest_mismatch", "allowlisted tool executable identity changed")

    def validate_arguments(self, arguments: Iterable[str]) -> tuple[str, ...]:
        if isinstance(arguments, (str, bytes)):
            raise CapabilityPolicyError("tool_argument_invalid", "tool arguments must be an argument sequence, not shell text")
        normalized = tuple(bounded_text(value, field_name="tool_argument", maximum=4096) for value in arguments)
        if any("\x00" in value for value in normalized):
            raise CapabilityPolicyError("tool_argument_invalid", "tool arguments must not contain NUL")
        if self.allowed_argument_prefixes and not any(normalized[:len(prefix)] == prefix for prefix in self.allowed_argument_prefixes):
            raise CapabilityPolicyError("tool_arguments_denied", "tool arguments do not match the host-owned allow-list")
        return normalized


@dataclass(frozen=True)
class ToolGrant:
    """Public tool identity; executable paths remain host-side policy data."""

    tool_id: str
    executable_digest: str
    arguments_digest: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "tool_id", _token(self.tool_id, field_name="tool_id"))
        object.__setattr__(self, "executable_digest", sha256_digest(self.executable_digest, field_name="tool_executable_digest"))
        object.__setattr__(self, "arguments_digest", sha256_digest(self.arguments_digest, field_name="tool_arguments_digest"))

    def to_dict(self) -> dict[str, str]:
        return {
            "tool_id": self.tool_id,
            "executable_digest": self.executable_digest,
            "arguments_digest": self.arguments_digest,
        }


@dataclass(frozen=True)
class SecretReference:
    """Opaque, short-lived secret handle; it is never the secret value."""

    reference_id: str
    expires_at: datetime
    max_reads: int = 1

    def __post_init__(self) -> None:
        reference = _opaque(self.reference_id, field_name="secret_reference")
        if not reference.startswith("secret:"):
            raise ValueError("secret references must use the secret: namespace")
        object.__setattr__(self, "reference_id", reference)
        if isinstance(self.expires_at, str):
            object.__setattr__(self, "expires_at", datetime.fromisoformat(self.expires_at))
        if self.expires_at.tzinfo is None:
            raise ValueError("secret reference expiry must be timezone-aware")
        object.__setattr__(self, "expires_at", self.expires_at.astimezone(UTC))
        if isinstance(self.max_reads, bool) or not isinstance(self.max_reads, int) or not 0 < self.max_reads <= 16:
            raise ValueError("secret reference max_reads must be between 1 and 16")

    def to_dict(self) -> dict[str, object]:
        return {
            "reference_id": self.reference_id,
            "expires_at": self.expires_at.isoformat(),
            "max_reads": self.max_reads,
        }


@dataclass(frozen=True)
class CapabilityDecision:
    """Effective capabilities and mediated public grants for one attempt."""

    requested: frozenset[str]
    effective: frozenset[str]
    denied: frozenset[str]
    network_endpoints: tuple[str, ...] = ()
    tool_grants: tuple[ToolGrant, ...] = ()
    secret_refs: tuple[SecretReference, ...] = ()
    schema_version: str = CAPABILITY_POLICY_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != CAPABILITY_POLICY_SCHEMA_VERSION:
            raise ValueError(f"unsupported capability decision schema {self.schema_version!r}")
        object.__setattr__(self, "requested", frozenset(_token(value, field_name="requested_capability") for value in self.requested))
        object.__setattr__(self, "effective", frozenset(_token(value, field_name="effective_capability") for value in self.effective))
        object.__setattr__(self, "denied", frozenset(_token(value, field_name="denied_capability") for value in self.denied))
        if not self.effective <= self.requested:
            raise ValueError("effective capabilities must be declared capabilities")
        if self.denied != self.requested - self.effective:
            raise ValueError("denied capabilities must be the undeclared effective remainder")
        object.__setattr__(self, "network_endpoints", tuple(sorted({_endpoint(value) for value in self.network_endpoints})))
        object.__setattr__(self, "tool_grants", tuple(self.tool_grants))
        if any(not isinstance(value, ToolGrant) for value in self.tool_grants):
            raise TypeError("tool_grants must contain ToolGrant records")
        raw_references = tuple(self.secret_refs)
        if any(not isinstance(value, SecretReference) for value in raw_references):
            raise TypeError("secret_refs must contain SecretReference records")
        references = tuple(sorted(raw_references, key=lambda item: item.reference_id))
        object.__setattr__(self, "secret_refs", references)
        if len({value.reference_id for value in references}) != len(references):
            raise ValueError("secret_refs must not contain duplicate references")

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "requested": sorted(self.requested),
            "effective": sorted(self.effective),
            "denied": sorted(self.denied),
            "network_endpoints": list(self.network_endpoints),
            "tool_grants": [item.to_dict() for item in self.tool_grants],
            "secret_refs": [item.to_dict() for item in self.secret_refs],
        }


@dataclass(frozen=True)
class CapabilityPolicy:
    """Host allow-lists for network origins, tools, and secret references."""

    allowed_network_endpoints: frozenset[str] = frozenset()
    tools: Mapping[str, ToolSpec] = field(default_factory=dict)
    allow_secret_references: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "allowed_network_endpoints", frozenset(_endpoint(value) for value in self.allowed_network_endpoints))
        tool_map = dict(self.tools or {})
        if any(not isinstance(value, ToolSpec) or key != value.tool_id for key, value in tool_map.items()):
            raise ValueError("tools must map tool IDs to matching ToolSpec records")
        object.__setattr__(self, "tools", MappingProxyType(dict(sorted(tool_map.items()))))
        if not isinstance(self.allow_secret_references, bool):
            raise TypeError("allow_secret_references must be boolean")

    def resolve(
        self,
        descriptor: PluginDescriptor,
        decision: PluginTrustDecision,
        *,
        network_endpoints: Iterable[str] = (),
        tool_requests: Mapping[str, Iterable[str]] | None = None,
        secret_refs: Iterable[SecretReference] = (),
        now: datetime | None = None,
    ) -> CapabilityDecision:
        if not isinstance(descriptor, PluginDescriptor) or not isinstance(decision, PluginTrustDecision):
            raise TypeError("descriptor and decision are required plugin contracts")
        if descriptor.plugin_id != decision.plugin_id:
            raise CapabilityPolicyError("decision_identity_mismatch", "trust decision does not belong to the plugin descriptor")
        requested = frozenset(descriptor.capabilities)
        effective = frozenset(decision.effective_capabilities)
        if not effective <= requested:
            raise CapabilityPolicyError("decision_capability_mismatch", "trust decision grants an undeclared capability")
        denied = frozenset(requested - effective)
        endpoints = tuple(sorted({_endpoint(value) for value in network_endpoints}))
        if endpoints and "network" not in effective:
            raise CapabilityPolicyError("network_not_granted", "network endpoints require the effective network capability")
        if any(value not in self.allowed_network_endpoints for value in endpoints):
            raise CapabilityPolicyError("network_endpoint_denied", "network endpoint is not in the host allow-list")
        grants: list[ToolGrant] = []
        for tool_id, arguments in (tool_requests or {}).items():
            normalized_id = _token(tool_id, field_name="tool_id")
            if "tool" not in effective and "subprocess" not in effective:
                raise CapabilityPolicyError("tool_not_granted", "tool invocation requires an effective tool capability")
            tool = self.tools.get(normalized_id)
            if tool is None:
                raise CapabilityPolicyError("tool_denied", "tool ID is not in the host allow-list")
            tool.verify_executable()
            normalized_arguments = tool.validate_arguments(arguments)
            grants.append(ToolGrant(
                tool_id=tool.tool_id,
                executable_digest=tool.executable_digest,
                arguments_digest=document_digest({"arguments": list(normalized_arguments)}),
            ))
        references = tuple(secret_refs)
        if references:
            if "secret_reference" not in effective or not self.allow_secret_references:
                raise CapabilityPolicyError("secret_reference_denied", "secret references are not enabled by policy")
            if any(not isinstance(item, SecretReference) for item in references):
                raise CapabilityPolicyError("secret_reference_invalid", "secret grants must be SecretReference records")
            current = now or datetime.now(UTC)
            if current.tzinfo is None:
                raise ValueError("now must be timezone-aware")
            if any(item.expires_at <= current.astimezone(UTC) for item in references):
                raise CapabilityPolicyError("secret_reference_expired", "a secret reference is expired")
        return CapabilityDecision(
            requested=requested,
            effective=effective,
            denied=denied,
            network_endpoints=endpoints,
            tool_grants=tuple(sorted(grants, key=lambda item: item.tool_id)),
            secret_refs=references,
        )


__all__ = [
    "CAPABILITY_POLICY_SCHEMA_VERSION",
    "CapabilityDecision",
    "CapabilityPolicy",
    "CapabilityPolicyError",
    "SecretReference",
    "ToolGrant",
    "ToolSpec",
]
