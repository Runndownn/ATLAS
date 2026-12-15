"""Compatibility migration for the unversioned ATLAS v0.1 pipeline format.

The legacy format is intentionally handled at one boundary.  It is parsed
with the same bounded loader as v1, converted into the canonical A-F contract,
and then validated by the v1 model before a caller can create a job.  No
legacy field is silently discarded: unsupported keys and unsafe phase
combinations produce actionable diagnostics.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Any, Mapping

from atlas.config.loader import (
    ConfigurationError,
    ConfigurationResolver,
    _canonicalize,
    load_raw_document,
)
from atlas.config.models import PipelineDefinitionError, PipelineDefinitionV1
from atlas.config.phases import PhaseConfigError, PhaseConfigSet
from atlas.models.states import CANONICAL_PHASES, FailurePolicy, PhaseMode, PipelinePhase


LEGACY_VERSION = "0.1"
TARGET_SCHEMA_VERSION = "1.0"
_LEGACY_KEYS = {
    "pipeline_id",
    "name",
    "source_path",
    "source_ref",
    "phases",
    "phase_config",
    "phase_configs",
    "continue_on_phase_error",
    "abort_on_error",
    "metadata",
}
_PHASE_ALIASES = {
    "reconnaissance": "reconnaissance",
    "fingerprinting": "fingerprinting",
    "structural_discovery": "structural_discovery",
    "controlled_extraction": "controlled_extraction",
    "extraction": "controlled_extraction",
    "deep_understanding": "deep_understanding",
    "analysis": "deep_understanding",
    "review_promotion": "review_promotion",
    "review": "review_promotion",
}
_PHASE_FIELDS = {
    "reconnaissance": {"max_depth", "max_files", "max_bytes", "follow_symlinks", "exclusions"},
    "fingerprinting": {"algorithms", "chunk_size", "capture_mode"},
    "structural_discovery": {
        "inspect_nested",
        "max_members",
        "max_nested_depth",
        "max_compression_ratio",
        "max_declared_bytes",
        "max_actual_bytes",
        "max_compressed_bytes",
        "max_inspection_seconds",
        "max_cpu_seconds",
        "max_temp_bytes",
        "max_inspection_queue",
    },
    "controlled_extraction": {"allow_overwrite", "max_uncompressed_bytes", "max_members", "max_workspace_bytes"},
    "deep_understanding": {"plugin_names", "max_findings", "max_file_bytes", "timeout_seconds", "plugin_policy_version"},
    "review_promotion": {"publication_enabled", "require_human_review", "max_evidence_items", "max_promotion_candidates"},
}


class LegacyMigrationError(ConfigurationError):
    """Stable diagnostic raised when a legacy document cannot be migrated."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        source: str = "<input>",
        path: str = "<root>",
        expected: str = "",
        unsupported_keys: tuple[str, ...] = (),
    ) -> None:
        self.unsupported_keys = unsupported_keys
        super().__init__(code, message, source=source, path=path, expected=expected)


@dataclass
class DeprecationTelemetry:
    """Bounded, secret-free legacy-use counters and events."""

    max_events: int = 256
    _counts: dict[str, int] = field(default_factory=dict, init=False, repr=False)
    _events: list[dict[str, Any]] = field(default_factory=list, init=False, repr=False)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)

    def record(self, *, operation: str, target_digest: str) -> dict[str, Any]:
        event = {
            "event": "atlas.config.legacy_used",
            "operation": operation,
            "input_version": f"legacy-{LEGACY_VERSION}",
            "target_schema_version": TARGET_SCHEMA_VERSION,
            "target_digest": target_digest,
            "sensitive_values_logged": False,
        }
        with self._lock:
            self._counts[operation] = self._counts.get(operation, 0) + 1
            if self.max_events > 0:
                self._events.append(dict(event))
                del self._events[:-self.max_events]
        return event

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {"counts": dict(self._counts), "events": [dict(event) for event in self._events]}


GLOBAL_LEGACY_TELEMETRY = DeprecationTelemetry()


@dataclass(frozen=True)
class LegacyMigrationResult:
    """Secret-free result of converting one legacy or already-v1 document."""

    definition: PipelineDefinitionV1
    digest: str
    source_path: str
    input_version: str
    legacy: bool
    legacy_phases: tuple[PipelinePhase, ...] = ()
    warnings: tuple[str, ...] = ()
    unsupported_keys: tuple[str, ...] = ()
    diff: Mapping[str, Any] = field(default_factory=dict)
    telemetry_event: Mapping[str, Any] | None = None

    def report(self) -> dict[str, Any]:
        return {
            "valid": True,
            "source_path": self.source_path,
            "input_version": self.input_version,
            "target_schema_version": self.definition.schema_version,
            "legacy": self.legacy,
            "already_canonical": not self.legacy,
            "digest": self.digest,
            "definition": self.definition.to_dict(),
            "diff": dict(self.diff),
            "unsupported_keys": list(self.unsupported_keys),
            "warnings": list(self.warnings),
            "telemetry": dict(self.telemetry_event) if self.telemetry_event is not None else None,
            "rollback": {
                "instructions": "Retain the original input and restore it if the target digest is not approved; the migration writes a new canonical file unless explicitly requested otherwise.",
                "original_preserved": True,
            },
        }


class LegacyPipelineLoader:
    """Normalize supported v0.1 documents without bypassing v1 validation."""

    def __init__(
        self,
        *,
        environment: Mapping[str, str] | None = None,
        telemetry: DeprecationTelemetry | None = None,
    ) -> None:
        self._environment = dict(environment or {})
        self.telemetry = telemetry or GLOBAL_LEGACY_TELEMETRY

    def load_file(self, path: str | Path, *, operation: str = "migrate") -> LegacyMigrationResult:
        source_path = str(path)
        payload = load_raw_document(path)
        if "schema_version" in payload:
            resolved = ConfigurationResolver(environment=self._environment).resolve(path)
            return self._already_versioned(resolved.definition, resolved.digest, source_path)
        return self.normalize(payload, source_path=source_path, operation=operation)

    def normalize(
        self,
        payload: Mapping[str, Any],
        *,
        source_path: str = "<input>",
        operation: str = "normalize",
    ) -> LegacyMigrationResult:
        if not isinstance(payload, Mapping):
            raise LegacyMigrationError("E_ROOT_TYPE", "legacy configuration root must be an object", source=source_path, expected="object")
        if "schema_version" in payload:
            raise LegacyMigrationError(
                "E_VERSIONED_INPUT",
                "input already declares schema_version; use ConfigurationResolver for v1",
                source=source_path,
                path="schema_version",
            )

        unknown = tuple(sorted(set(payload) - _LEGACY_KEYS))
        if unknown:
            raise LegacyMigrationError(
                "E_LEGACY_UNSUPPORTED",
                "unsupported legacy keys are present; migrate only after handling them explicitly",
                source=source_path,
                path="<root>",
                unsupported_keys=unknown,
            )

        source_ref = self._source_ref(payload, source_path)
        name = payload.get("name", "default")
        pipeline_id = self._pipeline_id(payload.get("pipeline_id"), source_path)
        metadata = payload.get("metadata", {})
        if not isinstance(metadata, Mapping):
            raise LegacyMigrationError("E_LEGACY_TYPE", "metadata must be an object", source=source_path, path="metadata", expected="object")
        metadata_value = dict(metadata)
        metadata_value.setdefault("pipeline_name", name)

        policies, disabled, legacy_phases = self._phase_policies(payload, source_path)
        phase_config_payload, config_changes = self._phase_configs(payload, source_path)
        failure_policy = self._failure_policy(payload, source_path)

        target: dict[str, Any] = {
            "schema_version": TARGET_SCHEMA_VERSION,
            "name": name,
            "source_ref": source_ref,
            "metadata": metadata_value,
            "failure_policy": failure_policy.value,
            "phase_configs": phase_config_payload,
            "phases": policies,
        }
        if pipeline_id is not None:
            target["pipeline_id"] = pipeline_id

        try:
            canonical_input = _canonicalize(target)
            definition = PipelineDefinitionV1.from_dict(canonical_input)
        except ConfigurationError as exc:
            raise LegacyMigrationError(
                exc.code,
                "legacy configuration contains a value that cannot be migrated",
                source=source_path,
                path=exc.path,
                expected=exc.expected,
            ) from exc
        except (PipelineDefinitionError, PhaseConfigError, TypeError, ValueError) as exc:
            raise LegacyMigrationError(
                "E_LEGACY_SCHEMA",
                "legacy configuration cannot be represented by PipelineDefinitionV1",
                source=source_path,
                path="<root>",
                expected="PipelineDefinitionV1",
            ) from exc

        digest = _definition_digest(definition)
        telemetry_event = self.telemetry.record(operation=operation, target_digest=digest)
        warnings = [
            "legacy v0.1 input detected; migrate to PipelineDefinitionV1 before the compatibility window ends",
            "legacy failure flags and phase_config are accepted only through this compatibility adapter",
        ]
        if config_changes:
            warnings.append("legacy phase configuration names were normalized to typed v1 phase sections")
        if disabled:
            warnings.append("omitted legacy phases became explicit disabled canonical slots")
        diff = {
            "added_paths": ["schema_version", "source_ref", "failure_policy", "phase_configs"],
            "renamed_paths": config_changes,
            "removed_paths": [
                key
                for key in ("source_path", "phase_config", "continue_on_phase_error", "abort_on_error")
                if key in payload
            ],
            "normalized_paths": ["phases", "metadata", "pipeline_id"] if "pipeline_id" in payload else ["phases", "metadata"],
            "disabled_phase_slots": disabled,
        }
        return LegacyMigrationResult(
            definition=definition,
            digest=digest,
            source_path=source_path,
            input_version=f"legacy-{LEGACY_VERSION}",
            legacy=True,
            legacy_phases=legacy_phases,
            warnings=tuple(warnings),
            diff=diff,
            telemetry_event=telemetry_event,
        )

    def write(self, result: LegacyMigrationResult, output: str | Path, *, force: bool = False) -> Path:
        """Atomically write canonical JSON, refusing accidental overwrite."""

        target = Path(output)
        if result.source_path not in {"<input>", "<mapping>"}:
            source = Path(result.source_path)
            try:
                if target.resolve() == source.resolve():
                    raise LegacyMigrationError(
                        "E_OUTPUT_SOURCE_COLLISION",
                        "migration output must not overwrite the source input",
                        source=result.source_path,
                        path="--output",
                    )
            except OSError as exc:
                raise LegacyMigrationError("E_OUTPUT_PATH", "cannot resolve migration output path", source=result.source_path) from exc
        if target.exists() and not force:
            raise LegacyMigrationError("E_OUTPUT_EXISTS", "migration output exists; pass --force to replace it", source=str(target), path="--output")
        if not target.parent.is_dir():
            raise LegacyMigrationError("E_OUTPUT_PATH", "migration output parent directory does not exist", source=str(target), path="--output")

        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=target.parent,
                prefix=f".{target.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                temporary = Path(handle.name)
                handle.write(result.definition.canonical_json())
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
        except OSError as exc:
            raise LegacyMigrationError("E_OUTPUT_WRITE", "unable to write migration output", source=str(target), path="--output") from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return target

    @staticmethod
    def _already_versioned(definition: PipelineDefinitionV1, digest: str, source_path: str) -> LegacyMigrationResult:
        return LegacyMigrationResult(
            definition=definition,
            digest=digest,
            source_path=source_path,
            input_version=definition.schema_version,
            legacy=False,
            legacy_phases=CANONICAL_PHASES,
            diff={"already_canonical": True, "added_paths": [], "removed_paths": [], "renamed_paths": []},
        )

    @staticmethod
    def _source_ref(payload: Mapping[str, Any], source_path: str) -> str:
        source_path_value = payload.get("source_path")
        source_ref_value = payload.get("source_ref")
        if source_path_value is not None and source_ref_value is not None and source_path_value != source_ref_value:
            raise LegacyMigrationError(
                "E_LEGACY_CONFLICT",
                "source_path and source_ref disagree; choose one source reference",
                source=source_path,
                path="source_ref",
            )
        value = source_path_value if source_path_value is not None else source_ref_value
        if value is None:
            raise LegacyMigrationError("E_LEGACY_REQUIRED", "legacy pipeline requires source_path", source=source_path, path="source_path")
        return value

    @staticmethod
    def _pipeline_id(value: Any, source_path: str) -> str | None:
        if value is None or value == "auto" or value == "":
            return None
        if not isinstance(value, str):
            raise LegacyMigrationError("E_LEGACY_TYPE", "pipeline_id must be a string or auto", source=source_path, path="pipeline_id", expected="string")
        return value

    @staticmethod
    def _failure_policy(payload: Mapping[str, Any], source_path: str) -> FailurePolicy:
        continue_value = payload.get("continue_on_phase_error")
        abort_value = payload.get("abort_on_error")
        if continue_value is not None and not isinstance(continue_value, bool):
            raise LegacyMigrationError("E_LEGACY_TYPE", "continue_on_phase_error must be boolean", source=source_path, path="continue_on_phase_error", expected="boolean")
        if abort_value is not None and not isinstance(abort_value, bool):
            raise LegacyMigrationError("E_LEGACY_TYPE", "abort_on_error must be boolean", source=source_path, path="abort_on_error", expected="boolean")
        if continue_value is not None and abort_value is not None and continue_value == abort_value:
            raise LegacyMigrationError(
                "E_LEGACY_CONFLICT",
                "continue_on_phase_error and abort_on_error are contradictory; provide one unambiguous policy",
                source=source_path,
                path="<root>",
            )
        if continue_value is True or abort_value is False:
            return FailurePolicy.CONTINUE
        return FailurePolicy.ABORT

    @staticmethod
    def _phase_policies(payload: Mapping[str, Any], source_path: str) -> tuple[list[dict[str, Any]], list[str], tuple[PipelinePhase, ...]]:
        if "phases" not in payload:
            enabled = set(CANONICAL_PHASES)
        else:
            raw_phases = payload["phases"]
            if not isinstance(raw_phases, list) or not raw_phases:
                raise LegacyMigrationError("E_LEGACY_PHASES", "phases must be a non-empty ordered array", source=source_path, path="phases", expected="array")
            parsed: list[PipelinePhase] = []
            for index, value in enumerate(raw_phases):
                if not isinstance(value, str):
                    raise LegacyMigrationError("E_LEGACY_PHASES", "legacy phase names must be strings", source=source_path, path=f"phases[{index}]", expected="string")
                try:
                    parsed.append(PipelinePhase(value))
                except ValueError as exc:
                    raise LegacyMigrationError("E_LEGACY_PHASES", "unknown legacy phase name", source=source_path, path=f"phases[{index}]") from exc
            if len(set(parsed)) != len(parsed):
                raise LegacyMigrationError("E_LEGACY_PHASES", "legacy phases must not contain duplicates", source=source_path, path="phases")
            positions = [CANONICAL_PHASES.index(phase) for phase in parsed]
            if positions != sorted(positions):
                raise LegacyMigrationError("E_LEGACY_PHASES", "legacy phases must preserve canonical A-F order", source=source_path, path="phases")
            enabled = set(parsed)

        for index, phase in enumerate(CANONICAL_PHASES):
            if phase in enabled and any(previous not in enabled for previous in CANONICAL_PHASES[:index]):
                missing = [previous.value for previous in CANONICAL_PHASES[:index] if previous not in enabled]
                raise LegacyMigrationError(
                    "E_LEGACY_PHASE_DEPENDENCY",
                    f"phase {phase.value} requires all preceding canonical phases to remain enabled",
                    source=source_path,
                    path="phases",
                    expected=f"include {', '.join(missing)}",
                )

        policies: list[dict[str, Any]] = []
        disabled: list[str] = []
        for phase in CANONICAL_PHASES:
            if phase in enabled:
                policies.append({"phase": phase.value, "mode": PhaseMode.ENABLED.value, "required": True})
            else:
                policies.append(
                    {
                        "phase": phase.value,
                        "mode": PhaseMode.DISABLED.value,
                        "required": False,
                        "reason": "omitted by legacy v0.1 input",
                    }
                )
                disabled.append(phase.value)
        return policies, disabled, tuple(phase for phase in CANONICAL_PHASES if phase in enabled)

    @staticmethod
    def _phase_configs(payload: Mapping[str, Any], source_path: str) -> tuple[dict[str, Any], list[dict[str, str]]]:
        if "phase_config" in payload and "phase_configs" in payload:
            raise LegacyMigrationError("E_LEGACY_CONFLICT", "phase_config and phase_configs cannot both be supplied", source=source_path, path="<root>")
        raw = payload.get("phase_configs")
        changes: list[dict[str, str]] = []
        if raw is None and "phase_config" in payload:
            raw_legacy = payload["phase_config"]
            if not isinstance(raw_legacy, Mapping):
                raise LegacyMigrationError("E_LEGACY_TYPE", "phase_config must be an object", source=source_path, path="phase_config", expected="object")
            converted: dict[str, Any] = {}
            for old_phase, fields_value in raw_legacy.items():
                target_phase = _PHASE_ALIASES.get(str(old_phase))
                if target_phase is None:
                    raise LegacyMigrationError("E_LEGACY_UNSUPPORTED", "unknown legacy phase_config section", source=source_path, path=f"phase_config.{old_phase}", unsupported_keys=(str(old_phase),))
                if not isinstance(fields_value, Mapping):
                    raise LegacyMigrationError("E_LEGACY_TYPE", "legacy phase_config sections must be objects", source=source_path, path=f"phase_config.{old_phase}", expected="object")
                if target_phase in converted:
                    raise LegacyMigrationError("E_LEGACY_CONFLICT", "multiple legacy sections map to one v1 phase", source=source_path, path=f"phase_config.{old_phase}")
                target_fields: dict[str, Any] = {}
                for old_field, value in fields_value.items():
                    field_name = str(old_field)
                    if target_phase == "controlled_extraction" and field_name == "max_uncompressed_mb":
                        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                            raise LegacyMigrationError("E_LEGACY_TYPE", "max_uncompressed_mb must be a positive integer", source=source_path, path=f"phase_config.{old_phase}.{field_name}", expected="positive integer")
                        field_name = "max_uncompressed_bytes"
                        value = value * 1024 * 1024
                        changes.append({"from": f"phase_config.{old_phase}.{old_field}", "to": f"phase_configs.{target_phase}.{field_name}"})
                    elif field_name in _PHASE_FIELDS[target_phase]:
                        if old_phase != target_phase:
                            changes.append({"from": f"phase_config.{old_phase}.{field_name}", "to": f"phase_configs.{target_phase}.{field_name}"})
                    else:
                        raise LegacyMigrationError("E_LEGACY_UNSUPPORTED", "unknown legacy phase configuration field", source=source_path, path=f"phase_config.{old_phase}.{field_name}", unsupported_keys=(field_name,))
                    if field_name in target_fields:
                        raise LegacyMigrationError("E_LEGACY_CONFLICT", "multiple legacy fields map to one v1 field", source=source_path, path=f"phase_config.{old_phase}.{field_name}")
                    target_fields[field_name] = value
                converted[target_phase] = target_fields
            raw = converted
            if raw:
                changes.append({"from": "phase_config", "to": "phase_configs"})
        if raw is None:
            return PhaseConfigSet.default().to_dict(), changes
        if not isinstance(raw, Mapping):
            raise LegacyMigrationError("E_LEGACY_TYPE", "phase_configs must be an object", source=source_path, path="phase_configs", expected="object")
        try:
            return PhaseConfigSet.from_dict(raw).to_dict(), changes
        except PhaseConfigError as exc:
            raise LegacyMigrationError("E_LEGACY_PHASE_CONFIG", "legacy phase configuration is not supported by the typed v1 contract", source=source_path, path="phase_configs", expected="PhaseConfigSet") from exc


def _definition_digest(definition: PipelineDefinitionV1) -> str:
    return hashlib.sha256(
        json.dumps(definition.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


__all__ = [
    "DeprecationTelemetry",
    "GLOBAL_LEGACY_TELEMETRY",
    "LegacyMigrationError",
    "LegacyMigrationResult",
    "LegacyPipelineLoader",
]
