"""Typed, versioned pipeline-definition contract for ATLAS."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Mapping

from atlas.config.phases import PhaseConfigSet
from atlas.models.states import (
    CANONICAL_PHASES,
    FailurePolicy,
    PhaseMode,
    PipelinePhase,
)


SCHEMA_VERSION = "1.0"
_DEFINITION_KEYS = {"schema_version", "pipeline_id", "name", "source_ref", "metadata", "failure_policy", "phases", "phase_configs"}
_PHASE_KEYS = {"phase", "mode", "required", "reason"}


class PipelineDefinitionError(ValueError):
    """Raised before job creation when a definition violates its contract."""


def _non_empty_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PipelineDefinitionError(f"{field_name} must be a non-empty string")
    return value.strip()


def _json_safe(value: Any, path: str = "metadata") -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {str(key): _json_safe(nested, f"{path}.{key}") for key, nested in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(nested, f"{path}[]") for nested in value]
    raise PipelineDefinitionError(f"{path} contains a non-JSON value: {type(value).__name__}")


@dataclass(frozen=True)
class PhasePolicy:
    """Policy for exactly one canonical phase slot."""

    phase: PipelinePhase
    mode: PhaseMode = PhaseMode.ENABLED
    required: bool = True
    reason: str | None = None

    def __post_init__(self) -> None:
        phase = self.phase if isinstance(self.phase, PipelinePhase) else PipelinePhase(self.phase)
        mode = self.mode if isinstance(self.mode, PhaseMode) else PhaseMode(self.mode)
        object.__setattr__(self, "phase", phase)
        object.__setattr__(self, "mode", mode)
        if not isinstance(self.required, bool):
            raise PipelineDefinitionError(f"{phase.value}.required must be boolean")
        if mode is PhaseMode.ENABLED:
            if self.reason is not None:
                raise PipelineDefinitionError(f"{phase.value}.reason is only valid for skipped phases")
        else:
            if self.required:
                raise PipelineDefinitionError(
                    f"{phase.value} cannot be required while mode is {mode.value}"
                )
            _non_empty_text(self.reason, f"{phase.value}.reason")

    @classmethod
    def enabled(cls, phase: PipelinePhase, *, required: bool = True) -> "PhasePolicy":
        return cls(phase=phase, mode=PhaseMode.ENABLED, required=required)

    @classmethod
    def skipped(cls, phase: PipelinePhase, *, mode: PhaseMode = PhaseMode.DISABLED, reason: str) -> "PhasePolicy":
        if mode is PhaseMode.ENABLED:
            raise PipelineDefinitionError("skipped phase mode must be disabled or inapplicable")
        return cls(phase=phase, mode=mode, required=False, reason=reason)

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "phase": self.phase.value,
            "mode": self.mode.value,
            "required": self.required,
        }
        if self.reason is not None:
            result["reason"] = self.reason
        return result


@dataclass(frozen=True)
class PipelineDefinitionV1:
    """Canonical version-1 definition with immutable A-F phase slots."""

    name: str
    source_ref: str
    phases: tuple[PhasePolicy, ...] = field(default_factory=lambda: tuple(PhasePolicy.enabled(phase) for phase in CANONICAL_PHASES))
    failure_policy: FailurePolicy = FailurePolicy.ABORT
    metadata: Mapping[str, Any] = field(default_factory=dict)
    phase_configs: PhaseConfigSet = field(default_factory=PhaseConfigSet.default)
    pipeline_id: str | None = None
    schema_version: str = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != SCHEMA_VERSION:
            raise PipelineDefinitionError(
                f"unsupported schema_version {self.schema_version!r}; expected {SCHEMA_VERSION!r}"
            )
        object.__setattr__(self, "name", _non_empty_text(self.name, "name"))
        object.__setattr__(self, "source_ref", _non_empty_text(self.source_ref, "source_ref"))
        if self.pipeline_id is not None:
            object.__setattr__(self, "pipeline_id", _non_empty_text(self.pipeline_id, "pipeline_id"))
        policy = self.failure_policy if isinstance(self.failure_policy, FailurePolicy) else FailurePolicy(self.failure_policy)
        object.__setattr__(self, "failure_policy", policy)
        phase_configs = self.phase_configs if isinstance(self.phase_configs, PhaseConfigSet) else PhaseConfigSet.from_dict(self.phase_configs)
        object.__setattr__(self, "phase_configs", phase_configs)
        normalized_phases = tuple(
            phase if isinstance(phase, PhasePolicy) else PhasePolicy(**phase)
            for phase in self.phases
        )
        if normalized_phases != self.phases:
            object.__setattr__(self, "phases", normalized_phases)
        actual = tuple(policy.phase for policy in normalized_phases)
        if actual != CANONICAL_PHASES:
            values = [phase.value for phase in actual]
            expected = [phase.value for phase in CANONICAL_PHASES]
            raise PipelineDefinitionError(f"phases must contain A-F exactly once in canonical order; got {values}, expected {expected}")
        object.__setattr__(self, "metadata", _json_safe(dict(self.metadata)))

    @classmethod
    def default(
        cls,
        source_ref: str,
        name: str = "default",
        *,
        pipeline_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        failure_policy: FailurePolicy = FailurePolicy.ABORT,
    ) -> "PipelineDefinitionV1":
        return cls(
            name=name,
            source_ref=source_ref,
            pipeline_id=pipeline_id,
            metadata=dict(metadata or {}),
            failure_policy=failure_policy,
        )

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "PipelineDefinitionV1":
        if not isinstance(payload, Mapping):
            raise PipelineDefinitionError("pipeline definition must be an object")
        legacy_flags = {key: payload[key] for key in ("continue_on_phase_error", "abort_on_error") if key in payload}
        if legacy_flags:
            raise PipelineDefinitionError(
                "legacy failure flags are not valid in PipelineDefinitionV1; provide one failure_policy"
            )
        unknown = set(payload) - _DEFINITION_KEYS
        missing = _DEFINITION_KEYS - set(payload) - {"pipeline_id", "metadata", "phase_configs"}
        if unknown:
            raise PipelineDefinitionError(f"unknown definition keys: {sorted(unknown)}")
        if missing:
            raise PipelineDefinitionError(f"missing definition keys: {sorted(missing)}")
        phases_payload = payload["phases"]
        if not isinstance(phases_payload, list):
            raise PipelineDefinitionError("phases must be an array")
        phase_policies: list[PhasePolicy] = []
        for index, phase_payload in enumerate(phases_payload):
            if not isinstance(phase_payload, Mapping):
                raise PipelineDefinitionError(f"phases[{index}] must be an object")
            unknown_phase = set(phase_payload) - _PHASE_KEYS
            if unknown_phase:
                raise PipelineDefinitionError(f"unknown phase keys at index {index}: {sorted(unknown_phase)}")
            for required_key in ("phase", "mode", "required"):
                if required_key not in phase_payload:
                    raise PipelineDefinitionError(f"phases[{index}] missing {required_key}")
            try:
                phase_policies.append(PhasePolicy(**dict(phase_payload)))
            except (TypeError, ValueError) as exc:
                raise PipelineDefinitionError(f"invalid phases[{index}]: {exc}") from exc
        return cls(
            schema_version=payload["schema_version"],
            pipeline_id=payload.get("pipeline_id"),
            name=payload["name"],
            source_ref=payload["source_ref"],
            metadata=payload.get("metadata", {}),
            failure_policy=payload["failure_policy"],
            phase_configs=PhaseConfigSet.from_dict(payload.get("phase_configs")),
            phases=tuple(phase_policies),
        )

    @classmethod
    def from_legacy_flags(
        cls,
        *,
        name: str,
        source_ref: str,
        phases: list[PipelinePhase] | tuple[PipelinePhase, ...] | None = None,
        continue_on_phase_error: bool | None = None,
        abort_on_error: bool | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> "PipelineDefinitionV1":
        """Normalize legacy flags only when their meaning is unambiguous."""

        if continue_on_phase_error is not None and not isinstance(continue_on_phase_error, bool):
            raise PipelineDefinitionError("continue_on_phase_error must be boolean")
        if abort_on_error is not None and not isinstance(abort_on_error, bool):
            raise PipelineDefinitionError("abort_on_error must be boolean")
        if continue_on_phase_error is not None and abort_on_error is not None:
            if continue_on_phase_error == abort_on_error:
                raise PipelineDefinitionError(
                    "contradictory legacy failure flags; provide one FailurePolicy"
                )
            failure_policy = FailurePolicy.CONTINUE if continue_on_phase_error else FailurePolicy.ABORT
        elif continue_on_phase_error is not None:
            failure_policy = FailurePolicy.CONTINUE if continue_on_phase_error else FailurePolicy.ABORT
        elif abort_on_error is not None:
            failure_policy = FailurePolicy.ABORT if abort_on_error else FailurePolicy.CONTINUE
        else:
            failure_policy = FailurePolicy.ABORT
        if phases is not None and tuple(phases) != CANONICAL_PHASES:
            raise PipelineDefinitionError("legacy phase lists cannot become a v1 definition unless they are canonical A-F")
        return cls.default(
            source_ref=source_ref,
            name=name,
            metadata=metadata,
            failure_policy=failure_policy,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            **({"pipeline_id": self.pipeline_id} if self.pipeline_id is not None else {}),
            "name": self.name,
            "source_ref": self.source_ref,
            "metadata": dict(self.metadata),
            "failure_policy": self.failure_policy.value,
            "phase_configs": self.phase_configs.to_dict(),
            "phases": [phase.to_dict() for phase in self.phases],
        }

    def canonical_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"

    def phase_policy(self, phase: PipelinePhase) -> PhasePolicy:
        for policy in self.phases:
            if policy.phase is phase:
                return policy
        raise PipelineDefinitionError(f"phase is not present: {phase.value}")
