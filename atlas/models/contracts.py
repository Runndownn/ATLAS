"""Shared validation helpers for versioned ATLAS contract records.

The helpers in this module deliberately accept only JSON-shaped values.  A
contract record may carry references and cursors, but it must never carry an
opaque Python object, a file handle, or a backend-specific value across a
phase boundary.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

MAX_CONTRACT_DOCUMENT_BYTES = 64 * 1024
MAX_CONTRACT_DEPTH = 16
MAX_CONTRACT_COLLECTION_ITEMS = 4096
MAX_CONTRACT_STRING_LENGTH = 4096

_SENSITIVE_ASSIGNMENT = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key|private[_ -]?key|credential)\b"
    r"(\s*[:=]\s*)[^\s,;]+"
)
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


def bounded_text(value: object, *, field_name: str, maximum: int = 256) -> str:
    """Validate one bounded text field without coercing attacker input."""

    if not isinstance(value, str) or not value or len(value) > maximum or "\x00" in value:
        raise ValueError(f"{field_name} must be a bounded non-empty string")
    return value


def optional_bounded_text(value: object, *, field_name: str, maximum: int = 256) -> str | None:
    """Validate an optional bounded text field."""

    if value is None:
        return None
    return bounded_text(value, field_name=field_name, maximum=maximum)


def nonnegative_integer(value: object, *, field_name: str) -> int:
    """Validate an integer that may be zero, rejecting booleans."""

    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be a non-negative integer")
    return value


def positive_integer(value: object, *, field_name: str) -> int:
    """Validate an integer greater than zero, rejecting booleans."""

    normalized = nonnegative_integer(value, field_name=field_name)
    if normalized == 0:
        raise ValueError(f"{field_name} must be positive")
    return normalized


def finite_number(value: object, *, field_name: str, minimum: float | None = None) -> float:
    """Validate a finite numeric value without accepting booleans."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number")
    normalized = float(value)
    if not math.isfinite(normalized) or (minimum is not None and normalized < minimum):
        suffix = f" >= {minimum}" if minimum is not None else ""
        raise ValueError(f"{field_name} must be a finite number{suffix}")
    return normalized


def aware_utc(value: object, *, field_name: str) -> datetime:
    """Require a timezone-aware timestamp and normalize it to UTC."""

    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def sha256_digest(value: object, *, field_name: str = "digest") -> str:
    """Validate a canonical lowercase SHA-256 hexadecimal digest."""

    normalized = bounded_text(value, field_name=field_name, maximum=64)
    if not _SHA256_HEX.fullmatch(normalized):
        raise ValueError(f"{field_name} must be exactly 64 lowercase hexadecimal characters")
    return normalized


def redact_text(value: object, *, field_name: str, maximum: int = 512) -> str:
    """Bound operator-facing text and redact common secret assignments."""

    normalized = bounded_text(value, field_name=field_name, maximum=maximum)
    return _SENSITIVE_ASSIGNMENT.sub(r"\1\2<REDACTED>", normalized)


def json_safe(value: object, *, path: str = "<root>", depth: int = 0) -> Any:
    """Normalize a bounded JSON-shaped value and reject opaque objects."""

    if depth > MAX_CONTRACT_DEPTH:
        raise ValueError(f"{path} exceeds the contract nesting limit")
    if value is None or isinstance(value, (str, bool, int)):
        if isinstance(value, str) and len(value) > MAX_CONTRACT_STRING_LENGTH:
            raise ValueError(f"{path} contains an oversized string")
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path} contains a non-finite number")
        return value
    if isinstance(value, Mapping):
        if len(value) > MAX_CONTRACT_COLLECTION_ITEMS:
            raise ValueError(f"{path} contains too many object members")
        normalized: dict[str, Any] = {}
        for key, nested in value.items():
            normalized_key = bounded_text(key, field_name=f"{path}.key", maximum=256)
            normalized[normalized_key] = json_safe(nested, path=f"{path}.{normalized_key}", depth=depth + 1)
        return normalized
    if isinstance(value, (list, tuple)):
        if len(value) > MAX_CONTRACT_COLLECTION_ITEMS:
            raise ValueError(f"{path} contains too many array items")
        return [json_safe(nested, path=f"{path}[]", depth=depth + 1) for nested in value]
    raise ValueError(f"{path} contains unsupported value type {type(value).__name__}")


def canonical_document(document: Mapping[str, Any]) -> tuple[dict[str, Any], bytes]:
    """Return normalized JSON and its bounded canonical byte representation."""

    normalized = json_safe(document)
    if not isinstance(normalized, dict):  # pragma: no cover - guarded by typing and json_safe
        raise ValueError("contract document must be a JSON object")
    encoded = json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    if len(encoded) > MAX_CONTRACT_DOCUMENT_BYTES:
        raise ValueError("contract document exceeds the schema byte bound")
    return normalized, encoded


def document_digest(document: Mapping[str, Any]) -> str:
    """Digest a contract document using its canonical JSON representation."""

    _, encoded = canonical_document(document)
    return hashlib.sha256(encoded).hexdigest()


def verify_record_digest(payload: Mapping[str, Any], *, field_name: str = "record_digest") -> None:
    """Reject a serialized record whose supplied digest does not match."""

    supplied = payload.get(field_name)
    if not isinstance(supplied, str):
        raise ValueError(f"{field_name} is required")
    unsigned = {key: value for key, value in payload.items() if key != field_name}
    expected = document_digest(unsigned)
    if not hmac.compare_digest(supplied, expected):
        raise ValueError(f"{field_name} does not match the serialized record")


__all__ = [
    "MAX_CONTRACT_COLLECTION_ITEMS",
    "MAX_CONTRACT_DEPTH",
    "MAX_CONTRACT_DOCUMENT_BYTES",
    "MAX_CONTRACT_STRING_LENGTH",
    "aware_utc",
    "bounded_text",
    "canonical_document",
    "document_digest",
    "finite_number",
    "json_safe",
    "nonnegative_integer",
    "optional_bounded_text",
    "positive_integer",
    "redact_text",
    "sha256_digest",
    "verify_record_digest",
]
