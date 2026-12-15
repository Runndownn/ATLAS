"""Centralized, deterministic redaction for ATLAS operator surfaces.

Telemetry is an untrusted-input boundary.  This module is intentionally
independent from the logging implementation so the same policy can be used
before a log sink, a diagnostic export, or a transport adapter is invoked.
It never mutates a caller-owned mapping and it never returns an opaque Python
object to a sink.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any
from collections.abc import Mapping


REDACTION_SCHEMA_VERSION = "1.0"
MAX_REDACTED_ATTRIBUTES = 64
MAX_REDACTED_DEPTH = 6
MAX_REDACTED_COLLECTION_ITEMS = 64
MAX_REDACTED_STRING_LENGTH = 1024

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_KEY_RE = re.compile(r"^[a-z][a-z0-9_.:-]{0,63}$")
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:^|[_:. -])(password|passwd|secret|token|api[-_]?key|private[-_ ]?key|credential|authorization|cookie)(?:$|[_:. -])"
)
_PATH_KEY_RE = re.compile(
    r"(?i)(?:^|[_:. -])(path|file|filename|source|destination|root|directory|workspace|cwd)(?:$|[_:. -])"
)
_SENSITIVE_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key|private[_ -]?key|credential|authorization)"
    r"(\s*[:=]\s*)[^\s,;\\]+"
)

_DEFAULT_ALLOWED_ATTRIBUTES = frozenset(
    {
        "action",
        "actor",
        "age_seconds",
        "attempt",
        "attempt_id",
        "backlog_size",
        "bytes",
        "category",
        "code",
        "component",
        "control_id",
        "count",
        "destination",
        "depth",
        "detail",
        "delivery",
        "duration_ms",
        "error_category",
        "error_code",
        "event_id",
        "event_type",
        "field",
        "items",
        "job_id",
        "message",
        "name",
        "operation",
        "operator_action",
        "outcome",
        "path",
        "percent",
        "phase",
        "phase_id",
        "phase_run_id",
        "policy",
        "progress",
        "queue",
        "reason",
        "reason_code",
        "request_id",
        "result_code",
        "result_ref",
        "retry_generation",
        "routing_key",
        "schema_version",
        "sequence",
        "severity",
        "source",
        "source_ref",
        "state",
        "status",
        "stream_key",
        "transport",
        "unknown",
        "value",
        "version",
        "warning",
        "work_id",
        "safe",
        "safe_field",
    }
)

_RESERVED_ATTRIBUTE_NAMES = frozenset(
    {
        "schema_version",
        "timestamp",
        "severity",
        "code",
        "message_template",
        "component",
        "actor",
        "correlation_id",
        "causation_id",
        "job_id",
        "phase_id",
        "phase_run_id",
        "attempt_id",
        "work_id",
        "control_id",
        "event_id",
        "request_id",
    }
)


class FieldClassification(str, Enum):
    """How a field may be represented on an operator-facing surface."""

    SAFE = "safe"
    HASHED = "hashed"
    SECRET = "secret"
    CONTENT_DERIVED = "content_derived"
    PROHIBITED = "prohibited"


def _bounded_key(value: object, *, field_name: str = "attribute name") -> str:
    if not isinstance(value, str) or not value or len(value) > 64 or "\x00" in value:
        raise ValueError(f"{field_name} must be a bounded non-empty string")
    normalized = value.lower()
    if _KEY_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be a lowercase telemetry key")
    return normalized


def _control_safe(value: str) -> str:
    """Make terminal controls inert while retaining their presence."""

    return _CONTROL_RE.sub(lambda match: f"\\u{ord(match.group(0)):04x}", value)


def _hash_value(value: object, *, prefix: str) -> str:
    """Return a stable marker without returning the original value."""

    marker_prefix = f"<{prefix}_SHA256:"
    if isinstance(value, str) and value.startswith(marker_prefix) and value.endswith(">"):
        return value
    if isinstance(value, str):
        material = value.encode("utf-8", errors="replace")
    else:
        try:
            material = json.dumps(
                value,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                default=lambda item: f"<{type(item).__module__}.{type(item).__qualname__}>",
            ).encode("utf-8")
        except (TypeError, ValueError):
            material = f"<{type(value).__module__}.{type(value).__qualname__}>".encode("utf-8")
    return f"<{prefix}_SHA256:{hashlib.sha256(material).hexdigest()}>"


def _safe_string(value: str, *, maximum: int) -> str:
    normalized = _SENSITIVE_ASSIGNMENT_RE.sub(r"\1\2<REDACTED>", value)
    normalized = _control_safe(normalized)
    if len(normalized) > maximum:
        marker = "<TRUNCATED>"
        if maximum <= len(marker):
            return marker[:maximum]
        return normalized[: maximum - len(marker)] + marker
    return normalized


@dataclass(frozen=True)
class RedactionPolicy:
    """Versioned bounds and classification policy for telemetry values."""

    schema_version: str = REDACTION_SCHEMA_VERSION
    max_attributes: int = MAX_REDACTED_ATTRIBUTES
    max_depth: int = MAX_REDACTED_DEPTH
    max_collection_items: int = MAX_REDACTED_COLLECTION_ITEMS
    max_string_length: int = MAX_REDACTED_STRING_LENGTH
    allowed_attribute_names: frozenset[str] = field(default_factory=lambda: _DEFAULT_ALLOWED_ATTRIBUTES)
    path_key_fragments: frozenset[str] = frozenset(
        {"path", "file", "filename", "source", "destination", "root", "directory", "workspace", "cwd"}
    )
    sensitive_key_fragments: frozenset[str] = frozenset(
        {"password", "passwd", "secret", "token", "api_key", "apikey", "private_key", "credential", "authorization", "cookie"}
    )
    prohibited_key_names: frozenset[str] = frozenset({"payload", "raw", "content", "body", "traceback", "stack_trace"})

    def __post_init__(self) -> None:
        if self.schema_version != REDACTION_SCHEMA_VERSION:
            raise ValueError(f"unsupported redaction policy version {self.schema_version!r}")
        for field_name in ("max_attributes", "max_depth", "max_collection_items", "max_string_length"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{field_name} must be a positive integer")
        normalized_allowed = frozenset(_bounded_key(item, field_name="allowed attribute") for item in self.allowed_attribute_names)
        object.__setattr__(self, "allowed_attribute_names", normalized_allowed)
        for field_name in ("path_key_fragments", "sensitive_key_fragments", "prohibited_key_names"):
            values = getattr(self, field_name)
            object.__setattr__(self, field_name, frozenset(_bounded_key(item, field_name=field_name) for item in values))


class Redactor:
    """Apply one explicit redaction policy before data reaches a sink."""

    def __init__(self, policy: RedactionPolicy | None = None) -> None:
        self._policy = policy or RedactionPolicy()

    @property
    def policy(self) -> RedactionPolicy:
        return self._policy

    def classify(self, field_name: str, *, classification: FieldClassification | str | None = None) -> FieldClassification:
        """Classify by explicit declaration first, then conservative key rules."""

        key = field_name.lower().replace("-", "_")
        if key in self._policy.prohibited_key_names:
            return FieldClassification.PROHIBITED
        if _SENSITIVE_KEY_RE.search(key) or any(fragment in key for fragment in self._policy.sensitive_key_fragments):
            return FieldClassification.SECRET
        if _PATH_KEY_RE.search(key) or any(fragment in key for fragment in self._policy.path_key_fragments):
            return FieldClassification.HASHED
        if classification is not None:
            normalized = getattr(classification, "value", classification)
            try:
                return FieldClassification(normalized)
            except ValueError as exc:
                raise ValueError(f"unsupported field classification {classification!r}") from exc
        return FieldClassification.SAFE

    def redact_text(self, value: object, *, field_name: str = "text", maximum: int | None = None) -> str:
        """Return bounded, terminal-safe text with common secret assignments removed."""

        if not isinstance(value, str) or not value or "\x00" in value:
            raise ValueError(f"{field_name} must be a bounded non-empty string")
        return _safe_string(value, maximum=maximum or self._policy.max_string_length)

    def redact_value(
        self,
        value: object,
        *,
        field_name: str,
        classification: FieldClassification | str | None = None,
        depth: int = 0,
    ) -> Any:
        """Return only bounded JSON-shaped, redacted data."""

        if depth > self._policy.max_depth:
            return "<DEPTH_LIMIT>"
        field_class = self.classify(field_name, classification=classification)
        if field_class is FieldClassification.PROHIBITED:
            return "<OMITTED>"
        if field_class is FieldClassification.SECRET:
            return "<REDACTED>"
        if field_class in {FieldClassification.HASHED, FieldClassification.CONTENT_DERIVED}:
            return _hash_value(value, prefix="PATH" if field_class is FieldClassification.HASHED else "CONTENT")
        if value is None or isinstance(value, (bool, int)):
            return value
        if isinstance(value, float):
            return value if value == value and value not in (float("inf"), float("-inf")) else "<NON_FINITE>"
        if isinstance(value, str):
            return _safe_string(value, maximum=self._policy.max_string_length)
        if isinstance(value, Mapping):
            if len(value) > self._policy.max_collection_items:
                items = list(value.items())[: self._policy.max_collection_items]
            else:
                items = list(value.items())
            normalized: dict[str, Any] = {}
            for raw_key, nested in items:
                try:
                    key = _bounded_key(raw_key, field_name="nested attribute")
                except ValueError:
                    continue
                normalized[key] = self.redact_value(nested, field_name=key, depth=depth + 1)
            if len(value) > len(items):
                normalized["_redacted_item_count"] = len(value) - len(items)
            return normalized
        if isinstance(value, (list, tuple)):
            items = list(value)[: self._policy.max_collection_items]
            normalized = [self.redact_value(item, field_name=field_name, depth=depth + 1) for item in items]
            if len(value) > len(items):
                normalized.append(f"<TRUNCATED_ITEMS:{len(value) - len(items)}>")
            return normalized
        return f"<{type(value).__module__}.{type(value).__qualname__}>"

    def redact_attributes(
        self,
        attributes: Mapping[str, object] | None,
        *,
        classifications: Mapping[str, FieldClassification | str] | None = None,
        allow_unknown: bool = False,
    ) -> dict[str, Any]:
        """Redact an attribute mapping using a root allowlist and hard bounds.

        Reserved envelope fields are always dropped from attributes.  That
        prevents attacker-controlled metadata from changing severity, code,
        actor, or correlation identity after the envelope has been built.
        Sensitive and path-like keys are retained as redacted/hash markers so
        operators can see that a value was present without receiving it.
        """

        if attributes is None:
            return {}
        if not isinstance(attributes, Mapping):
            raise TypeError("telemetry attributes must be a mapping")
        result: dict[str, Any] = {}
        for index, (raw_key, value) in enumerate(attributes.items()):
            if index >= self._policy.max_attributes:
                break
            try:
                key = _bounded_key(raw_key)
            except ValueError:
                continue
            if key in _RESERVED_ATTRIBUTE_NAMES:
                continue
            explicit = None if classifications is None else classifications.get(raw_key, classifications.get(key))
            field_class = self.classify(key, classification=explicit)
            if field_class is FieldClassification.PROHIBITED:
                continue
            allowed = key in self._policy.allowed_attribute_names or key.startswith("safe_") or key.startswith("x_")
            if not allowed and not allow_unknown and field_class is FieldClassification.SAFE:
                continue
            redacted = self.redact_value(value, field_name=key, classification=field_class)
            if redacted != "<OMITTED>":
                result[key] = redacted
        return result

    def redact_exception(self, exc: BaseException) -> dict[str, str]:
        """Return exception type and a digest, never the raw exception text."""

        type_name = f"{type(exc).__module__}.{type(exc).__qualname__}"
        return {
            "exception_type": _safe_string(type_name, maximum=128),
            "exception_digest": hashlib.sha256((str(exc) or type_name).encode("utf-8", errors="replace")).hexdigest(),
        }


__all__ = [
    "FieldClassification",
    "MAX_REDACTED_ATTRIBUTES",
    "MAX_REDACTED_COLLECTION_ITEMS",
    "MAX_REDACTED_DEPTH",
    "MAX_REDACTED_STRING_LENGTH",
    "REDACTION_SCHEMA_VERSION",
    "RedactionPolicy",
    "Redactor",
]
