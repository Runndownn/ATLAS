"""Immutable, backend-neutral contracts for governed ATLAS work.

The execution boundary is intentionally narrower than the lifecycle boundary.
``WorkSpec`` carries immutable, scoped authority bindings and never carries a
path, file handle, database handle, credential, or lifecycle object.
``WorkResult`` is an untrusted, digestable observation of backend execution;
the coordinator remains responsible for validating and accepting it.

This module contains no persistence or transition interfaces.  A future
in-process, subprocess, worker, or remote backend can implement the same
protocol without changing lifecycle semantics.
"""

from __future__ import annotations

import re
import hashlib
import json
from collections.abc import Mapping
from dataclasses import MISSING, dataclass, field
from datetime import UTC, datetime
from enum import Enum
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    canonical_document,
    finite_number,
    json_safe,
    nonnegative_integer,
    optional_bounded_text,
    positive_integer,
    redact_text,
    sha256_digest,
)
from atlas.recovery.semantics import (
    DEFAULT_OPERATION_SEMANTICS_DIGEST,
    DEFAULT_OPERATION_SEMANTICS_ID,
    DEFAULT_OPERATION_SEMANTICS_VERSION,
)


EXECUTION_CONTRACT_SCHEMA_VERSION = "1.0"
WORK_SPEC_SCHEMA_VERSION = "1.0"
WORK_RESULT_SCHEMA_VERSION = "1.0"
BACKEND_CONTRACT_SCHEMA_VERSION = "1.0"

MAX_WORK_INPUTS = 1024
MAX_WORK_OUTPUTS = 1024
MAX_WORK_FINDINGS = 4096
MAX_WORK_DIAGNOSTICS = 256
MAX_DIAGNOSTIC_FIELDS = 64
MAX_DIAGNOSTIC_MESSAGE_LENGTH = 2048
MAX_IDEMPOTENCY_KEY_LENGTH = 256
MAX_REFERENCE_LENGTH = 256
MAX_BACKEND_DETAIL_LENGTH = 4096
MAX_EXECUTION_DOCUMENT_BYTES = 16 * 1024 * 1024

_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,127}$")
_OPAQUE_REFERENCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,255}$")
_VERSION_RE = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){1,2}$")


class WorkContractError(ValueError):
    """A stable, bounded contract error suitable for validation evidence."""

    def __init__(self, code: str, message: str, *, field_name: str | None = None) -> None:
        self.code = code
        self.field_name = field_name
        super().__init__(message)


class WorkResultStatus(str, Enum):
    """Terminal outcomes returned by an execution backend."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    REJECTED = "rejected"


class BackendHealthStatus(str, Enum):
    """Backend availability without implying lifecycle state."""

    READY = "ready"
    DEGRADED = "degraded"
    DRAINING = "draining"
    UNAVAILABLE = "unavailable"


class CancellationStatus(str, Enum):
    """Idempotent cancellation outcomes."""

    ACCEPTED = "accepted"
    ALREADY_TERMINAL = "already_terminal"
    NOT_FOUND = "not_found"
    REJECTED = "rejected"


def _token(value: object, *, field_name: str, maximum: int = 128) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=maximum)
    if _TOKEN_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be a lowercase contract token")
    return normalized


def _version(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=32)
    if _VERSION_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be a numeric version")
    return normalized


def _opaque(value: object, *, field_name: str, maximum: int = MAX_REFERENCE_LENGTH) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=maximum)
    if _OPAQUE_REFERENCE_RE.fullmatch(normalized) is None:
        raise ValueError(
            f"{field_name} must be an opaque scoped reference; raw paths and whitespace are not allowed"
        )
    return normalized


def _digest(value: object, *, field_name: str) -> str:
    return sha256_digest(value, field_name=field_name)


def _execution_digest(document: Mapping[str, Any]) -> str:
    """Digest a bounded execution record without the smaller model-record cap."""

    normalized = json_safe(document, path="execution_record")
    if not isinstance(normalized, dict):  # pragma: no cover - guarded by typing
        raise ValueError("execution record must be an object")
    encoded = json.dumps(
        normalized,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    if len(encoded) > MAX_EXECUTION_DOCUMENT_BYTES:
        raise ValueError("execution record exceeds its byte bound")
    return hashlib.sha256(encoded).hexdigest()


def _enum(value: object, enum_type: type[Enum], *, field_name: str) -> str:
    normalized = getattr(value, "value", value)
    allowed = {member.value for member in enum_type}
    if normalized not in allowed:
        raise ValueError(f"{field_name} has unsupported value {normalized!r}")
    return str(normalized)


def _bounded_operator_text(value: object, *, field_name: str, maximum: int) -> str:
    normalized = redact_text(value, field_name=field_name, maximum=maximum)
    escaped: list[str] = []
    for character in normalized:
        codepoint = ord(character)
        if codepoint < 0x20 or codepoint == 0x7F:
            escaped.append(f"\\u{codepoint:04x}")
        else:
            escaped.append(character)
    return "".join(escaped)


def _freeze_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _freeze_json(nested) for key, nested in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_json(nested) for nested in value)
    return value


def _thaw_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _thaw_json(nested) for key, nested in value.items()}
    if isinstance(value, tuple):
        return [_thaw_json(nested) for nested in value]
    return value


def _json_object(value: object, *, field_name: str) -> MappingProxyType:
    normalized = _sanitize_json(value, path=field_name)
    if not isinstance(normalized, dict):
        raise ValueError(f"{field_name} must be a JSON object")
    canonical_document(normalized)
    frozen = _freeze_json(normalized)
    if not isinstance(frozen, MappingProxyType):  # pragma: no cover - guarded above
        raise TypeError(f"{field_name} did not normalize to an object")
    return frozen


def _sanitize_json(value: object, *, path: str, depth: int = 0) -> Any:
    """Normalize JSON data and redact operator-facing embedded strings."""

    normalized = json_safe(value, path=path, depth=depth)
    if isinstance(normalized, str):
        if not normalized:
            return ""
        return _bounded_operator_text(normalized, field_name=path, maximum=MAX_BACKEND_DETAIL_LENGTH)
    if isinstance(normalized, list):
        return [_sanitize_json(item, path=f"{path}[]", depth=depth + 1) for item in normalized]
    if isinstance(normalized, dict):
        return {
            key: _sanitize_json(item, path=f"{path}.{key}", depth=depth + 1)
            for key, item in normalized.items()
        }
    return normalized


def _parse_datetime(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be an ISO-8601 timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be an ISO-8601 timestamp") from exc
    return aware_utc(parsed, field_name=field_name)


def _unknown_fields(payload: Mapping[str, Any], allowed: set[str], *, record_name: str) -> None:
    unknown = sorted(set(payload) - allowed)
    if unknown:
        raise ValueError(f"unknown {record_name} fields: {unknown}")


def _normalize_records(
    values: object,
    *,
    field_name: str,
    maximum: int,
    item_type: type[Any],
) -> tuple[Any, ...]:
    if not isinstance(values, (list, tuple)):
        raise ValueError(f"{field_name} must be an array")
    if len(values) > maximum:
        raise ValueError(f"{field_name} exceeds its item bound")
    if any(not isinstance(value, item_type) for value in values):
        raise TypeError(f"{field_name} contains an invalid record")
    return tuple(values)


@dataclass(frozen=True)
class ExecutionResourceBudget:
    """Finite execution ceilings carried by a work specification."""

    max_cpu_seconds: float = 60.0
    max_wall_seconds: float = 300.0
    max_memory_bytes: int = 512 * 1024 * 1024
    max_output_bytes: int = 64 * 1024 * 1024
    max_temp_bytes: int = 64 * 1024 * 1024
    max_processes: int = 0
    max_findings: int = 4096
    max_diagnostics: int = MAX_WORK_DIAGNOSTICS

    def __post_init__(self) -> None:
        object.__setattr__(self, "max_cpu_seconds", finite_number(self.max_cpu_seconds, field_name="max_cpu_seconds", minimum=0.001))
        object.__setattr__(self, "max_wall_seconds", finite_number(self.max_wall_seconds, field_name="max_wall_seconds", minimum=0.001))
        object.__setattr__(self, "max_memory_bytes", positive_integer(self.max_memory_bytes, field_name="max_memory_bytes"))
        object.__setattr__(self, "max_output_bytes", nonnegative_integer(self.max_output_bytes, field_name="max_output_bytes"))
        object.__setattr__(self, "max_temp_bytes", nonnegative_integer(self.max_temp_bytes, field_name="max_temp_bytes"))
        object.__setattr__(self, "max_processes", nonnegative_integer(self.max_processes, field_name="max_processes"))
        object.__setattr__(self, "max_findings", nonnegative_integer(self.max_findings, field_name="max_findings"))
        object.__setattr__(self, "max_diagnostics", nonnegative_integer(self.max_diagnostics, field_name="max_diagnostics"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_cpu_seconds": self.max_cpu_seconds,
            "max_wall_seconds": self.max_wall_seconds,
            "max_memory_bytes": self.max_memory_bytes,
            "max_output_bytes": self.max_output_bytes,
            "max_temp_bytes": self.max_temp_bytes,
            "max_processes": self.max_processes,
            "max_findings": self.max_findings,
            "max_diagnostics": self.max_diagnostics,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ExecutionResourceBudget":
        if not isinstance(payload, Mapping):
            raise ValueError("resource_budget must be an object")
        _unknown_fields(payload, set(cls.__dataclass_fields__), record_name="resource budget")
        return cls(**{field_name: payload[field_name] for field_name in cls.__dataclass_fields__})


@dataclass(frozen=True)
class WorkInputRef:
    """An opaque, content-bound input identity; never a filesystem path."""

    reference_id: str
    identity_kind: str
    identity_digest: str
    size_bytes: int
    content_type: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "reference_id", _opaque(self.reference_id, field_name="reference_id"))
        object.__setattr__(self, "identity_kind", _token(self.identity_kind, field_name="identity_kind"))
        object.__setattr__(self, "identity_digest", _digest(self.identity_digest, field_name="identity_digest"))
        object.__setattr__(self, "size_bytes", nonnegative_integer(self.size_bytes, field_name="size_bytes"))
        object.__setattr__(self, "content_type", optional_bounded_text(self.content_type, field_name="content_type", maximum=256))

    def to_dict(self) -> dict[str, Any]:
        return {
            "reference_id": self.reference_id,
            "identity_kind": self.identity_kind,
            "identity_digest": self.identity_digest,
            "size_bytes": self.size_bytes,
            "content_type": self.content_type,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "WorkInputRef":
        if not isinstance(payload, Mapping):
            raise ValueError("input reference must be an object")
        _unknown_fields(payload, {"reference_id", "identity_kind", "identity_digest", "size_bytes", "content_type"}, record_name="input reference")
        return cls(
            reference_id=payload["reference_id"],
            identity_kind=payload["identity_kind"],
            identity_digest=payload["identity_digest"],
            size_bytes=payload["size_bytes"],
            content_type=payload.get("content_type"),
        )


@dataclass(frozen=True)
class WorkOutputRef:
    """An opaque content-addressed output reference returned by a backend."""

    reference_id: str
    identity_digest: str
    size_bytes: int
    content_type: str
    logical_name: str | None = None
    workspace_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "reference_id", _opaque(self.reference_id, field_name="reference_id"))
        object.__setattr__(self, "identity_digest", _digest(self.identity_digest, field_name="identity_digest"))
        object.__setattr__(self, "size_bytes", nonnegative_integer(self.size_bytes, field_name="size_bytes"))
        object.__setattr__(self, "content_type", bounded_text(self.content_type, field_name="content_type", maximum=256))
        object.__setattr__(self, "logical_name", optional_bounded_text(self.logical_name, field_name="logical_name", maximum=4096))
        object.__setattr__(self, "workspace_id", None if self.workspace_id is None else _opaque(self.workspace_id, field_name="workspace_id"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "reference_id": self.reference_id,
            "identity_digest": self.identity_digest,
            "size_bytes": self.size_bytes,
            "content_type": self.content_type,
            "logical_name": self.logical_name,
            "workspace_id": self.workspace_id,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "WorkOutputRef":
        if not isinstance(payload, Mapping):
            raise ValueError("output reference must be an object")
        _unknown_fields(payload, {"reference_id", "identity_digest", "size_bytes", "content_type", "logical_name", "workspace_id"}, record_name="output reference")
        return cls(
            reference_id=payload["reference_id"],
            identity_digest=payload["identity_digest"],
            size_bytes=payload["size_bytes"],
            content_type=payload["content_type"],
            logical_name=payload.get("logical_name"),
            workspace_id=payload.get("workspace_id"),
        )


class DiagnosticLevel(str, Enum):
    """Operator-facing diagnostic severity; not a lifecycle decision."""

    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


@dataclass(frozen=True)
class WorkDiagnostic:
    """Bounded, redacted diagnostic evidence from a backend."""

    code: str
    message: str
    level: DiagnosticLevel | str = DiagnosticLevel.INFO
    fields: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "code", _token(self.code, field_name="diagnostic_code"))
        object.__setattr__(self, "message", _bounded_operator_text(self.message, field_name="diagnostic_message", maximum=MAX_DIAGNOSTIC_MESSAGE_LENGTH))
        object.__setattr__(self, "level", _enum(self.level, DiagnosticLevel, field_name="diagnostic_level"))
        normalized = _json_object(self.fields, field_name="diagnostic_fields")
        if len(normalized) > MAX_DIAGNOSTIC_FIELDS:
            raise ValueError("diagnostic_fields exceeds its item bound")
        object.__setattr__(self, "fields", normalized)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "level": self.level,
            "fields": _thaw_json(self.fields),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "WorkDiagnostic":
        if not isinstance(payload, Mapping):
            raise ValueError("diagnostic must be an object")
        _unknown_fields(payload, {"code", "message", "level", "fields"}, record_name="diagnostic")
        return cls(
            code=payload["code"],
            message=payload["message"],
            level=payload.get("level", DiagnosticLevel.INFO.value),
            fields=payload.get("fields", {}),
        )


@dataclass(frozen=True)
class WorkUsage:
    """Measured resource usage; limits are validated against the WorkSpec."""

    cpu_seconds: float = 0.0
    wall_seconds: float = 0.0
    memory_bytes: int = 0
    output_bytes: int = 0
    temp_bytes: int = 0
    processes: int = 0
    findings: int = 0
    diagnostics: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "cpu_seconds", finite_number(self.cpu_seconds, field_name="cpu_seconds", minimum=0.0))
        object.__setattr__(self, "wall_seconds", finite_number(self.wall_seconds, field_name="wall_seconds", minimum=0.0))
        for field_name in ("memory_bytes", "output_bytes", "temp_bytes", "processes", "findings", "diagnostics"):
            object.__setattr__(self, field_name, nonnegative_integer(getattr(self, field_name), field_name=field_name))

    def to_dict(self) -> dict[str, Any]:
        return {
            "cpu_seconds": self.cpu_seconds,
            "wall_seconds": self.wall_seconds,
            "memory_bytes": self.memory_bytes,
            "output_bytes": self.output_bytes,
            "temp_bytes": self.temp_bytes,
            "processes": self.processes,
            "findings": self.findings,
            "diagnostics": self.diagnostics,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "WorkUsage":
        if not isinstance(payload, Mapping):
            raise ValueError("usage must be an object")
        _unknown_fields(payload, set(cls.__dataclass_fields__), record_name="usage")
        values: dict[str, Any] = {}
        for field_name, field_definition in cls.__dataclass_fields__.items():
            if field_name in payload:
                values[field_name] = payload[field_name]
            elif field_definition.default is not MISSING:
                values[field_name] = field_definition.default
            else:  # pragma: no cover - all current usage fields have defaults
                raise ValueError(f"usage field {field_name} is required")
        return cls(**values)


@dataclass(frozen=True)
class WorkSpec:
    """Immutable authorized description of one backend-independent operation."""

    operation_id: str
    operation_version: str
    handler_id: str
    handler_version: str
    input_refs: tuple[WorkInputRef, ...]
    config_digest: str
    policy_digest: str
    registry_digest: str
    resource_budget: ExecutionResourceBudget
    deadline: datetime
    idempotency_key: str
    attempt_id: str
    work_id: str
    fencing_token: str
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = WORK_SPEC_SCHEMA_VERSION
    registry_version: str = "1.0"
    policy_version: str | None = None
    operation_semantics_id: str = DEFAULT_OPERATION_SEMANTICS_ID
    operation_semantics_version: str = DEFAULT_OPERATION_SEMANTICS_VERSION
    operation_semantics_digest: str = DEFAULT_OPERATION_SEMANTICS_DIGEST

    def __post_init__(self) -> None:
        object.__setattr__(self, "operation_id", _token(self.operation_id, field_name="operation_id"))
        object.__setattr__(self, "operation_version", _version(self.operation_version, field_name="operation_version"))
        object.__setattr__(self, "handler_id", _token(self.handler_id, field_name="handler_id"))
        object.__setattr__(self, "handler_version", _version(self.handler_version, field_name="handler_version"))
        if not isinstance(self.input_refs, (tuple, list)) or not self.input_refs:
            raise ValueError("input_refs must contain at least one scoped input")
        normalized_inputs = _normalize_records(
            self.input_refs,
            field_name="input_refs",
            maximum=MAX_WORK_INPUTS,
            item_type=WorkInputRef,
        )
        if len({item.reference_id for item in normalized_inputs}) != len(normalized_inputs):
            raise ValueError("input_refs must not contain duplicate reference IDs")
        object.__setattr__(self, "input_refs", normalized_inputs)
        for field_name in ("config_digest", "policy_digest", "registry_digest"):
            object.__setattr__(self, field_name, _digest(getattr(self, field_name), field_name=field_name))
        if not isinstance(self.resource_budget, ExecutionResourceBudget):
            raise TypeError("resource_budget must be an ExecutionResourceBudget")
        normalized_created = aware_utc(self.created_at, field_name="created_at")
        normalized_deadline = aware_utc(self.deadline, field_name="deadline")
        if normalized_deadline <= normalized_created:
            raise ValueError("deadline must be after created_at")
        if (normalized_deadline - normalized_created).total_seconds() > self.resource_budget.max_wall_seconds:
            raise ValueError("deadline exceeds the resource budget wall-time ceiling")
        object.__setattr__(self, "created_at", normalized_created)
        object.__setattr__(self, "deadline", normalized_deadline)
        object.__setattr__(self, "idempotency_key", _opaque(self.idempotency_key, field_name="idempotency_key", maximum=MAX_IDEMPOTENCY_KEY_LENGTH))
        object.__setattr__(self, "attempt_id", _opaque(self.attempt_id, field_name="attempt_id"))
        object.__setattr__(self, "work_id", _opaque(self.work_id, field_name="work_id"))
        object.__setattr__(self, "fencing_token", _opaque(self.fencing_token, field_name="fencing_token"))
        object.__setattr__(self, "registry_version", _version(self.registry_version, field_name="registry_version"))
        object.__setattr__(self, "policy_version", None if self.policy_version is None else _version(self.policy_version, field_name="policy_version"))
        object.__setattr__(self, "operation_semantics_id", _token(self.operation_semantics_id, field_name="operation_semantics_id"))
        object.__setattr__(self, "operation_semantics_version", _version(self.operation_semantics_version, field_name="operation_semantics_version"))
        object.__setattr__(self, "operation_semantics_digest", _digest(self.operation_semantics_digest, field_name="operation_semantics_digest"))
        if self.schema_version != WORK_SPEC_SCHEMA_VERSION:
            raise ValueError(f"unsupported WorkSpec schema version {self.schema_version!r}")

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "operation_id": self.operation_id,
            "operation_version": self.operation_version,
            "handler_id": self.handler_id,
            "handler_version": self.handler_version,
            "input_refs": [item.to_dict() for item in self.input_refs],
            "config_digest": self.config_digest,
            "policy_digest": self.policy_digest,
            "registry_digest": self.registry_digest,
            "resource_budget": self.resource_budget.to_dict(),
            "deadline": self.deadline.isoformat(),
            "idempotency_key": self.idempotency_key,
            "attempt_id": self.attempt_id,
            "work_id": self.work_id,
            "fencing_token": self.fencing_token,
            "created_at": self.created_at.isoformat(),
            "registry_version": self.registry_version,
            "policy_version": self.policy_version,
            "operation_semantics_id": self.operation_semantics_id,
            "operation_semantics_version": self.operation_semantics_version,
            "operation_semantics_digest": self.operation_semantics_digest,
        }

    @property
    def spec_digest(self) -> str:
        return _execution_digest(self._unsigned_dict())

    def to_dict(self) -> dict[str, Any]:
        result = self._unsigned_dict()
        result["spec_digest"] = self.spec_digest
        return result

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "WorkSpec":
        if not isinstance(payload, Mapping):
            raise ValueError("WorkSpec must be an object")
        _unknown_fields(payload, {
            "schema_version", "operation_id", "operation_version", "handler_id", "handler_version",
            "input_refs", "config_digest", "policy_digest", "registry_digest", "resource_budget",
            "deadline", "idempotency_key", "attempt_id", "work_id", "fencing_token", "created_at",
            "registry_version", "policy_version", "spec_digest",
            "operation_semantics_id", "operation_semantics_version", "operation_semantics_digest",
        }, record_name="WorkSpec")
        result = cls(
            operation_id=payload["operation_id"],
            operation_version=payload["operation_version"],
            handler_id=payload["handler_id"],
            handler_version=payload["handler_version"],
            input_refs=tuple(WorkInputRef.from_dict(item) for item in payload["input_refs"]),
            config_digest=payload["config_digest"],
            policy_digest=payload["policy_digest"],
            registry_digest=payload["registry_digest"],
            resource_budget=ExecutionResourceBudget.from_dict(payload["resource_budget"]),
            deadline=_parse_datetime(payload["deadline"], field_name="deadline"),
            idempotency_key=payload["idempotency_key"],
            attempt_id=payload["attempt_id"],
            work_id=payload["work_id"],
            fencing_token=payload["fencing_token"],
            created_at=_parse_datetime(payload["created_at"], field_name="created_at"),
            schema_version=payload.get("schema_version", WORK_SPEC_SCHEMA_VERSION),
            registry_version=payload.get("registry_version", "1.0"),
            policy_version=payload.get("policy_version"),
            operation_semantics_id=payload.get("operation_semantics_id", DEFAULT_OPERATION_SEMANTICS_ID),
            operation_semantics_version=payload.get("operation_semantics_version", DEFAULT_OPERATION_SEMANTICS_VERSION),
            operation_semantics_digest=payload.get("operation_semantics_digest", DEFAULT_OPERATION_SEMANTICS_DIGEST),
        )
        supplied_digest = payload.get("spec_digest")
        if supplied_digest != result.spec_digest:
            raise WorkContractError("spec_digest_mismatch", "serialized WorkSpec digest does not match its canonical content", field_name="spec_digest")
        return result


@dataclass(frozen=True)
class WorkValidationIssue:
    """One non-authoritative reason a result cannot be accepted."""

    code: str
    field_name: str
    message: str
    category: str = "malformed"

    def __post_init__(self) -> None:
        object.__setattr__(self, "code", _token(self.code, field_name="validation_code"))
        object.__setattr__(self, "field_name", _opaque(self.field_name, field_name="validation_field", maximum=256))
        object.__setattr__(self, "message", _bounded_operator_text(self.message, field_name="validation_message", maximum=MAX_DIAGNOSTIC_MESSAGE_LENGTH))
        object.__setattr__(self, "category", _token(self.category, field_name="validation_category"))

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "field_name": self.field_name,
            "message": self.message,
            "category": self.category,
        }


@dataclass(frozen=True)
class WorkResultValidation:
    """Structured result acceptance/rejection evidence for the coordinator."""

    accepted: bool
    issues: tuple[WorkValidationIssue, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.accepted, bool):
            raise TypeError("accepted must be a boolean")
        normalized = _normalize_records(self.issues, field_name="issues", maximum=MAX_WORK_DIAGNOSTICS, item_type=WorkValidationIssue)
        if self.accepted and normalized:
            raise ValueError("accepted validation cannot carry rejection issues")
        if not self.accepted and not normalized:
            raise ValueError("rejected validation must carry at least one issue")
        object.__setattr__(self, "issues", normalized)

    @classmethod
    def ok(cls) -> "WorkResultValidation":
        return cls(accepted=True)

    @classmethod
    def rejected(cls, *issues: WorkValidationIssue) -> "WorkResultValidation":
        return cls(accepted=False, issues=issues)

    @property
    def code(self) -> str:
        return "accepted" if self.accepted else self.issues[0].code

    @property
    def stale(self) -> bool:
        return any(issue.category == "stale" for issue in self.issues)

    @property
    def foreign(self) -> bool:
        return any(issue.category == "foreign" for issue in self.issues)

    @property
    def budget_exceeded(self) -> bool:
        return any(issue.category == "budget" for issue in self.issues)

    def to_dict(self) -> dict[str, Any]:
        return {"accepted": self.accepted, "code": self.code, "issues": [issue.to_dict() for issue in self.issues]}


@dataclass(frozen=True)
class WorkResultParse:
    """Result of parsing untrusted wire data without throwing at admission."""

    result: "WorkResult | None"
    validation: WorkResultValidation


@dataclass(frozen=True)
class WorkResult:
    """Untrusted terminal outcome with echoed WorkSpec authority fields."""

    work_id: str
    spec_digest: str
    operation_id: str
    operation_version: str
    handler_id: str
    handler_version: str
    attempt_id: str
    fencing_token: str
    config_digest: str
    policy_digest: str
    registry_digest: str
    status: WorkResultStatus | str
    backend_id: str
    backend_version: str
    output_refs: tuple[WorkOutputRef, ...] = ()
    output_manifest_digest: str | None = None
    findings: tuple[Mapping[str, Any], ...] = ()
    diagnostics: tuple[WorkDiagnostic, ...] = ()
    usage: WorkUsage = field(default_factory=WorkUsage)
    started_at: datetime | None = None
    ended_at: datetime | None = None
    error_code: str | None = None
    error_message: str | None = None
    schema_version: str = WORK_RESULT_SCHEMA_VERSION
    registry_version: str = "1.0"
    policy_version: str | None = None
    operation_semantics_id: str = DEFAULT_OPERATION_SEMANTICS_ID
    operation_semantics_version: str = DEFAULT_OPERATION_SEMANTICS_VERSION
    operation_semantics_digest: str = DEFAULT_OPERATION_SEMANTICS_DIGEST
    result_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "work_id", _opaque(self.work_id, field_name="work_id"))
        object.__setattr__(self, "spec_digest", _digest(self.spec_digest, field_name="spec_digest"))
        object.__setattr__(self, "operation_id", _token(self.operation_id, field_name="operation_id"))
        object.__setattr__(self, "operation_version", _version(self.operation_version, field_name="operation_version"))
        object.__setattr__(self, "handler_id", _token(self.handler_id, field_name="handler_id"))
        object.__setattr__(self, "handler_version", _version(self.handler_version, field_name="handler_version"))
        object.__setattr__(self, "attempt_id", _opaque(self.attempt_id, field_name="attempt_id"))
        object.__setattr__(self, "fencing_token", _opaque(self.fencing_token, field_name="fencing_token"))
        for field_name in ("config_digest", "policy_digest", "registry_digest"):
            object.__setattr__(self, field_name, _digest(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "status", _enum(self.status, WorkResultStatus, field_name="status"))
        object.__setattr__(self, "backend_id", _token(self.backend_id, field_name="backend_id"))
        object.__setattr__(self, "backend_version", _version(self.backend_version, field_name="backend_version"))
        normalized_outputs = _normalize_records(self.output_refs, field_name="output_refs", maximum=MAX_WORK_OUTPUTS, item_type=WorkOutputRef)
        if len({item.reference_id for item in normalized_outputs}) != len(normalized_outputs):
            raise ValueError("output_refs must not contain duplicate reference IDs")
        object.__setattr__(self, "output_refs", normalized_outputs)
        expected_manifest = _execution_digest({"outputs": [item.to_dict() for item in normalized_outputs]})
        supplied_manifest = expected_manifest if self.output_manifest_digest is None else _digest(self.output_manifest_digest, field_name="output_manifest_digest")
        if supplied_manifest != expected_manifest:
            raise WorkContractError("output_manifest_mismatch", "output manifest digest does not match output references", field_name="output_manifest_digest")
        object.__setattr__(self, "output_manifest_digest", supplied_manifest)
        if not isinstance(self.findings, (tuple, list)) or len(self.findings) > MAX_WORK_FINDINGS:
            raise ValueError("findings exceeds its item bound")
        normalized_findings: list[MappingProxyType] = []
        for finding in self.findings:
            normalized_findings.append(_json_object(finding, field_name="finding"))
        object.__setattr__(self, "findings", tuple(normalized_findings))
        normalized_diagnostics = _normalize_records(self.diagnostics, field_name="diagnostics", maximum=MAX_WORK_DIAGNOSTICS, item_type=WorkDiagnostic)
        object.__setattr__(self, "diagnostics", normalized_diagnostics)
        if not isinstance(self.usage, WorkUsage):
            raise TypeError("usage must be a WorkUsage")
        for field_name in ("started_at", "ended_at"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, aware_utc(value, field_name=field_name))
        if self.started_at is not None and self.ended_at is not None and self.ended_at < self.started_at:
            raise ValueError("ended_at must not precede started_at")
        error_code = None if self.error_code is None else _token(self.error_code, field_name="error_code")
        error_message = None if self.error_message is None else _bounded_operator_text(self.error_message, field_name="error_message", maximum=MAX_DIAGNOSTIC_MESSAGE_LENGTH)
        object.__setattr__(self, "error_code", error_code)
        object.__setattr__(self, "error_message", error_message)
        object.__setattr__(self, "registry_version", _version(self.registry_version, field_name="registry_version"))
        object.__setattr__(self, "policy_version", None if self.policy_version is None else _version(self.policy_version, field_name="policy_version"))
        object.__setattr__(self, "operation_semantics_id", _token(self.operation_semantics_id, field_name="operation_semantics_id"))
        object.__setattr__(self, "operation_semantics_version", _version(self.operation_semantics_version, field_name="operation_semantics_version"))
        object.__setattr__(self, "operation_semantics_digest", _digest(self.operation_semantics_digest, field_name="operation_semantics_digest"))
        if self.status == WorkResultStatus.SUCCEEDED.value and error_code is not None:
            raise ValueError("successful result must not carry an error_code")
        if self.status != WorkResultStatus.SUCCEEDED.value and error_code is None:
            raise ValueError("non-successful result requires an error_code")
        if self.status != WorkResultStatus.REJECTED.value and (self.started_at is None or self.ended_at is None):
            raise ValueError("terminal execution result requires started_at and ended_at")
        if self.schema_version != WORK_RESULT_SCHEMA_VERSION:
            raise ValueError(f"unsupported WorkResult schema version {self.schema_version!r}")
        object.__setattr__(self, "result_digest", _execution_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "work_id": self.work_id,
            "spec_digest": self.spec_digest,
            "operation_id": self.operation_id,
            "operation_version": self.operation_version,
            "handler_id": self.handler_id,
            "handler_version": self.handler_version,
            "attempt_id": self.attempt_id,
            "fencing_token": self.fencing_token,
            "config_digest": self.config_digest,
            "policy_digest": self.policy_digest,
            "registry_digest": self.registry_digest,
            "status": self.status,
            "backend_id": self.backend_id,
            "backend_version": self.backend_version,
            "output_refs": [item.to_dict() for item in self.output_refs],
            "output_manifest_digest": self.output_manifest_digest,
            "findings": [_thaw_json(item) for item in self.findings],
            "diagnostics": [item.to_dict() for item in self.diagnostics],
            "usage": self.usage.to_dict(),
            "started_at": self.started_at.isoformat() if self.started_at is not None else None,
            "ended_at": self.ended_at.isoformat() if self.ended_at is not None else None,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "registry_version": self.registry_version,
            "policy_version": self.policy_version,
            "operation_semantics_id": self.operation_semantics_id,
            "operation_semantics_version": self.operation_semantics_version,
            "operation_semantics_digest": self.operation_semantics_digest,
        }

    def to_dict(self) -> dict[str, Any]:
        result = self._unsigned_dict()
        result["result_digest"] = self.result_digest
        return result

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "WorkResult":
        if not isinstance(payload, Mapping):
            raise ValueError("WorkResult must be an object")
        _unknown_fields(payload, {
            "schema_version", "work_id", "spec_digest", "operation_id", "operation_version", "handler_id",
            "handler_version", "attempt_id", "fencing_token", "config_digest", "policy_digest", "registry_digest",
            "status", "backend_id", "backend_version", "output_refs", "output_manifest_digest", "findings",
            "diagnostics", "usage", "started_at", "ended_at", "error_code", "error_message", "registry_version",
            "policy_version", "operation_semantics_id", "operation_semantics_version", "operation_semantics_digest", "result_digest",
        }, record_name="WorkResult")
        result = cls(
            work_id=payload["work_id"],
            spec_digest=payload["spec_digest"],
            operation_id=payload["operation_id"],
            operation_version=payload["operation_version"],
            handler_id=payload["handler_id"],
            handler_version=payload["handler_version"],
            attempt_id=payload["attempt_id"],
            fencing_token=payload["fencing_token"],
            config_digest=payload["config_digest"],
            policy_digest=payload["policy_digest"],
            registry_digest=payload["registry_digest"],
            status=payload["status"],
            backend_id=payload["backend_id"],
            backend_version=payload["backend_version"],
            output_refs=tuple(WorkOutputRef.from_dict(item) for item in payload.get("output_refs", ())),
            output_manifest_digest=payload.get("output_manifest_digest"),
            findings=tuple(payload.get("findings", ())),
            diagnostics=tuple(WorkDiagnostic.from_dict(item) for item in payload.get("diagnostics", ())),
            usage=WorkUsage.from_dict(payload.get("usage", {})),
            started_at=None if payload.get("started_at") is None else _parse_datetime(payload["started_at"], field_name="started_at"),
            ended_at=None if payload.get("ended_at") is None else _parse_datetime(payload["ended_at"], field_name="ended_at"),
            error_code=payload.get("error_code"),
            error_message=payload.get("error_message"),
            schema_version=payload.get("schema_version", WORK_RESULT_SCHEMA_VERSION),
            registry_version=payload.get("registry_version", "1.0"),
            policy_version=payload.get("policy_version"),
            operation_semantics_id=payload.get("operation_semantics_id", DEFAULT_OPERATION_SEMANTICS_ID),
            operation_semantics_version=payload.get("operation_semantics_version", DEFAULT_OPERATION_SEMANTICS_VERSION),
            operation_semantics_digest=payload.get("operation_semantics_digest", DEFAULT_OPERATION_SEMANTICS_DIGEST),
        )
        supplied_digest = payload.get("result_digest")
        if supplied_digest != result.result_digest:
            raise WorkContractError("result_digest_mismatch", "serialized WorkResult digest does not match its canonical content", field_name="result_digest")
        return result

    @classmethod
    def parse(cls, payload: object) -> WorkResultParse:
        """Parse untrusted data into a non-throwing validation projection."""

        try:
            result = cls.from_dict(payload)  # type: ignore[arg-type]
        except Exception as exc:
            code = exc.code if isinstance(exc, WorkContractError) else "malformed_result"
            field_name = exc.field_name if isinstance(exc, WorkContractError) and exc.field_name else "result"
            issue = WorkValidationIssue(code, field_name, str(exc), "malformed")
            return cls_parse_failure(issue)
        return WorkResultParse(result=result, validation=WorkResultValidation.ok())

    def validate_against(
        self,
        spec: WorkSpec,
        *,
        expected_backend_id: str | None = None,
        now: datetime | None = None,
    ) -> WorkResultValidation:
        """Compare echoed authority and resource facts without mutating state."""

        if not isinstance(spec, WorkSpec):
            raise TypeError("spec must be a WorkSpec")
        issues: list[WorkValidationIssue] = []

        def compare(field_name: str, actual: object, expected: object, *, category: str, code: str) -> None:
            if actual != expected:
                issues.append(WorkValidationIssue(code, field_name, f"result {field_name} does not match the authorized WorkSpec", category))

        compare("spec_digest", self.spec_digest, spec.spec_digest, category="foreign", code="spec_digest_mismatch")
        compare("work_id", self.work_id, spec.work_id, category="foreign", code="work_id_mismatch")
        compare("attempt_id", self.attempt_id, spec.attempt_id, category="stale", code="attempt_id_mismatch")
        compare("fencing_token", self.fencing_token, spec.fencing_token, category="stale", code="fencing_token_mismatch")
        compare("operation_id", self.operation_id, spec.operation_id, category="foreign", code="operation_id_mismatch")
        compare("operation_version", self.operation_version, spec.operation_version, category="foreign", code="operation_version_mismatch")
        compare("handler_id", self.handler_id, spec.handler_id, category="foreign", code="handler_id_mismatch")
        compare("handler_version", self.handler_version, spec.handler_version, category="foreign", code="handler_version_mismatch")
        compare("config_digest", self.config_digest, spec.config_digest, category="stale", code="config_digest_mismatch")
        compare("policy_digest", self.policy_digest, spec.policy_digest, category="stale", code="policy_digest_mismatch")
        compare("registry_digest", self.registry_digest, spec.registry_digest, category="stale", code="registry_digest_mismatch")
        compare("registry_version", self.registry_version, spec.registry_version, category="stale", code="registry_version_mismatch")
        compare("policy_version", self.policy_version, spec.policy_version, category="stale", code="policy_version_mismatch")
        compare("operation_semantics_id", self.operation_semantics_id, spec.operation_semantics_id, category="foreign", code="operation_semantics_id_mismatch")
        compare("operation_semantics_version", self.operation_semantics_version, spec.operation_semantics_version, category="stale", code="operation_semantics_version_mismatch")
        compare("operation_semantics_digest", self.operation_semantics_digest, spec.operation_semantics_digest, category="stale", code="operation_semantics_digest_mismatch")
        if expected_backend_id is not None:
            compare("backend_id", self.backend_id, _token(expected_backend_id, field_name="expected_backend_id"), category="foreign", code="backend_id_mismatch")
        if self.started_at is not None and self.started_at < spec.created_at:
            issues.append(WorkValidationIssue("started_before_spec", "started_at", "result started before the WorkSpec was created", "stale"))
        if self.ended_at is not None and self.ended_at > spec.deadline and self.status not in {
            WorkResultStatus.CANCELLED.value,
            WorkResultStatus.TIMED_OUT.value,
        }:
            issues.append(WorkValidationIssue("deadline_exceeded", "ended_at", "result completed after the authorized deadline", "stale"))
        usage_checks = (
            ("cpu_seconds", self.usage.cpu_seconds, spec.resource_budget.max_cpu_seconds),
            ("wall_seconds", self.usage.wall_seconds, spec.resource_budget.max_wall_seconds),
            ("memory_bytes", self.usage.memory_bytes, spec.resource_budget.max_memory_bytes),
            ("output_bytes", self.usage.output_bytes, spec.resource_budget.max_output_bytes),
            ("temp_bytes", self.usage.temp_bytes, spec.resource_budget.max_temp_bytes),
            ("processes", self.usage.processes, spec.resource_budget.max_processes),
            ("findings", self.usage.findings, spec.resource_budget.max_findings),
            ("diagnostics", self.usage.diagnostics, spec.resource_budget.max_diagnostics),
        )
        for field_name, actual, maximum in usage_checks:
            if actual > maximum:
                issues.append(WorkValidationIssue("resource_budget_exceeded", field_name, f"reported {field_name} exceeds the authorized resource budget", "budget"))
        return WorkResultValidation.ok() if not issues else WorkResultValidation.rejected(*issues)


def cls_parse_failure(issue: WorkValidationIssue) -> WorkResultParse:
    return WorkResultParse(result=None, validation=WorkResultValidation.rejected(issue))


@dataclass(frozen=True)
class BackendNegotiation:
    """Backend/version compatibility outcome before submission."""

    accepted: bool
    backend_id: str
    backend_version: str
    spec_schema_version: str
    result_schema_version: str
    operation_version: str
    reason_code: str = "accepted"
    message: str = "backend accepts the WorkSpec contract"

    def __post_init__(self) -> None:
        if not isinstance(self.accepted, bool):
            raise TypeError("accepted must be a boolean")
        object.__setattr__(self, "backend_id", _token(self.backend_id, field_name="backend_id"))
        object.__setattr__(self, "backend_version", _version(self.backend_version, field_name="backend_version"))
        object.__setattr__(self, "spec_schema_version", _version(self.spec_schema_version, field_name="spec_schema_version"))
        object.__setattr__(self, "result_schema_version", _version(self.result_schema_version, field_name="result_schema_version"))
        object.__setattr__(self, "operation_version", _version(self.operation_version, field_name="operation_version"))
        object.__setattr__(self, "reason_code", _token(self.reason_code, field_name="reason_code"))
        object.__setattr__(self, "message", _bounded_operator_text(self.message, field_name="negotiation_message", maximum=MAX_DIAGNOSTIC_MESSAGE_LENGTH))

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "backend_id": self.backend_id,
            "backend_version": self.backend_version,
            "spec_schema_version": self.spec_schema_version,
            "result_schema_version": self.result_schema_version,
            "operation_version": self.operation_version,
            "reason_code": self.reason_code,
            "message": self.message,
        }


@dataclass(frozen=True)
class BackendCapabilities:
    """Explicit protocol/resource facts advertised by one backend."""

    backend_id: str
    backend_version: str
    supported_spec_versions: tuple[str, ...] = (WORK_SPEC_SCHEMA_VERSION,)
    supported_result_versions: tuple[str, ...] = (WORK_RESULT_SCHEMA_VERSION,)
    supported_operation_versions: tuple[str, ...] = ("1.0",)
    supports_cancel: bool = True
    supports_deadline: bool = True
    supports_fencing: bool = True
    supports_progress: bool = False
    reports_resource_usage: bool = True
    enforces_cpu_budget: bool = False
    enforces_memory_budget: bool = False
    max_resource_budget: ExecutionResourceBudget = field(default_factory=ExecutionResourceBudget)
    schema_version: str = BACKEND_CONTRACT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "backend_id", _token(self.backend_id, field_name="backend_id"))
        object.__setattr__(self, "backend_version", _version(self.backend_version, field_name="backend_version"))
        for field_name in ("supported_spec_versions", "supported_result_versions", "supported_operation_versions"):
            values = getattr(self, field_name)
            if not isinstance(values, (tuple, list)) or not values:
                raise ValueError(f"{field_name} must be a non-empty version list")
            normalized = tuple(_version(value, field_name=f"{field_name}[]") for value in values)
            if len(set(normalized)) != len(normalized):
                raise ValueError(f"{field_name} must not contain duplicates")
            object.__setattr__(self, field_name, normalized)
        for field_name in (
            "supports_cancel",
            "supports_deadline",
            "supports_fencing",
            "supports_progress",
            "reports_resource_usage",
            "enforces_cpu_budget",
            "enforces_memory_budget",
        ):
            if not isinstance(getattr(self, field_name), bool):
                raise TypeError(f"{field_name} must be a boolean")
        if not isinstance(self.max_resource_budget, ExecutionResourceBudget):
            raise TypeError("max_resource_budget must be an ExecutionResourceBudget")
        if self.schema_version != BACKEND_CONTRACT_SCHEMA_VERSION:
            raise ValueError(f"unsupported backend contract schema {self.schema_version!r}")

    def negotiate(self, spec: WorkSpec) -> BackendNegotiation:
        if not isinstance(spec, WorkSpec):
            raise TypeError("spec must be a WorkSpec")
        checks = (
            (spec.schema_version in self.supported_spec_versions, "spec_schema_unsupported", "WorkSpec schema is not supported"),
            (WORK_RESULT_SCHEMA_VERSION in self.supported_result_versions, "result_schema_unsupported", "WorkResult schema is not supported"),
            (spec.operation_version in self.supported_operation_versions, "operation_version_unsupported", "operation version is not supported"),
            (self.supports_deadline, "deadline_unsupported", "backend does not support authorized deadlines"),
            (self.supports_fencing, "fencing_unsupported", "backend does not support fencing tokens"),
            (spec.resource_budget.max_cpu_seconds <= self.max_resource_budget.max_cpu_seconds, "cpu_budget_unsupported", "requested CPU budget exceeds backend capacity"),
            (spec.resource_budget.max_wall_seconds <= self.max_resource_budget.max_wall_seconds, "wall_budget_unsupported", "requested wall budget exceeds backend capacity"),
            (spec.resource_budget.max_memory_bytes <= self.max_resource_budget.max_memory_bytes, "memory_budget_unsupported", "requested memory budget exceeds backend capacity"),
            (spec.resource_budget.max_output_bytes <= self.max_resource_budget.max_output_bytes, "output_budget_unsupported", "requested output budget exceeds backend capacity"),
            (spec.resource_budget.max_temp_bytes <= self.max_resource_budget.max_temp_bytes, "temp_budget_unsupported", "requested temp budget exceeds backend capacity"),
            (spec.resource_budget.max_processes <= self.max_resource_budget.max_processes, "process_budget_unsupported", "requested process budget exceeds backend capacity"),
        )
        for supported, code, message in checks:
            if not supported:
                return BackendNegotiation(False, self.backend_id, self.backend_version, spec.schema_version, WORK_RESULT_SCHEMA_VERSION, spec.operation_version, code, message)
        return BackendNegotiation(True, self.backend_id, self.backend_version, spec.schema_version, WORK_RESULT_SCHEMA_VERSION, spec.operation_version)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "backend_id": self.backend_id,
            "backend_version": self.backend_version,
            "supported_spec_versions": list(self.supported_spec_versions),
            "supported_result_versions": list(self.supported_result_versions),
            "supported_operation_versions": list(self.supported_operation_versions),
            "supports_cancel": self.supports_cancel,
            "supports_deadline": self.supports_deadline,
            "supports_fencing": self.supports_fencing,
            "supports_progress": self.supports_progress,
            "reports_resource_usage": self.reports_resource_usage,
            "enforces_cpu_budget": self.enforces_cpu_budget,
            "enforces_memory_budget": self.enforces_memory_budget,
            "max_resource_budget": self.max_resource_budget.to_dict(),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "BackendCapabilities":
        if not isinstance(payload, Mapping):
            raise ValueError("backend capabilities must be an object")
        _unknown_fields(payload, {
            "schema_version", "backend_id", "backend_version", "supported_spec_versions",
            "supported_result_versions", "supported_operation_versions", "supports_cancel",
            "supports_deadline", "supports_fencing", "supports_progress", "reports_resource_usage",
            "enforces_cpu_budget", "enforces_memory_budget", "max_resource_budget",
        }, record_name="backend capabilities")
        return cls(
            backend_id=payload["backend_id"],
            backend_version=payload["backend_version"],
            supported_spec_versions=tuple(payload["supported_spec_versions"]),
            supported_result_versions=tuple(payload["supported_result_versions"]),
            supported_operation_versions=tuple(payload["supported_operation_versions"]),
            supports_cancel=payload["supports_cancel"],
            supports_deadline=payload["supports_deadline"],
            supports_fencing=payload["supports_fencing"],
            supports_progress=payload.get("supports_progress", False),
            reports_resource_usage=payload.get("reports_resource_usage", True),
            enforces_cpu_budget=payload.get("enforces_cpu_budget", False),
            enforces_memory_budget=payload.get("enforces_memory_budget", False),
            max_resource_budget=ExecutionResourceBudget.from_dict(payload["max_resource_budget"]),
            schema_version=payload.get("schema_version", BACKEND_CONTRACT_SCHEMA_VERSION),
        )


@dataclass(frozen=True)
class BackendHealth:
    """Bounded liveness/readiness information, separate from job state."""

    backend_id: str
    backend_version: str
    status: BackendHealthStatus | str
    observed_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    details: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "backend_id", _token(self.backend_id, field_name="backend_id"))
        object.__setattr__(self, "backend_version", _version(self.backend_version, field_name="backend_version"))
        object.__setattr__(self, "status", _enum(self.status, BackendHealthStatus, field_name="health_status"))
        object.__setattr__(self, "observed_at", aware_utc(self.observed_at, field_name="observed_at"))
        normalized = _json_object(self.details, field_name="health_details")
        canonical_document(_thaw_json(normalized))
        object.__setattr__(self, "details", normalized)

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend_id": self.backend_id,
            "backend_version": self.backend_version,
            "status": self.status,
            "observed_at": self.observed_at.isoformat(),
            "details": _thaw_json(self.details),
        }


@dataclass(frozen=True)
class CancelRequest:
    """Fenced, idempotent cancellation request sent to a backend."""

    work_id: str
    spec_digest: str
    fencing_token: str
    reason: str
    idempotency_key: str
    requested_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        object.__setattr__(self, "work_id", _opaque(self.work_id, field_name="work_id"))
        object.__setattr__(self, "spec_digest", _digest(self.spec_digest, field_name="spec_digest"))
        object.__setattr__(self, "fencing_token", _opaque(self.fencing_token, field_name="fencing_token"))
        object.__setattr__(self, "reason", _token(self.reason, field_name="reason"))
        object.__setattr__(self, "idempotency_key", _opaque(self.idempotency_key, field_name="idempotency_key", maximum=MAX_IDEMPOTENCY_KEY_LENGTH))
        object.__setattr__(self, "requested_at", aware_utc(self.requested_at, field_name="requested_at"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "work_id": self.work_id,
            "spec_digest": self.spec_digest,
            "fencing_token": self.fencing_token,
            "reason": self.reason,
            "idempotency_key": self.idempotency_key,
            "requested_at": self.requested_at.isoformat(),
        }


@dataclass(frozen=True)
class CancellationResult:
    """Backend acknowledgement of a cancellation request."""

    work_id: str
    spec_digest: str
    fencing_token: str
    backend_id: str
    backend_version: str
    status: CancellationStatus | str
    observed_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    error_code: str | None = None
    message: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "work_id", _opaque(self.work_id, field_name="work_id"))
        object.__setattr__(self, "spec_digest", _digest(self.spec_digest, field_name="spec_digest"))
        object.__setattr__(self, "fencing_token", _opaque(self.fencing_token, field_name="fencing_token"))
        object.__setattr__(self, "backend_id", _token(self.backend_id, field_name="backend_id"))
        object.__setattr__(self, "backend_version", _version(self.backend_version, field_name="backend_version"))
        object.__setattr__(self, "status", _enum(self.status, CancellationStatus, field_name="cancellation_status"))
        object.__setattr__(self, "observed_at", aware_utc(self.observed_at, field_name="observed_at"))
        object.__setattr__(self, "error_code", None if self.error_code is None else _token(self.error_code, field_name="error_code"))
        object.__setattr__(self, "message", None if self.message is None else _bounded_operator_text(self.message, field_name="message", maximum=MAX_DIAGNOSTIC_MESSAGE_LENGTH))

    def to_dict(self) -> dict[str, Any]:
        return {
            "work_id": self.work_id,
            "spec_digest": self.spec_digest,
            "fencing_token": self.fencing_token,
            "backend_id": self.backend_id,
            "backend_version": self.backend_version,
            "status": self.status,
            "observed_at": self.observed_at.isoformat(),
            "error_code": self.error_code,
            "message": self.message,
        }


@runtime_checkable
class ExecutionBackend(Protocol):
    """Backend adapter with no persistence, transition, or lifecycle authority."""

    @property
    def backend_id(self) -> str:
        """Stable backend identity used in result attribution."""
        ...

    @property
    def backend_version(self) -> str:
        """Backend implementation version."""
        ...

    def capabilities(self) -> BackendCapabilities:
        """Return immutable protocol and resource capabilities."""
        ...

    def negotiate(self, spec: WorkSpec) -> BackendNegotiation:
        """Check schema, operation, fencing, deadline, and budget support."""
        ...

    async def submit(self, spec: WorkSpec) -> WorkResult:
        """Execute authorized work and return untrusted outcome evidence."""
        ...

    async def cancel(self, request: CancelRequest) -> CancellationResult:
        """Request cancellation without mutating lifecycle state."""
        ...

    async def health(self) -> BackendHealth:
        """Report backend health separately from pipeline/job state."""
        ...


__all__ = [
    "BACKEND_CONTRACT_SCHEMA_VERSION",
    "EXECUTION_CONTRACT_SCHEMA_VERSION",
    "WORK_RESULT_SCHEMA_VERSION",
    "WORK_SPEC_SCHEMA_VERSION",
    "BackendCapabilities",
    "BackendHealth",
    "BackendHealthStatus",
    "BackendNegotiation",
    "CancelRequest",
    "CancellationResult",
    "CancellationStatus",
    "DiagnosticLevel",
    "ExecutionBackend",
    "ExecutionResourceBudget",
    "WorkContractError",
    "WorkDiagnostic",
    "WorkInputRef",
    "WorkOutputRef",
    "WorkResult",
    "WorkResultParse",
    "WorkResultStatus",
    "WorkResultValidation",
    "WorkSpec",
    "WorkUsage",
    "WorkValidationIssue",
]
