"""The single explicit read/write compatibility catalog for ATLAS contracts.

Compatibility is an authority boundary, not a convenience parser.  Every
entry names the contract owner, the versions that may be read, the versions
that may be written, and the deprecation/removal gate.  Callers must use an
explicit translator when the source and target are different; this module
never guesses how unknown fields or versions should be handled.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
import re
from types import MappingProxyType
from typing import Any

from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    document_digest,
    redact_text,
    sha256_digest,
    verify_record_digest,
)


COMPATIBILITY_CATALOG_SCHEMA_VERSION = "1.0"
COMPATIBILITY_REPORT_SCHEMA_VERSION = "1.0"
_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,127}$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,63}$")
_MAX_CONTRACTS = 512
_MAX_DECISIONS = 4096
_MAX_TELEMETRY_KEYS = 256
_MAX_TELEMETRY_EVENTS = 256


class CompatibilityOperation(str, Enum):
    """Operation whose version policy is being checked."""

    READ = "read"
    WRITE = "write"
    NEGOTIATE = "negotiate"


class CompatibilityStatus(str, Enum):
    """Closed set of operator-visible compatibility outcomes."""

    SUPPORTED = "supported"
    DEPRECATED = "deprecated"
    REQUIRES_TRANSLATION = "requires_translation"
    UNSUPPORTED = "unsupported"
    INCOMPATIBLE = "incompatible"


def _text(value: object, *, field_name: str, maximum: int = 256) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=maximum)
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in normalized):
        raise ValueError(f"{field_name} contains control characters")
    return normalized


def _token(value: object, *, field_name: str) -> str:
    normalized = _text(value, field_name=field_name, maximum=128)
    if _TOKEN_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be a lowercase contract token")
    return normalized


def _version(value: object, *, field_name: str) -> str:
    normalized = _text(value, field_name=field_name, maximum=64)
    if _VERSION_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} is not a supported contract-version token")
    return normalized


def _unique_sorted(values: Iterable[object], *, field_name: str, maximum: int = 64) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)):
        raise ValueError(f"{field_name} must be a collection")
    try:
        materialized = tuple(values)
    except TypeError as exc:
        raise ValueError(f"{field_name} must be a collection") from exc
    if not materialized or len(materialized) > maximum:
        raise ValueError(f"{field_name} must contain between one and {maximum} values")
    normalized = tuple(sorted({_version(value, field_name=f"{field_name}[]") for value in materialized}))
    if len(normalized) != len(materialized):
        raise ValueError(f"{field_name} must not contain duplicate versions")
    return normalized


def _optional_versions(values: Iterable[object], *, field_name: str, maximum: int = 64) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)):
        raise ValueError(f"{field_name} must be a collection")
    try:
        materialized = tuple(values)
    except TypeError as exc:
        raise ValueError(f"{field_name} must be a collection") from exc
    if len(materialized) > maximum:
        raise ValueError(f"{field_name} contains too many versions")
    if not materialized:
        return ()
    normalized = tuple(_version(value, field_name=f"{field_name}[]") for value in materialized)
    if len(set(normalized)) != len(normalized):
        raise ValueError(f"{field_name} must not contain duplicate versions")
    return normalized


@dataclass(frozen=True)
class ContractDescriptor:
    """One explicit persisted or public contract and its version policy."""

    contract_id: str
    kind: str
    current_version: str
    read_versions: tuple[str, ...]
    write_versions: tuple[str, ...]
    source: str
    authority_bearing: bool = True
    version_order: tuple[str, ...] = ()
    deprecated_versions: tuple[str, ...] = ()
    replacement_contract_id: str | None = None
    removal_gate: str | None = None
    schema_path: str | None = None
    notes: str = ""
    schema_version: str = COMPATIBILITY_CATALOG_SCHEMA_VERSION
    descriptor_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "contract_id", _token(self.contract_id, field_name="contract_id"))
        object.__setattr__(self, "kind", _token(self.kind, field_name="kind"))
        object.__setattr__(self, "current_version", _version(self.current_version, field_name="current_version"))
        read_versions = _unique_sorted(self.read_versions, field_name="read_versions")
        write_versions = _optional_versions(self.write_versions, field_name="write_versions")
        object.__setattr__(self, "read_versions", read_versions)
        object.__setattr__(self, "write_versions", write_versions)
        if self.current_version not in read_versions:
            raise ValueError("current_version must be readable")
        if write_versions and self.current_version not in write_versions:
            raise ValueError("current_version must be writable when the contract has write support")
        order = _optional_versions(self.version_order, field_name="version_order")
        if not order:
            order = tuple(sorted(set(read_versions) | set(write_versions)))
        all_versions = set(read_versions) | set(write_versions)
        if not all_versions.issubset(order):
            raise ValueError("version_order must include every readable and writable version")
        if len(order) != len(set(order)):
            raise ValueError("version_order must not contain duplicates")
        object.__setattr__(self, "version_order", order)
        deprecated = _optional_versions(self.deprecated_versions, field_name="deprecated_versions")
        if not set(deprecated).issubset(read_versions):
            raise ValueError("deprecated_versions must be readable versions")
        object.__setattr__(self, "deprecated_versions", deprecated)
        if not isinstance(self.authority_bearing, bool):
            raise TypeError("authority_bearing must be boolean")
        object.__setattr__(self, "source", _text(self.source, field_name="source", maximum=256))
        object.__setattr__(self, "schema_path", None if self.schema_path is None else _text(self.schema_path, field_name="schema_path", maximum=512))
        object.__setattr__(self, "notes", "" if not self.notes else redact_text(self.notes, field_name="notes", maximum=1024))
        if self.replacement_contract_id is not None:
            replacement = _token(self.replacement_contract_id, field_name="replacement_contract_id")
            if replacement == self.contract_id:
                raise ValueError("replacement_contract_id must differ from contract_id")
            object.__setattr__(self, "replacement_contract_id", replacement)
        if deprecated and not self.removal_gate:
            raise ValueError("deprecated contracts require an explicit removal_gate")
        if self.removal_gate is not None:
            object.__setattr__(self, "removal_gate", _token(self.removal_gate, field_name="removal_gate"))
        if self.schema_version != COMPATIBILITY_CATALOG_SCHEMA_VERSION:
            raise ValueError(f"unsupported compatibility descriptor schema {self.schema_version!r}")
        object.__setattr__(self, "descriptor_digest", document_digest(self._unsigned_dict()))

    @property
    def is_deprecated(self) -> bool:
        return bool(self.deprecated_versions)

    def supports(self, version: str, operation: CompatibilityOperation | str) -> bool:
        normalized = _version(version, field_name="version")
        operation_value = getattr(operation, "value", operation)
        if operation_value == CompatibilityOperation.READ.value:
            return normalized in self.read_versions
        if operation_value == CompatibilityOperation.WRITE.value:
            return normalized in self.write_versions
        if operation_value == CompatibilityOperation.NEGOTIATE.value:
            return normalized in self.read_versions or normalized in self.write_versions
        raise ValueError(f"unsupported compatibility operation {operation_value!r}")

    def version_relation(self, version: str) -> str:
        """Classify an unknown version using the explicit order, never parsing guesses."""

        normalized = _version(version, field_name="version")
        if normalized in self.version_order:
            current_index = self.version_order.index(self.current_version)
            version_index = self.version_order.index(normalized)
            if version_index < current_index:
                return "older"
            if version_index > current_index:
                return "newer"
            return "current"
        return "unknown"

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "contract_id": self.contract_id,
            "kind": self.kind,
            "current_version": self.current_version,
            "read_versions": list(self.read_versions),
            "write_versions": list(self.write_versions),
            "source": self.source,
            "authority_bearing": self.authority_bearing,
            "version_order": list(self.version_order),
            "deprecated_versions": list(self.deprecated_versions),
            "replacement_contract_id": self.replacement_contract_id,
            "removal_gate": self.removal_gate,
            "schema_path": self.schema_path,
            "notes": self.notes,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "descriptor_digest": self.descriptor_digest}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ContractDescriptor":
        if not isinstance(payload, Mapping):
            raise ValueError("compatibility descriptor must be an object")
        verify_record_digest(payload, field_name="descriptor_digest")
        allowed = {
            "schema_version", "contract_id", "kind", "current_version", "read_versions", "write_versions",
            "source", "authority_bearing", "version_order", "deprecated_versions", "replacement_contract_id",
            "removal_gate", "schema_path", "notes", "descriptor_digest",
        }
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"unknown compatibility descriptor fields: {unknown}")
        return cls(
            schema_version=payload["schema_version"],
            contract_id=payload["contract_id"],
            kind=payload["kind"],
            current_version=payload["current_version"],
            read_versions=tuple(payload["read_versions"]),
            write_versions=tuple(payload["write_versions"]),
            source=payload["source"],
            authority_bearing=payload["authority_bearing"],
            version_order=tuple(payload.get("version_order", ())),
            deprecated_versions=tuple(payload.get("deprecated_versions", ())),
            replacement_contract_id=payload.get("replacement_contract_id"),
            removal_gate=payload.get("removal_gate"),
            schema_path=payload.get("schema_path"),
            notes=payload.get("notes", ""),
        )


@dataclass(frozen=True)
class CompatibilityRequest:
    """One version-bearing record, plugin, or configuration to assess."""

    contract_id: str
    version: str
    operation: CompatibilityOperation | str = CompatibilityOperation.READ
    subject_ref: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "contract_id", _token(self.contract_id, field_name="contract_id"))
        object.__setattr__(self, "version", _version(self.version, field_name="version"))
        operation = getattr(self.operation, "value", self.operation)
        if operation not in {item.value for item in CompatibilityOperation}:
            raise ValueError(f"unsupported compatibility operation {operation!r}")
        object.__setattr__(self, "operation", operation)
        if self.subject_ref is not None:
            object.__setattr__(self, "subject_ref", redact_text(self.subject_ref, field_name="subject_ref", maximum=256))

    @classmethod
    def from_value(cls, value: "CompatibilityRequest | Mapping[str, Any]") -> "CompatibilityRequest":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise ValueError("compatibility request must be a request or object")
        allowed = {"contract_id", "version", "operation", "subject_ref"}
        unknown = sorted(set(value) - allowed)
        if unknown:
            raise ValueError(f"unknown compatibility request fields: {unknown}")
        return cls(
            contract_id=value["contract_id"],
            version=value["version"],
            operation=value.get("operation", CompatibilityOperation.READ.value),
            subject_ref=value.get("subject_ref"),
        )


@dataclass(frozen=True)
class CompatibilityDecision:
    """Actionable result of one catalog check."""

    contract_id: str
    operation: str
    requested_version: str
    current_version: str | None
    status: CompatibilityStatus | str
    allowed: bool
    reason_code: str
    action: str
    authority_bearing: bool
    deprecated: bool = False
    translator_required: bool = False
    replacement_contract_id: str | None = None
    subject_ref: str | None = None
    decision_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "contract_id", _token(self.contract_id, field_name="contract_id"))
        operation = getattr(self.operation, "value", self.operation)
        if operation not in {item.value for item in CompatibilityOperation}:
            raise ValueError(f"unsupported compatibility operation {operation!r}")
        object.__setattr__(self, "operation", operation)
        object.__setattr__(self, "requested_version", _version(self.requested_version, field_name="requested_version"))
        if self.current_version is not None:
            object.__setattr__(self, "current_version", _version(self.current_version, field_name="current_version"))
        status = getattr(self.status, "value", self.status)
        if status not in {item.value for item in CompatibilityStatus}:
            raise ValueError(f"unsupported compatibility status {status!r}")
        object.__setattr__(self, "status", status)
        if not isinstance(self.allowed, bool) or not isinstance(self.authority_bearing, bool):
            raise TypeError("allowed and authority_bearing must be boolean")
        if not isinstance(self.deprecated, bool) or not isinstance(self.translator_required, bool):
            raise TypeError("deprecated and translator_required must be boolean")
        object.__setattr__(self, "reason_code", _token(self.reason_code, field_name="reason_code"))
        object.__setattr__(self, "action", redact_text(self.action, field_name="action", maximum=512))
        if self.replacement_contract_id is not None:
            object.__setattr__(self, "replacement_contract_id", _token(self.replacement_contract_id, field_name="replacement_contract_id"))
        if self.subject_ref is not None:
            object.__setattr__(self, "subject_ref", redact_text(self.subject_ref, field_name="subject_ref", maximum=256))
        object.__setattr__(self, "decision_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "contract_id": self.contract_id,
            "operation": self.operation,
            "requested_version": self.requested_version,
            "current_version": self.current_version,
            "status": self.status,
            "allowed": self.allowed,
            "reason_code": self.reason_code,
            "action": self.action,
            "authority_bearing": self.authority_bearing,
            "deprecated": self.deprecated,
            "translator_required": self.translator_required,
            "replacement_contract_id": self.replacement_contract_id,
            "subject_ref": self.subject_ref,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "decision_digest": self.decision_digest}


@dataclass(frozen=True)
class CompatibilityReport:
    """Bounded pre-upgrade compatibility report."""

    catalog_digest: str
    decisions: tuple[CompatibilityDecision, ...]
    generated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = COMPATIBILITY_REPORT_SCHEMA_VERSION
    report_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "catalog_digest", sha256_digest(self.catalog_digest, field_name="catalog_digest"))
        if not isinstance(self.decisions, (tuple, list)) or len(self.decisions) > _MAX_DECISIONS:
            raise ValueError("compatibility report decisions are bounded")
        if any(not isinstance(item, CompatibilityDecision) for item in self.decisions):
            raise TypeError("compatibility report decisions must be CompatibilityDecision records")
        object.__setattr__(self, "decisions", tuple(self.decisions))
        object.__setattr__(self, "generated_at", aware_utc(self.generated_at, field_name="generated_at"))
        if self.schema_version != COMPATIBILITY_REPORT_SCHEMA_VERSION:
            raise ValueError(f"unsupported compatibility report schema {self.schema_version!r}")
        object.__setattr__(self, "report_digest", document_digest(self._unsigned_dict()))

    @property
    def affected_count(self) -> int:
        return sum(not item.allowed or item.deprecated or item.translator_required for item in self.decisions)

    @property
    def unsupported_count(self) -> int:
        return sum(not item.allowed for item in self.decisions)

    @property
    def deprecated_count(self) -> int:
        return sum(item.deprecated for item in self.decisions)

    @property
    def translator_count(self) -> int:
        return sum(item.translator_required for item in self.decisions)

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "catalog_digest": self.catalog_digest,
            "decisions": [item.to_dict() for item in self.decisions],
            "generated_at": self.generated_at.isoformat(),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            **self._unsigned_dict(),
            "affected_count": self.affected_count,
            "unsupported_count": self.unsupported_count,
            "deprecated_count": self.deprecated_count,
            "translator_count": self.translator_count,
            "report_digest": self.report_digest,
        }


@dataclass(frozen=True)
class CompatibilityNegotiation:
    """Deterministic intersection result for plugin/protocol handshakes."""

    contract_id: str
    offered_versions: tuple[str, ...]
    selected_version: str | None
    accepted: bool
    status: CompatibilityStatus | str
    reason_code: str
    action: str
    negotiation_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "contract_id", _token(self.contract_id, field_name="contract_id"))
        object.__setattr__(self, "offered_versions", _unique_sorted(self.offered_versions, field_name="offered_versions"))
        if self.selected_version is not None:
            object.__setattr__(self, "selected_version", _version(self.selected_version, field_name="selected_version"))
        if not isinstance(self.accepted, bool):
            raise TypeError("accepted must be boolean")
        status = getattr(self.status, "value", self.status)
        if status not in {item.value for item in CompatibilityStatus}:
            raise ValueError(f"unsupported compatibility status {status!r}")
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "reason_code", _token(self.reason_code, field_name="reason_code"))
        object.__setattr__(self, "action", redact_text(self.action, field_name="action", maximum=512))
        object.__setattr__(self, "negotiation_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "contract_id": self.contract_id,
            "offered_versions": list(self.offered_versions),
            "selected_version": self.selected_version,
            "accepted": self.accepted,
            "status": self.status,
            "reason_code": self.reason_code,
            "action": self.action,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "negotiation_digest": self.negotiation_digest}


@dataclass(frozen=True)
class PluginNegotiation:
    """Combined plugin API, output, and optional protocol negotiation."""

    plugin_id: str
    accepted: bool
    api_version: str | None
    protocol_version: str | None
    output_schema_versions: tuple[str, ...]
    failures: tuple[str, ...] = ()
    negotiation_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "plugin_id", _token(self.plugin_id, field_name="plugin_id"))
        if self.api_version is not None:
            object.__setattr__(self, "api_version", _version(self.api_version, field_name="api_version"))
        if self.protocol_version is not None:
            object.__setattr__(self, "protocol_version", _version(self.protocol_version, field_name="protocol_version"))
        object.__setattr__(self, "output_schema_versions", _optional_versions(self.output_schema_versions, field_name="output_schema_versions"))
        if len(self.failures) > 32:
            raise ValueError("plugin negotiation failures are bounded")
        object.__setattr__(self, "failures", tuple(_token(item, field_name="failure") for item in self.failures))
        if not isinstance(self.accepted, bool):
            raise TypeError("accepted must be boolean")
        object.__setattr__(self, "negotiation_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "accepted": self.accepted,
            "api_version": self.api_version,
            "protocol_version": self.protocol_version,
            "output_schema_versions": list(self.output_schema_versions),
            "failures": list(self.failures),
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "negotiation_digest": self.negotiation_digest}


@dataclass(frozen=True)
class CatalogCompleteness:
    """Completeness result for the required contract lane set."""

    required_contract_ids: tuple[str, ...]
    present_contract_ids: tuple[str, ...]
    missing_contract_ids: tuple[str, ...]
    catalog_digest: str

    @property
    def complete(self) -> bool:
        return not self.missing_contract_ids

    def to_dict(self) -> dict[str, Any]:
        return {
            "complete": self.complete,
            "required_contract_ids": list(self.required_contract_ids),
            "present_contract_ids": list(self.present_contract_ids),
            "missing_contract_ids": list(self.missing_contract_ids),
            "catalog_digest": self.catalog_digest,
        }


class DeprecationTelemetry:
    """Bounded, secret-free telemetry for deprecated contract use."""

    def __init__(self, *, max_events: int = _MAX_TELEMETRY_EVENTS, max_keys: int = _MAX_TELEMETRY_KEYS) -> None:
        if isinstance(max_events, bool) or not isinstance(max_events, int) or not 0 <= max_events <= 4096:
            raise ValueError("max_events must be between zero and 4096")
        if isinstance(max_keys, bool) or not isinstance(max_keys, int) or not 1 <= max_keys <= 4096:
            raise ValueError("max_keys must be between one and 4096")
        from threading import Lock

        self.max_events = max_events
        self.max_keys = max_keys
        self._counts: dict[str, int] = {}
        self._events: list[dict[str, Any]] = []
        self._overflow_count = 0
        self._lock = Lock()

    def record(
        self,
        *,
        contract_id: str,
        input_version: str,
        operation: CompatibilityOperation | str,
        target_contract_id: str | None = None,
        target_version: str | None = None,
        target_digest: str | None = None,
        status: str = CompatibilityStatus.DEPRECATED.value,
    ) -> dict[str, Any]:
        contract = _token(contract_id, field_name="contract_id")
        version = _version(input_version, field_name="input_version")
        operation_value = getattr(operation, "value", operation)
        if operation_value not in {item.value for item in CompatibilityOperation}:
            raise ValueError(f"unsupported compatibility operation {operation_value!r}")
        if target_contract_id is not None:
            target_contract_id = _token(target_contract_id, field_name="target_contract_id")
        if target_version is not None:
            target_version = _version(target_version, field_name="target_version")
        if target_digest is not None:
            target_digest = sha256_digest(target_digest, field_name="target_digest")
        status_value = getattr(status, "value", status)
        if status_value not in {item.value for item in CompatibilityStatus}:
            raise ValueError(f"unsupported deprecation status {status_value!r}")
        key = f"{contract}:{version}:{operation_value}"
        event = {
            "event": "atlas.compat.deprecated_used",
            "contract_id": contract,
            "input_version": version,
            "operation": operation_value,
            "target_contract_id": target_contract_id,
            "target_version": target_version,
            "target_digest": target_digest,
            "status": status_value,
            "sensitive_values_logged": False,
        }
        with self._lock:
            if key in self._counts or len(self._counts) < self.max_keys:
                self._counts[key] = self._counts.get(key, 0) + 1
            else:
                self._overflow_count += 1
            if self.max_events:
                self._events.append(dict(event))
                del self._events[:-self.max_events]
        return dict(event)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "counts": dict(sorted(self._counts.items())),
                "events": [dict(event) for event in self._events],
                "overflow_count": self._overflow_count,
                "max_events": self.max_events,
                "max_keys": self.max_keys,
            }


def _contract(
    contract_id: str,
    kind: str,
    current_version: str,
    source: str,
    *,
    read_versions: tuple[str, ...] | None = None,
    write_versions: tuple[str, ...] | None = None,
    version_order: tuple[str, ...] | None = None,
    authority_bearing: bool = True,
    deprecated_versions: tuple[str, ...] = (),
    replacement_contract_id: str | None = None,
    removal_gate: str | None = None,
    schema_path: str | None = None,
    notes: str = "",
) -> ContractDescriptor:
    return ContractDescriptor(
        contract_id=contract_id,
        kind=kind,
        current_version=current_version,
        read_versions=read_versions or (current_version,),
        write_versions=(current_version,) if write_versions is None else write_versions,
        version_order=version_order or (current_version,),
        source=source,
        authority_bearing=authority_bearing,
        deprecated_versions=deprecated_versions,
        replacement_contract_id=replacement_contract_id,
        removal_gate=removal_gate,
        schema_path=schema_path,
        notes=notes,
    )


def _default_contracts() -> tuple[ContractDescriptor, ...]:
    """Declare the current persisted/public lanes and their owners."""

    entries = (
        _contract("atlas.database", "database", "33", "atlas/persistence/migrations/__init__.py"),
        _contract("atlas.config", "config", "1.0", "atlas/config/models.py", schema_path="atlas/schema/pipeline-definition-v1.schema.json"),
        _contract("atlas.pipeline.definition", "pipeline", "1.0", "atlas/config/models.py", schema_path="atlas/schema/pipeline-definition-v1.schema.json"),
        _contract(
            "atlas.pipeline.legacy-config", "config", "0.1", "atlas/config/legacy.py",
            write_versions=(), version_order=("0.1",), deprecated_versions=("0.1",),
            replacement_contract_id="atlas.pipeline.definition", removal_gate="migration_and_rollback_evidence",
            notes="Read-only legacy input; use the explicit v0.1 to v1.0 translator.",
        ),
        _contract("atlas.config.phase-policy", "config", "1.0", "atlas/config/phases.py"),
        _contract("atlas.events.envelope", "event", "atlas-events/v1", "atlas/events/contracts.py", schema_path="atlas/schema/event-envelope-v1.schema.json"),
        _contract("atlas.events.record", "event", "1.0", "atlas/events/models.py"),
        _contract("atlas.webhook.envelope", "event", "atlas-webhooks/v1", "atlas/models/webhooks.py", schema_path="atlas/schema/webhook-v1.schema.json"),
        _contract("atlas.api.transport", "api", "atlas-api/v1", "atlas/api/contracts.py", schema_path="atlas/schema/api-contracts-v1.schema.json"),
        _contract("atlas.api.rest", "api", "atlas-rest/v1", "atlas/api/rest.py"),
        _contract("atlas.status.job", "status", "1.0", "atlas/status/models.py", schema_path="atlas/schema/job-status-v1.schema.json"),
        _contract("atlas.status.public", "status", "atlas-status-public/v1", "atlas/status/models.py"),
        _contract("atlas.health", "status", "atlas-health/v1", "atlas/status/health.py", schema_path="atlas/schema/health-v1.schema.json"),
        _contract("atlas.diagnostics.bundle", "diagnostic", "atlas-diagnostic-bundle/v1", "atlas/diagnostics/bundle.py"),
        _contract("atlas.diagnostics.manifest", "manifest", "atlas-diagnostic-manifest/v1", "atlas/diagnostics/bundle.py", schema_path="atlas/schema/diagnostic-bundle-manifest-v1.schema.json"),
        _contract("atlas.telemetry.log", "telemetry", "1.0", "atlas/telemetry/logging.py", schema_path="atlas/schema/telemetry-envelope-v1.schema.json"),
        _contract("atlas.telemetry.metrics", "telemetry", "1.0", "atlas/telemetry/metrics.py", schema_path="atlas/schema/metrics-catalog-v1.schema.json"),
        _contract("atlas.telemetry.trace", "telemetry", "1.0", "atlas/telemetry/tracing.py"),
        _contract("atlas.telemetry.error-catalog", "telemetry", "1.0", "atlas/telemetry/errors.py"),
        _contract("atlas.telemetry.redaction", "telemetry", "1.0", "atlas/telemetry/redaction.py"),
        _contract("atlas.plugins.contract", "plugin", "1.0", "atlas/plugins/contracts.py"),
        _contract("atlas.plugins.api", "plugin", "1.0", "atlas/plugins/contracts.py"),
        _contract("atlas.plugins.finding", "finding", "1.0", "atlas/plugins/contracts.py"),
        _contract("atlas.plugins.registry", "plugin", "1.0", "atlas/plugins/registry.py"),
        _contract("atlas.plugins.policy", "policy", "1.0", "atlas/plugins/policy.py"),
        _contract("atlas.evidence", "evidence", "1.0", "atlas/models/evidence.py"),
        _contract("atlas.evidence.set", "evidence", "1.0", "atlas/models/evidence.py"),
        _contract("atlas.finding", "finding", "1.0", "atlas/models/findings.py"),
        _contract("atlas.checkpoint", "checkpoint", "1.0", "atlas/models/checkpoints.py"),
        _contract("atlas.claim", "claim", "1.0", "atlas/models/claims.py"),
        _contract("atlas.command", "command", "1.0", "atlas/models/commands.py"),
        _contract("atlas.control", "control", "1.0", "atlas/models/controls.py"),
        _contract("atlas.phase-state", "state", "1.0", "atlas/models/states.py"),
        _contract("atlas.progress", "progress", "1.0", "atlas/models/progress.py"),
        _contract("atlas.work-item", "work", "1.0", "atlas/models/work_items.py"),
        _contract("atlas.review", "review", "1.0", "atlas/models/review.py"),
        _contract("atlas.publication", "publication", "1.0", "atlas/models/publication.py"),
        _contract("atlas.artifact", "artifact", "1.0", "atlas/artifacts/models.py"),
        _contract("atlas.artifact.content", "artifact", "1.0", "atlas/artifacts/models.py"),
        _contract("atlas.artifact.derivation", "artifact", "1.0", "atlas/artifacts/models.py"),
        _contract("atlas.artifact.lineage", "artifact", "1.0", "atlas/artifacts/lineage.py"),
        _contract("atlas.artifact.workspace", "artifact", "1.0", "atlas/artifacts/workspace.py"),
        _contract("atlas.execution.work-spec", "execution", "1.0", "atlas/execution/base.py"),
        _contract("atlas.execution.work-result", "execution", "1.0", "atlas/execution/base.py"),
        _contract("atlas.execution.protocol", "protocol", "1.0", "atlas/execution/protocol.py"),
        _contract("atlas.execution.capability-policy", "policy", "1.0", "atlas/execution/capabilities.py"),
        _contract("atlas.recovery.decision", "recovery", "1.0", "atlas/recovery/models.py"),
        _contract("atlas.recovery.policy", "recovery", "1.0", "atlas/recovery/policy.py"),
        _contract("atlas.recovery.semantics", "recovery", "1.0", "atlas/recovery/semantics.py"),
        _contract("atlas.resource-budget", "resource", "1.0", "atlas/resources/budgets.py"),
        _contract("atlas.retention", "retention", "1.0", "atlas/retention/models.py"),
        _contract("atlas.backup.manifest", "manifest", "atlas-backup/v1", "atlas/persistence/backup.py"),
        _contract("atlas.daemon.protocol", "protocol", "1.0", "atlas/service/daemon.py"),
    )
    return tuple(sorted(entries, key=lambda item: item.contract_id))


DEFAULT_CONTRACT_IDS = tuple(item.contract_id for item in _default_contracts())


class CompatibilityCatalog:
    """Immutable catalog with fail-closed evaluation and negotiation."""

    def __init__(self, contracts: Iterable[ContractDescriptor]) -> None:
        materialized = tuple(contracts)
        if not materialized or len(materialized) > _MAX_CONTRACTS:
            raise ValueError(f"compatibility catalog must contain between one and {_MAX_CONTRACTS} contracts")
        if any(not isinstance(item, ContractDescriptor) for item in materialized):
            raise TypeError("compatibility catalog contains a non-descriptor value")
        ordered = tuple(sorted(materialized, key=lambda item: item.contract_id))
        if len({item.contract_id for item in ordered}) != len(ordered):
            raise ValueError("compatibility catalog contains duplicate contract IDs")
        by_id = {item.contract_id: item for item in ordered}
        for item in ordered:
            if item.replacement_contract_id is not None and item.replacement_contract_id not in by_id:
                raise ValueError(f"replacement contract {item.replacement_contract_id!r} is not registered")
        self._contracts = ordered
        self._by_id = MappingProxyType(by_id)
        self.catalog_digest = document_digest(self._unsigned_dict())

    @property
    def contracts(self) -> tuple[ContractDescriptor, ...]:
        return self._contracts

    def get(self, contract_id: str) -> ContractDescriptor:
        normalized = _token(contract_id, field_name="contract_id")
        try:
            return self._by_id[normalized]
        except KeyError as exc:
            raise KeyError(f"unknown compatibility contract {normalized!r}; register it explicitly") from exc

    def evaluate(
        self,
        contract_id: str,
        version: str,
        operation: CompatibilityOperation | str = CompatibilityOperation.READ,
        *,
        subject_ref: str | None = None,
    ) -> CompatibilityDecision:
        operation_value = getattr(operation, "value", operation)
        if operation_value not in {item.value for item in CompatibilityOperation}:
            raise ValueError(f"unsupported compatibility operation {operation_value!r}")
        normalized_version = _version(version, field_name="version")
        try:
            descriptor = self.get(contract_id)
        except KeyError:
            return CompatibilityDecision(
                contract_id=contract_id,
                operation=operation_value,
                requested_version=normalized_version,
                current_version=None,
                status=CompatibilityStatus.UNSUPPORTED,
                allowed=False,
                reason_code="unknown_contract",
                action="Register the contract owner and its explicit read/write policy before use.",
                authority_bearing=True,
                subject_ref=subject_ref,
            )
        supported = descriptor.supports(normalized_version, operation_value)
        deprecated = normalized_version in descriptor.deprecated_versions
        if supported and deprecated:
            return CompatibilityDecision(
                contract_id=descriptor.contract_id,
                operation=operation_value,
                requested_version=normalized_version,
                current_version=descriptor.current_version,
                status=CompatibilityStatus.DEPRECATED,
                allowed=operation_value != CompatibilityOperation.WRITE.value,
                reason_code="deprecated_version",
                action="Migrate through the registered translator and retain rollback evidence before removal.",
                authority_bearing=descriptor.authority_bearing,
                deprecated=True,
                translator_required=True,
                replacement_contract_id=descriptor.replacement_contract_id,
                subject_ref=subject_ref,
            )
        if supported:
            return CompatibilityDecision(
                contract_id=descriptor.contract_id,
                operation=operation_value,
                requested_version=normalized_version,
                current_version=descriptor.current_version,
                status=CompatibilityStatus.SUPPORTED,
                allowed=True,
                reason_code="supported",
                action="No compatibility action is required.",
                authority_bearing=descriptor.authority_bearing,
                subject_ref=subject_ref,
            )
        relation = descriptor.version_relation(normalized_version)
        reason_code = {
            "newer": "newer_version_unsupported",
            "older": "older_version_unsupported",
            "unknown": "unknown_version",
            "current": "operation_not_supported",
        }[relation]
        if operation_value == CompatibilityOperation.WRITE.value and normalized_version in descriptor.read_versions:
            reason_code = "read_only_version"
        action = (
            "Add an explicit translator and validate its lossiness, or use the current writable version."
            if descriptor.authority_bearing
            else "Use a registered reader/writer for this version; do not infer fields."
        )
        return CompatibilityDecision(
            contract_id=descriptor.contract_id,
            operation=operation_value,
            requested_version=normalized_version,
            current_version=descriptor.current_version,
            status=CompatibilityStatus.REQUIRES_TRANSLATION if normalized_version in descriptor.read_versions else CompatibilityStatus.UNSUPPORTED,
            allowed=False,
            reason_code=reason_code,
            action=action,
            authority_bearing=descriptor.authority_bearing,
            translator_required=normalized_version in descriptor.read_versions,
            replacement_contract_id=descriptor.replacement_contract_id,
            subject_ref=subject_ref,
        )

    check = evaluate

    def report(self, requests: Iterable[CompatibilityRequest | Mapping[str, Any]]) -> CompatibilityReport:
        materialized = tuple(CompatibilityRequest.from_value(item) for item in requests)
        if len(materialized) > _MAX_DECISIONS:
            raise ValueError("compatibility report request count is bounded")
        decisions = tuple(
            self.evaluate(
                item.contract_id,
                item.version,
                item.operation,
                subject_ref=item.subject_ref,
            )
            for item in materialized
        )
        return CompatibilityReport(catalog_digest=self.catalog_digest, decisions=decisions)

    def negotiate(
        self,
        contract_id: str,
        offered_versions: Iterable[str],
        *,
        operation: CompatibilityOperation | str = CompatibilityOperation.NEGOTIATE,
    ) -> CompatibilityNegotiation:
        descriptor = self.get(contract_id)
        offered = _unique_sorted(offered_versions, field_name="offered_versions")
        operation_value = getattr(operation, "value", operation)
        if operation_value not in {item.value for item in CompatibilityOperation}:
            raise ValueError(f"unsupported compatibility operation {operation_value!r}")
        if operation_value == CompatibilityOperation.WRITE.value:
            supported = set(descriptor.write_versions)
        else:
            supported = set(descriptor.read_versions)
        common = [version for version in descriptor.version_order if version in offered and version in supported]
        if common:
            selected = common[-1]
            return CompatibilityNegotiation(
                contract_id=descriptor.contract_id,
                offered_versions=offered,
                selected_version=selected,
                accepted=True,
                status=CompatibilityStatus.SUPPORTED,
                reason_code="common_version",
                action="Use the selected version and retain the negotiated contract in the session record.",
            )
        return CompatibilityNegotiation(
            contract_id=descriptor.contract_id,
            offered_versions=offered,
            selected_version=None,
            accepted=False,
            status=CompatibilityStatus.INCOMPATIBLE,
            reason_code="no_common_version",
            action="Fail closed; install an explicit translator or align the peer contract versions.",
        )

    def negotiate_plugin(self, descriptor: Any, *, protocol_versions: Iterable[str] | None = None) -> Any:
        """Negotiate a typed plugin descriptor without widening its authority."""

        plugin_id = _token(getattr(descriptor, "plugin_id", ""), field_name="plugin_id")
        api = self.get("atlas.plugins.api")
        api_offered = tuple(version for version in api.read_versions if descriptor.supports_api(version))
        api_version = api_offered[-1] if api_offered else None
        failures: list[str] = []
        if api_version is None:
            failures.append("plugin_api_no_common_version")
        accepted_outputs: list[str] = []
        for version in tuple(getattr(descriptor, "output_schema_versions", ())):
            decision = self.evaluate("atlas.plugins.finding", version, CompatibilityOperation.WRITE)
            if decision.allowed:
                accepted_outputs.append(version)
            else:
                failures.append(f"finding_output:{decision.reason_code}")
        protocol_version = None
        if protocol_versions is not None:
            negotiation = self.negotiate("atlas.execution.protocol", protocol_versions)
            protocol_version = negotiation.selected_version
            if not negotiation.accepted:
                failures.append(f"protocol:{negotiation.reason_code}")
        accepted = not failures and bool(accepted_outputs)
        payload = {
            "plugin_id": plugin_id,
            "accepted": accepted,
            "api_version": api_version,
            "protocol_version": protocol_version,
            "output_schema_versions": sorted(accepted_outputs),
            "failures": sorted(failures),
        }
        return PluginNegotiation(
            **payload,
        )

    def completeness(self, required_contract_ids: Iterable[str] = DEFAULT_CONTRACT_IDS) -> CatalogCompleteness:
        required = tuple(sorted({_token(item, field_name="required_contract_id") for item in required_contract_ids}))
        present = tuple(item for item in required if item in self._by_id)
        missing = tuple(item for item in required if item not in self._by_id)
        return CatalogCompleteness(required, present, missing, self.catalog_digest)

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": COMPATIBILITY_CATALOG_SCHEMA_VERSION,
            "contracts": [item.to_dict() for item in self._contracts],
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "catalog_digest": self.catalog_digest}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "CompatibilityCatalog":
        if not isinstance(payload, Mapping):
            raise ValueError("compatibility catalog must be an object")
        supplied = payload.get("catalog_digest")
        if not isinstance(supplied, str):
            raise ValueError("catalog_digest is required")
        unsigned = {key: value for key, value in payload.items() if key != "catalog_digest"}
        if document_digest(unsigned) != supplied:
            raise ValueError("catalog_digest does not match the serialized catalog")
        allowed = {"schema_version", "contracts", "catalog_digest"}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"unknown compatibility catalog fields: {unknown}")
        if payload.get("schema_version") != COMPATIBILITY_CATALOG_SCHEMA_VERSION:
            raise ValueError("unsupported compatibility catalog schema")
        contracts = payload.get("contracts")
        if not isinstance(contracts, list):
            raise ValueError("compatibility catalog contracts must be an array")
        return cls(ContractDescriptor.from_dict(item) for item in contracts)


DEFAULT_COMPATIBILITY_CATALOG = CompatibilityCatalog(_default_contracts())
GLOBAL_DEPRECATION_TELEMETRY = DeprecationTelemetry()


__all__ = [
    "COMPATIBILITY_CATALOG_SCHEMA_VERSION",
    "COMPATIBILITY_REPORT_SCHEMA_VERSION",
    "DEFAULT_COMPATIBILITY_CATALOG",
    "DEFAULT_CONTRACT_IDS",
    "GLOBAL_DEPRECATION_TELEMETRY",
    "CatalogCompleteness",
    "CompatibilityCatalog",
    "CompatibilityDecision",
    "CompatibilityNegotiation",
    "PluginNegotiation",
    "CompatibilityOperation",
    "CompatibilityReport",
    "CompatibilityRequest",
    "CompatibilityStatus",
    "ContractDescriptor",
    "DeprecationTelemetry",
]
