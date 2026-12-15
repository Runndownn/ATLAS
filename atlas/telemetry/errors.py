"""Versioned stable error catalog for ATLAS operator and telemetry surfaces."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any
from collections.abc import Iterable, Mapping

from atlas.errors import AtlasError, AtlasErrorCategory
from atlas.models.contracts import bounded_text, document_digest


ERROR_CATALOG_SCHEMA_VERSION = "1.0"
_TOKEN_RE = re.compile(r"^[a-z][a-z0-9._:-]{0,127}$")


class ErrorSeverity(str, Enum):
    """Operator-facing severity, independent from lifecycle authority."""

    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


def _token(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=128).lower()
    if _TOKEN_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be a lowercase ATLAS token")
    return normalized


def _safe_message(value: object, *, field_name: str, maximum: int = 512) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=maximum)
    # Error definitions are authored code, but keep terminal control characters
    # inert so catalog messages remain safe when exported as plain text.
    return "".join(f"\\u{ord(char):04x}" if ord(char) < 0x20 or ord(char) == 0x7F else char for char in normalized)


@dataclass(frozen=True)
class ErrorDefinition:
    """Stable safe projection for one error code."""

    code: str
    category: AtlasErrorCategory | str
    severity: ErrorSeverity | str
    safe_message: str
    operator_guidance: str
    retryable: bool = False
    unknown_outcome: bool = False
    schema_version: str = ERROR_CATALOG_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "code", _token(self.code, field_name="error code"))
        category = getattr(self.category, "value", self.category)
        if category not in {item.value for item in AtlasErrorCategory}:
            raise ValueError(f"unsupported error category {category!r}")
        object.__setattr__(self, "category", str(category))
        severity = getattr(self.severity, "value", self.severity)
        if severity not in {item.value for item in ErrorSeverity}:
            raise ValueError(f"unsupported error severity {severity!r}")
        object.__setattr__(self, "severity", str(severity))
        object.__setattr__(self, "safe_message", _safe_message(self.safe_message, field_name="safe_message"))
        object.__setattr__(self, "operator_guidance", _safe_message(self.operator_guidance, field_name="operator_guidance"))
        if not isinstance(self.retryable, bool) or not isinstance(self.unknown_outcome, bool):
            raise TypeError("retryable and unknown_outcome must be booleans")
        if self.schema_version != ERROR_CATALOG_SCHEMA_VERSION:
            raise ValueError(f"unsupported error catalog schema {self.schema_version!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "category": self.category,
            "severity": self.severity,
            "safe_message": self.safe_message,
            "operator_guidance": self.operator_guidance,
            "retryable": self.retryable,
            "unknown_outcome": self.unknown_outcome,
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ErrorDefinition":
        if not isinstance(payload, Mapping):
            raise ValueError("error definition must be an object")
        allowed = {
            "code",
            "category",
            "severity",
            "safe_message",
            "operator_guidance",
            "retryable",
            "unknown_outcome",
            "schema_version",
        }
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"unknown error definition fields: {unknown}")
        return cls(
            code=payload["code"],
            category=payload["category"],
            severity=payload["severity"],
            safe_message=payload["safe_message"],
            operator_guidance=payload["operator_guidance"],
            retryable=payload.get("retryable", False),
            unknown_outcome=payload.get("unknown_outcome", False),
            schema_version=payload.get("schema_version", ERROR_CATALOG_SCHEMA_VERSION),
        )


def _definition(
    code: str,
    category: AtlasErrorCategory,
    severity: ErrorSeverity,
    safe_message: str,
    guidance: str,
    *,
    retryable: bool = False,
    unknown_outcome: bool = False,
) -> ErrorDefinition:
    return ErrorDefinition(
        code=code,
        category=category,
        severity=severity,
        safe_message=safe_message,
        operator_guidance=guidance,
        retryable=retryable,
        unknown_outcome=unknown_outcome,
    )


_DEFAULT_DEFINITIONS: tuple[ErrorDefinition, ...] = (
    _definition(
        "error.unclassified",
        AtlasErrorCategory.UNKNOWN_EXTERNAL_OUTCOME,
        ErrorSeverity.ERROR,
        "ATLAS observed an unclassified failure.",
        "Inspect the bounded diagnostic bundle and reconcile external effects before retrying.",
        unknown_outcome=True,
    ),
    _definition(
        "validation.legacy_exception",
        AtlasErrorCategory.VALIDATION,
        ErrorSeverity.ERROR,
        "ATLAS rejected an invalid value or contract.",
        "Correct the versioned input or contract and resubmit it.",
    ),
    _definition(
        "policy.permission_denied",
        AtlasErrorCategory.POLICY,
        ErrorSeverity.WARNING,
        "ATLAS denied an operation under the active policy.",
        "Review the declared capability and policy decision; do not bypass the boundary.",
    ),
    _definition(
        "operation.cancelled",
        AtlasErrorCategory.CANCELLATION,
        ErrorSeverity.INFO,
        "The operation was cancelled at a safe boundary.",
        "Inspect the authoritative status projection before resuming.",
    ),
    _definition(
        "operation.timeout",
        AtlasErrorCategory.TIMEOUT,
        ErrorSeverity.WARNING,
        "The operation exceeded its bounded deadline.",
        "Inspect the attempt and reconcile unknown external effects before retrying.",
        retryable=True,
    ),
    _definition(
        "resource.memory_exhausted",
        AtlasErrorCategory.RESOURCE_LIMIT,
        ErrorSeverity.ERROR,
        "The operation exceeded its memory budget.",
        "Reduce the bounded workload or increase the approved resource budget.",
    ),
    _definition(
        "persistence.backend_failure",
        AtlasErrorCategory.PERSISTENCE,
        ErrorSeverity.CRITICAL,
        "ATLAS could not complete a persistence operation.",
        "Preserve the database, inspect the persistence diagnostic, and recover from a verified backup.",
        unknown_outcome=True,
    ),
    _definition(
        "dependency.io_failure",
        AtlasErrorCategory.DEPENDENCY,
        ErrorSeverity.ERROR,
        "An approved dependency did not complete its operation.",
        "Inspect dependency health and reconcile the operation before retrying.",
        retryable=True,
        unknown_outcome=True,
    ),
    _definition(
        "external.unclassified_failure",
        AtlasErrorCategory.UNKNOWN_EXTERNAL_OUTCOME,
        ErrorSeverity.ERROR,
        "An external operation failed without a classified outcome.",
        "Reconcile the external system before allowing another attempt.",
        unknown_outcome=True,
    ),
    _definition(
        "external.unknown_outcome",
        AtlasErrorCategory.UNKNOWN_EXTERNAL_OUTCOME,
        ErrorSeverity.CRITICAL,
        "The outcome of an external operation is unknown.",
        "Do not blindly retry; reconcile the external system and retain evidence.",
        unknown_outcome=True,
    ),
    _definition(
        "telemetry.sink_failed",
        AtlasErrorCategory.DEPENDENCY,
        ErrorSeverity.WARNING,
        "A telemetry sink did not accept a diagnostic record.",
        "Inspect sink health; authoritative lifecycle state is not changed by telemetry delivery.",
        retryable=True,
    ),
    _definition(
        "shutdown.blocked",
        AtlasErrorCategory.POLICY,
        ErrorSeverity.WARNING,
        "Shutdown remained blocked because safe completion was not proven.",
        "Reconcile active work and inspect the shutdown report before releasing ownership.",
    ),
    _definition(
        "recovery.reconciliation_required",
        AtlasErrorCategory.UNKNOWN_EXTERNAL_OUTCOME,
        ErrorSeverity.WARNING,
        "Recovery requires reconciliation before another side effect.",
        "Inspect retained evidence and make an explicit recovery decision.",
        unknown_outcome=True,
    ),
    _definition(
        "protocol.incompatible_version",
        AtlasErrorCategory.PROTOCOL,
        ErrorSeverity.ERROR,
        "A versioned ATLAS contract was not compatible with this runtime.",
        "Use the matching contract version or perform an approved migration.",
    ),
    _definition(
        "invariant.violation",
        AtlasErrorCategory.INVARIANT,
        ErrorSeverity.CRITICAL,
        "ATLAS detected a violated safety invariant.",
        "Stop the affected operation, preserve evidence, and investigate the first failed invariant.",
    ),
    _definition(
        "plugin.failure",
        AtlasErrorCategory.PLUGIN,
        ErrorSeverity.ERROR,
        "An approved plugin did not complete its bounded operation.",
        "Inspect the plugin diagnostic and verify its declared contract before retrying.",
        unknown_outcome=True,
    ),
    _definition(
        "input.mutated",
        AtlasErrorCategory.INPUT_MUTATION,
        ErrorSeverity.WARNING,
        "The source changed during the operation.",
        "Retain the before/after identities and restart from a new intake generation.",
    ),
)


class ErrorCatalog:
    """Immutable catalog of safe definitions with explicit unknown handling."""

    def __init__(self, definitions: Iterable[ErrorDefinition] | None = None) -> None:
        values = tuple(definitions or _DEFAULT_DEFINITIONS)
        mapping: dict[str, ErrorDefinition] = {}
        for definition in values:
            if not isinstance(definition, ErrorDefinition):
                raise TypeError("error catalog definitions must be ErrorDefinition records")
            if definition.code in mapping:
                raise ValueError(f"duplicate error definition {definition.code!r}")
            mapping[definition.code] = definition
        if "error.unclassified" not in mapping:
            raise ValueError("error catalog must define error.unclassified")
        self._definitions = MappingProxyType(mapping)
        self._digest = document_digest(
            {
                "schema_version": ERROR_CATALOG_SCHEMA_VERSION,
                "definitions": [item.to_dict() for item in sorted(mapping.values(), key=lambda item: item.code)],
            }
        )

    @classmethod
    def default(cls) -> "ErrorCatalog":
        return cls()

    @property
    def schema_version(self) -> str:
        return ERROR_CATALOG_SCHEMA_VERSION

    @property
    def catalog_digest(self) -> str:
        return self._digest

    @property
    def definitions(self) -> tuple[ErrorDefinition, ...]:
        return tuple(sorted(self._definitions.values(), key=lambda item: item.code))

    def get(self, code: str) -> ErrorDefinition | None:
        return self._definitions.get(code)

    def require(self, code: str) -> ErrorDefinition:
        definition = self.get(code)
        if definition is None:
            raise KeyError(f"unknown ATLAS error code {code!r}")
        return definition

    def resolve(self, error: AtlasError | BaseException | str) -> ErrorDefinition:
        """Resolve a typed error without copying exception text into output."""

        if isinstance(error, AtlasError):
            code = error.code
        elif isinstance(error, str):
            code = error
        else:
            code = AtlasError.from_exception(error).code
        return self._definitions.get(code, self._definitions["error.unclassified"])

    def missing_categories(self) -> tuple[str, ...]:
        covered = {definition.category for definition in self._definitions.values()}
        return tuple(sorted(item.value for item in AtlasErrorCategory if item.value not in covered))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": ERROR_CATALOG_SCHEMA_VERSION,
            "catalog_digest": self.catalog_digest,
            "definitions": [item.to_dict() for item in self.definitions],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ErrorCatalog":
        if not isinstance(payload, Mapping):
            raise ValueError("error catalog must be an object")
        if payload.get("schema_version") != ERROR_CATALOG_SCHEMA_VERSION:
            raise ValueError("unsupported error catalog schema")
        if set(payload) != {"schema_version", "catalog_digest", "definitions"}:
            raise ValueError("unknown or missing error catalog fields")
        definitions = tuple(ErrorDefinition.from_dict(item) for item in payload["definitions"])
        result = cls(definitions)
        if result.catalog_digest != payload["catalog_digest"]:
            raise ValueError("error catalog digest does not match its definitions")
        return result


DEFAULT_ERROR_CATALOG = ErrorCatalog.default()


__all__ = [
    "DEFAULT_ERROR_CATALOG",
    "ERROR_CATALOG_SCHEMA_VERSION",
    "ErrorCatalog",
    "ErrorDefinition",
    "ErrorSeverity",
]
