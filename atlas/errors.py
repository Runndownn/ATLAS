"""Stable, redacted ATLAS error contracts.

An :class:`AtlasError` is an operator/API projection, not a serialized copy of
an arbitrary Python exception.  It keeps the stable category/code and bounded
causation facts needed by recovery policy while deliberately excluding raw
payloads, paths, credentials, and exception tracebacks.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import sqlite3
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping

from atlas.models.contracts import bounded_text, document_digest, redact_text, sha256_digest, verify_record_digest


ATLAS_ERROR_SCHEMA_VERSION = "1.0"
_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,127}$")
_VERSION_RE = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){1,2}$")


class AtlasErrorCategory(str, Enum):
    """Stable categories consumed by operation-semantics policy."""

    VALIDATION = "validation"
    POLICY = "policy"
    INPUT_MUTATION = "input_mutation"
    RESOURCE_LIMIT = "resource_limit"
    TIMEOUT = "timeout"
    CANCELLATION = "cancellation"
    DEPENDENCY = "dependency"
    PERSISTENCE = "persistence"
    PROTOCOL = "protocol"
    PLUGIN = "plugin"
    INVARIANT = "invariant"
    UNKNOWN_EXTERNAL_OUTCOME = "unknown_external_outcome"


_CATEGORIES = frozenset(item.value for item in AtlasErrorCategory)


def _token(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=128)
    if _TOKEN_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be a lowercase ATLAS token")
    return normalized


def _version(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=32)
    if _VERSION_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be a numeric version")
    return normalized


def _safe_exception_type(exc: BaseException) -> str:
    raw = f"{type(exc).__module__}.{type(exc).__qualname__}".lower()
    normalized = re.sub(r"[^a-z0-9._:-]+", "_", raw).strip("._:") or "unknown.exception"
    return _token(normalized, field_name="cause_type")


def _cause_digest(exc: BaseException) -> str:
    redacted = redact_text(str(exc) or type(exc).__name__, field_name="cause", maximum=512)
    return hashlib.sha256(f"{type(exc).__module__}.{type(exc).__qualname__}:{redacted}".encode("utf-8")).hexdigest()


def _legacy_mapping(exc: BaseException) -> tuple[AtlasErrorCategory, str, bool]:
    """Map legacy exceptions conservatively without using exception text as policy."""

    if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt)):
        return AtlasErrorCategory.CANCELLATION, "operation.cancelled", False
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return AtlasErrorCategory.TIMEOUT, "operation.timeout", False
    if isinstance(exc, MemoryError):
        return AtlasErrorCategory.RESOURCE_LIMIT, "resource.memory_exhausted", False
    if isinstance(exc, (PermissionError,)):
        return AtlasErrorCategory.POLICY, "policy.permission_denied", False
    if isinstance(exc, (sqlite3.IntegrityError, sqlite3.OperationalError, sqlite3.DatabaseError)):
        return AtlasErrorCategory.PERSISTENCE, "persistence.backend_failure", False
    if isinstance(exc, (ValueError, TypeError, KeyError, IndexError)):
        return AtlasErrorCategory.VALIDATION, "validation.legacy_exception", False
    if isinstance(exc, OSError):
        return AtlasErrorCategory.DEPENDENCY, "dependency.io_failure", False
    if getattr(exc, "unknown", False) is True:
        return AtlasErrorCategory.UNKNOWN_EXTERNAL_OUTCOME, "external.unknown_outcome", True
    return AtlasErrorCategory.UNKNOWN_EXTERNAL_OUTCOME, "external.unclassified_failure", True


def _legacy_message(category: AtlasErrorCategory, code: str) -> str:
    """Return a stable message without copying exception payload into evidence."""

    return f"legacy exception classified as {category.value}:{code}"


@dataclass(frozen=True)
class AtlasError(Exception):
    """Bounded, serializable failure evidence used by recovery policy."""

    code: str
    category: AtlasErrorCategory | str
    message: str
    operation_id: str = "legacy.unknown"
    operation_semantics_id: str = "legacy.unknown"
    operation_semantics_version: str = "1.0.0"
    operation_semantics_digest: str = ""
    cause_type: str | None = None
    cause_digest: str | None = None
    unknown_outcome: bool = False
    schema_version: str = ATLAS_ERROR_SCHEMA_VERSION
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "code", _token(self.code, field_name="error_code"))
        category = getattr(self.category, "value", self.category)
        if category not in _CATEGORIES:
            raise ValueError(f"unsupported ATLAS error category {category!r}")
        object.__setattr__(self, "category", str(category))
        object.__setattr__(self, "message", redact_text(self.message, field_name="error_message", maximum=2048))
        object.__setattr__(self, "operation_id", _token(self.operation_id, field_name="operation_id"))
        object.__setattr__(self, "operation_semantics_id", _token(self.operation_semantics_id, field_name="operation_semantics_id"))
        object.__setattr__(self, "operation_semantics_version", _version(self.operation_semantics_version, field_name="operation_semantics_version"))
        if self.operation_semantics_digest:
            object.__setattr__(self, "operation_semantics_digest", sha256_digest(self.operation_semantics_digest, field_name="operation_semantics_digest"))
        elif self.operation_semantics_id == "legacy.unknown" and self.operation_semantics_version == "1.0.0":
            # Defer the import until an error instance is constructed.  The
            # semantics module imports AtlasError to classify failures, while
            # this lazy path still gives legacy errors the real current
            # declaration digest instead of a made-up ID/version digest.
            from atlas.recovery.semantics import DEFAULT_OPERATION_SEMANTICS_DIGEST

            object.__setattr__(
                self,
                "operation_semantics_digest",
                DEFAULT_OPERATION_SEMANTICS_DIGEST,
            )
        else:
            raise ValueError("operation_semantics_digest is required for a non-legacy semantics reference")
        if self.cause_type is not None:
            object.__setattr__(self, "cause_type", _token(self.cause_type, field_name="cause_type"))
        if self.cause_digest is not None:
            object.__setattr__(self, "cause_digest", sha256_digest(self.cause_digest, field_name="cause_digest"))
        if not isinstance(self.unknown_outcome, bool):
            raise TypeError("unknown_outcome must be boolean")
        if self.schema_version != ATLAS_ERROR_SCHEMA_VERSION:
            raise ValueError(f"unsupported ATLAS error schema {self.schema_version!r}")
        object.__setattr__(self, "record_digest", document_digest(self._unsigned_dict()))
        Exception.__init__(self, self.message)

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "code": self.code,
            "category": self.category,
            "message": self.message,
            "operation_id": self.operation_id,
            "operation_semantics_id": self.operation_semantics_id,
            "operation_semantics_version": self.operation_semantics_version,
            "operation_semantics_digest": self.operation_semantics_digest,
            "cause_type": self.cause_type,
            "cause_digest": self.cause_digest,
            "unknown_outcome": self.unknown_outcome,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "AtlasError":
        if not isinstance(payload, Mapping):
            raise ValueError("ATLAS error must be an object")
        verify_record_digest(payload)
        allowed = set(cls.__dataclass_fields__) - {"record_digest"}  # type: ignore[attr-defined]
        allowed.add("record_digest")
        if set(payload) - allowed:
            raise ValueError("unknown ATLAS error fields")
        result = cls(
            code=payload["code"],
            category=payload["category"],
            message=payload["message"],
            operation_id=payload.get("operation_id", "legacy.unknown"),
            operation_semantics_id=payload.get("operation_semantics_id", "legacy.unknown"),
            operation_semantics_version=payload.get("operation_semantics_version", "1.0.0"),
            operation_semantics_digest=payload.get("operation_semantics_digest", ""),
            cause_type=payload.get("cause_type"),
            cause_digest=payload.get("cause_digest"),
            unknown_outcome=payload.get("unknown_outcome", False),
            schema_version=payload.get("schema_version", ATLAS_ERROR_SCHEMA_VERSION),
        )
        if result.record_digest != payload["record_digest"]:
            raise ValueError("ATLAS error record_digest does not match its canonical content")
        return result

    @classmethod
    def from_exception(
        cls,
        exc: BaseException,
        *,
        operation_id: str = "legacy.unknown",
        operation_semantics_id: str = "legacy.unknown",
        operation_semantics_version: str = "1.0.0",
        operation_semantics_digest: str = "",
    ) -> "AtlasError":
        """Convert legacy exceptions to a bounded error without raw traceback data."""

        if isinstance(exc, cls):
            return exc
        category, code, unknown = _legacy_mapping(exc)
        safe_message = _legacy_message(category, code)
        return cls(
            code=code,
            category=category,
            message=safe_message,
            operation_id=operation_id,
            operation_semantics_id=operation_semantics_id,
            operation_semantics_version=operation_semantics_version,
            operation_semantics_digest=operation_semantics_digest,
            cause_type=_safe_exception_type(exc),
            cause_digest=_cause_digest(exc),
            unknown_outcome=unknown,
        )


__all__ = ["ATLAS_ERROR_SCHEMA_VERSION", "AtlasError", "AtlasErrorCategory"]
