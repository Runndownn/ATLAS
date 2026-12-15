"""Versioned operation semantics and conservative recovery classification."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from atlas.errors import AtlasError, AtlasErrorCategory
from atlas.models.contracts import bounded_text, document_digest, redact_text, sha256_digest


SEMANTICS_SCHEMA_VERSION = "1.0"
_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,127}$")
_VERSION_RE = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){1,2}$")


class OperationSemanticsClass(str, Enum):
    """The duplicate-effect and restart contract for one operation."""

    PURE_RESTARTABLE = "pure_restartable"
    CHECKPOINT_RESUMABLE = "checkpoint_resumable"
    IDEMPOTENT_SIDE_EFFECT = "idempotent_side_effect"
    EXTERNALLY_RECONCILABLE_SIDE_EFFECT = "externally_reconcilable_side_effect"
    NON_RETRIABLE_MANUAL = "non_retriable_manual"


class RecoveryDisposition(str, Enum):
    """Policy result for one error and one registered operation semantics."""

    RETRYABLE = "retryable"
    TERMINAL = "terminal"
    BLOCKED = "blocked"
    RECONCILIATION_REQUIRED = "reconciliation_required"


def _token(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=128)
    if _TOKEN_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be a lowercase operation token")
    return normalized


def _version(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=32)
    if _VERSION_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be a numeric version")
    return normalized


def _bool(value: object, *, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{field_name} must be boolean")
    return value


@dataclass(frozen=True)
class OperationSemantics:
    """Immutable semantics declaration for one built-in or registered operation."""

    operation_id: str
    semantics_id: str
    semantics_version: str
    classification: OperationSemanticsClass | str
    automatic_retry: bool
    checkpoint_resumable: bool
    duplicate_effect_safe: bool
    external_reconciliation: bool
    description: str
    schema_version: str = SEMANTICS_SCHEMA_VERSION
    semantics_digest: str = field(init=False)

    def __post_init__(self) -> None:
        for field_name in ("operation_id", "semantics_id"):
            object.__setattr__(self, field_name, _token(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "semantics_version", _version(self.semantics_version, field_name="semantics_version"))
        classification = getattr(self.classification, "value", self.classification)
        if classification not in {item.value for item in OperationSemanticsClass}:
            raise ValueError(f"unsupported operation semantics classification {classification!r}")
        object.__setattr__(self, "classification", str(classification))
        for field_name in ("automatic_retry", "checkpoint_resumable", "duplicate_effect_safe", "external_reconciliation"):
            object.__setattr__(self, field_name, _bool(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "description", redact_text(self.description, field_name="semantics_description", maximum=1024))
        if self.schema_version != SEMANTICS_SCHEMA_VERSION:
            raise ValueError(f"unsupported operation semantics schema {self.schema_version!r}")
        if self.classification == OperationSemanticsClass.CHECKPOINT_RESUMABLE.value and not self.checkpoint_resumable:
            raise ValueError("checkpoint_resumable classification requires checkpoint_resumable=True")
        if self.classification == OperationSemanticsClass.IDEMPOTENT_SIDE_EFFECT.value and not self.duplicate_effect_safe:
            raise ValueError("idempotent_side_effect classification requires duplicate_effect_safe=True")
        if self.classification == OperationSemanticsClass.EXTERNALLY_RECONCILABLE_SIDE_EFFECT.value and not self.external_reconciliation:
            raise ValueError("externally_reconcilable_side_effect requires external_reconciliation=True")
        if self.classification == OperationSemanticsClass.NON_RETRIABLE_MANUAL.value and self.automatic_retry:
            raise ValueError("non_retriable_manual semantics cannot enable automatic retry")
        object.__setattr__(self, "semantics_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "operation_id": self.operation_id,
            "semantics_id": self.semantics_id,
            "semantics_version": self.semantics_version,
            "classification": self.classification,
            "automatic_retry": self.automatic_retry,
            "checkpoint_resumable": self.checkpoint_resumable,
            "duplicate_effect_safe": self.duplicate_effect_safe,
            "external_reconciliation": self.external_reconciliation,
            "description": self.description,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "semantics_digest": self.semantics_digest}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "OperationSemantics":
        if not isinstance(payload, Mapping):
            raise ValueError("operation semantics must be an object")
        allowed = set(cls.__dataclass_fields__) - {"semantics_digest"}  # type: ignore[attr-defined]
        allowed.add("semantics_digest")
        if set(payload) - allowed:
            raise ValueError("unknown operation semantics fields")
        result = cls(
            operation_id=payload["operation_id"],
            semantics_id=payload["semantics_id"],
            semantics_version=payload["semantics_version"],
            classification=payload["classification"],
            automatic_retry=payload["automatic_retry"],
            checkpoint_resumable=payload["checkpoint_resumable"],
            duplicate_effect_safe=payload["duplicate_effect_safe"],
            external_reconciliation=payload["external_reconciliation"],
            description=payload["description"],
            schema_version=payload.get("schema_version", SEMANTICS_SCHEMA_VERSION),
        )
        if result.semantics_digest != payload.get("semantics_digest"):
            raise ValueError("operation semantics digest does not match its canonical content")
        return result


@dataclass(frozen=True)
class SemanticsDecision:
    """Explainable recovery disposition for one error observation."""

    operation_id: str
    disposition: RecoveryDisposition | str
    reason_code: str
    reason: str
    error_code: str
    error_category: str
    automatic_retry: bool
    unknown_outcome: bool
    semantics_id: str | None = None
    semantics_version: str | None = None
    semantics_digest: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "operation_id", _token(self.operation_id, field_name="operation_id"))
        disposition = getattr(self.disposition, "value", self.disposition)
        if disposition not in {item.value for item in RecoveryDisposition}:
            raise ValueError("unsupported recovery disposition")
        object.__setattr__(self, "disposition", str(disposition))
        object.__setattr__(self, "reason_code", _token(self.reason_code, field_name="reason_code"))
        object.__setattr__(self, "reason", redact_text(self.reason, field_name="reason", maximum=1024))
        object.__setattr__(self, "error_code", _token(self.error_code, field_name="error_code"))
        object.__setattr__(self, "error_category", _token(self.error_category, field_name="error_category"))
        _bool(self.automatic_retry, field_name="automatic_retry")
        _bool(self.unknown_outcome, field_name="unknown_outcome")
        if self.semantics_id is not None:
            object.__setattr__(self, "semantics_id", _token(self.semantics_id, field_name="semantics_id"))
            object.__setattr__(self, "semantics_version", _version(self.semantics_version, field_name="semantics_version"))
            object.__setattr__(self, "semantics_digest", sha256_digest(self.semantics_digest, field_name="semantics_digest"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "disposition": self.disposition,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "error_code": self.error_code,
            "error_category": self.error_category,
            "automatic_retry": self.automatic_retry,
            "unknown_outcome": self.unknown_outcome,
            "semantics_id": self.semantics_id,
            "semantics_version": self.semantics_version,
            "semantics_digest": self.semantics_digest,
        }


class SemanticsRegistryError(ValueError):
    """A missing, duplicate, or incompatible operation semantics declaration."""


@dataclass(frozen=True)
class OperationSemanticsRegistry:
    """Immutable registry with exactly one current declaration per operation."""

    entries: tuple[OperationSemantics, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.entries, (tuple, list)):
            raise TypeError("semantics registry entries must be a tuple or list")
        normalized = tuple(self.entries)
        if any(not isinstance(item, OperationSemantics) for item in normalized):
            raise TypeError("semantics registry entries must contain OperationSemantics")
        operation_ids = [item.operation_id for item in normalized]
        if len(set(operation_ids)) != len(operation_ids):
            raise SemanticsRegistryError("each operation must have exactly one current semantics declaration")
        references = [(item.semantics_id, item.semantics_version) for item in normalized]
        if len(set(references)) != len(references):
            raise SemanticsRegistryError("each semantics ID/version must identify one current declaration")
        object.__setattr__(self, "entries", tuple(sorted(normalized, key=lambda item: item.operation_id)))

    @classmethod
    def builtins(cls) -> "OperationSemanticsRegistry":
        return cls(tuple(_builtin_semantics()))

    def current(self, operation_id: str) -> OperationSemantics | None:
        normalized = _token(operation_id, field_name="operation_id")
        return next((item for item in self.entries if item.operation_id == normalized), None)

    def require(self, operation_id: str) -> OperationSemantics:
        result = self.current(operation_id)
        if result is None:
            raise SemanticsRegistryError(f"operation {operation_id!r} has no registered current semantics")
        return result

    def register(self, semantics: OperationSemantics, *, replace_current: bool = False) -> "OperationSemanticsRegistry":
        if not isinstance(semantics, OperationSemantics):
            raise TypeError("semantics must be an OperationSemantics")
        existing = self.current(semantics.operation_id)
        if existing is not None and not replace_current:
            raise SemanticsRegistryError("operation already has a current semantics declaration")
        if existing is not None and replace_current and semantics.semantics_version == existing.semantics_version:
            raise SemanticsRegistryError("replacing semantics requires a new version")
        retained = tuple(item for item in self.entries if item.operation_id != semantics.operation_id)
        return OperationSemanticsRegistry((*retained, semantics))

    def resolve(
        self,
        operation_id: str,
        semantics_id: str,
        semantics_version: str,
        semantics_digest: str,
    ) -> OperationSemantics:
        current = self.require(operation_id)
        if (
            current.semantics_id != semantics_id
            or current.semantics_version != semantics_version
            or current.semantics_digest != semantics_digest
        ):
            raise SemanticsRegistryError("operation semantics reference is not the current registered declaration")
        return current

    def resolve_reference(
        self,
        semantics_id: str,
        semantics_version: str,
        semantics_digest: str,
    ) -> OperationSemantics:
        """Resolve a descriptor reference without trusting its operation label."""

        normalized_id = _token(semantics_id, field_name="semantics_id")
        normalized_version = _version(semantics_version, field_name="semantics_version")
        normalized_digest = sha256_digest(semantics_digest, field_name="semantics_digest")
        matches = tuple(
            item
            for item in self.entries
            if item.semantics_id == normalized_id
            and item.semantics_version == normalized_version
            and item.semantics_digest == normalized_digest
        )
        if len(matches) != 1:
            raise SemanticsRegistryError("operation semantics reference is not a unique current declaration")
        return matches[0]

    def classify(self, operation_id: str, error: AtlasError | BaseException) -> SemanticsDecision:
        try:
            semantics = self.require(operation_id)
        except SemanticsRegistryError:
            observed = error if isinstance(error, AtlasError) else AtlasError.from_exception(error, operation_id=operation_id)
            return SemanticsDecision(
                operation_id=operation_id,
                disposition=RecoveryDisposition.BLOCKED,
                reason_code="semantics.unregistered",
                reason="automatic recovery is blocked because operation semantics are unregistered",
                error_code=observed.code,
                error_category=observed.category,
                automatic_retry=False,
                unknown_outcome=observed.unknown_outcome,
            )
        observed = error if isinstance(error, AtlasError) else AtlasError.from_exception(
            error,
            operation_id=operation_id,
            operation_semantics_id=semantics.semantics_id,
            operation_semantics_version=semantics.semantics_version,
            operation_semantics_digest=semantics.semantics_digest,
        )
        if observed.unknown_outcome or observed.category == AtlasErrorCategory.UNKNOWN_EXTERNAL_OUTCOME.value:
            disposition = (
                RecoveryDisposition.RECONCILIATION_REQUIRED
                if semantics.external_reconciliation
                else RecoveryDisposition.BLOCKED
            )
            return self._decision(semantics, observed, disposition, "semantics.unknown_requires_reconciliation", "the outcome is not trustworthy and must be reconciled before any retry")
        terminal_categories = {
            AtlasErrorCategory.VALIDATION.value,
            AtlasErrorCategory.POLICY.value,
            AtlasErrorCategory.INPUT_MUTATION.value,
            AtlasErrorCategory.CANCELLATION.value,
            AtlasErrorCategory.INVARIANT.value,
        }
        if observed.category in terminal_categories:
            return self._decision(semantics, observed, RecoveryDisposition.TERMINAL, "semantics.terminal_error", "the error is terminal under the declared operation contract")
        transient_categories = {
            AtlasErrorCategory.RESOURCE_LIMIT.value,
            AtlasErrorCategory.TIMEOUT.value,
            AtlasErrorCategory.DEPENDENCY.value,
            AtlasErrorCategory.PERSISTENCE.value,
            AtlasErrorCategory.PROTOCOL.value,
            AtlasErrorCategory.PLUGIN.value,
        }
        if observed.category in transient_categories and semantics.automatic_retry:
            return self._decision(semantics, observed, RecoveryDisposition.RETRYABLE, "semantics.retryable_transient", "the declared semantics permit bounded retry for this transient category")
        if semantics.classification == OperationSemanticsClass.NON_RETRIABLE_MANUAL.value:
            return self._decision(semantics, observed, RecoveryDisposition.BLOCKED, "semantics.manual_recovery", "the operation requires explicit operator recovery")
        return self._decision(semantics, observed, RecoveryDisposition.BLOCKED, "semantics.retry_not_authorized", "the declared semantics do not authorize automatic retry")

    @staticmethod
    def _decision(
        semantics: OperationSemantics,
        error: AtlasError,
        disposition: RecoveryDisposition,
        reason_code: str,
        reason: str,
    ) -> SemanticsDecision:
        return SemanticsDecision(
            operation_id=semantics.operation_id,
            disposition=disposition,
            reason_code=reason_code,
            reason=reason,
            error_code=error.code,
            error_category=error.category,
            automatic_retry=disposition is RecoveryDisposition.RETRYABLE,
            unknown_outcome=error.unknown_outcome,
            semantics_id=semantics.semantics_id,
            semantics_version=semantics.semantics_version,
            semantics_digest=semantics.semantics_digest,
        )


def _builtin(
    operation_id: str,
    classification: OperationSemanticsClass,
    *,
    automatic_retry: bool,
    checkpoint_resumable: bool,
    duplicate_effect_safe: bool,
    external_reconciliation: bool,
    description: str,
) -> OperationSemantics:
    semantics_id = f"atlas.{operation_id.replace(':', '.')}"
    return OperationSemantics(
        operation_id=operation_id,
        semantics_id=semantics_id,
        semantics_version="1.0.0",
        classification=classification,
        automatic_retry=automatic_retry,
        checkpoint_resumable=checkpoint_resumable,
        duplicate_effect_safe=duplicate_effect_safe,
        external_reconciliation=external_reconciliation,
        description=description,
    )


def _builtin_semantics() -> tuple[OperationSemantics, ...]:
    return (
        OperationSemantics(
            operation_id="legacy.unknown",
            semantics_id="legacy.unknown",
            semantics_version="1.0.0",
            classification=OperationSemanticsClass.NON_RETRIABLE_MANUAL,
            automatic_retry=False,
            checkpoint_resumable=False,
            duplicate_effect_safe=False,
            external_reconciliation=False,
            description="Legacy or missing semantics; automatic retry is blocked.",
        ),
        _builtin("phase:reconnaissance", OperationSemanticsClass.CHECKPOINT_RESUMABLE, automatic_retry=True, checkpoint_resumable=True, duplicate_effect_safe=False, external_reconciliation=False, description="Bounded source reconnaissance with checkpointed restart semantics."),
        _builtin("phase:fingerprinting", OperationSemanticsClass.CHECKPOINT_RESUMABLE, automatic_retry=True, checkpoint_resumable=True, duplicate_effect_safe=False, external_reconciliation=False, description="Deterministic content fingerprinting with checkpointed restart semantics."),
        _builtin("phase:structural_discovery", OperationSemanticsClass.CHECKPOINT_RESUMABLE, automatic_retry=True, checkpoint_resumable=True, duplicate_effect_safe=False, external_reconciliation=False, description="Bounded structural inspection with exact report binding."),
        _builtin("phase:controlled_extraction", OperationSemanticsClass.EXTERNALLY_RECONCILABLE_SIDE_EFFECT, automatic_retry=False, checkpoint_resumable=True, duplicate_effect_safe=False, external_reconciliation=True, description="Materialization with durable output manifests and reconciliation."),
        _builtin("phase:deep_understanding", OperationSemanticsClass.PURE_RESTARTABLE, automatic_retry=True, checkpoint_resumable=False, duplicate_effect_safe=True, external_reconciliation=False, description="Analysis that produces durable observations without destination side effects."),
        _builtin("phase:review_promotion", OperationSemanticsClass.PURE_RESTARTABLE, automatic_retry=True, checkpoint_resumable=False, duplicate_effect_safe=True, external_reconciliation=False, description="Evidence and decision evaluation without destination side effects."),
        _builtin("work:analyze", OperationSemanticsClass.PURE_RESTARTABLE, automatic_retry=True, checkpoint_resumable=False, duplicate_effect_safe=True, external_reconciliation=False, description="Bounded analyzer work with no destination authority."),
        _builtin("content:cas_write", OperationSemanticsClass.IDEMPOTENT_SIDE_EFFECT, automatic_retry=True, checkpoint_resumable=False, duplicate_effect_safe=True, external_reconciliation=False, description="Content-addressed write whose duplicate identity is the content digest."),
        _builtin("publication:local_filesystem", OperationSemanticsClass.EXTERNALLY_RECONCILABLE_SIDE_EFFECT, automatic_retry=False, checkpoint_resumable=True, duplicate_effect_safe=False, external_reconciliation=True, description="No-replace destination publication requiring query-first reconciliation."),
        _builtin("outbox:dispatch", OperationSemanticsClass.EXTERNALLY_RECONCILABLE_SIDE_EFFECT, automatic_retry=False, checkpoint_resumable=True, duplicate_effect_safe=False, external_reconciliation=True, description="Durable event delivery requiring delivery/effect reconciliation."),
        _builtin("database:backup", OperationSemanticsClass.IDEMPOTENT_SIDE_EFFECT, automatic_retry=False, checkpoint_resumable=False, duplicate_effect_safe=True, external_reconciliation=False, description="Verified backup operation with explicit destination identity."),
        _builtin("database:restore", OperationSemanticsClass.NON_RETRIABLE_MANUAL, automatic_retry=False, checkpoint_resumable=False, duplicate_effect_safe=False, external_reconciliation=False, description="Destructive restore requiring explicit operator control."),
    )


_DEFAULT_SEMANTICS = next(item for item in _builtin_semantics() if item.operation_id == "legacy.unknown")
DEFAULT_OPERATION_SEMANTICS_ID = _DEFAULT_SEMANTICS.semantics_id
DEFAULT_OPERATION_SEMANTICS_VERSION = _DEFAULT_SEMANTICS.semantics_version
DEFAULT_OPERATION_SEMANTICS_DIGEST = _DEFAULT_SEMANTICS.semantics_digest
BUILTIN_OPERATION_IDS = tuple(item.operation_id for item in _builtin_semantics())


__all__ = [
    "BUILTIN_OPERATION_IDS",
    "DEFAULT_OPERATION_SEMANTICS_DIGEST",
    "DEFAULT_OPERATION_SEMANTICS_ID",
    "DEFAULT_OPERATION_SEMANTICS_VERSION",
    "OperationSemantics",
    "OperationSemanticsClass",
    "OperationSemanticsRegistry",
    "RecoveryDisposition",
    "SemanticsDecision",
    "SemanticsRegistryError",
    "SEMANTICS_SCHEMA_VERSION",
]
