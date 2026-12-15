"""Strict, versioned wire contracts for isolated ATLAS plugins.

The transport is intentionally a small length-prefixed JSON protocol.  JSON
is used for the contract boundary because it is inspectable and has no object
deserialization authority; the framing and duplicate-key checks are strict so
the same bytes cannot acquire two interpretations.  A later process
supervisor may carry these frames over pipes or sockets without changing the
typed messages.
"""

from __future__ import annotations

import json
import math
import struct
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

from atlas.models.contracts import bounded_text, redact_text, sha256_digest

from .artifact_access import (
    ARTIFACT_ACCESS_SCHEMA_VERSION,
    ArtifactAccessBundle,
    CapabilityGrant,
    ContentHandle,
    OutputWorkspaceGrant,
)
from .base import WorkResult, WorkSpec


SUBPROCESS_PROTOCOL_MAJOR = 1
SUBPROCESS_PROTOCOL_MINOR = 0
SUBPROCESS_PROTOCOL_VERSION = f"{SUBPROCESS_PROTOCOL_MAJOR}.{SUBPROCESS_PROTOCOL_MINOR}"
MAX_PROTOCOL_FRAME_BYTES = 4 * 1024 * 1024
MAX_PROTOCOL_BUFFER_BYTES = MAX_PROTOCOL_FRAME_BYTES + 4
MAX_PROTOCOL_SEQUENCE = 1_000_000
MAX_PROTOCOL_EVIDENCE = 256
MAX_PROGRESS_STAGE_LENGTH = 128

_TOKEN_RE = r"^[a-z0-9][a-z0-9._:-]{0,127}$"
_OPAQUE_RE = r"^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,255}$"
_MESSAGE_TYPES = frozenset(
    {
        "host_hello",
        "plugin_hello",
        "accept",
        "request",
        "progress",
        "result",
        "error",
        "cancel",
        "cancel_ack",
    }
)
_MESSAGE_SHAPES: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "host_hello": (
        frozenset({"backend_id", "backend_version", "supported_protocols", "supported_spec_versions", "supported_result_versions", "supported_operation_versions"}),
        frozenset(),
    ),
    "plugin_hello": (
        frozenset({"plugin_id", "plugin_version", "descriptor_digest", "supported_protocols", "supported_operations", "declared_capabilities"}),
        frozenset(),
    ),
    "accept": (
        frozenset({"selected_protocol", "plugin_id", "plugin_version", "descriptor_digest", "work_id", "spec_digest", "operation_id", "operation_version", "accepted_capabilities"}),
        frozenset(),
    ),
    "request": (
        frozenset({"work_spec", "plugin_id", "plugin_version", "descriptor_digest", "inputs", "capability_grant", "output_workspace"}),
        frozenset(),
    ),
    "progress": (
        frozenset({"work_id", "spec_digest", "attempt_id", "fencing_token", "processed", "total"}),
        frozenset({"stage"}),
    ),
    "result": (
        frozenset({"work_id", "spec_digest", "attempt_id", "fencing_token", "result", "evidence"}),
        frozenset(),
    ),
    "error": (
        frozenset({"work_id", "spec_digest", "attempt_id", "fencing_token", "code", "message", "fatal"}),
        frozenset(),
    ),
    "cancel": (
        frozenset({"work_id", "spec_digest", "attempt_id", "fencing_token", "reason", "idempotency_key"}),
        frozenset(),
    ),
    "cancel_ack": (
        frozenset({"work_id", "spec_digest", "attempt_id", "fencing_token", "status"}),
        frozenset({"error_code", "message"}),
    ),
}


class ProtocolError(ValueError):
    """Bounded protocol rejection with no lifecycle side effect."""

    def __init__(self, code: str, reason: str) -> None:
        self.code = code
        self.reason = reason
        super().__init__(f"{code}: {reason}")


def _token(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=128)
    import re

    if re.fullmatch(_TOKEN_RE, normalized) is None:
        raise ProtocolError("invalid_token", f"{field_name} is not a contract token")
    return normalized


def _opaque(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=256)
    import re

    if re.fullmatch(_OPAQUE_RE, normalized) is None:
        raise ProtocolError("invalid_opaque_reference", f"{field_name} is not an opaque reference")
    return normalized


def _sequence(value: object, *, field_name: str = "sequence") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_PROTOCOL_SEQUENCE:
        raise ProtocolError("invalid_sequence", f"{field_name} is outside its bounded range")
    return value


def _version_string(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=32)
    import re

    if re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){1,2}", normalized) is None:
        raise ProtocolError("invalid_version", f"{field_name} must use numeric version form")
    return normalized


def _safe_text(value: object, *, field_name: str, maximum: int = 2048) -> str:
    try:
        return redact_text(value, field_name=field_name, maximum=maximum)
    except ValueError as exc:
        raise ProtocolError("invalid_text", f"{field_name} is not bounded text") from exc


def _object(value: object, *, field_name: str, required: frozenset[str], optional: frozenset[str] = frozenset()) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ProtocolError("object_required", f"{field_name} must be an object")
    keys = {str(key) for key in value}
    unknown = sorted(keys - required - optional)
    missing = sorted(required - keys)
    if unknown:
        raise ProtocolError("unknown_fields", f"{field_name} contains unknown fields: {unknown}")
    if missing:
        raise ProtocolError("missing_fields", f"{field_name} is missing fields: {missing}")
    if any(not isinstance(key, str) for key in value):
        raise ProtocolError("invalid_field_name", f"{field_name} contains a non-string field name")
    return value


def _bounded_json(value: object, *, field_name: str = "payload", depth: int = 0) -> None:
    if depth > 16:
        raise ProtocolError("json_depth_exceeded", f"{field_name} exceeds the nesting bound")
    if value is None or isinstance(value, (str, bool, int)):
        if isinstance(value, str) and len(value) > 16 * 1024:
            raise ProtocolError("string_too_large", f"{field_name} contains oversized text")
        if isinstance(value, str) and any(0xD800 <= ord(char) <= 0xDFFF for char in value):
            raise ProtocolError("invalid_unicode", f"{field_name} contains an unpaired surrogate")
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ProtocolError("nonfinite_number", f"{field_name} contains a non-finite number")
        return
    if isinstance(value, Mapping):
        if len(value) > 4096:
            raise ProtocolError("object_too_large", f"{field_name} contains too many fields")
        for key, nested in value.items():
            if not isinstance(key, str) or not key or len(key) > 256:
                raise ProtocolError("invalid_field_name", f"{field_name} contains an invalid field name")
            _bounded_json(nested, field_name=f"{field_name}.{key}", depth=depth + 1)
        return
    if isinstance(value, (list, tuple)):
        if len(value) > 4096:
            raise ProtocolError("array_too_large", f"{field_name} contains too many items")
        for index, nested in enumerate(value):
            _bounded_json(nested, field_name=f"{field_name}[{index}]", depth=depth + 1)
        return
    raise ProtocolError("unsupported_json_value", f"{field_name} contains an unsupported value")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError("duplicate_field", f"duplicate JSON field {key!r}")
        result[key] = value
    return result


@dataclass(frozen=True)
class ProtocolVersion:
    """Explicit major/minor wire version."""

    major: int
    minor: int

    def __post_init__(self) -> None:
        if isinstance(self.major, bool) or not isinstance(self.major, int) or not 0 <= self.major <= 255:
            raise ProtocolError("invalid_version", "protocol major must be a bounded integer")
        if isinstance(self.minor, bool) or not isinstance(self.minor, int) or not 0 <= self.minor <= 255:
            raise ProtocolError("invalid_version", "protocol minor must be a bounded integer")

    @property
    def text(self) -> str:
        return f"{self.major}.{self.minor}"

    def to_dict(self) -> dict[str, int]:
        return {"major": self.major, "minor": self.minor}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ProtocolVersion":
        value = _object(payload, field_name="protocol_version", required=frozenset({"major", "minor"}))
        return cls(value["major"], value["minor"])


SUPPORTED_PROTOCOL_VERSION = ProtocolVersion(SUBPROCESS_PROTOCOL_MAJOR, SUBPROCESS_PROTOCOL_MINOR)


def negotiate_protocol_version(
    offered: Iterable[ProtocolVersion],
    supported: Iterable[ProtocolVersion] = (SUPPORTED_PROTOCOL_VERSION,),
) -> ProtocolVersion:
    offered_values = {ProtocolVersion(item.major, item.minor) for item in offered}
    supported_values = {ProtocolVersion(item.major, item.minor) for item in supported}
    common = offered_values & supported_values
    if not common:
        raise ProtocolError("protocol_version_mismatch", "no compatible subprocess protocol version")
    return max(common, key=lambda version: (version.major, version.minor))


@dataclass(frozen=True)
class ProtocolEvidence:
    """Bounded non-authoritative evidence attached to one result."""

    evidence_id: str
    kind: str
    digest: str
    summary: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "evidence_id", _opaque(self.evidence_id, field_name="evidence_id"))
        object.__setattr__(self, "kind", _token(self.kind, field_name="evidence_kind"))
        object.__setattr__(self, "digest", sha256_digest(self.digest, field_name="evidence_digest"))
        object.__setattr__(self, "summary", _safe_text(self.summary, field_name="evidence_summary", maximum=2048))

    def to_dict(self) -> dict[str, str]:
        return {
            "evidence_id": self.evidence_id,
            "kind": self.kind,
            "digest": self.digest,
            "summary": self.summary,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ProtocolEvidence":
        value = _object(payload, field_name="evidence", required=frozenset({"evidence_id", "kind", "digest", "summary"}))
        return cls(value["evidence_id"], value["kind"], value["digest"], value["summary"])


@dataclass(frozen=True)
class ProtocolMessage:
    """One strictly shaped, sequence-numbered protocol message."""

    message_type: str
    sequence: int
    payload: Mapping[str, Any]
    protocol: ProtocolVersion = SUPPORTED_PROTOCOL_VERSION

    def __post_init__(self) -> None:
        message_type = _token(self.message_type, field_name="message_type")
        if message_type not in _MESSAGE_TYPES:
            raise ProtocolError("unknown_message_type", f"unsupported protocol message {message_type!r}")
        object.__setattr__(self, "message_type", message_type)
        object.__setattr__(self, "sequence", _sequence(self.sequence))
        if not isinstance(self.protocol, ProtocolVersion):
            raise TypeError("protocol must be a ProtocolVersion")
        value = _object(self.payload, field_name=f"{message_type}.payload", **{
            "required": _MESSAGE_SHAPES[message_type][0],
            "optional": _MESSAGE_SHAPES[message_type][1],
        })
        _bounded_json(value, field_name=f"{message_type}.payload")
        object.__setattr__(self, "payload", dict(value))

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol": self.protocol.to_dict(),
            "type": self.message_type,
            "sequence": self.sequence,
            "payload": dict(self.payload),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ProtocolMessage":
        value = _object(payload, field_name="message", required=frozenset({"protocol", "type", "sequence", "payload"}))
        protocol_payload = _object(value["protocol"], field_name="message.protocol", required=frozenset({"major", "minor"}))
        return cls(
            message_type=value["type"],
            sequence=value["sequence"],
            payload=value["payload"],
            protocol=ProtocolVersion.from_dict(protocol_payload),
        )


def _encode_json(value: Mapping[str, Any]) -> bytes:
    _bounded_json(value)
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, UnicodeError, ValueError) as exc:
        raise ProtocolError("json_encode_failed", "protocol value could not be encoded") from exc
    if len(encoded) > MAX_PROTOCOL_FRAME_BYTES:
        raise ProtocolError("frame_too_large", "protocol frame exceeds the byte bound")
    return encoded


def encode_frame(message: ProtocolMessage | Mapping[str, Any]) -> bytes:
    """Encode one message as a four-byte network-order length-delimited frame."""

    normalized = message if isinstance(message, ProtocolMessage) else ProtocolMessage.from_dict(message)
    body = _encode_json(normalized.to_dict())
    return struct.pack("!I", len(body)) + body


def decode_frame(frame: bytes) -> ProtocolMessage:
    """Decode exactly one complete frame and reject trailing or truncated data."""

    if not isinstance(frame, bytes):
        raise TypeError("frame must be bytes")
    if len(frame) < 4:
        raise ProtocolError("truncated_frame", "protocol frame is shorter than its length prefix")
    declared = struct.unpack("!I", frame[:4])[0]
    if declared > MAX_PROTOCOL_FRAME_BYTES:
        raise ProtocolError("frame_too_large", "protocol frame exceeds the byte bound")
    if len(frame) != 4 + declared:
        raise ProtocolError("truncated_frame" if len(frame) < 4 + declared else "trailing_bytes", "frame length does not match its payload")
    try:
        document = json.loads(
            frame[4:].decode("utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=lambda value: (_ for _ in ()).throw(ProtocolError("nonfinite_number", f"invalid JSON constant {value}")),
        )
    except ProtocolError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError("invalid_encoding", "protocol frame is not strict UTF-8 JSON") from exc
    if not isinstance(document, Mapping):
        raise ProtocolError("object_required", "protocol frame must contain an object")
    message = ProtocolMessage.from_dict(document)
    canonical = _encode_json(message.to_dict())
    if canonical != frame[4:]:
        raise ProtocolError("noncanonical_encoding", "protocol JSON must use the canonical key and encoding order")
    return message


class FrameDecoder:
    """Incremental bounded decoder for pipe/socket reads."""

    def __init__(self) -> None:
        self._buffer = bytearray()

    def feed(self, chunk: bytes) -> tuple[ProtocolMessage, ...]:
        if not isinstance(chunk, bytes):
            raise TypeError("decoder input must be bytes")
        if len(self._buffer) + len(chunk) > MAX_PROTOCOL_BUFFER_BYTES:
            raise ProtocolError("frame_buffer_exceeded", "incomplete protocol input exceeds the byte bound")
        self._buffer.extend(chunk)
        messages: list[ProtocolMessage] = []
        while len(self._buffer) >= 4:
            declared = struct.unpack("!I", self._buffer[:4])[0]
            if declared > MAX_PROTOCOL_FRAME_BYTES:
                raise ProtocolError("frame_too_large", "protocol frame exceeds the byte bound")
            total = 4 + declared
            if len(self._buffer) < total:
                break
            frame = bytes(self._buffer[:total])
            del self._buffer[:total]
            messages.append(decode_frame(frame))
        return tuple(messages)

    def finish(self) -> None:
        if self._buffer:
            raise ProtocolError("truncated_frame", "protocol stream ended inside a frame")


@dataclass(frozen=True)
class HostHello:
    backend_id: str
    backend_version: str
    supported_protocols: tuple[ProtocolVersion, ...] = (SUPPORTED_PROTOCOL_VERSION,)
    supported_spec_versions: tuple[str, ...] = ("1.0",)
    supported_result_versions: tuple[str, ...] = ("1.0",)
    supported_operation_versions: tuple[str, ...] = ("1.0",)

    def to_payload(self) -> dict[str, Any]:
        return {
            "backend_id": _token(self.backend_id, field_name="backend_id"),
            "backend_version": _version_string(self.backend_version, field_name="backend_version"),
            "supported_protocols": [item.to_dict() for item in self.supported_protocols],
            "supported_spec_versions": list(self.supported_spec_versions),
            "supported_result_versions": list(self.supported_result_versions),
            "supported_operation_versions": list(self.supported_operation_versions),
        }


@dataclass(frozen=True)
class PluginHello:
    plugin_id: str
    plugin_version: str
    descriptor_digest: str
    supported_protocols: tuple[ProtocolVersion, ...]
    supported_operations: tuple[str, ...]
    declared_capabilities: tuple[str, ...]

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "PluginHello":
        value = _object(payload, field_name="plugin_hello", required=_MESSAGE_SHAPES["plugin_hello"][0])
        protocols = tuple(ProtocolVersion.from_dict(item) for item in value["supported_protocols"])
        operations = tuple(_token(item, field_name="supported_operation") for item in value["supported_operations"])
        capabilities = tuple(_token(item, field_name="declared_capability") for item in value["declared_capabilities"])
        if len(set(protocols)) != len(protocols):
            raise ProtocolError("duplicate_capability", "plugin hello repeats a protocol version")
        if len(set(operations)) != len(operations):
            raise ProtocolError("duplicate_capability", "plugin hello repeats an operation")
        if len(set(capabilities)) != len(capabilities):
            raise ProtocolError("duplicate_capability", "plugin hello repeats a capability")
        return cls(
            plugin_id=_token(value["plugin_id"], field_name="plugin_id"),
            plugin_version=_version_string(value["plugin_version"], field_name="plugin_version"),
            descriptor_digest=sha256_digest(value["descriptor_digest"], field_name="descriptor_digest"),
            supported_protocols=protocols,
            supported_operations=operations,
            declared_capabilities=capabilities,
        )


@dataclass(frozen=True)
class ExecutionRequest:
    """Host-issued request containing only WorkSpec and opaque grants."""

    work_spec: WorkSpec
    plugin_id: str
    plugin_version: str
    descriptor_digest: str
    inputs: tuple[ContentHandle, ...]
    capability_grant: CapabilityGrant
    output_workspace: OutputWorkspaceGrant

    def __post_init__(self) -> None:
        if not isinstance(self.work_spec, WorkSpec):
            raise TypeError("work_spec must be a WorkSpec")
        object.__setattr__(self, "plugin_id", _token(self.plugin_id, field_name="plugin_id"))
        object.__setattr__(self, "plugin_version", _version_string(self.plugin_version, field_name="plugin_version"))
        object.__setattr__(self, "descriptor_digest", sha256_digest(self.descriptor_digest, field_name="descriptor_digest"))
        if self.work_spec.handler_id != self.plugin_id or self.work_spec.handler_version != self.plugin_version:
            raise ProtocolError("request_identity_mismatch", "request plugin identity differs from WorkSpec")
        if len(self.inputs) != len(self.work_spec.input_refs):
            raise ProtocolError("input_handle_count_mismatch", "request handles differ from WorkSpec inputs")
        for handle, reference in zip(self.inputs, self.work_spec.input_refs, strict=True):
            if not isinstance(handle, ContentHandle):
                raise TypeError("inputs must contain ContentHandle records")
            if (
                handle.attempt_id != self.work_spec.attempt_id
                or handle.fencing_token != self.work_spec.fencing_token
                or handle.reference_id != reference.reference_id
                or handle.identity_digest != reference.identity_digest
                or handle.size_bytes != reference.size_bytes
            ):
                raise ProtocolError("input_handle_identity_mismatch", "request handle is not bound to its WorkSpec input")
        if not isinstance(self.capability_grant, CapabilityGrant) or not isinstance(self.output_workspace, OutputWorkspaceGrant):
            raise TypeError("request grants must use typed artifact access records")
        if (
            self.capability_grant.attempt_id != self.work_spec.attempt_id
            or self.capability_grant.fencing_token != self.work_spec.fencing_token
            or self.capability_grant.plugin_id != self.plugin_id
            or self.capability_grant.output_workspace_id != self.output_workspace.workspace_id
            or self.output_workspace.attempt_id != self.work_spec.attempt_id
            or self.output_workspace.fencing_token != self.work_spec.fencing_token
        ):
            raise ProtocolError("grant_identity_mismatch", "request grants are not bound to the WorkSpec")
        if set(self.capability_grant.input_handle_ids) != {item.handle_id for item in self.inputs}:
            raise ProtocolError("grant_handle_mismatch", "request grant does not cover exactly the declared inputs")

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "ExecutionRequest":
        value = _object(payload, field_name="request", required=_MESSAGE_SHAPES["request"][0])
        work_spec = WorkSpec.from_dict(value["work_spec"])
        inputs = tuple(ContentHandle.from_dict(item) for item in value["inputs"])
        bundle_grant = CapabilityGrant.from_dict(value["capability_grant"])
        workspace = OutputWorkspaceGrant.from_dict(value["output_workspace"])
        return cls(
            work_spec=work_spec,
            plugin_id=value["plugin_id"],
            plugin_version=value["plugin_version"],
            descriptor_digest=value["descriptor_digest"],
            inputs=inputs,
            capability_grant=bundle_grant,
            output_workspace=workspace,
        )

    @classmethod
    def from_bundle(
        cls,
        work_spec: WorkSpec,
        *,
        plugin_id: str,
        plugin_version: str,
        descriptor_digest: str,
        bundle: ArtifactAccessBundle,
    ) -> "ExecutionRequest":
        return cls(
            work_spec=work_spec,
            plugin_id=plugin_id,
            plugin_version=plugin_version,
            descriptor_digest=descriptor_digest,
            inputs=bundle.input_handles,
            capability_grant=bundle.capability_grant,
            output_workspace=bundle.output_workspace,
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "work_spec": self.work_spec.to_dict(),
            "plugin_id": self.plugin_id,
            "plugin_version": self.plugin_version,
            "descriptor_digest": self.descriptor_digest,
            "inputs": [item.to_dict() for item in self.inputs],
            "capability_grant": self.capability_grant.to_dict(),
            "output_workspace": self.output_workspace.to_dict(),
        }


@dataclass(frozen=True)
class ProgressEnvelope:
    work_id: str
    spec_digest: str
    attempt_id: str
    fencing_token: str
    processed: int
    total: int | None
    stage: str | None = None

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "ProgressEnvelope":
        value = _object(payload, field_name="progress", required=_MESSAGE_SHAPES["progress"][0], optional=_MESSAGE_SHAPES["progress"][1])
        if isinstance(value["processed"], bool) or not isinstance(value["processed"], int) or value["processed"] < 0:
            raise ProtocolError("invalid_progress", "processed must be a non-negative integer")
        total = value["total"]
        if total is not None and (isinstance(total, bool) or not isinstance(total, int) or total < 0 or value["processed"] > total):
            raise ProtocolError("invalid_progress", "total must bound processed")
        stage = None if value.get("stage") is None else _safe_text(value["stage"], field_name="stage", maximum=MAX_PROGRESS_STAGE_LENGTH)
        return cls(
            work_id=_opaque(value["work_id"], field_name="work_id"),
            spec_digest=sha256_digest(value["spec_digest"], field_name="spec_digest"),
            attempt_id=_opaque(value["attempt_id"], field_name="attempt_id"),
            fencing_token=_opaque(value["fencing_token"], field_name="fencing_token"),
            processed=value["processed"],
            total=total,
            stage=stage,
        )


@dataclass(frozen=True)
class ResultEnvelope:
    result: WorkResult
    evidence: tuple[ProtocolEvidence, ...]

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "ResultEnvelope":
        value = _object(payload, field_name="result", required=_MESSAGE_SHAPES["result"][0])
        parsed = WorkResult.parse(value["result"])
        if parsed.result is None:
            raise ProtocolError("result_invalid", parsed.validation.code)
        evidence_items = value["evidence"]
        if not isinstance(evidence_items, list) or len(evidence_items) > MAX_PROTOCOL_EVIDENCE:
            raise ProtocolError("evidence_invalid", "result evidence is not a bounded array")
        evidence = tuple(ProtocolEvidence.from_dict(item) for item in evidence_items)
        result = parsed.result
        for field_name, expected in (
            ("work_id", result.work_id),
            ("spec_digest", result.spec_digest),
            ("attempt_id", result.attempt_id),
            ("fencing_token", result.fencing_token),
        ):
            if value[field_name] != expected:
                raise ProtocolError("result_identity_mismatch", f"result envelope {field_name} differs from WorkResult")
        return cls(result=result, evidence=evidence)


@dataclass(frozen=True)
class ErrorEnvelope:
    work_id: str
    spec_digest: str
    attempt_id: str
    fencing_token: str
    code: str
    message: str
    fatal: bool

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "ErrorEnvelope":
        value = _object(payload, field_name="error", required=_MESSAGE_SHAPES["error"][0])
        if not isinstance(value["fatal"], bool):
            raise ProtocolError("invalid_error", "fatal must be a boolean")
        return cls(
            work_id=_opaque(value["work_id"], field_name="work_id"),
            spec_digest=sha256_digest(value["spec_digest"], field_name="spec_digest"),
            attempt_id=_opaque(value["attempt_id"], field_name="attempt_id"),
            fencing_token=_opaque(value["fencing_token"], field_name="fencing_token"),
            code=_token(value["code"], field_name="error_code"),
            message=_safe_text(value["message"], field_name="error_message"),
            fatal=value["fatal"],
        )


class ProtocolRole(str, Enum):
    HOST = "host"
    PLUGIN = "plugin"


class _SessionState(str, Enum):
    START = "start"
    WAITING_PLUGIN_HELLO = "waiting_plugin_hello"
    HELLO_RECEIVED = "hello_received"
    ACCEPT_SENT = "accept_sent"
    RUNNING = "running"
    CANCEL_SENT = "cancel_sent"
    TERMINAL = "terminal"


class ProtocolSession:
    """Per-direction sequence and handshake-order gate.

    This state machine is transport agnostic.  It rejects protocol bytes
    before a real backend can validate lifecycle identity, and it never writes
    lifecycle state itself.
    """

    def __init__(self, *, role: ProtocolRole | str = ProtocolRole.HOST, version: ProtocolVersion = SUPPORTED_PROTOCOL_VERSION) -> None:
        normalized_role = getattr(role, "value", role)
        if normalized_role not in {item.value for item in ProtocolRole}:
            raise ValueError("unsupported protocol role")
        self.role = ProtocolRole(normalized_role)
        self.version = version
        self._state = _SessionState.START
        self._next_outbound = 0
        self._next_inbound = 0

    @property
    def state(self) -> str:
        return self._state.value

    def outgoing(self, message_type: str, payload: Mapping[str, Any]) -> ProtocolMessage:
        normalized = _token(message_type, field_name="message_type")
        if self.role is ProtocolRole.HOST:
            allowed = {
                _SessionState.START: {"host_hello"},
                _SessionState.HELLO_RECEIVED: {"accept"},
                _SessionState.ACCEPT_SENT: {"request"},
                _SessionState.RUNNING: {"cancel"},
                _SessionState.CANCEL_SENT: set(),
            }.get(self._state, set())
        else:
            allowed = {
                _SessionState.HELLO_RECEIVED: {"plugin_hello"},
                _SessionState.RUNNING: {"progress", "result", "error", "cancel_ack"},
            }.get(self._state, set())
        if normalized not in allowed:
            raise ProtocolError("unexpected_message_order", f"cannot send {normalized} while session is {self.state}")
        message = ProtocolMessage(normalized, self._next_outbound, payload, protocol=self.version)
        self._next_outbound += 1
        if self.role is ProtocolRole.HOST:
            self._state = {
                "host_hello": _SessionState.WAITING_PLUGIN_HELLO,
                "accept": _SessionState.ACCEPT_SENT,
                "request": _SessionState.RUNNING,
                "cancel": _SessionState.CANCEL_SENT,
            }[normalized]
        else:
            if normalized == "plugin_hello":
                self._state = _SessionState.HELLO_RECEIVED
        return message

    def incoming(self, frame_or_message: bytes | ProtocolMessage) -> ProtocolMessage:
        message = decode_frame(frame_or_message) if isinstance(frame_or_message, bytes) else frame_or_message
        if not isinstance(message, ProtocolMessage):
            raise TypeError("incoming value must be a frame or ProtocolMessage")
        if message.protocol != self.version:
            raise ProtocolError("protocol_version_mismatch", "message version does not match the negotiated session")
        if message.sequence != self._next_inbound:
            raise ProtocolError("sequence_mismatch", "protocol message sequence is not strictly ordered")
        self._next_inbound += 1
        if self.role is ProtocolRole.HOST:
            allowed = {
                _SessionState.WAITING_PLUGIN_HELLO: {"plugin_hello"},
                _SessionState.RUNNING: {"progress", "result", "error"},
                _SessionState.CANCEL_SENT: {"progress", "result", "error", "cancel_ack"},
            }.get(self._state, set())
            if message.message_type not in allowed:
                raise ProtocolError("unexpected_message_order", f"cannot receive {message.message_type} while session is {self.state}")
            if self._state is _SessionState.WAITING_PLUGIN_HELLO:
                self._state = _SessionState.HELLO_RECEIVED
            elif message.message_type in {"result", "error", "cancel_ack"}:
                self._state = _SessionState.TERMINAL
        else:
            allowed = {
                _SessionState.START: {"host_hello"},
                _SessionState.HELLO_RECEIVED: {"accept"},
                _SessionState.ACCEPT_SENT: {"request"},
                _SessionState.RUNNING: {"cancel"},
            }.get(self._state, set())
            if message.message_type not in allowed:
                raise ProtocolError("unexpected_message_order", f"cannot receive {message.message_type} while session is {self.state}")
            if message.message_type == "host_hello":
                self._state = _SessionState.HELLO_RECEIVED
            elif message.message_type == "accept":
                self._state = _SessionState.ACCEPT_SENT
            elif message.message_type == "request":
                self._state = _SessionState.RUNNING
            elif message.message_type == "cancel":
                self._state = _SessionState.TERMINAL
        return message


__all__ = [
    "ARTIFACT_ACCESS_SCHEMA_VERSION",
    "ErrorEnvelope",
    "ExecutionRequest",
    "FrameDecoder",
    "HostHello",
    "MAX_PROTOCOL_BUFFER_BYTES",
    "MAX_PROTOCOL_EVIDENCE",
    "MAX_PROTOCOL_FRAME_BYTES",
    "PluginHello",
    "ProgressEnvelope",
    "ProtocolError",
    "ProtocolEvidence",
    "ProtocolMessage",
    "ProtocolRole",
    "ProtocolSession",
    "ProtocolVersion",
    "ResultEnvelope",
    "SUBPROCESS_PROTOCOL_MAJOR",
    "SUBPROCESS_PROTOCOL_MINOR",
    "SUBPROCESS_PROTOCOL_VERSION",
    "SUPPORTED_PROTOCOL_VERSION",
    "decode_frame",
    "encode_frame",
    "negotiate_protocol_version",
]
