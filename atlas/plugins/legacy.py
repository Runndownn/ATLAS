"""Strict compatibility adapter for the pre-v1 analyzer protocol.

Legacy analyzers historically received a file path-like object and a mutable
``JobRecord`` and returned arbitrary dictionaries.  This module preserves a
bounded compatibility window without allowing those objects to cross the
typed plugin boundary.  The adapter owns normalization; the phase remains
the owner of lifecycle and persistence decisions.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from atlas.models.contracts import bounded_text, document_digest, json_safe, redact_text
from atlas.plugins.contracts import (
    AnalysisContext,
    AnalysisFinding,
    AnalysisInputRef,
    EvidenceType,
    FindingConfidence,
    FindingSeverity,
    PluginDescriptor,
    PluginProvenance,
    PluginResourceLimits,
)


LEGACY_ADAPTER_VERSION = "1.0"
LEGACY_PLUGIN_VERSION = "0.1.0"
MAX_LEGACY_COMPAT_RESULT_BYTES = 1 << 20
_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,127}$")
_VERSION_RE = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){1,2}$")


class LegacyMigrationError(ValueError):
    """A legacy plugin assumption that requires migration guidance."""

    def __init__(self, code: str, message: str, *, guidance: str) -> None:
        self.code = code
        self.guidance = guidance
        super().__init__(f"{code}: {message}; migration: {guidance}")


class LegacyOutputError(LegacyMigrationError):
    """Legacy output cannot be represented within the finding contract."""


class LegacyAnalyzer(Protocol):
    name: str

    async def analyze(self, file_input: object, job: object) -> object:
        """Return one legacy result object for one input."""


@dataclass(frozen=True)
class LegacyInputProjection:
    """Read-only legacy metadata with no direct source authority."""

    input: AnalysisInputRef

    @property
    def source_ref(self) -> str:
        return self.input.source_ref

    @property
    def relative_path(self) -> str:
        return self.input.relative_path

    @property
    def artifact_type(self) -> str:
        return self.input.artifact_type

    @property
    def size(self) -> int:
        return self.input.size_bytes

    @property
    def size_bytes(self) -> int:
        return self.input.size_bytes

    @property
    def name(self) -> str:
        return self.input.name

    @property
    def extension(self) -> str:
        return self.input.extension

    @property
    def path(self) -> str:
        raise LegacyMigrationError(
            "legacy.direct_path_access",
            "legacy analyzer requested a direct source path",
            guidance="use AnalysisContext.read_input() through the v1 Analyzer contract",
        )

    def open(self) -> object:
        raise LegacyMigrationError(
            "legacy.direct_open_access",
            "legacy analyzer requested an unmediated source handle",
            guidance="use AnalysisContext.read_input() through the v1 Analyzer contract",
        )


@dataclass(frozen=True)
class LegacyJobProjection:
    """Immutable job identity; mutable job state is deliberately absent."""

    job_id: str

    @property
    def metadata(self) -> Mapping[str, Any]:
        raise LegacyMigrationError(
            "legacy.job_metadata_access",
            "legacy analyzer requested mutable job metadata",
            guidance="consume only the typed AnalysisContext input and mediated callbacks",
        )

    @property
    def source_path(self) -> str:
        raise LegacyMigrationError(
            "legacy.job_source_path_access",
            "legacy analyzer requested the job source path",
            guidance="use the mediated AnalysisContext input identity and read callback",
        )

    @property
    def lifecycle_state(self) -> str:
        raise LegacyMigrationError(
            "legacy.lifecycle_access",
            "legacy analyzer requested lifecycle state",
            guidance="lifecycle transitions are owned by the ATLAS orchestrator",
        )


@dataclass(frozen=True)
class LegacyInvocation:
    """Safe normalized projection of one legacy call."""

    result: Any
    findings: tuple[AnalysisFinding, ...]
    normalization_diagnostic: Mapping[str, str] | None = None


def _plugin_token(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise LegacyMigrationError(
            "legacy.plugin_identity_required",
            f"{field_name} must be a non-empty string",
            guidance="declare a stable lowercase plugin name and version",
        )
    normalized = value.strip().lower().replace(" ", "-")
    normalized = re.sub(r"[^a-z0-9._:-]+", "-", normalized)
    if not normalized or _TOKEN_RE.fullmatch(normalized) is None:
        raise LegacyMigrationError(
            "legacy.plugin_identity_invalid",
            f"{field_name} cannot be converted to a stable plugin token",
            guidance="declare a stable lowercase plugin name and version",
        )
    return normalized


def _plugin_version(value: object) -> str:
    if value is None:
        return LEGACY_PLUGIN_VERSION
    if not isinstance(value, str) or _VERSION_RE.fullmatch(value) is None:
        raise LegacyMigrationError(
            "legacy.plugin_version_invalid",
            "legacy plugin version is not numeric",
            guidance="declare a numeric plugin version such as 0.1.0",
        )
    return value


def _safe_legacy_result(value: object) -> Any:
    try:
        return _redact_legacy_value(json_safe(value, path="legacy_result"), path="legacy_result")
    except (TypeError, ValueError) as exc:
        raise LegacyOutputError(
            "legacy.output_not_json_safe",
            "legacy analyzer output is not a bounded JSON value",
            guidance="return JSON-shaped findings within the declared contract bounds",
        ) from exc


def _redact_legacy_value(value: Any, *, path: str) -> Any:
    """Keep derived compatibility summaries secret-safe without truncation."""

    if isinstance(value, str):
        return redact_text(
            value,
            field_name=path,
            maximum=max(512, len(value)),
        )
    if isinstance(value, list):
        return [_redact_legacy_value(item, path=f"{path}[]") for item in value]
    if isinstance(value, dict):
        return {
            bounded_text(key, field_name=f"{path}.key", maximum=256): _redact_legacy_value(item, path=f"{path}.{key}")
            for key, item in value.items()
        }
    return value


def _source_ref(input_ref: AnalysisInputRef) -> str:
    return f"legacy-input:{document_digest(input_ref.to_dict())}"


def _enum_or_default(value: object, enum_type: type, default: str) -> str:
    normalized = getattr(value, "value", value)
    allowed = {item.value for item in enum_type}
    return normalized if normalized in allowed else default


class LegacyAnalyzerAdapter:
    """Translate one supported legacy analyzer into typed findings."""

    def __init__(
        self,
        plugin: LegacyAnalyzer,
        *,
        plugin_id: str | None = None,
        plugin_version: str | None = None,
    ) -> None:
        analyze = getattr(plugin, "analyze", None)
        if not callable(analyze):
            raise LegacyMigrationError(
                "legacy.analyze_required",
                "legacy plugin does not expose analyze(file_input, job)",
                guidance="implement the v1 Analyzer.analyze(AnalysisContext) contract",
            )
        self._plugin = plugin
        legacy_name = getattr(plugin, "name", None)
        if plugin_id is None and (not isinstance(legacy_name, str) or not legacy_name.strip()):
            raise LegacyMigrationError(
                "legacy.plugin_identity_required",
                "legacy plugin name is missing",
                guidance="declare a stable lowercase plugin name and version",
            )
        name = plugin_id or f"legacy.{legacy_name}"
        self._plugin_id = _plugin_token(name, field_name="plugin_id")
        self._plugin_version = _plugin_version(
            plugin_version if plugin_version is not None else getattr(plugin, "version", None)
        )
        identity = {
            "adapter_version": LEGACY_ADAPTER_VERSION,
            "plugin_id": self._plugin_id,
            "plugin_version": self._plugin_version,
            "module": type(plugin).__module__,
            "qualname": type(plugin).__qualname__,
        }
        source_ref = f"legacy://{type(plugin).__module__}.{type(plugin).__qualname__}"
        self._descriptor = PluginDescriptor(
            plugin_id=self._plugin_id,
            plugin_version=self._plugin_version,
            api_min_version="1.0",
            api_max_version="1.0",
            input_content_types=("application/octet-stream",),
            input_artifact_types=("file",),
            output_schema_versions=("1.0",),
            resources=PluginResourceLimits(
                max_cpu_seconds=30,
                max_memory_bytes=64 * 1024 * 1024,
                max_temp_bytes=0,
                max_processes=0,
                timeout_seconds=30,
            ),
            provenance=PluginProvenance(
                publisher="atlas.legacy-adapter",
                source_ref=source_ref,
                build_digest=document_digest(identity),
                license=None,
            ),
            supported_backends=("in_process",),
            capabilities=frozenset(),
            deterministic=False,
            cacheable=False,
        )

    @property
    def descriptor(self) -> PluginDescriptor:
        return self._descriptor

    @property
    def plugin(self) -> LegacyAnalyzer:
        return self._plugin

    def deprecation_event(self) -> dict[str, Any]:
        return {
            "event": "atlas.plugins.legacy_used",
            "plugin_id": self._descriptor.plugin_id,
            "plugin_version": self._descriptor.plugin_version,
            "adapter_version": LEGACY_ADAPTER_VERSION,
            "migration_required": True,
            "sensitive_values_logged": False,
        }

    @staticmethod
    def input_ref_for_legacy(file_input: object) -> AnalysisInputRef:
        path_text = str(getattr(file_input, "path", file_input))
        name = path_text.replace("\\", "/").rsplit("/", 1)[-1] or "legacy-input"
        size = getattr(file_input, "size", 0)
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            size = 0
        return AnalysisInputRef(
            source_ref="legacy-direct-path",
            relative_path=name,
            artifact_type="file",
            size_bytes=size,
        )

    @staticmethod
    def _job_projection(job: object, *, execution_id: str) -> LegacyJobProjection:
        job_id = getattr(job, "job_id", execution_id)
        return LegacyJobProjection(job_id=str(job_id))

    async def _invoke(
        self,
        input_projection: object,
        job_projection: LegacyJobProjection,
        *,
        timeout_seconds: float | None = None,
    ) -> Any:
        result = self._plugin.analyze(input_projection, job_projection)
        if not inspect.isawaitable(result):
            raise LegacyOutputError(
                "legacy.analyze_must_be_async",
                "legacy analyzer returned without an awaitable result",
                guidance="implement async analyze or migrate to the v1 Analyzer contract",
            )
        timeout = self._descriptor.resources.timeout_seconds if timeout_seconds is None or timeout_seconds <= 0 else timeout_seconds
        try:
            return await asyncio.wait_for(result, timeout=timeout)
        except TimeoutError as exc:
            raise LegacyMigrationError(
                "legacy.execution_timeout",
                "legacy analyzer exceeded its bounded execution time",
                guidance="honor the declared analyzer timeout or migrate to an isolated execution backend",
            ) from exc

    async def analyze(self, context: AnalysisContext) -> tuple[AnalysisFinding, ...]:
        """Run through the typed context and return normalized findings."""

        invocation = await self.analyze_with_context(context)
        return invocation.findings

    async def analyze_with_context(
        self,
        context: AnalysisContext,
        *,
        job: object | None = None,
        timeout_seconds: float | None = None,
    ) -> LegacyInvocation:
        if not isinstance(context, AnalysisContext):
            raise TypeError("context must be an AnalysisContext")
        raw_result = await self._invoke(
            LegacyInputProjection(context.input),
            self._job_projection(job if job is not None else object(), execution_id=context.execution_id),
            timeout_seconds=timeout_seconds,
        )
        return self._normalize_invocation(raw_result, context.input)

    async def invoke_legacy(
        self,
        file_input: object,
        job: object,
        *,
        strict: bool = True,
        timeout_seconds: float | None = None,
    ) -> LegacyInvocation:
        """Use the legacy phase fallback without granting direct-path access."""

        input_ref = self.input_ref_for_legacy(file_input)
        raw_result = await self._invoke(
            LegacyInputProjection(input_ref),
            self._job_projection(job, execution_id="legacy-direct"),
            timeout_seconds=timeout_seconds,
        )
        try:
            return self._normalize_invocation(raw_result, input_ref)
        except LegacyOutputError as exc:
            if strict:
                raise
            try:
                encoded = json.dumps(raw_result, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")
                if len(encoded) > MAX_LEGACY_COMPAT_RESULT_BYTES:
                    raise ValueError("legacy compatibility result exceeds its byte bound")
                compatibility_result = json.loads(encoded.decode("utf-8"))
            except (TypeError, ValueError, UnicodeError) as compat_exc:
                raise exc from compat_exc
            return LegacyInvocation(
                result=compatibility_result,
                findings=(),
                normalization_diagnostic={
                    "code": exc.code,
                    "guidance": exc.guidance,
                },
            )

    def normalize_legacy_result(self, result: object, input_ref: AnalysisInputRef) -> LegacyInvocation:
        """Normalize a result already obtained by the legacy compatibility path."""

        return self._normalize_invocation(result, input_ref)

    def _normalize_invocation(self, result: object, input_ref: AnalysisInputRef) -> LegacyInvocation:
        normalized_result = _safe_legacy_result(result)
        if normalized_result is None:
            items: list[Any] = []
        elif isinstance(normalized_result, list):
            items = normalized_result
        else:
            items = [normalized_result]
        findings: list[AnalysisFinding] = []
        for item in items:
            if isinstance(item, Mapping):
                legacy_payload: Any = dict(item)
                observation_value = item.get("observation")
                observation = (
                    observation_value
                    if isinstance(observation_value, str)
                    else json.dumps(legacy_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                )
                category = item.get("category", "legacy.result")
                content_ref = item.get("content_ref") if isinstance(item.get("content_ref"), str) else None
                severity = _enum_or_default(item.get("severity"), FindingSeverity, FindingSeverity.INFO.value)
                confidence = _enum_or_default(item.get("confidence"), FindingConfidence, FindingConfidence.UNKNOWN.value)
                evidence_type = _enum_or_default(item.get("evidence_type"), EvidenceType, EvidenceType.DIRECT_OBSERVATION.value)
            else:
                legacy_payload = {"value": item}
                observation = json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                category = "legacy.result"
                content_ref = None
                severity = FindingSeverity.INFO.value
                confidence = FindingConfidence.UNKNOWN.value
                evidence_type = EvidenceType.DIRECT_OBSERVATION.value
            try:
                findings.append(
                    AnalysisFinding(
                        plugin_id=self._descriptor.plugin_id,
                        plugin_version=self._descriptor.plugin_version,
                        output_schema_version="1.0",
                        category=category,
                        observation=observation,
                        source_ref=_source_ref(input_ref),
                        severity=severity,
                        confidence=confidence,
                        evidence_type=evidence_type,
                        content_ref=content_ref,
                        structured_data={
                            "legacy": legacy_payload,
                            "input": input_ref.to_dict(),
                        },
                    )
                )
            except (TypeError, ValueError) as exc:
                raise LegacyOutputError(
                    "legacy.output_contract_violation",
                    "legacy analyzer output could not be normalized as a finding",
                    guidance="return bounded JSON-shaped findings and remove unsupported authority fields",
                ) from exc
        return LegacyInvocation(result=normalized_result, findings=tuple(findings))


__all__ = [
    "LEGACY_ADAPTER_VERSION",
    "LEGACY_PLUGIN_VERSION",
    "MAX_LEGACY_COMPAT_RESULT_BYTES",
    "LegacyAnalyzerAdapter",
    "LegacyInputProjection",
    "LegacyInvocation",
    "LegacyJobProjection",
    "LegacyMigrationError",
    "LegacyOutputError",
]
