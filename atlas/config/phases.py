"""Typed configuration contracts for the six built-in ATLAS phases."""

from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass, fields
from enum import Enum
from typing import Any, Mapping

from atlas.models.states import BlobIntegrity, CANONICAL_PHASES, PipelinePhase, RetentionMode


PHASE_CONFIG_VERSION = "1.0"
RETENTION_POLICY_VERSION = "1.0"
PLUGIN_POLICY_CONFIG_VERSION = "1.0"
_VERSION_RE = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){1,2}$")


class PhaseConfigError(ValueError):
    """Raised when phase configuration is unknown, invalid, or unsupported."""


def _positive_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise PhaseConfigError(f"{field_name} must be a positive integer")
    return value


def _non_negative_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise PhaseConfigError(f"{field_name} must be a non-negative number")
    return float(value)


def _string_tuple(value: Any, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) and item for item in value):
        raise PhaseConfigError(f"{field_name} must be an array of non-empty strings")
    if len(set(value)) != len(value):
        raise PhaseConfigError(f"{field_name} must not contain duplicates")
    return tuple(value)


def _version(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 32 or _VERSION_RE.fullmatch(value) is None:
        raise PhaseConfigError(f"{field_name} must be a numeric version")
    return value


class RetentionJobEffect(str, Enum):
    """The single job/replay effect selected by a retention policy."""

    IDENTITY_ONLY = "identity_only"
    CAPTURED = "captured"
    DEGRADED = "degraded"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class RetentionEvaluation:
    """Deterministic result of one retention decision."""

    mode: str
    integrity: str
    effect: RetentionJobEffect | str
    job_state_effect: str
    replayable_from_managed_bytes: bool
    diagnostic: str

    def __post_init__(self) -> None:
        if self.mode not in {item.value for item in RetentionMode}:
            raise PhaseConfigError("unsupported retention evaluation mode")
        if self.integrity not in {item.value for item in BlobIntegrity}:
            raise PhaseConfigError("unsupported retention evaluation integrity")
        effect = getattr(self.effect, "value", self.effect)
        if effect not in {item.value for item in RetentionJobEffect}:
            raise PhaseConfigError("unsupported retention evaluation effect")
        object.__setattr__(self, "effect", effect)
        if self.job_state_effect not in {"continue", "blocked"}:
            raise PhaseConfigError("retention job_state_effect must be continue or blocked")
        if not isinstance(self.replayable_from_managed_bytes, bool):
            raise PhaseConfigError("retention replayability must be boolean")
        if not isinstance(self.diagnostic, str) or not self.diagnostic:
            raise PhaseConfigError("retention diagnostic must be non-empty")

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "integrity": self.integrity,
            "effect": self.effect,
            "job_state_effect": self.job_state_effect,
            "replayable_from_managed_bytes": self.replayable_from_managed_bytes,
            "diagnostic": self.diagnostic,
        }


@dataclass(frozen=True)
class ContentRetentionPolicy:
    """Explicit identity-only/preferred/required byte-retention policy.

    The default deliberately preserves the current compatibility behavior:
    hashing creates durable identity but does not create a managed-byte claim.
    """

    mode: RetentionMode | str = RetentionMode.IDENTITY_ONLY
    provider: str = "local"
    quota_bytes: int | None = None
    policy_version: str = RETENTION_POLICY_VERSION

    def __post_init__(self) -> None:
        mode = getattr(self.mode, "value", self.mode)
        if mode not in {item.value for item in RetentionMode}:
            raise PhaseConfigError("content_retention.mode must be required, preferred, or identity_only")
        object.__setattr__(self, "mode", mode)
        if not isinstance(self.provider, str) or not self.provider or len(self.provider) > 128 or "\x00" in self.provider:
            raise PhaseConfigError("content_retention.provider must be a bounded non-empty string")
        if self.quota_bytes is not None:
            object.__setattr__(self, "quota_bytes", _positive_int(self.quota_bytes, "content_retention.quota_bytes"))
        if self.policy_version != RETENTION_POLICY_VERSION:
            raise PhaseConfigError(f"unsupported content retention policy version: {self.policy_version}")

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any] | None) -> "ContentRetentionPolicy":
        if payload is not None and not isinstance(payload, Mapping):
            raise PhaseConfigError("content_retention configuration must be an object")
        raw = dict(payload or {})
        allowed = {"mode", "provider", "quota_bytes", "policy_version"}
        unknown = set(raw) - allowed
        if unknown:
            raise PhaseConfigError(f"unknown content_retention fields: {sorted(unknown)}")
        return cls(**raw)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "provider": self.provider,
            "quota_bytes": self.quota_bytes,
            "policy_version": self.policy_version,
        }

    def evaluate(
        self,
        integrity: BlobIntegrity | str,
        *,
        identity_verified: bool = True,
    ) -> RetentionEvaluation:
        """Map one provider observation to one job and replayability effect."""

        normalized_integrity = getattr(integrity, "value", integrity)
        if normalized_integrity not in {item.value for item in BlobIntegrity}:
            raise PhaseConfigError("content_retention.integrity must be absent, corrupt, unknown, or verified")
        if not isinstance(identity_verified, bool):
            raise PhaseConfigError("identity_verified must be boolean")
        if not identity_verified:
            return RetentionEvaluation(
                self.mode,
                normalized_integrity,
                RetentionJobEffect.BLOCKED,
                "blocked",
                False,
                "identity_unverified",
            )
        if self.mode == RetentionMode.IDENTITY_ONLY.value:
            return RetentionEvaluation(
                self.mode,
                normalized_integrity,
                RetentionJobEffect.IDENTITY_ONLY,
                "continue",
                False,
                "identity_only_no_managed_bytes",
            )
        if normalized_integrity == BlobIntegrity.VERIFIED.value:
            return RetentionEvaluation(
                self.mode,
                normalized_integrity,
                RetentionJobEffect.CAPTURED,
                "continue",
                True,
                "managed_bytes_verified",
            )
        if self.mode == RetentionMode.PREFERRED.value:
            return RetentionEvaluation(
                self.mode,
                normalized_integrity,
                RetentionJobEffect.DEGRADED,
                "continue",
                False,
                "managed_bytes_unavailable_preferred_capture",
            )
        return RetentionEvaluation(
            self.mode,
            normalized_integrity,
            RetentionJobEffect.BLOCKED,
            "blocked",
            False,
            "managed_bytes_required_but_unavailable",
        )


@dataclass(frozen=True)
class ReconnaissanceConfig:
    max_depth: int = 32
    max_files: int = 100_000
    max_bytes: int = 1 << 40
    follow_symlinks: bool = False
    exclusions: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "max_depth", _positive_int(self.max_depth, "reconnaissance.max_depth"))
        object.__setattr__(self, "max_files", _positive_int(self.max_files, "reconnaissance.max_files"))
        object.__setattr__(self, "max_bytes", _positive_int(self.max_bytes, "reconnaissance.max_bytes"))
        if not isinstance(self.follow_symlinks, bool):
            raise PhaseConfigError("reconnaissance.follow_symlinks must be boolean")
        object.__setattr__(self, "exclusions", _string_tuple(self.exclusions, "reconnaissance.exclusions"))


@dataclass(frozen=True)
class FingerprintingConfig:
    algorithms: tuple[str, ...] = ("sha256",)
    chunk_size: int = 1 << 20
    capture_mode: str = "metadata"

    def __post_init__(self) -> None:
        algorithms = _string_tuple(self.algorithms, "fingerprinting.algorithms")
        allowed = {"sha256", "sha384", "sha512", "blake3"}
        unsupported = set(algorithms) - allowed
        if not algorithms or unsupported:
            raise PhaseConfigError(f"fingerprinting.algorithms contains unsupported values: {sorted(unsupported)}")
        object.__setattr__(self, "algorithms", algorithms)
        object.__setattr__(self, "chunk_size", _positive_int(self.chunk_size, "fingerprinting.chunk_size"))
        if self.capture_mode not in {"metadata", "content"}:
            raise PhaseConfigError("fingerprinting.capture_mode must be metadata or content")


@dataclass(frozen=True)
class StructuralDiscoveryConfig:
    inspect_nested: bool = True
    max_members: int = 50_000
    max_nested_depth: int = 5
    max_compression_ratio: float = 100.0
    max_declared_bytes: int = 1 << 30
    max_actual_bytes: int = 1 << 30
    max_compressed_bytes: int = 128 << 20
    max_inspection_seconds: float = 10.0
    max_cpu_seconds: float = 10.0
    max_temp_bytes: int = 128 << 20
    max_inspection_queue: int = 1_024

    def __post_init__(self) -> None:
        if not isinstance(self.inspect_nested, bool):
            raise PhaseConfigError("structural_discovery.inspect_nested must be boolean")
        object.__setattr__(self, "max_members", _positive_int(self.max_members, "structural_discovery.max_members"))
        object.__setattr__(self, "max_nested_depth", _positive_int(self.max_nested_depth, "structural_discovery.max_nested_depth"))
        object.__setattr__(self, "max_compression_ratio", _non_negative_float(self.max_compression_ratio, "structural_discovery.max_compression_ratio"))
        for field_name in (
            "max_declared_bytes",
            "max_actual_bytes",
            "max_compressed_bytes",
            "max_temp_bytes",
            "max_inspection_queue",
        ):
            object.__setattr__(self, field_name, _positive_int(getattr(self, field_name), f"structural_discovery.{field_name}"))
        object.__setattr__(self, "max_inspection_seconds", _non_negative_float(self.max_inspection_seconds, "structural_discovery.max_inspection_seconds"))
        object.__setattr__(self, "max_cpu_seconds", _non_negative_float(self.max_cpu_seconds, "structural_discovery.max_cpu_seconds"))


@dataclass(frozen=True)
class ExtractionConfig:
    allow_overwrite: bool = False
    max_uncompressed_bytes: int = 1 << 30
    max_members: int = 50_000
    max_workspace_bytes: int = 1 << 30

    def __post_init__(self) -> None:
        if not isinstance(self.allow_overwrite, bool):
            raise PhaseConfigError("controlled_extraction.allow_overwrite must be boolean")
        object.__setattr__(self, "max_uncompressed_bytes", _positive_int(self.max_uncompressed_bytes, "controlled_extraction.max_uncompressed_bytes"))
        object.__setattr__(self, "max_members", _positive_int(self.max_members, "controlled_extraction.max_members"))
        object.__setattr__(self, "max_workspace_bytes", _positive_int(self.max_workspace_bytes, "controlled_extraction.max_workspace_bytes"))


@dataclass(frozen=True)
class AnalysisConfig:
    plugin_names: tuple[str, ...] = ()
    max_findings: int = 50
    max_file_bytes: int = 64 << 20
    timeout_seconds: float = 30.0
    plugin_policy_version: str = PLUGIN_POLICY_CONFIG_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "plugin_names", _string_tuple(self.plugin_names, "deep_understanding.plugin_names"))
        object.__setattr__(self, "max_findings", _positive_int(self.max_findings, "deep_understanding.max_findings"))
        object.__setattr__(self, "max_file_bytes", _positive_int(self.max_file_bytes, "deep_understanding.max_file_bytes"))
        object.__setattr__(self, "timeout_seconds", _non_negative_float(self.timeout_seconds, "deep_understanding.timeout_seconds"))
        object.__setattr__(self, "plugin_policy_version", _version(self.plugin_policy_version, "deep_understanding.plugin_policy_version"))


@dataclass(frozen=True)
class ReviewConfig:
    publication_enabled: bool = True
    require_human_review: bool = True
    max_evidence_items: int = 1_000
    max_promotion_candidates: int = 1_000

    def __post_init__(self) -> None:
        for field_name in ("publication_enabled", "require_human_review"):
            if not isinstance(getattr(self, field_name), bool):
                raise PhaseConfigError(f"review_promotion.{field_name} must be boolean")
        object.__setattr__(self, "max_evidence_items", _positive_int(self.max_evidence_items, "review_promotion.max_evidence_items"))
        object.__setattr__(self, "max_promotion_candidates", _positive_int(self.max_promotion_candidates, "review_promotion.max_promotion_candidates"))


_CONFIG_TYPES: dict[str, type] = {
    PipelinePhase.RECONNAISSANCE.value: ReconnaissanceConfig,
    PipelinePhase.FINGERPRINTING.value: FingerprintingConfig,
    PipelinePhase.STRUCTURAL_DISCOVERY.value: StructuralDiscoveryConfig,
    PipelinePhase.CONTROLLED_EXTRACTION.value: ExtractionConfig,
    PipelinePhase.DEEP_UNDERSTANDING.value: AnalysisConfig,
    PipelinePhase.REVIEW_PROMOTION.value: ReviewConfig,
}


@dataclass(frozen=True)
class PhaseConfigSet:
    """Typed settings for every canonical phase slot."""

    reconnaissance: ReconnaissanceConfig = ReconnaissanceConfig()
    fingerprinting: FingerprintingConfig = FingerprintingConfig()
    structural_discovery: StructuralDiscoveryConfig = StructuralDiscoveryConfig()
    controlled_extraction: ExtractionConfig = ExtractionConfig()
    deep_understanding: AnalysisConfig = AnalysisConfig()
    review_promotion: ReviewConfig = ReviewConfig()
    content_retention: ContentRetentionPolicy = ContentRetentionPolicy()
    config_version: str = PHASE_CONFIG_VERSION

    def __post_init__(self) -> None:
        if self.config_version != PHASE_CONFIG_VERSION:
            raise PhaseConfigError(f"unsupported phase config version: {self.config_version}")
        retention = self.content_retention if isinstance(self.content_retention, ContentRetentionPolicy) else ContentRetentionPolicy.from_dict(self.content_retention)
        object.__setattr__(self, "content_retention", retention)

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any] | None) -> "PhaseConfigSet":
        payload = dict(payload or {})
        version = payload.pop("config_version", PHASE_CONFIG_VERSION)
        retention_payload = payload.pop("content_retention", {})
        unknown = set(payload) - set(_CONFIG_TYPES)
        if unknown:
            raise PhaseConfigError(f"unknown phase configuration keys: {sorted(unknown)}")
        values: dict[str, Any] = {
            "config_version": version,
            "content_retention": ContentRetentionPolicy.from_dict(retention_payload),
        }
        for phase in CANONICAL_PHASES:
            key = phase.value
            raw = payload.get(key, {})
            if not isinstance(raw, Mapping):
                raise PhaseConfigError(f"{key} configuration must be an object")
            config_type = _CONFIG_TYPES[key]
            allowed = {field.name for field in fields(config_type)}
            extra = set(raw) - allowed
            if extra:
                raise PhaseConfigError(f"unknown {key} configuration fields: {sorted(extra)}")
            values[key] = config_type(**dict(raw))
        return cls(**values)

    @classmethod
    def default(cls) -> "PhaseConfigSet":
        return cls()

    def for_phase(self, phase: PipelinePhase) -> Any:
        return getattr(self, phase.value)

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"config_version": self.config_version}
        # Keep legacy v1 definitions byte-stable when they rely on the
        # compatibility default.  Non-default retention is explicit and is
        # included in the canonical configuration digest.
        if self.content_retention != ContentRetentionPolicy():
            result["content_retention"] = self.content_retention.to_dict()
        for phase in CANONICAL_PHASES:
            config = asdict(self.for_phase(phase))
            if phase is PipelinePhase.DEEP_UNDERSTANDING and config.get("plugin_policy_version") == PLUGIN_POLICY_CONFIG_VERSION:
                # Preserve the byte-stable v1 representation when callers use
                # the compatibility default.  An explicit policy-version
                # override remains part of the canonical config digest.
                config.pop("plugin_policy_version")
            result[phase.value] = {
                key: list(value) if isinstance(value, tuple) else value
                for key, value in config.items()
            }
        return result

    def validate_platform(self, *, symlink_supported: bool | None = None) -> None:
        """Reject settings that the current host cannot honor."""

        if symlink_supported is None:
            symlink_supported = hasattr(os, "symlink")
        if self.reconnaissance.follow_symlinks and not symlink_supported:
            raise PhaseConfigError("reconnaissance.follow_symlinks requires symlink capability")
