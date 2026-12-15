"""Parent-owned mediated artifact access for isolated execution.

The objects in this module are deliberately *locators*, not filesystem
paths.  A composition root may bind the opaque locators to a content store or
an attempt workspace, but an isolated plugin receives only the serialized
records.  The callbacks held by :class:`ArtifactAccessBroker` remain in the
parent process and are never serialized into a protocol request.
"""

from __future__ import annotations

import hashlib
import posixpath
import re
import secrets
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    document_digest,
    nonnegative_integer,
    optional_bounded_text,
    positive_integer,
    sha256_digest,
)
from atlas.plugins.contracts import (
    MAX_DERIVED_ARTIFACT_BYTES,
    MAX_PLUGIN_READ_BYTES,
    DerivedArtifactRef,
    PluginDescriptor,
)

from .base import WorkOutputRef, WorkSpec


ARTIFACT_ACCESS_SCHEMA_VERSION = "1.0"
MAX_ARTIFACT_HANDLES = 1024
MAX_GRANT_CAPABILITIES = 64
MAX_OUTPUT_FILES = 1024
MAX_LOGICAL_NAME_LENGTH = 4096
_OPAQUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,255}$")
_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,127}$")


class ArtifactAccessError(RuntimeError):
    """A bounded, fail-closed mediated-access error."""

    def __init__(self, code: str, reason: str) -> None:
        self.code = code
        self.reason = reason
        super().__init__(f"{code}: {reason}")


def _opaque(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=256)
    if _OPAQUE_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be an opaque scoped reference")
    return normalized


def _token(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=128)
    if _TOKEN_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be a lowercase contract token")
    return normalized


def _network_origin(value: object) -> str:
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


def _timestamp(value: object, *, field_name: str) -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"{field_name} must be an ISO-8601 timestamp") from exc
    return aware_utc(value, field_name=field_name)


def _logical_name(value: object) -> str:
    normalized = bounded_text(value, field_name="logical_name", maximum=MAX_LOGICAL_NAME_LENGTH)
    if "\\" in normalized or normalized.startswith("/") or ":" in normalized:
        raise ArtifactAccessError("logical_name_invalid", "logical output names must be relative")
    canonical = posixpath.normpath(normalized)
    if canonical in {"", ".", ".."} or canonical.startswith("../"):
        raise ArtifactAccessError("logical_name_invalid", "logical output name escapes its grant")
    if any(part in {"", ".", ".."} for part in canonical.split("/")):
        raise ArtifactAccessError("logical_name_invalid", "logical output name contains an invalid component")
    return canonical


@dataclass(frozen=True)
class ContentHandle:
    """Opaque, read-only locator for one immutable WorkSpec input."""

    handle_id: str
    attempt_id: str
    fencing_token: str
    reference_id: str
    identity_kind: str
    identity_digest: str
    size_bytes: int
    content_type: str | None
    expires_at: datetime
    max_read_bytes: int
    schema_version: str = ARTIFACT_ACCESS_SCHEMA_VERSION

    def __post_init__(self) -> None:
        for field_name in ("handle_id", "attempt_id", "fencing_token", "reference_id"):
            object.__setattr__(self, field_name, _opaque(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "identity_kind", _token(self.identity_kind, field_name="identity_kind"))
        object.__setattr__(self, "identity_digest", sha256_digest(self.identity_digest, field_name="identity_digest"))
        object.__setattr__(self, "size_bytes", nonnegative_integer(self.size_bytes, field_name="size_bytes"))
        object.__setattr__(self, "content_type", optional_bounded_text(self.content_type, field_name="content_type", maximum=256))
        object.__setattr__(self, "expires_at", _timestamp(self.expires_at, field_name="expires_at"))
        object.__setattr__(self, "max_read_bytes", positive_integer(self.max_read_bytes, field_name="max_read_bytes"))
        if self.max_read_bytes > MAX_PLUGIN_READ_BYTES:
            raise ValueError("max_read_bytes exceeds the plugin input bound")
        if self.schema_version != ARTIFACT_ACCESS_SCHEMA_VERSION:
            raise ValueError(f"unsupported content handle schema {self.schema_version!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "handle_id": self.handle_id,
            "attempt_id": self.attempt_id,
            "fencing_token": self.fencing_token,
            "reference_id": self.reference_id,
            "identity_kind": self.identity_kind,
            "identity_digest": self.identity_digest,
            "size_bytes": self.size_bytes,
            "content_type": self.content_type,
            "expires_at": self.expires_at.isoformat(),
            "max_read_bytes": self.max_read_bytes,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ContentHandle":
        allowed = {
            "schema_version", "handle_id", "attempt_id", "fencing_token", "reference_id",
            "identity_kind", "identity_digest", "size_bytes", "content_type", "expires_at",
            "max_read_bytes",
        }
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"unknown content handle fields: {unknown}")
        return cls(
            schema_version=payload.get("schema_version", ARTIFACT_ACCESS_SCHEMA_VERSION),
            handle_id=payload["handle_id"],
            attempt_id=payload["attempt_id"],
            fencing_token=payload["fencing_token"],
            reference_id=payload["reference_id"],
            identity_kind=payload["identity_kind"],
            identity_digest=payload["identity_digest"],
            size_bytes=payload["size_bytes"],
            content_type=payload.get("content_type"),
            expires_at=payload["expires_at"],
            max_read_bytes=payload["max_read_bytes"],
        )


@dataclass(frozen=True)
class OutputWorkspaceGrant:
    """Opaque capability for one attempt-owned output workspace."""

    grant_id: str
    workspace_id: str
    attempt_id: str
    fencing_token: str
    expires_at: datetime
    max_output_bytes: int
    max_output_files: int = MAX_OUTPUT_FILES
    schema_version: str = ARTIFACT_ACCESS_SCHEMA_VERSION

    def __post_init__(self) -> None:
        for field_name in ("grant_id", "workspace_id", "attempt_id", "fencing_token"):
            object.__setattr__(self, field_name, _opaque(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "expires_at", _timestamp(self.expires_at, field_name="expires_at"))
        object.__setattr__(self, "max_output_bytes", nonnegative_integer(self.max_output_bytes, field_name="max_output_bytes"))
        object.__setattr__(self, "max_output_files", nonnegative_integer(self.max_output_files, field_name="max_output_files"))
        if self.max_output_files > MAX_OUTPUT_FILES:
            raise ValueError("max_output_files exceeds the mediated output bound")
        if self.schema_version != ARTIFACT_ACCESS_SCHEMA_VERSION:
            raise ValueError(f"unsupported workspace grant schema {self.schema_version!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "grant_id": self.grant_id,
            "workspace_id": self.workspace_id,
            "attempt_id": self.attempt_id,
            "fencing_token": self.fencing_token,
            "expires_at": self.expires_at.isoformat(),
            "max_output_bytes": self.max_output_bytes,
            "max_output_files": self.max_output_files,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "OutputWorkspaceGrant":
        allowed = {
            "schema_version", "grant_id", "workspace_id", "attempt_id", "fencing_token",
            "expires_at", "max_output_bytes", "max_output_files",
        }
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"unknown output workspace fields: {unknown}")
        return cls(
            schema_version=payload.get("schema_version", ARTIFACT_ACCESS_SCHEMA_VERSION),
            grant_id=payload["grant_id"],
            workspace_id=payload["workspace_id"],
            attempt_id=payload["attempt_id"],
            fencing_token=payload["fencing_token"],
            expires_at=payload["expires_at"],
            max_output_bytes=payload["max_output_bytes"],
            max_output_files=payload.get("max_output_files", MAX_OUTPUT_FILES),
        )


@dataclass(frozen=True)
class CapabilityGrant:
    """Attempt-scoped, non-transferable capability projection.

    The constructor is useful for decoding host-issued records, but a plugin
    result is never allowed to introduce one.  The broker is the only owner of
    active grants and checks the attempt, fencing token, expiry, and immutable
    handle set before every operation.
    """

    grant_id: str
    attempt_id: str
    fencing_token: str
    plugin_id: str
    capabilities: tuple[str, ...]
    input_handle_ids: tuple[str, ...]
    output_workspace_id: str
    issued_at: datetime
    expires_at: datetime
    non_transferable: bool = True
    network_endpoints: tuple[str, ...] = ()
    tool_grants: tuple[str, ...] = ()
    secret_refs: tuple[str, ...] = ()
    schema_version: str = ARTIFACT_ACCESS_SCHEMA_VERSION
    grant_digest: str = field(init=False)

    def __post_init__(self) -> None:
        for field_name in ("grant_id", "attempt_id", "fencing_token", "output_workspace_id"):
            object.__setattr__(self, field_name, _opaque(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "plugin_id", _token(self.plugin_id, field_name="plugin_id"))
        capabilities = tuple(sorted({_token(value, field_name="capability") for value in self.capabilities}))
        if len(capabilities) > MAX_GRANT_CAPABILITIES:
            raise ValueError("capabilities exceed the mediated grant bound")
        object.__setattr__(self, "capabilities", capabilities)
        handles = tuple(_opaque(value, field_name="input_handle_id") for value in self.input_handle_ids)
        if len(handles) > MAX_ARTIFACT_HANDLES or len(set(handles)) != len(handles):
            raise ValueError("input_handle_ids must be unique and bounded")
        object.__setattr__(self, "input_handle_ids", handles)
        network = tuple(sorted({_network_origin(value) for value in self.network_endpoints}))
        tools = tuple(sorted({_token(value, field_name="tool_grant") for value in self.tool_grants}))
        secrets = tuple(sorted({_opaque(value, field_name="secret_ref") for value in self.secret_refs}))
        if any(not value.startswith("secret:") for value in secrets):
            raise ValueError("secret_refs must use the secret: namespace")
        object.__setattr__(self, "network_endpoints", network)
        object.__setattr__(self, "tool_grants", tools)
        object.__setattr__(self, "secret_refs", secrets)
        if network and "network" not in capabilities:
            raise ValueError("network endpoints require the network capability")
        if tools and not ({"tool", "subprocess"} & set(capabilities)):
            raise ValueError("tool grants require the tool or subprocess capability")
        if secrets and "secret_reference" not in capabilities:
            raise ValueError("secret references require the secret_reference capability")
        issued = _timestamp(self.issued_at, field_name="issued_at")
        expires = _timestamp(self.expires_at, field_name="expires_at")
        if expires <= issued:
            raise ValueError("grant expiry must be after issuance")
        object.__setattr__(self, "issued_at", issued)
        object.__setattr__(self, "expires_at", expires)
        if self.non_transferable is not True:
            raise ValueError("capability grants must be non-transferable")
        if self.schema_version != ARTIFACT_ACCESS_SCHEMA_VERSION:
            raise ValueError(f"unsupported capability grant schema {self.schema_version!r}")
        object.__setattr__(self, "grant_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "grant_id": self.grant_id,
            "attempt_id": self.attempt_id,
            "fencing_token": self.fencing_token,
            "plugin_id": self.plugin_id,
            "capabilities": list(self.capabilities),
            "input_handle_ids": list(self.input_handle_ids),
            "output_workspace_id": self.output_workspace_id,
            "issued_at": self.issued_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "non_transferable": self.non_transferable,
            "network_endpoints": list(self.network_endpoints),
            "tool_grants": list(self.tool_grants),
            "secret_refs": list(self.secret_refs),
        }

    def to_dict(self) -> dict[str, Any]:
        result = self._unsigned_dict()
        result["grant_digest"] = self.grant_digest
        return result

    def allows(self, capability: str) -> bool:
        return capability in self.capabilities

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "CapabilityGrant":
        allowed = {
            "schema_version", "grant_id", "attempt_id", "fencing_token", "plugin_id", "capabilities",
            "input_handle_ids", "output_workspace_id", "issued_at", "expires_at", "non_transferable",
            "network_endpoints", "tool_grants", "secret_refs", "grant_digest",
        }
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"unknown capability grant fields: {unknown}")
        result = cls(
            schema_version=payload.get("schema_version", ARTIFACT_ACCESS_SCHEMA_VERSION),
            grant_id=payload["grant_id"],
            attempt_id=payload["attempt_id"],
            fencing_token=payload["fencing_token"],
            plugin_id=payload["plugin_id"],
            capabilities=tuple(payload["capabilities"]),
            input_handle_ids=tuple(payload["input_handle_ids"]),
            output_workspace_id=payload["output_workspace_id"],
            issued_at=payload["issued_at"],
            expires_at=payload["expires_at"],
            non_transferable=payload.get("non_transferable", True),
            network_endpoints=tuple(payload.get("network_endpoints", ())),
            tool_grants=tuple(payload.get("tool_grants", ())),
            secret_refs=tuple(payload.get("secret_refs", ())),
        )
        if payload.get("grant_digest") != result.grant_digest:
            raise ValueError("capability grant digest does not match its canonical content")
        return result


@dataclass(frozen=True)
class ArtifactAccessBundle:
    """All host-issued artifact records for one isolated invocation."""

    input_handles: tuple[ContentHandle, ...]
    output_workspace: OutputWorkspaceGrant
    capability_grant: CapabilityGrant

    def __post_init__(self) -> None:
        if any(not isinstance(item, ContentHandle) for item in self.input_handles):
            raise TypeError("input_handles must contain ContentHandle records")
        if not isinstance(self.output_workspace, OutputWorkspaceGrant):
            raise TypeError("output_workspace must be an OutputWorkspaceGrant")
        if not isinstance(self.capability_grant, CapabilityGrant):
            raise TypeError("capability_grant must be a CapabilityGrant")
        if len(self.input_handles) > MAX_ARTIFACT_HANDLES:
            raise ValueError("input handle count exceeds the mediated bound")
        identities = tuple(handle.reference_id for handle in self.input_handles)
        if len(set(identities)) != len(identities):
            raise ValueError("input handles must not duplicate a WorkSpec reference")
        if self.capability_grant.output_workspace_id != self.output_workspace.workspace_id:
            raise ValueError("capability grant workspace does not match the workspace record")
        if set(self.capability_grant.input_handle_ids) != {handle.handle_id for handle in self.input_handles}:
            raise ValueError("capability grant handle set does not match the input handles")

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_handles": [handle.to_dict() for handle in self.input_handles],
            "output_workspace": self.output_workspace.to_dict(),
            "capability_grant": self.capability_grant.to_dict(),
        }


ContentReader = Callable[[str, int], Awaitable[bytes]]
DerivedWriter = Callable[[bytes, str, str, str], Awaitable[DerivedArtifactRef]]
TokenFactory = Callable[[], str]


@dataclass(frozen=True)
class MediatedOutput:
    """A derived artifact receipt still bound to its attempt workspace."""

    artifact: DerivedArtifactRef
    workspace_id: str
    attempt_id: str
    grant_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.artifact, DerivedArtifactRef):
            raise TypeError("artifact must be a DerivedArtifactRef")
        for field_name in ("workspace_id", "attempt_id", "grant_id"):
            object.__setattr__(self, field_name, _opaque(getattr(self, field_name), field_name=field_name))

    def to_work_output_ref(self, *, reference_id: str, content_type: str) -> WorkOutputRef:
        return WorkOutputRef(
            reference_id=reference_id,
            identity_digest=self.artifact.content_ref.removeprefix("sha256:"),
            size_bytes=self.artifact.size_bytes,
            content_type=content_type,
            logical_name=self.artifact.logical_name,
            workspace_id=self.workspace_id,
        )


class ArtifactAccessBroker:
    """Host-side broker for opaque input reads and derived output writes."""

    def __init__(
        self,
        *,
        reader: ContentReader,
        writer: DerivedWriter | None = None,
        token_factory: TokenFactory | None = None,
    ) -> None:
        if not callable(reader):
            raise TypeError("reader must be callable")
        if writer is not None and not callable(writer):
            raise TypeError("writer must be callable")
        self._reader = reader
        self._writer = writer
        self._token_factory = token_factory or (lambda: secrets.token_hex(16))
        self._bundles: dict[str, ArtifactAccessBundle] = {}
        self._handles: dict[str, ContentHandle] = {}
        self._grants: dict[str, CapabilityGrant] = {}
        self._workspaces: dict[str, OutputWorkspaceGrant] = {}
        self._output_usage: dict[str, tuple[int, int]] = {}

    def _new_token(self) -> str:
        for _ in range(32):
            token = _opaque(self._token_factory(), field_name="opaque_token")
            if token not in self._handles and token not in self._grants and token not in self._workspaces:
                return token
        raise ArtifactAccessError("token_collision", "opaque token factory did not produce a fresh locator")

    def issue(
        self,
        spec: WorkSpec,
        descriptor: PluginDescriptor,
        *,
        workspace_id: str,
        granted_capabilities: Iterable[str],
        now: datetime | None = None,
        ttl_seconds: int = 300,
        max_read_bytes: int = MAX_PLUGIN_READ_BYTES,
        max_output_files: int = MAX_OUTPUT_FILES,
        network_endpoints: Iterable[str] = (),
        tool_grants: Iterable[str] = (),
        secret_refs: Iterable[str] = (),
    ) -> ArtifactAccessBundle:
        """Issue an immutable bundle from host policy, never from plugin text."""

        if not isinstance(spec, WorkSpec) or not isinstance(descriptor, PluginDescriptor):
            raise TypeError("spec and descriptor are required contract records")
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be a positive integer")
        normalized_now = aware_utc(now or datetime.now(UTC), field_name="now")
        expires_at = normalized_now + timedelta(seconds=ttl_seconds)
        normalized_workspace = _opaque(workspace_id, field_name="workspace_id")
        if max_output_files > MAX_OUTPUT_FILES:
            raise ValueError("max_output_files exceeds the mediated output bound")
        declared = set(descriptor.capabilities)
        granted = tuple(sorted({_token(value, field_name="granted_capability") for value in granted_capabilities}))
        if set(granted) - declared:
            raise ArtifactAccessError("capability_not_declared", "host grant contains a capability absent from the descriptor")
        normalized_network = tuple(sorted({bounded_text(value, field_name="network_endpoint", maximum=512) for value in network_endpoints}))
        normalized_tools = tuple(sorted({bounded_text(value, field_name="tool_grant", maximum=256) for value in tool_grants}))
        normalized_secrets = tuple(sorted({bounded_text(value, field_name="secret_ref", maximum=256) for value in secret_refs}))
        if normalized_network and "network" not in granted:
            raise ArtifactAccessError("capability_not_granted", "network endpoints require an effective network capability")
        if normalized_tools and not ({"tool", "subprocess"} & set(granted)):
            raise ArtifactAccessError("capability_not_granted", "tool grants require an effective tool capability")
        if normalized_secrets and "secret_reference" not in granted:
            raise ArtifactAccessError("capability_not_granted", "secret references require an effective secret capability")
        handles = tuple(
            ContentHandle(
                handle_id=self._new_token(),
                attempt_id=spec.attempt_id,
                fencing_token=spec.fencing_token,
                reference_id=reference.reference_id,
                identity_kind=reference.identity_kind,
                identity_digest=reference.identity_digest,
                size_bytes=reference.size_bytes,
                content_type=reference.content_type,
                expires_at=expires_at,
                max_read_bytes=min(max_read_bytes, MAX_PLUGIN_READ_BYTES),
            )
            for reference in spec.input_refs
        )
        workspace = OutputWorkspaceGrant(
            grant_id=self._new_token(),
            workspace_id=normalized_workspace,
            attempt_id=spec.attempt_id,
            fencing_token=spec.fencing_token,
            expires_at=expires_at,
            max_output_bytes=spec.resource_budget.max_output_bytes,
            max_output_files=max_output_files,
        )
        grant = CapabilityGrant(
            grant_id=self._new_token(),
            attempt_id=spec.attempt_id,
            fencing_token=spec.fencing_token,
            plugin_id=descriptor.plugin_id,
            capabilities=granted,
            input_handle_ids=tuple(handle.handle_id for handle in handles),
            output_workspace_id=workspace.workspace_id,
            issued_at=normalized_now,
            expires_at=expires_at,
            network_endpoints=normalized_network,
            tool_grants=normalized_tools,
            secret_refs=normalized_secrets,
        )
        bundle = ArtifactAccessBundle(handles, workspace, grant)
        self._bundles[grant.grant_id] = bundle
        self._grants[grant.grant_id] = grant
        self._workspaces[workspace.grant_id] = workspace
        for handle in handles:
            self._handles[handle.handle_id] = handle
        self._output_usage[grant.grant_id] = (0, 0)
        return bundle

    def _grant_for(self, grant: CapabilityGrant | str, *, attempt_id: str, fencing_token: str, now: datetime) -> CapabilityGrant:
        grant_id = grant.grant_id if isinstance(grant, CapabilityGrant) else _opaque(grant, field_name="grant_id")
        active = self._grants.get(grant_id)
        if active is None or (isinstance(grant, CapabilityGrant) and grant.grant_digest != active.grant_digest):
            raise ArtifactAccessError("grant_unknown", "capability grant is not active")
        if active.attempt_id != attempt_id or active.fencing_token != fencing_token:
            raise ArtifactAccessError("grant_identity_mismatch", "capability grant is bound to another attempt")
        if now >= active.expires_at:
            raise ArtifactAccessError("grant_expired", "capability grant has expired")
        return active

    async def read_input(
        self,
        grant: CapabilityGrant | str,
        handle_id: str,
        *,
        attempt_id: str,
        fencing_token: str,
        max_bytes: int | None = None,
        now: datetime | None = None,
    ) -> bytes:
        """Read bytes by an active input handle and verify its digest."""

        normalized_now = aware_utc(now or datetime.now(UTC), field_name="now")
        active = self._grant_for(grant, attempt_id=attempt_id, fencing_token=fencing_token, now=normalized_now)
        if not active.allows("filesystem_read"):
            raise ArtifactAccessError("capability_not_granted", "filesystem_read is not granted")
        handle = self._handles.get(_opaque(handle_id, field_name="handle_id"))
        if handle is None or handle.handle_id not in active.input_handle_ids:
            raise ArtifactAccessError("handle_not_granted", "input handle is not part of this grant")
        if handle.attempt_id != attempt_id or handle.fencing_token != fencing_token:
            raise ArtifactAccessError("handle_identity_mismatch", "input handle is bound to another attempt")
        if normalized_now >= handle.expires_at:
            raise ArtifactAccessError("handle_expired", "input handle has expired")
        limit = handle.max_read_bytes if max_bytes is None else max_bytes
        if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= handle.max_read_bytes:
            raise ArtifactAccessError("read_bound_invalid", "requested read exceeds the handle bound")
        reader_limit = min(limit, max(1, handle.size_bytes))
        data = await self._reader(handle.reference_id, reader_limit)
        if not isinstance(data, bytes):
            raise ArtifactAccessError("reader_contract", "content reader did not return bytes")
        if len(data) > limit or len(data) > handle.size_bytes:
            raise ArtifactAccessError("read_bound_exceeded", "content reader exceeded the mediated bound")
        if hashlib.sha256(data).hexdigest() != handle.identity_digest:
            raise ArtifactAccessError("content_digest_mismatch", "content bytes do not match the issued identity")
        return data

    async def write_derived(
        self,
        grant: CapabilityGrant | str,
        data: bytes,
        *,
        attempt_id: str,
        fencing_token: str,
        media_type: str,
        logical_name: str,
        now: datetime | None = None,
    ) -> MediatedOutput:
        """Write derived bytes through the host writer and bound workspace."""

        if not isinstance(data, bytes):
            raise TypeError("derived data must be bytes")
        if len(data) > MAX_DERIVED_ARTIFACT_BYTES:
            raise ArtifactAccessError("output_bound_exceeded", "derived data exceeds the plugin output bound")
        normalized_media_type = bounded_text(media_type, field_name="media_type", maximum=256)
        normalized_name = _logical_name(logical_name)
        normalized_now = aware_utc(now or datetime.now(UTC), field_name="now")
        active = self._grant_for(grant, attempt_id=attempt_id, fencing_token=fencing_token, now=normalized_now)
        if not active.allows("derived_content_write"):
            raise ArtifactAccessError("capability_not_granted", "derived_content_write is not granted")
        bundle = self._bundles[active.grant_id]
        workspace = bundle.output_workspace
        used_bytes, used_files = self._output_usage[active.grant_id]
        if used_bytes + len(data) > workspace.max_output_bytes:
            raise ArtifactAccessError("output_budget_exceeded", "derived output exceeds the attempt budget")
        if used_files >= workspace.max_output_files:
            raise ArtifactAccessError("output_files_exceeded", "derived output file count exceeds the attempt budget")
        if self._writer is None:
            raise ArtifactAccessError("writer_unavailable", "derived content writer is not wired")
        artifact = await self._writer(data, normalized_media_type, normalized_name, workspace.workspace_id)
        if not isinstance(artifact, DerivedArtifactRef) or artifact.size_bytes != len(data):
            raise ArtifactAccessError("writer_contract", "derived writer returned an invalid receipt")
        self._output_usage[active.grant_id] = (used_bytes + len(data), used_files + 1)
        return MediatedOutput(
            artifact=artifact,
            workspace_id=workspace.workspace_id,
            attempt_id=attempt_id,
            grant_id=active.grant_id,
        )

    def revoke(self, grant: CapabilityGrant | str) -> None:
        grant_id = grant.grant_id if isinstance(grant, CapabilityGrant) else _opaque(grant, field_name="grant_id")
        active = self._grants.pop(grant_id, None)
        if active is None:
            return
        bundle = self._bundles.pop(grant_id, None)
        self._output_usage.pop(grant_id, None)
        if bundle is not None:
            self._workspaces.pop(bundle.output_workspace.grant_id, None)
            for handle in bundle.input_handles:
                self._handles.pop(handle.handle_id, None)


__all__ = [
    "ARTIFACT_ACCESS_SCHEMA_VERSION",
    "ArtifactAccessBroker",
    "ArtifactAccessBundle",
    "ArtifactAccessError",
    "CapabilityGrant",
    "ContentHandle",
    "MediatedOutput",
    "OutputWorkspaceGrant",
]
