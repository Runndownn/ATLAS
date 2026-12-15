"""Explicit, digest-traced translators for ATLAS version boundaries."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from atlas.compat.catalog import (
    DEFAULT_COMPATIBILITY_CATALOG,
    GLOBAL_DEPRECATION_TELEMETRY,
    CompatibilityCatalog,
    CompatibilityOperation,
    CompatibilityStatus,
    DeprecationTelemetry,
)
from atlas.config.legacy import DeprecationTelemetry as LegacyDeprecationTelemetry
from atlas.config.legacy import LegacyPipelineLoader
from atlas.models.contracts import (
    canonical_document,
    document_digest,
    redact_text,
    sha256_digest,
)


MAX_TRANSLATOR_HOPS = 8
MAX_TRANSLATOR_WARNINGS = 32
MAX_TRANSLATOR_CHAIN = 16


class TranslationError(ValueError):
    """Fail-closed translator rejection with an actionable status code."""

    def __init__(self, code: str, message: str, *, action: str = "") -> None:
        self.code = code
        self.action = action or "Register an explicit compatible translator and validate its output."
        super().__init__(f"{code}: {message}")

    def to_status(self) -> dict[str, str]:
        return {"code": self.code, "message": str(self), "action": self.action}


def _contract_id(value: object, *, field_name: str) -> str:
    from atlas.compat.catalog import _token  # private helper keeps one validation policy

    return _token(value, field_name=field_name)


def _version(value: object, *, field_name: str) -> str:
    from atlas.compat.catalog import _version as catalog_version

    return catalog_version(value, field_name=field_name)


def _fields(values: Iterable[str], *, field_name: str) -> frozenset[str]:
    if isinstance(values, (str, bytes)):
        raise ValueError(f"{field_name} must be a collection")
    result = frozenset(str(value) for value in values)
    if any(not value or "\x00" in value for value in result):
        raise ValueError(f"{field_name} contains an invalid field")
    return result


@dataclass(frozen=True)
class TranslatorSpec:
    """One named edge between two explicitly cataloged contract versions."""

    translator_id: str
    source_contract_id: str
    source_version: str
    target_contract_id: str
    target_version: str
    transform: Callable[[Mapping[str, Any]], Mapping[str, Any]]
    input_fields: frozenset[str]
    output_fields: frozenset[str]
    required_input_fields: frozenset[str] = frozenset()
    warnings: tuple[str, ...] = ()
    lossy: bool = False
    authority_bearing: bool = True

    def __post_init__(self) -> None:
        self_id = _contract_id(self.translator_id, field_name="translator_id")
        object.__setattr__(self, "translator_id", self_id)
        object.__setattr__(self, "source_contract_id", _contract_id(self.source_contract_id, field_name="source_contract_id"))
        object.__setattr__(self, "target_contract_id", _contract_id(self.target_contract_id, field_name="target_contract_id"))
        object.__setattr__(self, "source_version", _version(self.source_version, field_name="source_version"))
        object.__setattr__(self, "target_version", _version(self.target_version, field_name="target_version"))
        if self.source_contract_id == self.target_contract_id and self.source_version == self.target_version:
            raise ValueError("translator source and target must differ")
        if not callable(self.transform):
            raise TypeError("translator transform must be callable")
        object.__setattr__(self, "input_fields", _fields(self.input_fields, field_name="input_fields"))
        object.__setattr__(self, "output_fields", _fields(self.output_fields, field_name="output_fields"))
        required = _fields(self.required_input_fields, field_name="required_input_fields")
        if not required.issubset(self.input_fields):
            raise ValueError("required_input_fields must be included in input_fields")
        object.__setattr__(self, "required_input_fields", required)
        if len(self.warnings) > MAX_TRANSLATOR_WARNINGS:
            raise ValueError("translator warnings are bounded")
        normalized_warnings = tuple(redact_text(item, field_name="translator_warning", maximum=256) for item in self.warnings)
        object.__setattr__(self, "warnings", normalized_warnings)
        if not isinstance(self.lossy, bool) or not isinstance(self.authority_bearing, bool):
            raise TypeError("lossy and authority_bearing must be boolean")
        if self.lossy and self.authority_bearing:
            raise ValueError("lossy authority-bearing translators are not permitted")


@dataclass(frozen=True)
class TranslationTrace:
    """Immutable provenance for one translation chain."""

    source_contract_id: str
    source_version: str
    original_digest: str
    translator_chain: tuple[str, ...]
    target_contract_id: str
    target_version: str
    output_digest: str
    warnings: tuple[str, ...]
    lossy: bool
    trace_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_contract_id", _contract_id(self.source_contract_id, field_name="source_contract_id"))
        object.__setattr__(self, "target_contract_id", _contract_id(self.target_contract_id, field_name="target_contract_id"))
        object.__setattr__(self, "source_version", _version(self.source_version, field_name="source_version"))
        object.__setattr__(self, "target_version", _version(self.target_version, field_name="target_version"))
        object.__setattr__(self, "original_digest", sha256_digest(self.original_digest, field_name="original_digest"))
        object.__setattr__(self, "output_digest", sha256_digest(self.output_digest, field_name="output_digest"))
        if not self.translator_chain or len(self.translator_chain) > MAX_TRANSLATOR_CHAIN:
            raise ValueError("translator_chain must contain a bounded explicit chain")
        object.__setattr__(self, "translator_chain", tuple(_contract_id(item, field_name="translator_id") for item in self.translator_chain))
        if len(self.warnings) > MAX_TRANSLATOR_WARNINGS:
            raise ValueError("translation warnings are bounded")
        object.__setattr__(self, "warnings", tuple(redact_text(item, field_name="translation_warning", maximum=256) for item in self.warnings))
        if not isinstance(self.lossy, bool):
            raise TypeError("lossy must be boolean")
        object.__setattr__(self, "trace_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "source_contract_id": self.source_contract_id,
            "source_version": self.source_version,
            "original_digest": self.original_digest,
            "translator_chain": list(self.translator_chain),
            "target_contract_id": self.target_contract_id,
            "target_version": self.target_version,
            "output_digest": self.output_digest,
            "warnings": list(self.warnings),
            "lossy": self.lossy,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "trace_digest": self.trace_digest}


@dataclass(frozen=True)
class TranslationResult:
    """Typed translated payload plus its immutable provenance trace."""

    payload: Mapping[str, Any]
    trace: TranslationTrace

    def __post_init__(self) -> None:
        normalized, _ = canonical_document(self.payload)
        object.__setattr__(self, "payload", normalized)
        if not isinstance(self.trace, TranslationTrace):
            raise TypeError("trace must be a TranslationTrace")

    def to_dict(self) -> dict[str, Any]:
        return {"payload": dict(self.payload), "trace": self.trace.to_dict()}


class TranslatorRegistry:
    """Bounded deterministic translator graph with no implicit conversions."""

    def __init__(
        self,
        catalog: CompatibilityCatalog = DEFAULT_COMPATIBILITY_CATALOG,
        translators: Iterable[TranslatorSpec] = (),
        *,
        telemetry: DeprecationTelemetry = GLOBAL_DEPRECATION_TELEMETRY,
    ) -> None:
        self.catalog = catalog
        self.telemetry = telemetry
        self._specs: dict[str, TranslatorSpec] = {}
        for spec in translators:
            self.register(spec)

    @property
    def translators(self) -> tuple[TranslatorSpec, ...]:
        return tuple(self._specs[key] for key in sorted(self._specs))

    def register(self, spec: TranslatorSpec) -> None:
        if not isinstance(spec, TranslatorSpec):
            raise TypeError("translator registry accepts TranslatorSpec records")
        if spec.translator_id in self._specs:
            raise ValueError(f"duplicate translator ID {spec.translator_id!r}")
        source = self.catalog.get(spec.source_contract_id)
        target = self.catalog.get(spec.target_contract_id)
        if not source.supports(spec.source_version, CompatibilityOperation.READ):
            raise TranslationError("source_version_not_readable", "translator source is not catalog-readable")
        if not target.supports(spec.target_version, CompatibilityOperation.WRITE):
            raise TranslationError("target_version_not_writable", "translator target is not catalog-writable")
        if spec.lossy and (spec.authority_bearing or source.authority_bearing or target.authority_bearing):
            raise TranslationError(
                "lossy_authority_conversion",
                "lossy conversion would cross an authority-bearing boundary",
                action="Preserve the original record or add a lossless, reviewed translator.",
            )
        self._specs[spec.translator_id] = spec

    def _find_chain(
        self,
        source_contract_id: str,
        source_version: str,
        target_contract_id: str,
        target_version: str,
        *,
        max_hops: int,
    ) -> tuple[TranslatorSpec, ...]:
        start = (source_contract_id, source_version)
        target = (target_contract_id, target_version)
        queue: deque[tuple[tuple[str, str], tuple[TranslatorSpec, ...]]] = deque([(start, ())])
        seen = {start}
        while queue:
            node, chain = queue.popleft()
            if node == target:
                return chain
            if len(chain) >= max_hops:
                continue
            for spec in self.translators:
                if (spec.source_contract_id, spec.source_version) != node:
                    continue
                next_node = (spec.target_contract_id, spec.target_version)
                if next_node in seen:
                    continue
                seen.add(next_node)
                queue.append((next_node, (*chain, spec)))
        raise TranslationError(
            "translator_chain_missing",
            f"no explicit translator chain from {source_contract_id}@{source_version} to {target_contract_id}@{target_version}",
            action="Register a reviewed translator edge for every version boundary; unknown fields are not guessed.",
        )

    @staticmethod
    def _validate_fields(payload: Mapping[str, Any], spec: TranslatorSpec) -> None:
        keys = set(payload)
        unknown = sorted(keys - set(spec.input_fields))
        missing = sorted(set(spec.required_input_fields) - keys)
        if unknown:
            raise TranslationError(
                "unknown_input_fields",
                f"{spec.translator_id} rejects unknown input fields: {unknown}",
                action="Update the source contract or register a translator that explicitly handles each field.",
            )
        if missing:
            raise TranslationError("missing_input_fields", f"{spec.translator_id} requires fields: {missing}")

    @staticmethod
    def _validate_output(payload: Mapping[str, Any], spec: TranslatorSpec) -> None:
        unknown = sorted(set(payload) - set(spec.output_fields))
        if unknown:
            raise TranslationError(
                "unknown_output_fields",
                f"{spec.translator_id} produced undeclared fields: {unknown}",
                action="Fix the translator or declare the output field in its reviewed contract.",
            )

    def translate(
        self,
        source_contract_id: str,
        payload: Mapping[str, Any],
        *,
        source_version: str,
        target_contract_id: str | None = None,
        target_version: str | None = None,
        max_hops: int = MAX_TRANSLATOR_HOPS,
    ) -> TranslationResult:
        if not isinstance(payload, Mapping):
            raise TranslationError("input_object_required", "translated payload must be a JSON object")
        if isinstance(max_hops, bool) or not isinstance(max_hops, int) or not 1 <= max_hops <= MAX_TRANSLATOR_HOPS:
            raise ValueError(f"max_hops must be between one and {MAX_TRANSLATOR_HOPS}")
        source_contract_id = _contract_id(source_contract_id, field_name="source_contract_id")
        source_version = _version(source_version, field_name="source_version")
        target_contract_id = source_contract_id if target_contract_id is None else _contract_id(target_contract_id, field_name="target_contract_id")
        if target_version is None:
            target_version = self.catalog.get(target_contract_id).current_version
        target_version = _version(target_version, field_name="target_version")
        source_decision = self.catalog.evaluate(source_contract_id, source_version, CompatibilityOperation.READ)
        if not source_decision.allowed and not source_decision.translator_required:
            raise TranslationError("source_version_unsupported", source_decision.action)
        target_decision = self.catalog.evaluate(target_contract_id, target_version, CompatibilityOperation.WRITE)
        if not target_decision.allowed:
            raise TranslationError("target_version_unsupported", target_decision.action)
        normalized, _ = canonical_document(payload)
        original_digest = document_digest(normalized)
        if (source_contract_id, source_version) == (target_contract_id, target_version):
            return TranslationResult(
                payload=normalized,
                trace=TranslationTrace(
                    source_contract_id=source_contract_id,
                    source_version=source_version,
                    original_digest=original_digest,
                    translator_chain=("identity",),
                    target_contract_id=target_contract_id,
                    target_version=target_version,
                    output_digest=original_digest,
                    warnings=(),
                    lossy=False,
                ),
            )
        chain = self._find_chain(source_contract_id, source_version, target_contract_id, target_version, max_hops=max_hops)
        current: Mapping[str, Any] = normalized
        warnings: list[str] = []
        lossy = False
        for spec in chain:
            self._validate_fields(current, spec)
            try:
                converted = spec.transform(current)
            except TranslationError:
                raise
            except Exception as exc:
                raise TranslationError(
                    "translator_failed",
                    f"{spec.translator_id} rejected the input: {type(exc).__name__}",
                    action="Keep the original record and remediate the translator before retrying.",
                ) from exc
            if not isinstance(converted, Mapping):
                raise TranslationError("translator_output_object_required", f"{spec.translator_id} did not return an object")
            try:
                converted, _ = canonical_document(converted)
            except ValueError as exc:
                raise TranslationError("translator_output_invalid", str(exc)) from exc
            self._validate_output(converted, spec)
            current = converted
            warnings.extend(spec.warnings)
            lossy = lossy or spec.lossy
        if len(warnings) > MAX_TRANSLATOR_WARNINGS:
            raise TranslationError("translator_warning_bound_exceeded", "translator chain emitted too many warnings")
        output_digest = document_digest(current)
        if source_decision.deprecated or source_decision.translator_required:
            self.telemetry.record(
                contract_id=source_contract_id,
                input_version=source_version,
                operation=CompatibilityOperation.READ,
                target_contract_id=target_contract_id,
                target_version=target_version,
                target_digest=output_digest,
                status=CompatibilityStatus.DEPRECATED.value,
            )
        return TranslationResult(
            payload=current,
            trace=TranslationTrace(
                source_contract_id=source_contract_id,
                source_version=source_version,
                original_digest=original_digest,
                translator_chain=tuple(spec.translator_id for spec in chain),
                target_contract_id=target_contract_id,
                target_version=target_version,
                output_digest=output_digest,
                warnings=tuple(warnings),
                lossy=lossy,
            ),
        )


def _legacy_pipeline_to_v1(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """Adapt the existing strict legacy loader without dropping its checks."""

    # The legacy loader has its own established event contract.  A zero-retention
    # sink keeps that compatibility behavior available without duplicating raw
    # payloads; the generic compatibility telemetry is emitted by the registry.
    loader = LegacyPipelineLoader(telemetry=LegacyDeprecationTelemetry(max_events=0))
    result = loader.normalize(payload, source_path="<compatibility-translator>", operation="compatibility_translate")
    return result.definition.to_dict()


_LEGACY_INPUT_FIELDS = frozenset({
    "pipeline_id", "name", "source_path", "source_ref", "phases", "phase_config", "phase_configs",
    "continue_on_phase_error", "abort_on_error", "metadata",
})
_PIPELINE_OUTPUT_FIELDS = frozenset({
    "schema_version", "pipeline_id", "name", "source_ref", "metadata", "failure_policy", "phases", "phase_configs",
})


def register_builtin_translators(
    registry: TranslatorRegistry | None = None,
) -> TranslatorRegistry:
    target = registry or TranslatorRegistry()
    if not any(item.translator_id == "atlas.pipeline.legacy-config-to-v1" for item in target.translators):
        target.register(
            TranslatorSpec(
                translator_id="atlas.pipeline.legacy-config-to-v1",
                source_contract_id="atlas.pipeline.legacy-config",
                source_version="0.1",
                target_contract_id="atlas.pipeline.definition",
                target_version="1.0",
                transform=_legacy_pipeline_to_v1,
                input_fields=_LEGACY_INPUT_FIELDS,
                output_fields=_PIPELINE_OUTPUT_FIELDS,
                warnings=("legacy_pipeline_input_requires_removal_gate",),
                authority_bearing=True,
            )
        )
    return target


DEFAULT_TRANSLATOR_REGISTRY = register_builtin_translators()


__all__ = [
    "DEFAULT_TRANSLATOR_REGISTRY",
    "MAX_TRANSLATOR_HOPS",
    "TranslationError",
    "TranslationResult",
    "TranslationTrace",
    "TranslatorRegistry",
    "TranslatorSpec",
    "register_builtin_translators",
]
