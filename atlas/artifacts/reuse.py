"""Exact-key structural-report reuse with durable use provenance.

Structural reports are immutable evidence.  Reuse therefore never mutates or
copies a report: the policy selects one exact deterministic report and the
StateStore records the current job/attempt use separately.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from atlas.artifacts.models import (
    ArtifactOccurrence,
    ContentIdentity,
    ContentIntegrityStatus,
    StructuralAcceptance,
    StructuralReport,
    STRUCTURAL_REPORT_SCHEMA_VERSION,
    canonical_content_id,
)
from atlas.models.contracts import aware_utc, bounded_text, document_digest, json_safe, sha256_digest


STRUCTURAL_REUSE_SCHEMA_VERSION = "1.0"
_SHA256_HEX = frozenset("0123456789abcdef")

DETERMINISTIC_REUSE_SCHEMA_VERSION = "1.0"
MAX_REUSE_INPUTS = 1024
MAX_REUSE_OUTPUTS = 1024
MAX_REUSE_FINDINGS = 4096
MAX_REUSE_REPORT_IDS = 4096
MAX_REUSE_ENVIRONMENT_INPUTS = 256


class StructuralReuseError(ValueError):
    """A malformed or unsafe structural reuse operation."""


class DeterministicReuseError(ValueError):
    """A malformed or unsafe deterministic result reuse record."""


class DeterministicReuseDecision(str, Enum):
    """Stable outcomes of one exact-key result reuse decision."""

    REUSED = "reused"
    MISS = "miss"
    INELIGIBLE = "ineligible"
    INVALID = "invalid"


class StructuralReuseDecision(str, Enum):
    """Stable, bounded outcomes of an exact-key reuse lookup."""

    REUSED = "reused"
    MISS = "miss"
    INELIGIBLE = "ineligible"


def _digest(value: str, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=128)
    if len(normalized) != 64 or any(character not in _SHA256_HEX for character in normalized):
        raise StructuralReuseError(f"{field_name} must be a lowercase SHA-256 digest")
    return normalized


@dataclass(frozen=True)
class StructuralReuseKey:
    """The complete operation key required before a report can be reused."""

    parent_content_id: str
    inspector_name: str
    inspector_version: str
    operation_version: str
    config_digest: str
    policy_digest: str
    schema_version: str = STRUCTURAL_REPORT_SCHEMA_VERSION
    deterministic: bool = True
    capability_version: str = "1.0"
    schema: str = STRUCTURAL_REUSE_SCHEMA_VERSION

    def __post_init__(self) -> None:
        try:
            object.__setattr__(self, "parent_content_id", canonical_content_id(self.parent_content_id))
        except ValueError as exc:
            raise StructuralReuseError(str(exc)) from exc
        for field_name in (
            "inspector_name",
            "inspector_version",
            "operation_version",
            "schema_version",
            "capability_version",
        ):
            object.__setattr__(self, field_name, bounded_text(getattr(self, field_name), field_name=field_name, maximum=128))
        object.__setattr__(self, "config_digest", _digest(self.config_digest, field_name="config_digest"))
        object.__setattr__(self, "policy_digest", _digest(self.policy_digest, field_name="policy_digest"))
        if not isinstance(self.deterministic, bool):
            raise StructuralReuseError("deterministic must be boolean")
        if self.schema != STRUCTURAL_REUSE_SCHEMA_VERSION:
            raise StructuralReuseError(f"unsupported structural reuse schema {self.schema!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "parent_content_id": self.parent_content_id,
            "inspector_name": self.inspector_name,
            "inspector_version": self.inspector_version,
            "operation_version": self.operation_version,
            "config_digest": self.config_digest,
            "policy_digest": self.policy_digest,
            "schema_version": self.schema_version,
            "deterministic": self.deterministic,
            "capability_version": self.capability_version,
        }

    @property
    def digest(self) -> str:
        """Return the canonical exact operation-key digest."""

        return document_digest(self.to_dict())


@dataclass(frozen=True)
class StructuralReuseRecord:
    """Immutable provenance for one report use by one phase attempt."""

    report_id: str
    key: StructuralReuseKey
    occurrence_id: str
    generation_id: str
    source_root_id: str
    job_id: str
    phase_run_id: str
    attempt_id: str
    used_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    reuse_id: str = ""
    record_digest: str = ""

    def __post_init__(self) -> None:
        for field_name in (
            "report_id",
            "occurrence_id",
            "generation_id",
            "source_root_id",
            "job_id",
            "phase_run_id",
            "attempt_id",
        ):
            object.__setattr__(self, field_name, bounded_text(getattr(self, field_name), field_name=field_name, maximum=256))
        if not isinstance(self.key, StructuralReuseKey):
            raise StructuralReuseError("reuse records require a StructuralReuseKey")
        if not isinstance(self.used_at, datetime) or self.used_at.tzinfo is None or self.used_at.utcoffset() is None:
            raise StructuralReuseError("used_at must be timezone-aware")
        object.__setattr__(self, "used_at", self.used_at.astimezone(UTC))
        expected_id = document_digest(self._identity_dict())
        if self.reuse_id:
            if _digest(self.reuse_id, field_name="reuse_id") != expected_id:
                raise StructuralReuseError("reuse_id does not match reuse provenance")
        else:
            object.__setattr__(self, "reuse_id", expected_id)
        expected_record = document_digest(self._unsigned_dict())
        if self.record_digest:
            if _digest(self.record_digest, field_name="record_digest") != expected_record:
                raise StructuralReuseError("record_digest does not match reuse provenance")
        else:
            object.__setattr__(self, "record_digest", expected_record)

    def _identity_dict(self) -> dict[str, Any]:
        return {
            "schema": STRUCTURAL_REUSE_SCHEMA_VERSION,
            "report_id": self.report_id,
            "reuse_key": self.key.digest,
            "occurrence_id": self.occurrence_id,
            "generation_id": self.generation_id,
            "source_root_id": self.source_root_id,
            "job_id": self.job_id,
            "phase_run_id": self.phase_run_id,
            "attempt_id": self.attempt_id,
        }

    def _unsigned_dict(self) -> dict[str, Any]:
        return {**self._identity_dict(), "used_at": self.used_at.isoformat()}

    def to_dict(self) -> dict[str, Any]:
        return {
            **self._unsigned_dict(),
            "key": self.key.to_dict(),
            "reuse_id": self.reuse_id,
            "record_digest": self.record_digest,
        }

    @classmethod
    def build(
        cls,
        *,
        report: StructuralReport,
        key: StructuralReuseKey,
        occurrence_id: str,
        generation_id: str,
        source_root_id: str,
        job_id: str,
        phase_run_id: str,
        attempt_id: str,
        used_at: datetime | None = None,
    ) -> "StructuralReuseRecord":
        if not isinstance(report, StructuralReport):
            raise StructuralReuseError("reuse provenance requires a durable structural report")
        return cls(
            report_id=report.report_id,
            key=key,
            occurrence_id=occurrence_id,
            generation_id=generation_id,
            source_root_id=source_root_id,
            job_id=job_id,
            phase_run_id=phase_run_id,
            attempt_id=attempt_id,
            used_at=used_at or datetime.now(UTC),
        )

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "StructuralReuseRecord":
        """Restore one retained reuse record without relaxing its digests."""

        if not isinstance(payload, dict):
            raise StructuralReuseError("reuse record must be an object")
        try:
            return cls(
                report_id=payload["report_id"],
                key=StructuralReuseKey(**payload["key"]),
                occurrence_id=payload["occurrence_id"],
                generation_id=payload["generation_id"],
                source_root_id=payload["source_root_id"],
                job_id=payload["job_id"],
                phase_run_id=payload["phase_run_id"],
                attempt_id=payload["attempt_id"],
                used_at=datetime.fromisoformat(payload["used_at"]),
                reuse_id=payload.get("reuse_id", ""),
                record_digest=payload.get("record_digest", ""),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise StructuralReuseError("reuse record is malformed") from exc


@dataclass(frozen=True)
class StructuralReuseResult:
    """Bounded result of one lookup, optionally including retained use proof."""

    decision: StructuralReuseDecision | str
    key: StructuralReuseKey
    report: StructuralReport | None = None
    record: StructuralReuseRecord | None = None
    reason: str = ""

    def __post_init__(self) -> None:
        decision = getattr(self.decision, "value", self.decision)
        if decision not in {item.value for item in StructuralReuseDecision}:
            raise StructuralReuseError("unsupported structural reuse decision")
        object.__setattr__(self, "decision", decision)
        object.__setattr__(self, "reason", bounded_text(self.reason or "unspecified", field_name="reason", maximum=256))
        if decision == StructuralReuseDecision.REUSED.value and self.report is None:
            raise StructuralReuseError("reused results require a report")
        if self.record is not None and self.report is not None and self.record.report_id != self.report.report_id:
            raise StructuralReuseError("reuse record report does not match result report")


@dataclass(frozen=True)
class StructuralReusePolicy:
    """Select only complete deterministic reports under one exact key."""

    inspector_name: str = "atlas.archive_safety"
    inspector_version: str = "1.0"
    operation_version: str = "structural-discovery.v1"
    schema_version: str = STRUCTURAL_REPORT_SCHEMA_VERSION
    deterministic: bool = True
    capability_version: str = "1.0"

    def __post_init__(self) -> None:
        for field_name in (
            "inspector_name",
            "inspector_version",
            "operation_version",
            "schema_version",
            "capability_version",
        ):
            object.__setattr__(self, field_name, bounded_text(getattr(self, field_name), field_name=field_name, maximum=128))
        if not isinstance(self.deterministic, bool):
            raise StructuralReuseError("deterministic must be boolean")

    def key(self, *, parent_content_id: str, config_digest: str, policy_digest: str) -> StructuralReuseKey:
        return StructuralReuseKey(
            parent_content_id=parent_content_id,
            inspector_name=self.inspector_name,
            inspector_version=self.inspector_version,
            operation_version=self.operation_version,
            config_digest=config_digest,
            policy_digest=policy_digest,
            schema_version=self.schema_version,
            deterministic=self.deterministic,
            capability_version=self.capability_version,
        )

    @staticmethod
    def key_for_report(report: StructuralReport) -> StructuralReuseKey:
        return StructuralReuseKey(
            parent_content_id=report.parent_content_id or "",
            inspector_name=report.inspector_name,
            inspector_version=report.inspector_version,
            operation_version=report.operation_version,
            config_digest=report.config_digest or "",
            policy_digest=report.policy_digest or "",
            schema_version=report.schema_version,
            deterministic=report.deterministic,
            capability_version=report.capability_version,
        )

    def accepts(self, report: StructuralReport, key: StructuralReuseKey) -> bool:
        """Return whether a loaded report satisfies the complete reuse policy."""

        if not isinstance(report, StructuralReport) or not report.members_loaded:
            return False
        if (
            not report.cacheable
            or not report.deterministic
            or report.acceptance_decision != StructuralAcceptance.ACCEPTED.value
            or not report.safe
            or not report.complete
            or report.unknown
            or report.partial
        ):
            return False
        try:
            return self.key_for_report(report) == key and report.reuse_key == document_digest(report._reuse_payload())
        except (AttributeError, StructuralReuseError, ValueError):
            return False

    @staticmethod
    async def _validate_current_binding(
        store: Any,
        *,
        parent_content_id: str,
        occurrence_id: str,
        generation_id: str,
        source_root_id: str,
    ) -> tuple[ContentIdentity, ArtifactOccurrence] | None:
        identity = await store.content.get_identity(parent_content_id)
        occurrence = await store.intake.get_occurrence(occurrence_id)
        generation = await store.intake.get_generation(generation_id)
        if identity is None or identity.integrity_status != ContentIntegrityStatus.VERIFIED.value:
            return None
        if occurrence is None or generation is None:
            return None
        if (
            occurrence.generation_id != generation_id
            or occurrence.source_root_id != source_root_id
            or generation.source_root_id != source_root_id
            or generation.state != "accepted"
            or await store.intake.has_superseding_generation(source_root_id, generation_id)
            or occurrence.decision != "included"
            or occurrence.size_bytes != identity.size_bytes
        ):
            return None
        # The attempt-specific link is checked by the reuse repository.  This
        # lookup only proves that the occurrence and identity are current.
        links = await store.content.list_occurrence_links(occurrence_id)
        if not any(item.content_id == parent_content_id and item.capture_status == "verified" for item in links):
            return None
        return identity, occurrence

    async def find_reusable(
        self,
        store: Any,
        *,
        parent_content_id: str,
        occurrence_id: str,
        generation_id: str,
        source_root_id: str,
        config_digest: str,
        policy_digest: str,
        limit: int = 100,
    ) -> StructuralReuseResult:
        key = self.key(parent_content_id=parent_content_id, config_digest=config_digest, policy_digest=policy_digest)
        if not self.deterministic:
            return StructuralReuseResult(StructuralReuseDecision.INELIGIBLE, key, reason="policy_not_deterministic")
        if await self._validate_current_binding(
            store,
            parent_content_id=parent_content_id,
            occurrence_id=occurrence_id,
            generation_id=generation_id,
            source_root_id=source_root_id,
        ) is None:
            return StructuralReuseResult(StructuralReuseDecision.INELIGIBLE, key, reason="current_binding_unverified")
        candidates = await store.structures.find_reusable(
            parent_content_id=parent_content_id,
            inspector_name=key.inspector_name,
            inspector_version=key.inspector_version,
            operation_version=key.operation_version,
            config_digest=key.config_digest,
            policy_digest=key.policy_digest,
            schema_version=key.schema_version,
            deterministic=key.deterministic,
            capability_version=key.capability_version,
            limit=limit,
        )
        for report in candidates:
            if await store.structures.has_superseding(report.report_id):
                continue
            full = report if report.members_loaded else await store.structures.get(report.report_id, include_members=True)
            if full is not None and self.accepts(full, key):
                return StructuralReuseResult(StructuralReuseDecision.REUSED, key, report=full, reason="exact_key_match")
        return StructuralReuseResult(StructuralReuseDecision.MISS, key, reason="no_exact_report")

    async def record_use(
        self,
        store: Any,
        result: StructuralReuseResult,
        *,
        occurrence_id: str,
        generation_id: str,
        source_root_id: str,
        job_id: str,
        phase_run_id: str,
        attempt_id: str,
    ) -> StructuralReuseRecord:
        if result.decision != StructuralReuseDecision.REUSED.value or result.report is None:
            raise StructuralReuseError("cannot record provenance for a non-reused result")
        record = StructuralReuseRecord.build(
            report=result.report,
            key=result.key,
            occurrence_id=occurrence_id,
            generation_id=generation_id,
            source_root_id=source_root_id,
            job_id=job_id,
            phase_run_id=phase_run_id,
            attempt_id=attempt_id,
        )
        existing = await store.reuses.get(record.reuse_id)
        if existing is not None:
            return existing
        try:
            async with store.transaction() as transaction:
                await store.reuses.append(record, transaction=transaction)
        except StructuralReuseError:
            # A concurrent retry may have committed the same immutable use
            # record after the lookup.  Re-read only that exact identity;
            # unrelated integrity failures remain fail-closed.
            existing = await store.reuses.get(record.reuse_id)
            if existing is None:
                raise
            return existing
        return record

    async def resolve_and_record(
        self,
        store: Any,
        *,
        parent_content_id: str,
        occurrence_id: str,
        generation_id: str,
        source_root_id: str,
        config_digest: str,
        policy_digest: str,
        job_id: str,
        phase_run_id: str,
        attempt_id: str,
    ) -> StructuralReuseResult:
        result = await self.find_reusable(
            store,
            parent_content_id=parent_content_id,
            occurrence_id=occurrence_id,
            generation_id=generation_id,
            source_root_id=source_root_id,
            config_digest=config_digest,
            policy_digest=policy_digest,
        )
        if result.decision == StructuralReuseDecision.REUSED.value:
            record = await self.record_use(
                store,
                result,
                occurrence_id=occurrence_id,
                generation_id=generation_id,
                source_root_id=source_root_id,
                job_id=job_id,
                phase_run_id=phase_run_id,
                attempt_id=attempt_id,
            )
            return StructuralReuseResult(result.decision, result.key, report=result.report, record=record, reason=result.reason)
        return result


def _reuse_opaque(value: object, *, field_name: str, maximum: int = 256) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=maximum)
    if any(character.isspace() for character in normalized):
        raise DeterministicReuseError(f"{field_name} must not contain whitespace")
    return normalized


def _reuse_version(value: object, *, field_name: str) -> str:
    normalized = _reuse_opaque(value, field_name=field_name, maximum=64)
    if any(character not in "0123456789." for character in normalized) or normalized.startswith(".") or normalized.endswith("."):
        raise DeterministicReuseError(f"{field_name} must be a bounded numeric version")
    return normalized


def _reuse_digest(value: object, *, field_name: str) -> str:
    try:
        return sha256_digest(value, field_name=field_name)
    except ValueError as exc:
        raise DeterministicReuseError(str(exc)) from exc


@dataclass(frozen=True)
class ReuseInputIdentity:
    """One canonical input identity included in a deterministic operation key."""

    reference_id: str
    identity_kind: str
    identity_digest: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "reference_id", _reuse_opaque(self.reference_id, field_name="reference_id"))
        object.__setattr__(self, "identity_kind", _reuse_opaque(self.identity_kind, field_name="identity_kind", maximum=128))
        object.__setattr__(self, "identity_digest", _reuse_digest(self.identity_digest, field_name="identity_digest"))

    def to_dict(self) -> dict[str, str]:
        return {
            "reference_id": self.reference_id,
            "identity_kind": self.identity_kind,
            "identity_digest": self.identity_digest,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ReuseInputIdentity":
        if not isinstance(payload, Mapping):
            raise DeterministicReuseError("reuse input identity must be an object")
        return cls(
            reference_id=payload["reference_id"],
            identity_kind=payload["identity_kind"],
            identity_digest=payload["identity_digest"],
        )


@dataclass(frozen=True)
class ReuseEnvironmentInput:
    """A declared environment value whose digest can affect operation output."""

    name: str
    value_digest: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _reuse_opaque(self.name, field_name="environment_name", maximum=128))
        object.__setattr__(self, "value_digest", _reuse_digest(self.value_digest, field_name="environment_value_digest"))

    def to_dict(self) -> dict[str, str]:
        return {"name": self.name, "value_digest": self.value_digest}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ReuseEnvironmentInput":
        if not isinstance(payload, Mapping):
            raise DeterministicReuseError("reuse environment input must be an object")
        return cls(name=payload["name"], value_digest=payload["value_digest"])


@dataclass(frozen=True)
class DeterministicReuseKey:
    """Complete canonical identity for one cacheable deterministic operation.

    Every value that can change the operation output is represented in the
    canonical payload.  Optional plugin/tool/model identities are all-or-
    nothing: an implementation cannot claim a version while omitting its
    package/code digest.
    """

    operation_id: str
    operation_version: str
    input_identities: tuple[ReuseInputIdentity, ...]
    config_digest: str
    policy_digest: str
    registry_digest: str
    schema_digest: str
    plugin_id: str | None = None
    plugin_version: str | None = None
    plugin_digest: str | None = None
    tool_id: str | None = None
    tool_version: str | None = None
    tool_digest: str | None = None
    model_id: str | None = None
    model_version: str | None = None
    model_digest: str | None = None
    prompt_digest: str | None = None
    environment_inputs: tuple[ReuseEnvironmentInput, ...] = ()
    deterministic: bool = True
    reproducibility_contract_digest: str | None = None
    schema_version: str = DETERMINISTIC_REUSE_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "operation_id", _reuse_opaque(self.operation_id, field_name="operation_id", maximum=128))
        object.__setattr__(self, "operation_version", _reuse_version(self.operation_version, field_name="operation_version"))
        if isinstance(self.input_identities, (str, bytes)) or not isinstance(self.input_identities, (tuple, list)):
            raise DeterministicReuseError("input_identities must be a tuple or list")
        if len(self.input_identities) > MAX_REUSE_INPUTS:
            raise DeterministicReuseError("input_identities exceeds its bound")
        if any(not isinstance(item, ReuseInputIdentity) for item in self.input_identities):
            raise TypeError("input_identities must contain ReuseInputIdentity records")
        normalized_inputs = tuple(sorted(self.input_identities, key=lambda item: (item.reference_id, item.identity_kind, item.identity_digest)))
        if len({item.reference_id for item in normalized_inputs}) != len(normalized_inputs):
            raise DeterministicReuseError("input_identities must not duplicate reference IDs")
        object.__setattr__(self, "input_identities", normalized_inputs)
        for field_name in ("config_digest", "policy_digest", "registry_digest", "schema_digest"):
            object.__setattr__(self, field_name, _reuse_digest(getattr(self, field_name), field_name=field_name))
        for prefix in ("plugin", "tool", "model"):
            identifier = getattr(self, f"{prefix}_id")
            version = getattr(self, f"{prefix}_version")
            digest = getattr(self, f"{prefix}_digest")
            if identifier is None:
                if version is not None or digest is not None:
                    raise DeterministicReuseError(f"{prefix}_version and {prefix}_digest require {prefix}_id")
                continue
            object.__setattr__(self, f"{prefix}_id", _reuse_opaque(identifier, field_name=f"{prefix}_id", maximum=128))
            if version is None or digest is None:
                raise DeterministicReuseError(f"{prefix} identity requires version and package digest")
            object.__setattr__(self, f"{prefix}_version", _reuse_version(version, field_name=f"{prefix}_version"))
            object.__setattr__(self, f"{prefix}_digest", _reuse_digest(digest, field_name=f"{prefix}_digest"))
        for field_name in ("prompt_digest", "reproducibility_contract_digest"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _reuse_digest(value, field_name=field_name))
        if self.model_id is None and (self.prompt_digest is not None or self.reproducibility_contract_digest is not None):
            raise DeterministicReuseError("prompt and reproducibility contract digests require model_id")
        if not isinstance(self.deterministic, bool):
            raise DeterministicReuseError("deterministic must be boolean")
        if isinstance(self.environment_inputs, (str, bytes)) or not isinstance(self.environment_inputs, (tuple, list)):
            raise DeterministicReuseError("environment_inputs must be a tuple or list")
        if len(self.environment_inputs) > MAX_REUSE_ENVIRONMENT_INPUTS:
            raise DeterministicReuseError("environment_inputs exceeds its bound")
        if any(not isinstance(item, ReuseEnvironmentInput) for item in self.environment_inputs):
            raise TypeError("environment_inputs must contain ReuseEnvironmentInput records")
        normalized_environment = tuple(sorted(self.environment_inputs, key=lambda item: item.name))
        if len({item.name for item in normalized_environment}) != len(normalized_environment):
            raise DeterministicReuseError("environment_inputs must not duplicate names")
        object.__setattr__(self, "environment_inputs", normalized_environment)
        if self.schema_version != DETERMINISTIC_REUSE_SCHEMA_VERSION:
            raise DeterministicReuseError(f"unsupported deterministic reuse schema {self.schema_version!r}")

    @property
    def cacheable(self) -> bool:
        """Whether this key carries the minimum proof for cache eligibility."""

        return self.deterministic and (self.model_id is None or self.reproducibility_contract_digest is not None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "operation_id": self.operation_id,
            "operation_version": self.operation_version,
            "input_identities": [item.to_dict() for item in self.input_identities],
            "plugin_id": self.plugin_id,
            "plugin_version": self.plugin_version,
            "plugin_digest": self.plugin_digest,
            "tool_id": self.tool_id,
            "tool_version": self.tool_version,
            "tool_digest": self.tool_digest,
            "model_id": self.model_id,
            "model_version": self.model_version,
            "model_digest": self.model_digest,
            "prompt_digest": self.prompt_digest,
            "config_digest": self.config_digest,
            "policy_digest": self.policy_digest,
            "registry_digest": self.registry_digest,
            "schema_digest": self.schema_digest,
            "environment_inputs": [item.to_dict() for item in self.environment_inputs],
            "deterministic": self.deterministic,
            "reproducibility_contract_digest": self.reproducibility_contract_digest,
        }

    @property
    def digest(self) -> str:
        return document_digest(self.to_dict())

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "DeterministicReuseKey":
        if not isinstance(payload, Mapping):
            raise DeterministicReuseError("deterministic reuse key must be an object")
        return cls(
            operation_id=payload["operation_id"],
            operation_version=payload["operation_version"],
            input_identities=tuple(ReuseInputIdentity.from_dict(item) for item in payload.get("input_identities", ())),
            config_digest=payload["config_digest"],
            policy_digest=payload["policy_digest"],
            registry_digest=payload["registry_digest"],
            schema_digest=payload["schema_digest"],
            plugin_id=payload.get("plugin_id"),
            plugin_version=payload.get("plugin_version"),
            plugin_digest=payload.get("plugin_digest"),
            tool_id=payload.get("tool_id"),
            tool_version=payload.get("tool_version"),
            tool_digest=payload.get("tool_digest"),
            model_id=payload.get("model_id"),
            model_version=payload.get("model_version"),
            model_digest=payload.get("model_digest"),
            prompt_digest=payload.get("prompt_digest"),
            environment_inputs=tuple(ReuseEnvironmentInput.from_dict(item) for item in payload.get("environment_inputs", ())),
            deterministic=payload.get("deterministic", True),
            reproducibility_contract_digest=payload.get("reproducibility_contract_digest"),
            schema_version=payload.get("schema_version", DETERMINISTIC_REUSE_SCHEMA_VERSION),
        )


@dataclass(frozen=True)
class DeterministicResultOutput:
    """One verified output reference retained with a reusable result."""

    reference_id: str
    identity_digest: str
    size_bytes: int = 0
    content_type: str = "application/octet-stream"
    logical_name: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "reference_id", _reuse_opaque(self.reference_id, field_name="output_reference_id"))
        object.__setattr__(self, "identity_digest", _reuse_digest(self.identity_digest, field_name="output_identity_digest"))
        if isinstance(self.size_bytes, bool) or not isinstance(self.size_bytes, int) or self.size_bytes < 0:
            raise DeterministicReuseError("output size_bytes must be a non-negative integer")
        object.__setattr__(self, "content_type", bounded_text(self.content_type, field_name="output_content_type", maximum=256))
        if self.logical_name is not None:
            object.__setattr__(self, "logical_name", bounded_text(self.logical_name, field_name="output_logical_name", maximum=4096))

    def to_dict(self) -> dict[str, Any]:
        return {
            "reference_id": self.reference_id,
            "identity_digest": self.identity_digest,
            "size_bytes": self.size_bytes,
            "content_type": self.content_type,
            "logical_name": self.logical_name,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "DeterministicResultOutput":
        if not isinstance(payload, Mapping):
            raise DeterministicReuseError("result output must be an object")
        return cls(
            reference_id=payload["reference_id"],
            identity_digest=payload["identity_digest"],
            size_bytes=payload.get("size_bytes", 0),
            content_type=payload.get("content_type", "application/octet-stream"),
            logical_name=payload.get("logical_name"),
        )


@dataclass(frozen=True)
class DeterministicResultRecord:
    """A verified, immutable source result indexed by an exact operation key."""

    key: DeterministicReuseKey
    result_digest: str
    output_refs: tuple[DeterministicResultOutput, ...]
    findings: tuple[Mapping[str, Any], ...] = ()
    report_ids: tuple[str, ...] = ()
    source_work_id: str = ""
    source_attempt_id: str = ""
    integrity_status: str = "verified"
    invalidation_reason: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = DETERMINISTIC_REUSE_SCHEMA_VERSION
    result_id: str = ""
    record_digest: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.key, DeterministicReuseKey):
            raise DeterministicReuseError("result record requires a deterministic reuse key")
        object.__setattr__(self, "result_digest", _reuse_digest(self.result_digest, field_name="result_digest"))
        if isinstance(self.output_refs, (str, bytes)) or not isinstance(self.output_refs, (tuple, list)):
            raise DeterministicReuseError("output_refs must be a tuple or list")
        if len(self.output_refs) > MAX_REUSE_OUTPUTS or any(not isinstance(item, DeterministicResultOutput) for item in self.output_refs):
            raise DeterministicReuseError("output_refs exceeds its bound or contains an invalid record")
        normalized_outputs = tuple(sorted(self.output_refs, key=lambda item: item.reference_id))
        if len({item.reference_id for item in normalized_outputs}) != len(normalized_outputs):
            raise DeterministicReuseError("output_refs must not contain duplicate references")
        object.__setattr__(self, "output_refs", normalized_outputs)
        if isinstance(self.findings, (str, bytes)) or not isinstance(self.findings, (tuple, list)):
            raise DeterministicReuseError("findings must be a tuple or list")
        if len(self.findings) > MAX_REUSE_FINDINGS:
            raise DeterministicReuseError("findings exceeds its bound")
        normalized_findings: list[Mapping[str, Any]] = []
        for finding in self.findings:
            if not isinstance(finding, Mapping):
                raise DeterministicReuseError("findings must contain JSON objects")
            normalized = json_safe(dict(finding), path="finding")
            if not isinstance(normalized, dict):  # pragma: no cover - guarded above
                raise DeterministicReuseError("finding must be an object")
            normalized_findings.append(normalized)
        object.__setattr__(self, "findings", tuple(normalized_findings))
        if isinstance(self.report_ids, (str, bytes)) or not isinstance(self.report_ids, (tuple, list)):
            raise DeterministicReuseError("report_ids must be a tuple or list")
        if len(self.report_ids) > MAX_REUSE_REPORT_IDS:
            raise DeterministicReuseError("report_ids exceeds its bound")
        normalized_reports = tuple(sorted(_reuse_opaque(item, field_name="report_id") for item in self.report_ids))
        if len(set(normalized_reports)) != len(normalized_reports):
            raise DeterministicReuseError("report_ids must not contain duplicates")
        object.__setattr__(self, "report_ids", normalized_reports)
        for field_name in ("source_work_id", "source_attempt_id"):
            object.__setattr__(self, field_name, _reuse_opaque(getattr(self, field_name), field_name=field_name))
        if self.integrity_status not in {"verified", "invalidated", "incident"}:
            raise DeterministicReuseError("unsupported result integrity status")
        object.__setattr__(self, "integrity_status", str(self.integrity_status))
        if self.invalidation_reason is not None:
            object.__setattr__(self, "invalidation_reason", bounded_text(self.invalidation_reason, field_name="invalidation_reason", maximum=512))
        if self.integrity_status == "verified" and self.invalidation_reason is not None:
            raise DeterministicReuseError("verified results cannot carry an invalidation reason")
        if self.integrity_status != "verified" and self.invalidation_reason is None:
            raise DeterministicReuseError("invalidated or incident results require an invalidation reason")
        object.__setattr__(self, "created_at", aware_utc(self.created_at, field_name="created_at"))
        object.__setattr__(self, "updated_at", aware_utc(self.updated_at, field_name="updated_at"))
        if self.updated_at < self.created_at:
            raise DeterministicReuseError("updated_at cannot precede created_at")
        if self.schema_version != DETERMINISTIC_REUSE_SCHEMA_VERSION:
            raise DeterministicReuseError(f"unsupported deterministic result schema {self.schema_version!r}")
        expected_id = document_digest({"schema_version": self.schema_version, "reuse_key": self.key.digest, "result_digest": self.result_digest})
        if self.result_id:
            if _reuse_digest(self.result_id, field_name="result_id") != expected_id:
                raise DeterministicReuseError("result_id does not match the result identity")
        else:
            object.__setattr__(self, "result_id", expected_id)
        expected_record = document_digest(self._unsigned_dict())
        if self.record_digest:
            if _reuse_digest(self.record_digest, field_name="record_digest") != expected_record:
                raise DeterministicReuseError("record_digest does not match result evidence")
        else:
            object.__setattr__(self, "record_digest", expected_record)

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "result_id": self.result_id,
            "reuse_key": self.key.digest,
            "key": self.key.to_dict(),
            "result_digest": self.result_digest,
            "output_refs": [item.to_dict() for item in self.output_refs],
            "findings": [dict(item) for item in self.findings],
            "report_ids": list(self.report_ids),
            "source_work_id": self.source_work_id,
            "source_attempt_id": self.source_attempt_id,
            "integrity_status": self.integrity_status,
            "invalidation_reason": self.invalidation_reason,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "DeterministicResultRecord":
        if not isinstance(payload, Mapping):
            raise DeterministicReuseError("deterministic result record must be an object")
        try:
            return cls(
                key=DeterministicReuseKey.from_dict(payload["key"]),
                result_digest=payload["result_digest"],
                output_refs=tuple(DeterministicResultOutput.from_dict(item) for item in payload.get("output_refs", ())),
                findings=tuple(payload.get("findings", ())),
                report_ids=tuple(payload.get("report_ids", ())),
                source_work_id=payload["source_work_id"],
                source_attempt_id=payload["source_attempt_id"],
                integrity_status=payload.get("integrity_status", "verified"),
                invalidation_reason=payload.get("invalidation_reason"),
                created_at=datetime.fromisoformat(payload["created_at"]),
                updated_at=datetime.fromisoformat(payload["updated_at"]),
                schema_version=payload.get("schema_version", DETERMINISTIC_REUSE_SCHEMA_VERSION),
                result_id=payload.get("result_id", ""),
                record_digest=payload.get("record_digest", ""),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise DeterministicReuseError("deterministic result record is malformed") from exc


@dataclass(frozen=True)
class DeterministicReuseUse:
    """Durable attribution of a reuse decision to the current attempt."""

    key: DeterministicReuseKey
    job_id: str
    phase_run_id: str
    attempt_id: str
    work_id: str
    decision: DeterministicReuseDecision | str
    reason: str
    result_id: str | None = None
    recorded_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    reuse_id: str = ""
    evidence_digest: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.key, DeterministicReuseKey):
            raise DeterministicReuseError("reuse use requires a deterministic reuse key")
        for field_name in ("job_id", "phase_run_id", "attempt_id", "work_id"):
            object.__setattr__(self, field_name, _reuse_opaque(getattr(self, field_name), field_name=field_name))
        decision = getattr(self.decision, "value", self.decision)
        if decision not in {item.value for item in DeterministicReuseDecision}:
            raise DeterministicReuseError("unsupported deterministic reuse decision")
        object.__setattr__(self, "decision", str(decision))
        object.__setattr__(self, "reason", bounded_text(self.reason, field_name="reuse_reason", maximum=512))
        if self.result_id is not None:
            object.__setattr__(self, "result_id", _reuse_digest(self.result_id, field_name="result_id"))
        object.__setattr__(self, "recorded_at", aware_utc(self.recorded_at, field_name="recorded_at"))
        identity = {
            "schema_version": DETERMINISTIC_REUSE_SCHEMA_VERSION,
            "reuse_key": self.key.digest,
            "result_id": self.result_id,
            "job_id": self.job_id,
            "phase_run_id": self.phase_run_id,
            "attempt_id": self.attempt_id,
            "work_id": self.work_id,
            "decision": self.decision,
        }
        expected_id = document_digest(identity)
        if self.reuse_id:
            if _reuse_digest(self.reuse_id, field_name="reuse_id") != expected_id:
                raise DeterministicReuseError("reuse_id does not match current-attempt identity")
        else:
            object.__setattr__(self, "reuse_id", expected_id)
        expected_evidence = document_digest({**identity, "reason": self.reason, "recorded_at": self.recorded_at.isoformat()})
        if self.evidence_digest:
            if _reuse_digest(self.evidence_digest, field_name="evidence_digest") != expected_evidence:
                raise DeterministicReuseError("evidence_digest does not match reuse decision")
        else:
            object.__setattr__(self, "evidence_digest", expected_evidence)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": DETERMINISTIC_REUSE_SCHEMA_VERSION,
            "reuse_id": self.reuse_id,
            "key": self.key.to_dict(),
            "result_id": self.result_id,
            "job_id": self.job_id,
            "phase_run_id": self.phase_run_id,
            "attempt_id": self.attempt_id,
            "work_id": self.work_id,
            "decision": self.decision,
            "reason": self.reason,
            "recorded_at": self.recorded_at.isoformat(),
            "evidence_digest": self.evidence_digest,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "DeterministicReuseUse":
        if not isinstance(payload, Mapping):
            raise DeterministicReuseError("deterministic reuse use must be an object")
        return cls(
            key=DeterministicReuseKey.from_dict(payload["key"]),
            result_id=payload.get("result_id"),
            job_id=payload["job_id"],
            phase_run_id=payload["phase_run_id"],
            attempt_id=payload["attempt_id"],
            work_id=payload["work_id"],
            decision=payload["decision"],
            reason=payload["reason"],
            recorded_at=datetime.fromisoformat(payload["recorded_at"]),
            reuse_id=payload.get("reuse_id", ""),
            evidence_digest=payload.get("evidence_digest", ""),
        )


@dataclass(frozen=True)
class DeterministicReuseResult:
    """Bounded outcome of one exact-key lookup and optional attribution."""

    decision: DeterministicReuseDecision | str
    key: DeterministicReuseKey
    record: DeterministicResultRecord | None = None
    use: DeterministicReuseUse | None = None
    reason: str = ""

    def __post_init__(self) -> None:
        decision = getattr(self.decision, "value", self.decision)
        if decision not in {item.value for item in DeterministicReuseDecision}:
            raise DeterministicReuseError("unsupported deterministic reuse decision")
        object.__setattr__(self, "decision", str(decision))
        object.__setattr__(self, "reason", bounded_text(self.reason or "unspecified", field_name="reuse_reason", maximum=512))
        if decision == DeterministicReuseDecision.REUSED.value and self.record is None:
            raise DeterministicReuseError("reused result requires a retained result record")
        if self.use is not None and self.use.key != self.key:
            raise DeterministicReuseError("reuse decision key does not match lookup key")

    @property
    def reused(self) -> bool:
        return self.decision == DeterministicReuseDecision.REUSED.value


class DeterministicResultIndex:
    """StateStore-backed exact-key index; it owns no lifecycle transitions."""

    def __init__(self, store: Any) -> None:
        self._store = store

    async def get(self, result_id: str) -> DeterministicResultRecord | None:
        return await self._store.deterministic_results.get(result_id)

    async def find(self, key: DeterministicReuseKey, *, limit: int = 100) -> list[DeterministicResultRecord]:
        if not isinstance(key, DeterministicReuseKey):
            raise TypeError("key must be a DeterministicReuseKey")
        return await self._store.deterministic_results.find_by_key(key.digest, limit=limit)

    async def append(self, record: DeterministicResultRecord, *, transaction: Any) -> DeterministicResultRecord:
        return await self._store.deterministic_results.append(record, transaction=transaction)

    async def record_decision(self, use: DeterministicReuseUse, *, transaction: Any) -> DeterministicReuseUse:
        return await self._store.deterministic_results.record_decision(use, transaction=transaction)

    async def invalidate(self, result_id: str, *, reason: str, incident: bool = False, transaction: Any) -> DeterministicResultRecord | None:
        return await self._store.deterministic_results.invalidate(result_id, reason=reason, incident=incident, transaction=transaction)


__all__ = [
    "DETERMINISTIC_REUSE_SCHEMA_VERSION",
    "MAX_REUSE_ENVIRONMENT_INPUTS",
    "MAX_REUSE_FINDINGS",
    "MAX_REUSE_INPUTS",
    "MAX_REUSE_OUTPUTS",
    "MAX_REUSE_REPORT_IDS",
    "STRUCTURAL_REUSE_SCHEMA_VERSION",
    "DeterministicReuseDecision",
    "DeterministicReuseError",
    "DeterministicReuseKey",
    "DeterministicReuseResult",
    "DeterministicResultIndex",
    "DeterministicResultOutput",
    "DeterministicResultRecord",
    "DeterministicReuseUse",
    "ReuseEnvironmentInput",
    "ReuseInputIdentity",
    "StructuralReuseDecision",
    "StructuralReuseError",
    "StructuralReuseKey",
    "StructuralReusePolicy",
    "StructuralReuseRecord",
    "StructuralReuseResult",
]
