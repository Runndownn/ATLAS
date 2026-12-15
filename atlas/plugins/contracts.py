"""Versioned, least-authority contracts for ATLAS analysis plugins.

The plugin boundary is deliberately narrower than :class:`PhaseContext`.
Plugins receive immutable identity and mediated callbacks; they do not receive
source-root objects, paths that can be opened directly, a state store, job or
phase records, lifecycle controls, publication services, or decision
authority.  Plugin output is an untrusted observation until it has crossed
the bounded ``AnalysisFinding`` contract.

This module defines the data boundary used by the registry and the legacy
adapter.  It does not discover plugins or persist findings; those concerns
remain owned by later layers.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from types import MappingProxyType
from typing import Any, Protocol

from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    canonical_document,
    document_digest,
    finite_number,
    json_safe,
    nonnegative_integer,
    optional_bounded_text,
    positive_integer,
    sha256_digest,
    verify_record_digest,
)
from atlas.recovery.semantics import (
    DEFAULT_OPERATION_SEMANTICS_DIGEST,
    DEFAULT_OPERATION_SEMANTICS_ID,
    DEFAULT_OPERATION_SEMANTICS_VERSION,
)


PLUGIN_CONTRACT_SCHEMA_VERSION = "1.0"
FINDING_SCHEMA_VERSION = "1.0"
PLUGIN_API_VERSION = "1.0"
MAX_PLUGIN_READ_BYTES = 64 * 1024 * 1024
MAX_DERIVED_ARTIFACT_BYTES = 64 * 1024 * 1024
MAX_DIAGNOSTIC_FIELDS = 64
MAX_RELATIONSHIPS = 256
MAX_FINDING_OBSERVATION_LENGTH = 16 * 1024
MAX_FINDING_REF_LENGTH = 1024

_VERSION_RE = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){1,2}$")
_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,127}$")
_SENSITIVE_ASSIGNMENT = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key|private[_ -]?key|credential)"
    r"(\s*[:=]\s*)[^\s,;\\]+"
)


class PluginCapability(str, Enum):
    """Capabilities that must be declared before a plugin can receive them."""

    FILESYSTEM_READ = "filesystem_read"
    FILESYSTEM_WRITE = "filesystem_write"
    NETWORK = "network"
    SUBPROCESS = "subprocess"
    TOOL = "tool"
    ACTIVE_CONTENT = "active_content"
    MODEL_INFERENCE = "model_inference"
    DERIVED_CONTENT_WRITE = "derived_content_write"
    SECRET_REFERENCE = "secret_reference"


class PluginBackend(str, Enum):
    """Common execution backends; deployments may add validated backend IDs."""

    IN_PROCESS = "in_process"
    ISOLATED_PROCESS = "isolated_process"
    WORKER = "worker"
    REMOTE = "remote"


class FindingSeverity(str, Enum):
    """Severity is descriptive evidence, not an approval or lifecycle action."""

    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    WARNING = "warning"
    HIGH = "high"
    CRITICAL = "critical"


class FindingConfidence(str, Enum):
    """Confidence is an attribution signal and never a policy decision."""

    UNKNOWN = "unknown"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CERTAIN = "certain"


class EvidenceType(str, Enum):
    """How an analyzer produced an observation."""

    DIRECT_OBSERVATION = "direct_observation"
    SIGNATURE = "signature"
    HEURISTIC = "heuristic"
    MODEL_INFERENCE = "model_inference"
    DERIVED = "derived"
    EXTERNAL_REFERENCE = "external_reference"
    UNKNOWN = "unknown"


def _enum_value(value: object, enum_type: type[Enum], *, field_name: str) -> str:
    normalized = getattr(value, "value", value)
    allowed = {member.value for member in enum_type}
    if normalized not in allowed:
        raise ValueError(f"{field_name} has unsupported value {normalized!r}")
    return str(normalized)


def _version(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=32)
    if _VERSION_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be a numeric version such as 1.0 or 1.0.0")
    return normalized


def _version_tuple(value: str) -> tuple[int, int, int]:
    parts = tuple(int(part) for part in value.split("."))
    return parts + (0,) * (3 - len(parts))


def _token(value: object, *, field_name: str, maximum: int = 128) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=maximum)
    if _TOKEN_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be a lowercase contract token")
    return normalized


def _string_tuple(
    values: Iterable[object],
    *,
    field_name: str,
    maximum_items: int = 128,
    maximum_length: int = 256,
    tokens: bool = False,
    allow_empty: bool = False,
) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)):
        raise ValueError(f"{field_name} must be a collection of strings")
    try:
        materialized = tuple(values)
    except TypeError as exc:
        raise ValueError(f"{field_name} must be a collection of strings") from exc
    if len(materialized) > maximum_items:
        raise ValueError(f"{field_name} contains too many values")
    if not materialized and not allow_empty:
        raise ValueError(f"{field_name} must not be empty")
    normalized: list[str] = []
    for index, value in enumerate(materialized):
        name = f"{field_name}[{index}]"
        item = _token(value, field_name=name, maximum=maximum_length) if tokens else bounded_text(value, field_name=name, maximum=maximum_length)
        if item in normalized:
            raise ValueError(f"{field_name} contains a duplicate value")
        normalized.append(item)
    return tuple(sorted(normalized))


def _capabilities(values: Iterable[PluginCapability | str]) -> frozenset[str]:
    if isinstance(values, (str, bytes)):
        raise ValueError("capabilities must be a collection")
    try:
        materialized = tuple(values)
    except TypeError as exc:
        raise ValueError("capabilities must be a collection") from exc
    allowed = {member.value for member in PluginCapability}
    normalized: set[str] = set()
    for value in materialized:
        item = getattr(value, "value", value)
        if item not in allowed:
            raise ValueError(f"unsupported plugin capability {item!r}; capabilities are explicit")
        normalized.add(str(item))
    return frozenset(normalized)


def _safe_untrusted_text(value: object, *, field_name: str, maximum: int) -> str:
    """Bound, redact, and make control characters inert in operator surfaces."""

    normalized = bounded_text(value, field_name=field_name, maximum=maximum)
    # Stop a redaction at a literal escaped control sequence.  This keeps the
    # sanitizer idempotent across ``to_dict``/``from_dict`` and avoids treating
    # ``\\u000a`` as part of a secret token.
    normalized = _SENSITIVE_ASSIGNMENT.sub(r"\1\2<REDACTED>", normalized)
    escaped: list[str] = []
    for character in normalized:
        codepoint = ord(character)
        if codepoint < 0x20 or codepoint == 0x7F:
            escaped.append(f"\\u{codepoint:04x}")
        else:
            escaped.append(character)
    return "".join(escaped)


def _safe_json(value: object, *, path: str = "<root>") -> Any:
    """Normalize JSON data and make embedded untrusted strings inert."""

    normalized = json_safe(value, path=path)
    if isinstance(normalized, str):
        return _safe_untrusted_text(normalized, field_name=path, maximum=4096) if normalized else ""
    if isinstance(normalized, list):
        return [_safe_json(item, path=f"{path}[]") for item in normalized]
    if isinstance(normalized, dict):
        return {
            key: _safe_json(item, path=f"{path}.{key}")
            for key, item in normalized.items()
        }
    return normalized


def _unknown_fields(payload: Mapping[str, Any], allowed: set[str], *, record_name: str) -> None:
    unknown = sorted(set(payload) - allowed)
    if unknown:
        raise ValueError(f"unknown {record_name} fields: {unknown}")


@dataclass(frozen=True)
class PluginResourceLimits:
    """Explicit resource expectations for one plugin invocation.

    Zero processes is valid for a pure in-process analyzer.  A descriptor that
    requests subprocess or tool capability must declare a positive process
    budget; no budget is inferred from the plugin implementation.
    """

    max_cpu_seconds: float
    max_memory_bytes: int
    max_temp_bytes: int
    max_processes: int
    timeout_seconds: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "max_cpu_seconds", finite_number(self.max_cpu_seconds, field_name="max_cpu_seconds", minimum=0.001))
        object.__setattr__(self, "max_memory_bytes", positive_integer(self.max_memory_bytes, field_name="max_memory_bytes"))
        object.__setattr__(self, "max_temp_bytes", nonnegative_integer(self.max_temp_bytes, field_name="max_temp_bytes"))
        object.__setattr__(self, "max_processes", nonnegative_integer(self.max_processes, field_name="max_processes"))
        object.__setattr__(self, "timeout_seconds", finite_number(self.timeout_seconds, field_name="timeout_seconds", minimum=0.001))

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_cpu_seconds": self.max_cpu_seconds,
            "max_memory_bytes": self.max_memory_bytes,
            "max_temp_bytes": self.max_temp_bytes,
            "max_processes": self.max_processes,
            "timeout_seconds": self.timeout_seconds,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "PluginResourceLimits":
        if not isinstance(payload, Mapping):
            raise ValueError("resources must be an object")
        _unknown_fields(payload, {
            "max_cpu_seconds",
            "max_memory_bytes",
            "max_temp_bytes",
            "max_processes",
            "timeout_seconds",
        }, record_name="plugin resource")
        return cls(
            max_cpu_seconds=payload["max_cpu_seconds"],
            max_memory_bytes=payload["max_memory_bytes"],
            max_temp_bytes=payload["max_temp_bytes"],
            max_processes=payload["max_processes"],
            timeout_seconds=payload["timeout_seconds"],
        )


# Short alias used by callers that describe these values as a budget.
PluginResourceBudget = PluginResourceLimits


@dataclass(frozen=True)
class PluginProvenance:
    """Build provenance required to distinguish changed plugin code."""

    publisher: str
    source_ref: str
    build_digest: str
    license: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "publisher", bounded_text(self.publisher, field_name="publisher", maximum=256))
        object.__setattr__(self, "source_ref", bounded_text(self.source_ref, field_name="source_ref", maximum=1024))
        object.__setattr__(self, "build_digest", sha256_digest(self.build_digest, field_name="build_digest"))
        object.__setattr__(self, "license", optional_bounded_text(self.license, field_name="license", maximum=128))

    def to_dict(self) -> dict[str, Any]:
        return {
            "publisher": self.publisher,
            "source_ref": self.source_ref,
            "build_digest": self.build_digest,
            "license": self.license,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "PluginProvenance":
        if not isinstance(payload, Mapping):
            raise ValueError("provenance must be an object")
        _unknown_fields(payload, {"publisher", "source_ref", "build_digest", "license"}, record_name="plugin provenance")
        return cls(
            publisher=payload["publisher"],
            source_ref=payload["source_ref"],
            build_digest=payload["build_digest"],
            license=payload.get("license"),
        )


@dataclass(frozen=True)
class PluginDescriptor:
    """Complete, versioned declaration of a plugin's contract and authority.

    ``capabilities`` intentionally defaults to an empty set.  An omitted
    declaration therefore means denied, never inferred permission.  The
    resource, provenance, backend, input, and output declarations are
    required constructor fields so incomplete descriptors fail at creation.
    """

    plugin_id: str
    plugin_version: str
    api_min_version: str
    api_max_version: str
    input_content_types: tuple[str, ...]
    input_artifact_types: tuple[str, ...]
    output_schema_versions: tuple[str, ...]
    resources: PluginResourceLimits
    provenance: PluginProvenance
    supported_backends: tuple[str, ...]
    capabilities: frozenset[str] = frozenset()
    deterministic: bool = False
    cacheable: bool = False
    schema_version: str = PLUGIN_CONTRACT_SCHEMA_VERSION
    operation_semantics_id: str = DEFAULT_OPERATION_SEMANTICS_ID
    operation_semantics_version: str = DEFAULT_OPERATION_SEMANTICS_VERSION
    operation_semantics_digest: str = DEFAULT_OPERATION_SEMANTICS_DIGEST

    def __post_init__(self) -> None:
        object.__setattr__(self, "plugin_id", _token(self.plugin_id, field_name="plugin_id"))
        object.__setattr__(self, "plugin_version", _version(self.plugin_version, field_name="plugin_version"))
        object.__setattr__(self, "api_min_version", _version(self.api_min_version, field_name="api_min_version"))
        object.__setattr__(self, "api_max_version", _version(self.api_max_version, field_name="api_max_version"))
        if _version_tuple(self.api_min_version) > _version_tuple(self.api_max_version):
            raise ValueError("api_min_version must not exceed api_max_version")
        object.__setattr__(
            self,
            "input_content_types",
            _string_tuple(self.input_content_types, field_name="input_content_types", maximum_length=256),
        )
        object.__setattr__(
            self,
            "input_artifact_types",
            _string_tuple(self.input_artifact_types, field_name="input_artifact_types", maximum_length=256),
        )
        object.__setattr__(
            self,
            "output_schema_versions",
            tuple(_version(value, field_name="output_schema_versions[]") for value in _string_tuple(
                self.output_schema_versions,
                field_name="output_schema_versions",
                maximum_length=32,
            )),
        )
        if not isinstance(self.resources, PluginResourceLimits):
            raise ValueError("resources must be an explicit PluginResourceLimits")
        if not isinstance(self.provenance, PluginProvenance):
            raise ValueError("provenance must be an explicit PluginProvenance")
        object.__setattr__(
            self,
            "supported_backends",
            _string_tuple(
                self.supported_backends,
                field_name="supported_backends",
                maximum_length=64,
                tokens=True,
            ),
        )
        normalized_capabilities = _capabilities(self.capabilities)
        object.__setattr__(self, "capabilities", normalized_capabilities)
        if (
            PluginCapability.SUBPROCESS.value in normalized_capabilities
            or PluginCapability.TOOL.value in normalized_capabilities
        ) and self.resources.max_processes == 0:
            raise ValueError("subprocess/tool capability requires a positive max_processes resource")
        if not isinstance(self.deterministic, bool) or not isinstance(self.cacheable, bool):
            raise ValueError("deterministic and cacheable must be booleans")
        if self.cacheable and not self.deterministic:
            raise ValueError("cacheable plugins must declare deterministic=True")
        object.__setattr__(self, "operation_semantics_id", _token(self.operation_semantics_id, field_name="operation_semantics_id"))
        object.__setattr__(self, "operation_semantics_version", _version(self.operation_semantics_version, field_name="operation_semantics_version"))
        object.__setattr__(self, "operation_semantics_digest", sha256_digest(self.operation_semantics_digest, field_name="operation_semantics_digest"))
        if self.schema_version != PLUGIN_CONTRACT_SCHEMA_VERSION:
            raise ValueError(f"unsupported plugin contract schema {self.schema_version!r}")

    @property
    def api_range(self) -> tuple[str, str]:
        """Return the inclusive API range used by registry compatibility checks."""

        return self.api_min_version, self.api_max_version

    def supports_api(self, api_version: str) -> bool:
        """Return whether one numeric API version is within this descriptor's range."""

        normalized = _version(api_version, field_name="api_version")
        candidate = _version_tuple(normalized)
        return _version_tuple(self.api_min_version) <= candidate <= _version_tuple(self.api_max_version)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "plugin_id": self.plugin_id,
            "plugin_version": self.plugin_version,
            "api_min_version": self.api_min_version,
            "api_max_version": self.api_max_version,
            "input_content_types": list(self.input_content_types),
            "input_artifact_types": list(self.input_artifact_types),
            "output_schema_versions": list(self.output_schema_versions),
            "resources": self.resources.to_dict(),
            "provenance": self.provenance.to_dict(),
            "supported_backends": list(self.supported_backends),
            "capabilities": sorted(self.capabilities),
            "deterministic": self.deterministic,
            "cacheable": self.cacheable,
            "operation_semantics_id": self.operation_semantics_id,
            "operation_semantics_version": self.operation_semantics_version,
            "operation_semantics_digest": self.operation_semantics_digest,
        }

    @property
    def descriptor_digest(self) -> str:
        """Stable digest for registry snapshots and job attribution."""

        return document_digest(self.to_dict())

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "PluginDescriptor":
        if not isinstance(payload, Mapping):
            raise ValueError("plugin descriptor must be an object")
        _unknown_fields(payload, {
            "schema_version",
            "plugin_id",
            "plugin_version",
            "api_min_version",
            "api_max_version",
            "input_content_types",
            "input_artifact_types",
            "output_schema_versions",
            "resources",
            "provenance",
            "supported_backends",
            "capabilities",
            "deterministic",
            "cacheable",
            "operation_semantics_id",
            "operation_semantics_version",
            "operation_semantics_digest",
        }, record_name="plugin descriptor")
        return cls(
            plugin_id=payload["plugin_id"],
            plugin_version=payload["plugin_version"],
            api_min_version=payload["api_min_version"],
            api_max_version=payload["api_max_version"],
            input_content_types=payload["input_content_types"],
            input_artifact_types=payload["input_artifact_types"],
            output_schema_versions=payload["output_schema_versions"],
            resources=PluginResourceLimits.from_dict(payload["resources"]),
            provenance=PluginProvenance.from_dict(payload["provenance"]),
            supported_backends=payload["supported_backends"],
            capabilities=payload.get("capabilities", ()),
            deterministic=payload.get("deterministic", False),
            cacheable=payload.get("cacheable", False),
            schema_version=payload.get("schema_version", PLUGIN_CONTRACT_SCHEMA_VERSION),
            operation_semantics_id=payload.get("operation_semantics_id", DEFAULT_OPERATION_SEMANTICS_ID),
            operation_semantics_version=payload.get("operation_semantics_version", DEFAULT_OPERATION_SEMANTICS_VERSION),
            operation_semantics_digest=payload.get("operation_semantics_digest", DEFAULT_OPERATION_SEMANTICS_DIGEST),
        )


@dataclass(frozen=True)
class AnalysisInputRef:
    """Safe identity projection of one accepted input occurrence.

    ``relative_path`` is display metadata only.  It is not an authority to
    open or write a filesystem path; reads are available only through the
    ``AnalysisContext.read_input`` callback.
    """

    source_ref: str
    relative_path: str
    artifact_type: str
    size_bytes: int
    content_ref: str | None = None
    content_type: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_ref", bounded_text(self.source_ref, field_name="source_ref", maximum=MAX_FINDING_REF_LENGTH))
        object.__setattr__(self, "relative_path", bounded_text(self.relative_path, field_name="relative_path", maximum=4096))
        object.__setattr__(self, "artifact_type", bounded_text(self.artifact_type, field_name="artifact_type", maximum=256))
        object.__setattr__(self, "size_bytes", nonnegative_integer(self.size_bytes, field_name="size_bytes"))
        object.__setattr__(self, "content_ref", optional_bounded_text(self.content_ref, field_name="content_ref", maximum=MAX_FINDING_REF_LENGTH))
        object.__setattr__(self, "content_type", optional_bounded_text(self.content_type, field_name="content_type", maximum=256))

    @property
    def name(self) -> str:
        return self.relative_path.rsplit("/", 1)[-1]

    @property
    def extension(self) -> str:
        name = self.name
        return "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_ref": self.source_ref,
            "relative_path": self.relative_path,
            "artifact_type": self.artifact_type,
            "size_bytes": self.size_bytes,
            "content_ref": self.content_ref,
            "content_type": self.content_type,
        }


# Names used by the plugin design documents and future registry code.
AnalyzerInput = AnalysisInputRef


@dataclass(frozen=True)
class DerivedArtifactRef:
    """Reference returned by a mediated derived-content write."""

    content_ref: str
    media_type: str
    size_bytes: int
    logical_name: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "content_ref", bounded_text(self.content_ref, field_name="content_ref", maximum=MAX_FINDING_REF_LENGTH))
        object.__setattr__(self, "media_type", bounded_text(self.media_type, field_name="media_type", maximum=256))
        object.__setattr__(self, "size_bytes", nonnegative_integer(self.size_bytes, field_name="size_bytes"))
        object.__setattr__(self, "logical_name", optional_bounded_text(self.logical_name, field_name="logical_name", maximum=4096))


ReadInputCallback = Callable[[int], Awaitable[bytes]]
WriteDerivedCallback = Callable[[bytes, str, str | None], Awaitable[DerivedArtifactRef]]
ProgressCallback = Callable[[int, int | None], Awaitable[None]]
DiagnosticCallback = Callable[[str, Mapping[str, Any]], Awaitable[None]]


@dataclass(frozen=True)
class AnalysisContext:
    """Least-authority execution surface for one analyzer invocation.

    The callback fields are private implementation wiring and are excluded
    from representation and equality.  A plugin can invoke only the
    mediated operations below; it cannot retrieve the callback bundle or a
    persistence/lifecycle object through this contract.
    """

    input: AnalysisInputRef
    execution_id: str
    plugin_id: str
    plugin_version: str
    max_read_bytes: int = MAX_PLUGIN_READ_BYTES
    _read_input: ReadInputCallback | None = field(default=None, repr=False, compare=False)
    _write_derived: WriteDerivedCallback | None = field(default=None, repr=False, compare=False)
    _report_progress: ProgressCallback | None = field(default=None, repr=False, compare=False)
    _emit_diagnostic: DiagnosticCallback | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.input, AnalysisInputRef):
            raise TypeError("input must be an AnalysisInputRef")
        object.__setattr__(self, "execution_id", bounded_text(self.execution_id, field_name="execution_id", maximum=256))
        object.__setattr__(self, "plugin_id", _token(self.plugin_id, field_name="plugin_id"))
        object.__setattr__(self, "plugin_version", _version(self.plugin_version, field_name="plugin_version"))
        if isinstance(self.max_read_bytes, bool) or not isinstance(self.max_read_bytes, int) or not 0 < self.max_read_bytes <= MAX_PLUGIN_READ_BYTES:
            raise ValueError(f"max_read_bytes must be between 1 and {MAX_PLUGIN_READ_BYTES}")
        for name in ("_read_input", "_write_derived", "_report_progress", "_emit_diagnostic"):
            callback = getattr(self, name)
            if callback is not None and not callable(callback):
                raise TypeError(f"{name} must be callable")

    async def read_input(self, *, max_bytes: int | None = None) -> bytes:
        """Read accepted input bytes through the host-owned bounded service."""

        if self._read_input is None:
            raise PermissionError("plugin input read capability is not wired")
        limit = self.max_read_bytes if max_bytes is None else max_bytes
        if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= self.max_read_bytes:
            raise ValueError(f"max_bytes must be between 1 and {self.max_read_bytes}")
        result = await self._read_input(limit)
        if not isinstance(result, bytes):
            raise TypeError("mediated input reader must return bytes")
        if len(result) > limit:
            raise ValueError("mediated input reader exceeded the requested byte bound")
        return result

    async def write_derived(
        self,
        data: bytes,
        *,
        media_type: str,
        logical_name: str | None = None,
    ) -> DerivedArtifactRef:
        """Write derived bytes through the host content/workspace authority."""

        if self._write_derived is None:
            raise PermissionError("derived content write capability is not wired")
        if not isinstance(data, bytes):
            raise TypeError("derived data must be bytes")
        if len(data) > MAX_DERIVED_ARTIFACT_BYTES:
            raise ValueError("derived data exceeds the contract byte bound")
        normalized_media_type = bounded_text(media_type, field_name="media_type", maximum=256)
        normalized_name = optional_bounded_text(logical_name, field_name="logical_name", maximum=4096)
        result = await self._write_derived(data, normalized_media_type, normalized_name)
        if not isinstance(result, DerivedArtifactRef):
            raise TypeError("mediated derived writer must return DerivedArtifactRef")
        if result.size_bytes != len(data):
            raise ValueError("derived writer returned a size inconsistent with the submitted bytes")
        return result

    async def report_progress(self, *, processed: int, total: int | None = None) -> None:
        """Report advisory progress without exposing lifecycle transitions."""

        if self._report_progress is None:
            raise RuntimeError("plugin progress service is not wired")
        processed_value = nonnegative_integer(processed, field_name="processed")
        total_value = None if total is None else nonnegative_integer(total, field_name="total")
        if total_value is not None and processed_value > total_value:
            raise ValueError("processed must not exceed total")
        await self._report_progress(processed_value, total_value)

    async def emit_diagnostic(self, code: str, fields: Mapping[str, Any] | None = None) -> None:
        """Emit bounded non-authoritative diagnostics through the host."""

        if self._emit_diagnostic is None:
            raise RuntimeError("plugin diagnostic service is not wired")
        normalized_code = _token(code, field_name="diagnostic_code")
        supplied = {} if fields is None else fields
        if not isinstance(supplied, Mapping):
            raise TypeError("diagnostic fields must be a mapping")
        if len(supplied) > MAX_DIAGNOSTIC_FIELDS:
            raise ValueError("diagnostic fields exceed the contract item bound")
        normalized = _safe_json(supplied, path="diagnostic_fields")
        if not isinstance(normalized, dict):  # pragma: no cover - guarded above
            raise TypeError("diagnostic fields must normalize to an object")
        canonical_document(normalized)
        await self._emit_diagnostic(normalized_code, MappingProxyType(normalized))


@dataclass(frozen=True)
class FindingRelationship:
    """A typed, non-authoritative relationship to another evidence record."""

    relation: str
    target_ref: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "relation", _token(self.relation, field_name="relation"))
        object.__setattr__(self, "target_ref", bounded_text(self.target_ref, field_name="target_ref", maximum=MAX_FINDING_REF_LENGTH))

    def to_dict(self) -> dict[str, str]:
        return {"relation": self.relation, "target_ref": self.target_ref}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "FindingRelationship":
        if not isinstance(payload, Mapping):
            raise ValueError("finding relationship must be an object")
        _unknown_fields(payload, {"relation", "target_ref"}, record_name="finding relationship")
        return cls(relation=payload["relation"], target_ref=payload["target_ref"])


@dataclass(frozen=True)
class AnalysisFinding:
    """Normalized attributed analyzer evidence.

    The record contains no command, approval, lifecycle, or publication
    operation.  ``structured_data`` is explicitly untrusted evidence and is
    recursively bounded/redacted before a stable record digest is computed.
    A finding is one record, so a result set is not limited to a metadata
    sample of fifty items.
    """

    plugin_id: str
    plugin_version: str
    output_schema_version: str
    category: str
    observation: str
    source_ref: str
    severity: FindingSeverity | str = FindingSeverity.INFO
    confidence: FindingConfidence | str = FindingConfidence.UNKNOWN
    evidence_type: EvidenceType | str = EvidenceType.DIRECT_OBSERVATION
    content_ref: str | None = None
    relationships: tuple[FindingRelationship, ...] = ()
    tool_version: str | None = None
    model_provider: str | None = None
    model_version: str | None = None
    prompt_digest: str | None = None
    observed_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    recorded_at: datetime | None = None
    structured_data: Mapping[str, Any] = field(default_factory=dict)
    finding_id: str | None = None
    schema_version: str = FINDING_SCHEMA_VERSION
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "plugin_id", _token(self.plugin_id, field_name="plugin_id"))
        object.__setattr__(self, "plugin_version", _version(self.plugin_version, field_name="plugin_version"))
        object.__setattr__(self, "output_schema_version", _version(self.output_schema_version, field_name="output_schema_version"))
        object.__setattr__(self, "category", _token(self.category, field_name="category"))
        object.__setattr__(self, "observation", _safe_untrusted_text(self.observation, field_name="observation", maximum=MAX_FINDING_OBSERVATION_LENGTH))
        object.__setattr__(self, "source_ref", bounded_text(self.source_ref, field_name="source_ref", maximum=MAX_FINDING_REF_LENGTH))
        object.__setattr__(self, "severity", _enum_value(self.severity, FindingSeverity, field_name="severity"))
        object.__setattr__(self, "confidence", _enum_value(self.confidence, FindingConfidence, field_name="confidence"))
        evidence_type = _enum_value(self.evidence_type, EvidenceType, field_name="evidence_type")
        object.__setattr__(self, "evidence_type", evidence_type)
        object.__setattr__(self, "content_ref", optional_bounded_text(self.content_ref, field_name="content_ref", maximum=MAX_FINDING_REF_LENGTH))
        if isinstance(self.relationships, (str, bytes)):
            raise ValueError("relationships must be a collection")
        normalized_relationships: list[FindingRelationship] = []
        for relationship in self.relationships:
            if isinstance(relationship, Mapping):
                relationship = FindingRelationship.from_dict(relationship)
            if not isinstance(relationship, FindingRelationship):
                raise TypeError("relationships must contain FindingRelationship records")
            normalized_relationships.append(relationship)
        if len(normalized_relationships) > MAX_RELATIONSHIPS:
            raise ValueError("finding relationships exceed the contract item bound")
        object.__setattr__(self, "relationships", tuple(normalized_relationships))
        object.__setattr__(self, "tool_version", optional_bounded_text(self.tool_version, field_name="tool_version", maximum=256))
        object.__setattr__(self, "model_provider", optional_bounded_text(self.model_provider, field_name="model_provider", maximum=256))
        object.__setattr__(self, "model_version", optional_bounded_text(self.model_version, field_name="model_version", maximum=256))
        object.__setattr__(self, "prompt_digest", None if self.prompt_digest is None else sha256_digest(self.prompt_digest, field_name="prompt_digest"))
        if evidence_type == EvidenceType.MODEL_INFERENCE.value and (
            self.model_provider is None or self.model_version is None or self.prompt_digest is None
        ):
            raise ValueError("model_inference findings require model_provider, model_version, and prompt_digest")
        object.__setattr__(self, "observed_at", aware_utc(self.observed_at, field_name="observed_at"))
        recorded = self.observed_at if self.recorded_at is None else aware_utc(self.recorded_at, field_name="recorded_at")
        object.__setattr__(self, "recorded_at", recorded)
        normalized_data = _safe_json(self.structured_data, path="structured_data")
        if not isinstance(normalized_data, dict):
            raise ValueError("structured_data must be a JSON object")
        object.__setattr__(self, "structured_data", MappingProxyType(normalized_data))
        if self.finding_id is None:
            object.__setattr__(self, "finding_id", document_digest(self._identity_dict()))
        else:
            object.__setattr__(self, "finding_id", bounded_text(self.finding_id, field_name="finding_id", maximum=128))
        if self.schema_version != FINDING_SCHEMA_VERSION:
            raise ValueError(f"unsupported finding schema {self.schema_version!r}")
        object.__setattr__(self, "record_digest", document_digest(self._unsigned_dict()))

    def _identity_dict(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "plugin_version": self.plugin_version,
            "output_schema_version": self.output_schema_version,
            "category": self.category,
            "observation": self.observation,
            "source_ref": self.source_ref,
            "severity": self.severity,
            "confidence": self.confidence,
            "evidence_type": self.evidence_type,
            "content_ref": self.content_ref,
            "relationships": [relationship.to_dict() for relationship in self.relationships],
            "tool_version": self.tool_version,
            "model_provider": self.model_provider,
            "model_version": self.model_version,
            "prompt_digest": self.prompt_digest,
            "observed_at": self.observed_at.isoformat(),
            "recorded_at": self.recorded_at.isoformat(),
            "structured_data": dict(self.structured_data),
            "schema_version": self.schema_version,
        }

    def _unsigned_dict(self) -> dict[str, Any]:
        return {**self._identity_dict(), "finding_id": self.finding_id}

    def to_dict(self) -> dict[str, Any]:
        result = self._unsigned_dict()
        result["record_digest"] = self.record_digest
        return result

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "AnalysisFinding":
        if not isinstance(payload, Mapping):
            raise ValueError("analysis finding must be an object")
        verify_record_digest(payload)
        _unknown_fields(payload, {
            "plugin_id",
            "plugin_version",
            "output_schema_version",
            "category",
            "observation",
            "source_ref",
            "severity",
            "confidence",
            "evidence_type",
            "content_ref",
            "relationships",
            "tool_version",
            "model_provider",
            "model_version",
            "prompt_digest",
            "observed_at",
            "recorded_at",
            "structured_data",
            "finding_id",
            "schema_version",
            "record_digest",
        }, record_name="analysis finding")
        result = cls(
            plugin_id=payload["plugin_id"],
            plugin_version=payload["plugin_version"],
            output_schema_version=payload["output_schema_version"],
            category=payload["category"],
            observation=payload["observation"],
            source_ref=payload["source_ref"],
            severity=payload.get("severity", FindingSeverity.INFO.value),
            confidence=payload.get("confidence", FindingConfidence.UNKNOWN.value),
            evidence_type=payload.get("evidence_type", EvidenceType.DIRECT_OBSERVATION.value),
            content_ref=payload.get("content_ref"),
            relationships=payload.get("relationships", ()),
            tool_version=payload.get("tool_version"),
            model_provider=payload.get("model_provider"),
            model_version=payload.get("model_version"),
            prompt_digest=payload.get("prompt_digest"),
            observed_at=datetime.fromisoformat(payload["observed_at"]),
            recorded_at=datetime.fromisoformat(payload["recorded_at"]) if payload.get("recorded_at") else None,
            structured_data=payload.get("structured_data", {}),
            finding_id=payload.get("finding_id"),
            schema_version=payload.get("schema_version", FINDING_SCHEMA_VERSION),
        )
        if result.record_digest != payload["record_digest"]:
            raise ValueError("record_digest does not match the analysis finding")
        return result

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any], **defaults: Any) -> "AnalysisFinding":
        """Build a finding only from known fields; unknown top-level data is rejected."""

        if not isinstance(payload, Mapping):
            raise TypeError("finding payload must be a mapping")
        allowed = {
            "plugin_id",
            "plugin_version",
            "output_schema_version",
            "category",
            "observation",
            "source_ref",
            "severity",
            "confidence",
            "evidence_type",
            "content_ref",
            "relationships",
            "tool_version",
            "model_provider",
            "model_version",
            "prompt_digest",
            "observed_at",
            "recorded_at",
            "structured_data",
            "finding_id",
            "schema_version",
        }
        _unknown_fields(payload, allowed, record_name="analysis finding")
        values = {key: value for key, value in payload.items() if key in allowed}
        values.update({key: value for key, value in defaults.items() if key not in values})
        return cls(**values)


class Analyzer(Protocol):
    """Typed analyzer shape consumed by the future deterministic registry."""

    descriptor: PluginDescriptor

    async def analyze(self, context: AnalysisContext) -> Iterable[AnalysisFinding]:
        """Return zero or more normalized, untrusted findings."""
        ...


__all__ = [
    "AnalysisContext",
    "AnalysisFinding",
    "AnalysisInputRef",
    "Analyzer",
    "AnalyzerInput",
    "DerivedArtifactRef",
    "EvidenceType",
    "FindingConfidence",
    "FindingRelationship",
    "FindingSeverity",
    "FINDING_SCHEMA_VERSION",
    "MAX_DERIVED_ARTIFACT_BYTES",
    "MAX_PLUGIN_READ_BYTES",
    "PLUGIN_API_VERSION",
    "PLUGIN_CONTRACT_SCHEMA_VERSION",
    "PluginBackend",
    "PluginCapability",
    "PluginDescriptor",
    "PluginProvenance",
    "PluginResourceBudget",
    "PluginResourceLimits",
]
