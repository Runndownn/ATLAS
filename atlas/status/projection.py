"""Deterministic job-level progress projection and StateStore adapter."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from atlas.artifacts import BlobIntegrity, BlobRecord, BlobStatus, ContentIdentity, RetentionMode
from atlas.artifacts.store import ReplayabilityReason, ReplayabilityStatus
from atlas.compat.catalog import CompatibilityReport
from atlas.core.context import CancellationToken, ProgressService
from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    document_digest,
    finite_number,
    nonnegative_integer,
    sha256_digest,
    verify_record_digest,
)
from atlas.models.progress import ProgressSnapshot, ProgressUpdate
from atlas.models.states import CANONICAL_PHASES
from atlas.persistence.base import StateStore
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.recovery.models import RecoveryDecision, RecoveryDisposition
from atlas.status.models import (
    JobStatusV1,
    PhaseStatusV1,
    StatusAvailability,
    StatusSection,
)
from atlas.resources import BudgetDecision, BudgetReconciliation, BudgetScope, BudgetScopeStatus

JOB_PROJECTION_SCHEMA_VERSION = "1.0"
CONTENT_STATUS_PROJECTION_SCHEMA_VERSION = "1.0"
RESOURCE_BUDGET_PROJECTION_SCHEMA_VERSION = "1.0"
RECOVERY_STATUS_PROJECTION_SCHEMA_VERSION = "1.0"
COMPATIBILITY_STATUS_PROJECTION_SCHEMA_VERSION = "1.0"
_CANONICAL_ORDER = {phase.value: index for index, phase in enumerate(CANONICAL_PHASES)}


@dataclass(frozen=True)
class PhaseProgressInput:
    """Read-only input used to derive one phase's job-level contribution."""

    phase_run_id: str
    phase: str
    state: str
    percent: float = 0.0
    weight: float = 1.0
    retry_generation: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "phase_run_id", bounded_text(self.phase_run_id, field_name="phase_run_id"))
        object.__setattr__(self, "phase", bounded_text(self.phase, field_name="phase"))
        object.__setattr__(self, "state", bounded_text(self.state, field_name="state"))
        object.__setattr__(self, "percent", finite_number(self.percent, field_name="percent", minimum=0.0))
        if self.percent > 100.0:
            raise ValueError("phase percent must not exceed 100")
        object.__setattr__(self, "weight", finite_number(self.weight, field_name="weight", minimum=0.0))
        if self.weight == 0.0:
            raise ValueError("phase weight must be positive")
        object.__setattr__(self, "retry_generation", nonnegative_integer(self.retry_generation, field_name="retry_generation"))


@dataclass(frozen=True)
class JobProgressProjection:
    """Digestible deterministic projection returned to status readers."""

    job_id: str
    percent: float
    retry_generation: int
    phase_count: int
    projected_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = JOB_PROJECTION_SCHEMA_VERSION
    projection_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "job_id", bounded_text(self.job_id, field_name="job_id"))
        object.__setattr__(self, "percent", finite_number(self.percent, field_name="percent", minimum=0.0))
        if self.percent > 100.0:
            raise ValueError("job percent must not exceed 100")
        object.__setattr__(self, "retry_generation", nonnegative_integer(self.retry_generation, field_name="retry_generation"))
        object.__setattr__(self, "phase_count", nonnegative_integer(self.phase_count, field_name="phase_count"))
        object.__setattr__(self, "projected_at", aware_utc(self.projected_at, field_name="projected_at"))
        if self.schema_version != JOB_PROJECTION_SCHEMA_VERSION:
            raise ValueError(f"unsupported job projection schema version {self.schema_version!r}")
        object.__setattr__(self, "projection_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "percent": self.percent,
            "retry_generation": self.retry_generation,
            "phase_count": self.phase_count,
            "projected_at": self.projected_at.isoformat(),
            "schema_version": self.schema_version,
        }

    def to_dict(self) -> dict[str, Any]:
        result = self._unsigned_dict()
        result["projection_digest"] = self.projection_digest
        return result


@dataclass(frozen=True)
class RecoveryStatusProjection:
    """Operator-facing projection of the latest startup decisions."""

    startup_generation: str
    scanned_jobs: int
    scanned_phase_runs: int
    scanned_attempts: int
    nonterminal_attempts: int
    newly_persisted_decisions: int
    decisions: tuple[RecoveryDecision, ...] = ()
    projected_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = RECOVERY_STATUS_PROJECTION_SCHEMA_VERSION
    projection_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "startup_generation", bounded_text(self.startup_generation, field_name="startup_generation", maximum=128))
        for field_name in (
            "scanned_jobs",
            "scanned_phase_runs",
            "scanned_attempts",
            "nonterminal_attempts",
            "newly_persisted_decisions",
        ):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field_name} must be a non-negative integer")
        if not isinstance(self.decisions, (tuple, list)) or len(self.decisions) > 100_000:
            raise ValueError("decisions must be a bounded sequence")
        if any(not isinstance(item, RecoveryDecision) for item in self.decisions):
            raise TypeError("decisions must contain RecoveryDecision records")
        object.__setattr__(self, "decisions", tuple(self.decisions))
        object.__setattr__(self, "projected_at", aware_utc(self.projected_at, field_name="projected_at"))
        if self.schema_version != RECOVERY_STATUS_PROJECTION_SCHEMA_VERSION:
            raise ValueError(f"unsupported recovery status schema version {self.schema_version!r}")
        object.__setattr__(self, "projection_digest", document_digest(self._unsigned_dict()))

    @property
    def disposition_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for decision in self.decisions:
            counts[decision.disposition] = counts.get(decision.disposition, 0) + 1
        return dict(sorted(counts.items()))

    @property
    def operator_actions(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                item.next_action
                for item in self.decisions
                if item.disposition
                in {
                    RecoveryDisposition.BLOCKED.value,
                    RecoveryDisposition.RECONCILIATION_REQUIRED.value,
                }
            )
        )

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "startup_generation": self.startup_generation,
            "scanned_jobs": self.scanned_jobs,
            "scanned_phase_runs": self.scanned_phase_runs,
            "scanned_attempts": self.scanned_attempts,
            "nonterminal_attempts": self.nonterminal_attempts,
            "newly_persisted_decisions": self.newly_persisted_decisions,
            "decisions": [item.decision_digest for item in self.decisions],
            "projected_at": self.projected_at.isoformat(),
            "schema_version": self.schema_version,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            **self._unsigned_dict(),
            "disposition_counts": self.disposition_counts,
            "operator_actions": list(self.operator_actions),
            "decisions": [item.to_dict() for item in self.decisions],
            "projection_digest": self.projection_digest,
        }


@dataclass(frozen=True)
class CompatibilityStatusProjection:
    """Compact read-only status for a pre-upgrade compatibility report.

    This is intentionally separate from ``JobStatusV1``. Compatibility
    assessment is an operator/report concern; adding it to the established
    job wire contract would make old readers guess at a new authority section.
    """

    catalog_digest: str
    report_digest: str
    state: str
    evaluated_count: int
    affected_count: int
    unsupported_count: int
    deprecated_count: int
    translator_count: int
    affected_contracts: tuple[str, ...] = ()
    operator_actions: tuple[str, ...] = ()
    deprecation_event_count: int = 0
    projected_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = COMPATIBILITY_STATUS_PROJECTION_SCHEMA_VERSION
    projection_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "catalog_digest", sha256_digest(self.catalog_digest, field_name="catalog_digest"))
        object.__setattr__(self, "report_digest", sha256_digest(self.report_digest, field_name="report_digest"))
        allowed_states = {item.value for item in StatusAvailability}
        if self.state not in allowed_states:
            raise ValueError(f"unsupported compatibility status state {self.state!r}")
        for field_name in (
            "evaluated_count",
            "affected_count",
            "unsupported_count",
            "deprecated_count",
            "translator_count",
            "deprecation_event_count",
        ):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field_name} must be a non-negative integer")
        if self.affected_count > self.evaluated_count or self.unsupported_count > self.evaluated_count:
            raise ValueError("compatibility counts cannot exceed evaluated_count")
        if self.deprecated_count > self.evaluated_count or self.translator_count > self.evaluated_count:
            raise ValueError("compatibility counts cannot exceed evaluated_count")
        object.__setattr__(self, "affected_contracts", self._bounded_strings(self.affected_contracts, "affected_contracts", 4096))
        object.__setattr__(self, "operator_actions", self._bounded_strings(self.operator_actions, "operator_actions", 128))
        object.__setattr__(self, "projected_at", aware_utc(self.projected_at, field_name="projected_at"))
        if self.schema_version != COMPATIBILITY_STATUS_PROJECTION_SCHEMA_VERSION:
            raise ValueError(f"unsupported compatibility status projection schema {self.schema_version!r}")
        object.__setattr__(self, "projection_digest", document_digest(self._unsigned_dict()))

    @staticmethod
    def _bounded_strings(values: tuple[str, ...] | list[str], field_name: str, maximum: int) -> tuple[str, ...]:
        if not isinstance(values, (tuple, list)) or len(values) > maximum:
            raise ValueError(f"{field_name} must be a bounded sequence")
        return tuple(sorted({bounded_text(value, field_name=field_name, maximum=512) for value in values}))

    @classmethod
    def from_report(
        cls,
        report: CompatibilityReport,
        *,
        deprecation_event_count: int = 0,
        projected_at: datetime | None = None,
    ) -> "CompatibilityStatusProjection":
        if not isinstance(report, CompatibilityReport):
            raise TypeError("report must be a CompatibilityReport")
        if isinstance(deprecation_event_count, bool) or not isinstance(deprecation_event_count, int) or deprecation_event_count < 0:
            raise ValueError("deprecation_event_count must be a non-negative integer")
        affected = tuple(
            item.contract_id
            for item in report.decisions
            if not item.allowed or item.deprecated or item.translator_required
        )
        actions = tuple(
            dict.fromkeys(
                item.action
                for item in report.decisions
                if not item.allowed or item.deprecated or item.translator_required
            )
        )
        if not report.decisions:
            state = StatusAvailability.EMPTY.value
        elif report.unsupported_count:
            state = StatusAvailability.PARTIAL.value
        elif report.deprecated_count or report.translator_count:
            state = StatusAvailability.LEGACY.value
        else:
            state = StatusAvailability.COMPLETE.value
        return cls(
            catalog_digest=report.catalog_digest,
            report_digest=report.report_digest,
            state=state,
            evaluated_count=len(report.decisions),
            affected_count=report.affected_count,
            unsupported_count=report.unsupported_count,
            deprecated_count=report.deprecated_count,
            translator_count=report.translator_count,
            affected_contracts=affected,
            operator_actions=actions,
            deprecation_event_count=deprecation_event_count,
            projected_at=projected_at or datetime.now(UTC),
        )

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "catalog_digest": self.catalog_digest,
            "report_digest": self.report_digest,
            "state": self.state,
            "evaluated_count": self.evaluated_count,
            "affected_count": self.affected_count,
            "unsupported_count": self.unsupported_count,
            "deprecated_count": self.deprecated_count,
            "translator_count": self.translator_count,
            "affected_contracts": list(self.affected_contracts),
            "operator_actions": list(self.operator_actions),
            "deprecation_event_count": self.deprecation_event_count,
            "projected_at": self.projected_at.isoformat(),
            "schema_version": self.schema_version,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "projection_digest": self.projection_digest}

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "CompatibilityStatusProjection":
        if not isinstance(payload, dict):
            raise ValueError("compatibility status projection must be an object")
        verify_record_digest(payload, field_name="projection_digest")
        allowed = {
            "catalog_digest", "report_digest", "state", "evaluated_count", "affected_count", "unsupported_count",
            "deprecated_count", "translator_count", "affected_contracts", "operator_actions",
            "deprecation_event_count", "projected_at", "schema_version", "projection_digest",
        }
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"unknown compatibility status projection fields: {unknown}")
        return cls(
            catalog_digest=payload["catalog_digest"],
            report_digest=payload["report_digest"],
            state=payload["state"],
            evaluated_count=payload["evaluated_count"],
            affected_count=payload["affected_count"],
            unsupported_count=payload["unsupported_count"],
            deprecated_count=payload["deprecated_count"],
            translator_count=payload["translator_count"],
            affected_contracts=tuple(payload["affected_contracts"]),
            operator_actions=tuple(payload["operator_actions"]),
            deprecation_event_count=payload["deprecation_event_count"],
            projected_at=datetime.fromisoformat(payload["projected_at"]),
            schema_version=payload["schema_version"],
        )


def project_compatibility_status(
    report: CompatibilityReport,
    *,
    deprecation_event_count: int = 0,
    projected_at: datetime | None = None,
) -> CompatibilityStatusProjection:
    """Project a compatibility report without changing job authority state."""

    return CompatibilityStatusProjection.from_report(
        report,
        deprecation_event_count=deprecation_event_count,
        projected_at=projected_at,
    )


def project_recovery_status(
    decisions: tuple[RecoveryDecision, ...] | list[RecoveryDecision],
    *,
    startup_generation: str,
    scanned_jobs: int,
    scanned_phase_runs: int,
    scanned_attempts: int,
    nonterminal_attempts: int,
    newly_persisted_decisions: int,
    projected_at: datetime | None = None,
) -> RecoveryStatusProjection:
    """Create a deterministic status projection from persisted decisions."""

    ordered = tuple(sorted(decisions, key=lambda item: (item.job_id, item.phase, item.attempt_id)))
    return RecoveryStatusProjection(
        startup_generation=startup_generation,
        scanned_jobs=scanned_jobs,
        scanned_phase_runs=scanned_phase_runs,
        scanned_attempts=scanned_attempts,
        nonterminal_attempts=nonterminal_attempts,
        newly_persisted_decisions=newly_persisted_decisions,
        decisions=ordered,
        projected_at=projected_at or datetime.now(UTC),
    )


@dataclass(frozen=True)
class ResourceBudgetProjection:
    """Read-only budget status with requested/reserved/used distinctions."""

    scope_statuses: tuple[BudgetScopeStatus, ...] = ()
    decisions: tuple[BudgetDecision, ...] = ()
    reconciliation: BudgetReconciliation | None = None
    projected_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = RESOURCE_BUDGET_PROJECTION_SCHEMA_VERSION
    projection_digest: str = field(init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.scope_statuses, (tuple, list)) or len(self.scope_statuses) > 4096:
            raise ValueError("scope_statuses must be a bounded tuple")
        if any(not isinstance(item, BudgetScopeStatus) for item in self.scope_statuses):
            raise TypeError("scope_statuses must contain BudgetScopeStatus records")
        if not isinstance(self.decisions, (tuple, list)) or len(self.decisions) > 4096:
            raise ValueError("decisions must be a bounded tuple")
        if any(not isinstance(item, BudgetDecision) for item in self.decisions):
            raise TypeError("decisions must contain BudgetDecision records")
        if self.reconciliation is not None and not isinstance(self.reconciliation, BudgetReconciliation):
            raise TypeError("reconciliation must be a BudgetReconciliation or None")
        object.__setattr__(self, "scope_statuses", tuple(self.scope_statuses))
        object.__setattr__(self, "decisions", tuple(self.decisions))
        object.__setattr__(self, "projected_at", aware_utc(self.projected_at, field_name="projected_at"))
        if self.schema_version != RESOURCE_BUDGET_PROJECTION_SCHEMA_VERSION:
            raise ValueError(f"unsupported resource budget projection schema {self.schema_version!r}")
        object.__setattr__(self, "projection_digest", document_digest(self._unsigned_dict()))

    @property
    def requested_total(self) -> float:
        return round(sum(item.requested for item in self.decisions), 6)

    @property
    def reserved_total(self) -> float:
        return round(sum(item.reserved for item in self.scope_statuses), 6)

    @property
    def used_total(self) -> float:
        return round(sum(item.used for item in self.scope_statuses), 6)

    @property
    def exceeded_count(self) -> int:
        return sum(1 for item in self.scope_statuses if item.exceeded)

    @property
    def unenforceable_count(self) -> int:
        return sum(1 for item in self.scope_statuses if item.unenforceable) + sum(
            1 for item in self.decisions if item.unenforceable
        )

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "scope_statuses": [item.to_dict() for item in self.scope_statuses],
            "decisions": [item.to_dict() for item in self.decisions],
            "reconciliation": self.reconciliation.to_dict() if self.reconciliation else None,
            "projected_at": self.projected_at.isoformat(),
            "schema_version": self.schema_version,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            **self._unsigned_dict(),
            "projection_digest": self.projection_digest,
            "requested_total": self.requested_total,
            "reserved_total": self.reserved_total,
            "used_total": self.used_total,
            "exceeded_count": self.exceeded_count,
            "unenforceable_count": self.unenforceable_count,
        }


def project_resource_budget(
    scope_statuses: tuple[BudgetScopeStatus, ...] | list[BudgetScopeStatus],
    *,
    decisions: tuple[BudgetDecision, ...] | list[BudgetDecision] = (),
    reconciliation: BudgetReconciliation | None = None,
    projected_at: datetime | None = None,
) -> ResourceBudgetProjection:
    """Create a stable status projection from current counters and decisions."""

    normalized_statuses = tuple(scope_statuses)
    if len({(item.scope.key(), item.dimension) for item in normalized_statuses}) != len(normalized_statuses):
        raise ValueError("resource budget status inputs must have unique scope/dimension identities")
    ordered = tuple(sorted(normalized_statuses, key=lambda item: (item.scope.key(), item.dimension)))
    return ResourceBudgetProjection(
        scope_statuses=ordered,
        decisions=tuple(decisions),
        reconciliation=reconciliation,
        projected_at=projected_at or datetime.now(UTC),
    )


def _effective_percent(item: PhaseProgressInput) -> float:
    if item.state in {"succeeded", "degraded", "skipped"}:
        return 100.0
    return item.percent


def project_job_progress(
    job_id: str,
    phases: tuple[PhaseProgressInput, ...] | list[PhaseProgressInput],
    *,
    projected_at: datetime | None = None,
) -> JobProgressProjection:
    """Aggregate canonical phases using a stable weighted average.

    Missing canonical phases contribute zero. Duplicate phase-run identities
    and duplicate phase names are rejected so callers cannot create false
    precision by submitting ambiguous inputs.
    """

    normalized = tuple(phases)
    if len({item.phase_run_id for item in normalized}) != len(normalized):
        raise ValueError("phase progress inputs must have unique phase-run identities")
    if len({item.phase for item in normalized}) != len(normalized):
        raise ValueError("phase progress inputs must have unique phase names")
    ordered = tuple(
        item
        for item in sorted(
            normalized,
            key=lambda item: (_CANONICAL_ORDER.get(item.phase, len(_CANONICAL_ORDER)), item.phase, item.phase_run_id),
        )
    )
    # The query scope is authoritative: a scoped job may intentionally run
    # fewer than the six canonical phases. A full canonical job still has all
    # six phase-run rows (including explicit SKIPPED rows), so unfinished
    # canonical work contributes zero without penalizing intentionally scoped
    # jobs for phase runs that do not exist.
    total_weight = sum(item.weight for item in ordered)
    percent = round(
        (sum(_effective_percent(item) * item.weight for item in ordered) + 0.0)
        / total_weight,
        6,
    ) if total_weight else 0.0
    generation = max((item.retry_generation for item in ordered), default=0)
    return JobProgressProjection(
        job_id=job_id,
        percent=percent,
        retry_generation=generation,
        phase_count=len(normalized),
        projected_at=projected_at or datetime.now(UTC),
    )


def project_content_status(
    identity: ContentIdentity,
    blob: BlobRecord | None,
    *,
    retention_mode: RetentionMode | str = RetentionMode.IDENTITY_ONLY,
    provider: str | None = None,
    reason: ReplayabilityReason | str | None = None,
    observed_at: datetime | None = None,
) -> ReplayabilityStatus:
    """Project identity and provider evidence without exposing provider paths.

    Identity existence is never treated as managed-byte availability. A blob
    is replayable only when the persisted provider record is both committed and
    verified; missing, corrupt, staging, and orphaned records remain
    non-replayable with a stable reason.
    """

    if not isinstance(identity, ContentIdentity):
        raise TypeError("identity must be a ContentIdentity")
    if blob is not None and not isinstance(blob, BlobRecord):
        raise TypeError("blob must be a BlobRecord or None")
    if blob is not None and blob.content_id != identity.content_id:
        raise ValueError("identity and blob content IDs must match")
    normalized_mode = getattr(retention_mode, "value", retention_mode)
    if normalized_mode not in {item.value for item in RetentionMode}:
        raise ValueError("unsupported retention mode")
    if blob is not None:
        normalized_mode = blob.retention_mode
        provider = blob.provider
    if provider is not None and (not isinstance(provider, str) or not provider or len(provider) > 128 or "\x00" in provider):
        raise ValueError("provider must be a bounded non-empty string")

    known_reason = getattr(reason, "value", reason)
    valid_reasons = {item.value for item in ReplayabilityReason}
    if known_reason not in valid_reasons:
        known_reason = None
    identity_verified = identity.integrity_status == "verified"
    replayable = False
    retained = False
    if not identity_verified:
        projected_reason = ReplayabilityReason.IDENTITY_NOT_VERIFIED.value
    elif blob is None:
        projected_reason = (
            ReplayabilityReason.IDENTITY_ONLY.value
            if normalized_mode == RetentionMode.IDENTITY_ONLY.value
            and known_reason in {None, ReplayabilityReason.IDENTITY_ONLY.value}
            else known_reason or ReplayabilityReason.MANAGED_BYTES_UNKNOWN.value
        )
    elif blob.status in {BlobStatus.MISSING.value, BlobStatus.DELETED.value} or blob.integrity == BlobIntegrity.ABSENT.value:
        projected_reason = ReplayabilityReason.MANAGED_BYTES_MISSING.value
    elif blob.status == BlobStatus.CORRUPT.value or blob.integrity == BlobIntegrity.CORRUPT.value:
        projected_reason = ReplayabilityReason.MANAGED_BYTES_CORRUPT.value
    elif blob.status == BlobStatus.COMMITTED.value and blob.integrity == BlobIntegrity.VERIFIED.value:
        retained = True
        replayable = True
        projected_reason = ReplayabilityReason.CAPTURED_VERIFIED.value
    else:
        projected_reason = known_reason or ReplayabilityReason.MANAGED_BYTES_UNKNOWN.value

    return ReplayabilityStatus(
        content_id=identity.content_id,
        identity_verified=identity_verified,
        blob_retained=retained,
        replayable_from_managed_bytes=replayable,
        retention_mode=normalized_mode,
        provider=provider,
        blob_status=blob.status if blob is not None else None,
        blob_integrity=blob.integrity if blob is not None else None,
        reason=projected_reason,
        reference_count=blob.reference_count if blob is not None else 0,
        lease_count=blob.lease_count if blob is not None else 0,
        observed_at=observed_at or (blob.updated_at if blob is not None else datetime.now(UTC)),
        schema_version=CONTENT_STATUS_PROJECTION_SCHEMA_VERSION,
    )


class SQLiteProgressService(ProgressService):
    """Bind a phase context to the canonical progress repository."""

    def __init__(
        self,
        state_store: StateStore,
        *,
        job_id: str,
        phase_run_id: str,
        attempt_id: str,
        retry_generation: int = 0,
        job_record: Any | None = None,
    ) -> None:
        self._state_store = state_store
        self._job_id = bounded_text(job_id, field_name="job_id")
        self._phase_run_id = bounded_text(phase_run_id, field_name="phase_run_id")
        self._attempt_id = bounded_text(attempt_id, field_name="attempt_id")
        self._retry_generation = nonnegative_integer(retry_generation, field_name="retry_generation")
        self._job_record = job_record

    async def report(
        self,
        update: ProgressUpdate,
        *,
        cancellation: CancellationToken | None = None,
    ) -> ProgressSnapshot:
        if cancellation is not None and cancellation.is_cancelled:
            raise RuntimeError("progress report cancelled before persistence")
        async with self._state_store.transaction() as transaction:
            snapshot = await self._state_store.progress.record(
                job_id=self._job_id,
                phase_run_id=self._phase_run_id,
                attempt_id=self._attempt_id,
                update=update,
                retry_generation=self._retry_generation,
                transaction=transaction,
            )
        if self._job_record is not None:
            projection = await self._state_store.progress.job_projection(self._job_id)
            if projection is not None:
                self._job_record.progress_percent = float(projection["progress_percent"])
                self._job_record.progress_sequence = int(projection["progress_sequence"])
                self._job_record.progress_generation = int(projection["progress_generation"])
                self._job_record.progress_updated_at = (
                    datetime.fromisoformat(projection["progress_updated_at"])
                    if projection.get("progress_updated_at")
                    else None
                )
                if projection.get("updated_at"):
                    self._job_record.updated_at = datetime.fromisoformat(projection["updated_at"])
        return snapshot


_STATUS_READ_LIMIT = 4096
_STATUS_EVENT_LIMIT = 256


class StatusProjection:
    """Build one read-only status projection from a consistent store view.

    The projection never writes, advances lifecycle state, renews claims, or
    treats events as authority.  A transaction is held across all reads for a
    job so a caller cannot receive a mixture of phase, attempt, and progress
    generations from different database snapshots.
    """

    def __init__(
        self,
        state_store: StateStore,
        *,
        clock: Callable[[], datetime] | None = None,
        max_phases: int = 4096,
        max_attempts: int = 256,
        max_checkpoints: int = 256,
        max_claims: int = 64,
        max_retries: int = 256,
        max_work_items: int = 512,
    ) -> None:
        self._state_store = state_store
        self._clock = clock or (lambda: datetime.now(UTC))
        bounds = {
            "max_phases": max_phases,
            "max_attempts": max_attempts,
            "max_checkpoints": max_checkpoints,
            "max_claims": max_claims,
            "max_retries": max_retries,
            "max_work_items": max_work_items,
        }
        for field_name, value in bounds.items():
            if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= _STATUS_READ_LIMIT:
                raise ValueError(f"{field_name} must be between 1 and {_STATUS_READ_LIMIT}")
        self._max_phases = max_phases
        self._max_attempts = max_attempts
        self._max_checkpoints = max_checkpoints
        self._max_claims = max_claims
        self._max_retries = max_retries
        self._max_work_items = max_work_items

    async def project_job(
        self,
        job_id: str,
        *,
        include_sensitive: bool = False,
    ) -> JobStatusV1 | None:
        """Project one job inside one StateStore transaction."""

        job_id = bounded_text(job_id, field_name="job_id", maximum=256)
        if not isinstance(include_sensitive, bool):
            raise TypeError("include_sensitive must be a boolean")
        result: JobStatusV1 | None = None
        failure: Exception | None = None
        async with self._state_store.transaction() as transaction:
            try:
                result = await self.project_job_in_transaction(
                    job_id,
                    transaction=transaction,
                    include_sensitive=include_sensitive,
                )
            except Exception as exc:  # the transaction owns rollback/suppression policy
                failure = exc
        if failure is not None:
            raise failure
        return result

    async def project_job_in_transaction(
        self,
        job_id: str,
        *,
        transaction: Any,
        include_sensitive: bool = False,
    ) -> JobStatusV1 | None:
        """Project one job using a caller-owned consistent transaction."""

        job = await self._state_store.jobs.get(job_id)
        if job is None:
            return None
        now = self._now()
        degradations: list[str] = []

        phase_rows, phase_state = await self._read_phase_rows(job_id)
        progress_rows, progress_state = await self._read_rows(
            "progress", lambda: self._state_store.progress.list(job_id),
        )
        progress_by_phase = {
            getattr(item, "phase_run_id", ""): item
            for item in progress_rows
            if getattr(item, "phase_run_id", None)
        }

        phase_views: list[PhaseStatusV1] = []
        if phase_state == StatusAvailability.LEGACY.value:
            for item in phase_rows[: self._max_phases]:
                try:
                    phase_views.append(self._legacy_phase_view(item, progress_by_phase.get(getattr(item, "phase_id", ""))))
                except Exception:
                    degradations.append("legacy_phase_record_corrupt")
            if len(phase_rows) > self._max_phases:
                degradations.append("phase_rows_truncated")
        else:
            for item in sorted(phase_rows, key=lambda value: (getattr(value, "ordinal", 0), getattr(value, "phase_run_id", "")))[: self._max_phases]:
                try:
                    phase_views.append(
                        await self._phase_view(
                            job,
                            item,
                            progress_by_phase.get(getattr(item, "phase_run_id", "")),
                            now=now,
                            include_sensitive=include_sensitive,
                            degradations=degradations,
                        )
                    )
                except Exception:
                    degradations.append("phase_record_corrupt")
            if len(phase_rows) > self._max_phases:
                degradations.append("phase_rows_truncated")

        phase_views_tuple = tuple(phase_views)
        current = self._select_current_phase(job, phase_views_tuple)
        current_phase = current.phase if current is not None else str(getattr(job, "phase", "unknown"))

        source = self._source_section(job, include_sensitive=include_sensitive)
        progress = self._job_progress_section(job, current, progress_state, phase_state)
        pending_control = await self._pending_control_section(job_id, current, degradations)
        provenance = await self._provenance_section(job_id, degradations)
        publication = await self._publication_section(job_id, degradations)
        budget = await self._budget_section(job, degradations)
        outbox = await self._outbox_section(now, degradations)
        events = await self._events_section(job_id, degradations)

        current_attempt = current.attempt if current is not None else self._empty_section("atlas_attempts")
        current_checkpoint = current.checkpoint if current is not None else self._empty_section("atlas_checkpoints")
        retry = current.retry if current is not None else self._empty_section("atlas_retry_schedules")
        claim = current.claim if current is not None else self._empty_section("atlas_claims")
        work_items = current.work if current is not None else self._empty_section("atlas_work_items")

        for name, section in (
            ("progress", progress), ("pending_control", pending_control), ("provenance", provenance),
            ("publication", publication), ("budget", budget), ("outbox", outbox), ("events", events),
        ):
            if section.state in {StatusAvailability.UNAVAILABLE.value, StatusAvailability.CORRUPT.value}:
                degradations.append(f"{name}_{section.state}")
            elif section.state in {StatusAvailability.PARTIAL.value, StatusAvailability.LEGACY.value}:
                degradations.append(f"{name}_{section.state}")
        blockers = self._blocker_section(
            job,
            current,
            pending_control=pending_control,
            provenance=provenance,
            budget=budget,
            outbox=outbox,
            degradations=degradations,
            now=now,
        )

        degradations = list(dict.fromkeys(degradations))[:128]
        availability = self._projection_availability(
            phase_state=phase_state,
            phase_count=len(phase_views_tuple),
            degradations=degradations,
        )
        return JobStatusV1(
            job_id=str(job.job_id),
            root_id=str(getattr(job, "root_id", "unknown")),
            lifecycle_state=str(getattr(job, "lifecycle_state", getattr(job, "status", "unknown"))),
            status=self._value(getattr(job, "status", "unknown")),
            current_phase=current_phase,
            state_version=self._nonnegative(getattr(job, "state_version", 0)),
            fencing_epoch=self._nonnegative(getattr(job, "fencing_epoch", 0)),
            availability=availability,
            source=source,
            progress=progress,
            phases=phase_views_tuple,
            current_attempt=current_attempt,
            current_checkpoint=current_checkpoint,
            pending_control=pending_control,
            blockers=blockers,
            retry=retry,
            claim=claim,
            work_items=work_items,
            budget=budget,
            outbox=outbox,
            provenance=provenance,
            publication=publication,
            events=events,
            degradations=tuple(degradations),
            projected_at=now,
        )

    def _now(self) -> datetime:
        return aware_utc(self._clock(), field_name="projection_clock")

    @staticmethod
    def _value(value: Any) -> str:
        return str(getattr(value, "value", value))

    @staticmethod
    def _nonnegative(value: Any) -> int:
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0

    @staticmethod
    def _failure_state(exc: Exception) -> tuple[str, str]:
        if isinstance(exc, PersistenceError):
            if exc.code in {PersistenceErrorCode.CORRUPTION, PersistenceErrorCode.SCHEMA_MISMATCH}:
                return StatusAvailability.CORRUPT.value, exc.code.value
            return StatusAvailability.UNAVAILABLE.value, exc.code.value
        if isinstance(exc, (ValueError, TypeError, KeyError, AttributeError)):
            return StatusAvailability.CORRUPT.value, f"record_invalid:{type(exc).__name__}"
        return StatusAvailability.UNAVAILABLE.value, f"read_failed:{type(exc).__name__}"

    async def _read_rows(
        self,
        name: str,
        reader: Callable[[], Awaitable[Any]],
    ) -> tuple[list[Any], str]:
        try:
            value = await reader()
            if value is None:
                return [], StatusAvailability.EMPTY.value
            rows = list(value)
            return rows, StatusAvailability.COMPLETE.value if rows else StatusAvailability.EMPTY.value
        except Exception as exc:
            state, _ = self._failure_state(exc)
            return [], state

    async def _read_phase_rows(self, job_id: str) -> tuple[list[Any], str]:
        try:
            rows = list(await self._state_store.phase_runs.list(job_id))
            if rows:
                return rows, StatusAvailability.COMPLETE.value
            return await self._legacy_phase_rows(job_id)
        except Exception as exc:
            state, _ = self._failure_state(exc)
            if state == StatusAvailability.CORRUPT.value:
                return [], state
            return await self._legacy_phase_rows(job_id)

    async def _legacy_phase_rows(self, job_id: str) -> tuple[list[Any], str]:
        try:
            rows = list(await self._state_store.phases.list(job_id))
            return rows, StatusAvailability.LEGACY.value if rows else StatusAvailability.EMPTY.value
        except Exception as exc:
            state, _ = self._failure_state(exc)
            return [], state

    @staticmethod
    def _empty_section(authority: str, *, state: str = StatusAvailability.EMPTY.value, reason: str | None = None) -> StatusSection:
        return StatusSection(state=state, authority=authority, value={}, reason=reason)

    def _section_from_failure(self, authority: str, exc: Exception) -> StatusSection:
        state, reason = self._failure_state(exc)
        return StatusSection(state=state, authority=authority, value={}, reason=reason)

    def _source_section(self, job: Any, *, include_sensitive: bool) -> StatusSection:
        path = getattr(job, "source_path", None)
        value: dict[str, Any] = {"available": bool(path), "redacted": not include_sensitive}
        if include_sensitive and path:
            value["path"] = str(path)
        return StatusSection(
            state=StatusAvailability.COMPLETE.value if path else StatusAvailability.PARTIAL.value,
            authority="atlas_jobs.source_path",
            value=value,
            reason=None if path else "source_reference_missing",
        )

    def _job_progress_section(
        self,
        job: Any,
        current: PhaseStatusV1 | None,
        progress_state: str,
        phase_state: str,
    ) -> StatusSection:
        if current is not None and current.progress.state in {StatusAvailability.COMPLETE.value, StatusAvailability.PARTIAL.value}:
            value = dict(current.progress.value)
            value["phase"] = current.phase
            value["phase_run_id"] = current.phase_run_id
            state = current.progress.state
            return StatusSection(state=state, authority="atlas_progress_current", value=value, reason=current.progress.reason)
        value = {
            "percent": float(getattr(job, "progress_percent", 0.0) or 0.0),
            "sequence": self._nonnegative(getattr(job, "progress_sequence", 0)),
            "retry_generation": self._nonnegative(getattr(job, "progress_generation", 0)),
            "observed_at": self._timestamp(getattr(job, "progress_updated_at", None)),
        }
        state = StatusAvailability.LEGACY.value if phase_state == StatusAvailability.LEGACY.value else progress_state
        if state == StatusAvailability.COMPLETE.value:
            state = StatusAvailability.PARTIAL.value
        return StatusSection(
            state=state,
            authority="atlas_jobs.progress_projection",
            value=value,
            reason="phase_progress_missing" if current is not None else None,
        )

    @staticmethod
    def _timestamp(value: Any) -> str | None:
        return value.isoformat() if isinstance(value, datetime) else None

    def _legacy_phase_view(self, item: Any, progress: Any | None) -> PhaseStatusV1:
        phase_name = str(getattr(item, "phase", "unknown"))
        phase_id = str(getattr(item, "phase_id", f"legacy:{phase_name}"))
        state = self._value(getattr(item, "status", "unknown"))
        progress_section = self._progress_section(progress, phase_id, legacy=True)
        legacy = self._empty_section("legacy.atlas_phases", state=StatusAvailability.LEGACY.value)
        return PhaseStatusV1(
            phase_run_id=phase_id,
            phase=phase_name,
            ordinal=0,
            state=state,
            state_version=0,
            fencing_epoch=0,
            availability=StatusAvailability.LEGACY.value,
            progress=progress_section,
            attempt=legacy,
            checkpoint=legacy,
            claim=legacy,
            retry=legacy,
            work=legacy,
            degradations=("legacy_phase_record",),
        )

    async def _phase_view(
        self,
        job: Any,
        phase: Any,
        progress: Any | None,
        *,
        now: datetime,
        include_sensitive: bool,
        degradations: list[str],
    ) -> PhaseStatusV1:
        phase_run_id = str(phase.phase_run_id)
        phase_name = str(phase.phase)
        attempts, attempts_state = await self._read_rows(
            "attempts", lambda: self._state_store.attempts.list(phase_run_id),
        )
        attempts = sorted(attempts, key=lambda value: (getattr(value, "ordinal", 0), getattr(value, "attempt_id", "")))
        attempts_truncated = len(attempts) > self._max_attempts
        attempts_page = attempts[-self._max_attempts :]
        selected_attempt = attempts_page[-1] if attempts_page else None
        attempt = self._attempt_section(attempts_page, selected_attempt, attempts_state, attempts_truncated)

        checkpoint, checkpoint_state = await self._checkpoint_section(
            job.job_id,
            phase,
            selected_attempt,
            degradations,
        )
        claim, claim_state = await self._claim_section(selected_attempt, now=now)
        retry, retry_state = await self._retry_section(selected_attempt)
        work, work_state = await self._work_section(phase_run_id)
        phase_degradations: list[str] = []
        for name, state in (
            ("attempt", attempt.state), ("checkpoint", checkpoint_state), ("claim", claim_state),
            ("retry", retry_state), ("work", work_state),
        ):
            if state in {StatusAvailability.PARTIAL.value, StatusAvailability.UNAVAILABLE.value, StatusAvailability.CORRUPT.value}:
                phase_degradations.append(f"{name}_{state}")
                degradations.append(f"phase_{phase_name}_{name}_{state}")
        if attempts_truncated:
            phase_degradations.append("attempts_truncated")
        availability = StatusAvailability.PARTIAL.value if phase_degradations else StatusAvailability.COMPLETE.value
        if not attempts and attempts_state == StatusAvailability.EMPTY.value:
            # A phase may legitimately be pending before its first attempt;
            # the empty subsection remains explicit without claiming attempt
            # completeness.
            availability = StatusAvailability.PARTIAL.value if phase.state in {"running", "retry_wait"} else availability
        return PhaseStatusV1(
            phase_run_id=phase_run_id,
            phase=phase_name,
            ordinal=self._nonnegative(getattr(phase, "ordinal", 0)),
            state=self._value(getattr(phase, "state", "unknown")),
            state_version=self._nonnegative(getattr(phase, "state_version", 0)),
            fencing_epoch=self._nonnegative(getattr(phase, "fencing_epoch", 0)),
            availability=availability,
            progress=self._progress_section(progress, phase_run_id, legacy=False),
            attempt=attempt,
            checkpoint=checkpoint,
            claim=claim,
            retry=retry,
            work=work,
            degradations=tuple(dict.fromkeys(phase_degradations)),
        )

    def _progress_section(self, progress: Any | None, phase_run_id: str, *, legacy: bool) -> StatusSection:
        if progress is None:
            return self._empty_section(
                "atlas_progress_current",
                state=StatusAvailability.LEGACY.value if legacy else StatusAvailability.EMPTY.value,
                reason="progress_row_missing",
            )
        value = {
            "phase_run_id": str(getattr(progress, "phase_run_id", phase_run_id)),
            "attempt_id": str(getattr(progress, "attempt_id", "unknown")),
            "sequence": self._nonnegative(getattr(progress, "sequence", 0)),
            "percent": float(getattr(progress, "percent", 0.0)),
            "processed": self._nonnegative(getattr(progress, "processed", 0)),
            "total": getattr(progress, "total", None),
            "retry_generation": self._nonnegative(getattr(progress, "retry_generation", 0)),
            "message_code": getattr(progress, "message_code", None),
            "observed_at": self._timestamp(getattr(progress, "observed_at", None)),
            "record_digest": getattr(progress, "record_digest", None),
        }
        return StatusSection(
            state=StatusAvailability.LEGACY.value if legacy else StatusAvailability.COMPLETE.value,
            authority="atlas_progress_current",
            value=value,
        )

    def _attempt_section(
        self,
        attempts: list[Any],
        selected: Any | None,
        state: str,
        truncated: bool,
    ) -> StatusSection:
        if state in {StatusAvailability.UNAVAILABLE.value, StatusAvailability.CORRUPT.value}:
            return StatusSection(state=state, authority="atlas_attempts", value={}, reason=f"attempt_read_{state}")
        summaries = [self._attempt_summary(item) for item in attempts]
        value: dict[str, Any] = {
            "count": len(attempts),
            "truncated": truncated,
            "items": summaries,
        }
        if selected is not None:
            value["attempt_id"] = str(selected.attempt_id)
            value["state"] = self._value(selected.state)
        return StatusSection(
            state=StatusAvailability.PARTIAL.value if truncated else (StatusAvailability.COMPLETE.value if attempts else StatusAvailability.EMPTY.value),
            authority="atlas_attempts",
            value=value,
            reason="attempts_bounded" if truncated else None,
        )

    @staticmethod
    def _attempt_summary(attempt: Any) -> dict[str, Any]:
        return {
            "attempt_id": str(attempt.attempt_id),
            "ordinal": int(attempt.ordinal),
            "state": str(getattr(attempt.state, "value", attempt.state)),
            "backend_id": str(attempt.backend_id),
            "plugin_id": getattr(attempt, "plugin_id", None),
            "plugin_version": getattr(attempt, "plugin_version", None),
            "state_version": int(getattr(attempt, "state_version", 0)),
            "fencing_epoch": int(getattr(attempt, "fencing_epoch", 0)),
            "created_at": StatusProjection._timestamp(getattr(attempt, "created_at", None)),
            "started_at": StatusProjection._timestamp(getattr(attempt, "started_at", None)),
            "ended_at": StatusProjection._timestamp(getattr(attempt, "ended_at", None)),
            "input_digest": getattr(attempt, "input_digest", None),
            "config_digest": getattr(attempt, "config_digest", None),
            "policy_digest": getattr(attempt, "policy_digest", None),
            "operation_semantics_id": getattr(attempt, "operation_semantics_id", None),
            "operation_semantics_version": getattr(attempt, "operation_semantics_version", None),
            "operation_semantics_digest": getattr(attempt, "operation_semantics_digest", None),
        }

    async def _checkpoint_section(
        self,
        job_id: str,
        phase: Any,
        attempt: Any | None,
        degradations: list[str],
    ) -> tuple[StatusSection, str]:
        attempt_id = getattr(attempt, "attempt_id", None)
        try:
            rows = list(
                await self._state_store.checkpoints.list(
                    job_id,
                    phase_run_id=phase.phase_run_id,
                    attempt_id=attempt_id,
                    include_superseded=False,
                    limit=self._max_checkpoints + 1,
                )
            )
        except Exception as exc:
            section = self._section_from_failure("atlas_checkpoints", exc)
            return section, section.state
        truncated = len(rows) > self._max_checkpoints
        rows = rows[: self._max_checkpoints]
        summaries = [self._checkpoint_summary(item) for item in rows]
        value: dict[str, Any] = {"count": len(rows), "truncated": truncated, "items": summaries}
        if summaries:
            value["checkpoint_id"] = summaries[0]["checkpoint_id"]
        state = StatusAvailability.PARTIAL.value if truncated else (StatusAvailability.COMPLETE.value if rows else StatusAvailability.EMPTY.value)
        return StatusSection(state=state, authority="atlas_checkpoints", value=value, reason="checkpoints_bounded" if truncated else None), state

    def _checkpoint_summary(self, checkpoint: Any) -> dict[str, Any]:
        created_at = getattr(checkpoint, "created_at", None)
        age = max(0.0, (self._now() - created_at).total_seconds()) if isinstance(created_at, datetime) else None
        return {
            "checkpoint_id": str(checkpoint.checkpoint_id),
            "phase_run_id": str(checkpoint.phase_run_id),
            "attempt_id": str(checkpoint.attempt_id),
            "phase": str(checkpoint.phase),
            "operation": str(checkpoint.operation),
            "safe_point_class": str(getattr(checkpoint.safe_point_class, "value", checkpoint.safe_point_class)),
            "backend_id": str(checkpoint.backend_id),
            "plugin_version": str(checkpoint.plugin_version),
            "fencing_epoch": int(checkpoint.fencing_epoch),
            "created_at": self._timestamp(created_at),
            "age_seconds": round(age, 3) if age is not None else None,
            "predecessor_checkpoint_id": getattr(checkpoint, "predecessor_checkpoint_id", None),
            "integrity_digest": getattr(checkpoint, "integrity_digest", None),
            "input_digest": getattr(checkpoint, "input_digest", None),
            "config_digest": getattr(checkpoint, "config_digest", None),
            "policy_digest": getattr(checkpoint, "policy_digest", None),
        }

    async def _claim_section(self, attempt: Any | None, *, now: datetime) -> tuple[StatusSection, str]:
        if attempt is None:
            return self._empty_section("atlas_claims"), StatusAvailability.EMPTY.value
        try:
            rows = list(await self._state_store.claims.list_for_attempt(attempt.attempt_id, limit=self._max_claims + 1))
        except Exception as exc:
            section = self._section_from_failure("atlas_claims", exc)
            return section, section.state
        truncated = len(rows) > self._max_claims
        rows = rows[: self._max_claims]
        summaries: list[dict[str, Any]] = []
        for item in rows:
            summary = dict(item.to_dict())
            summary.pop("fencing_token", None)
            summary["lease_expired"] = item.state == "active" and item.lease_expires_at <= now
            summaries.append(summary)
        active = [item for item in summaries if item.get("state") == "active"]
        value = {
            "count": len(rows),
            "truncated": truncated,
            "active": len(active),
            "lease_expired": any(item.get("lease_expired") for item in summaries),
            "items": summaries,
        }
        state = StatusAvailability.PARTIAL.value if truncated else (StatusAvailability.COMPLETE.value if rows else StatusAvailability.EMPTY.value)
        return StatusSection(state=state, authority="atlas_claims", value=value, reason="claims_bounded" if truncated else None), state

    async def _retry_section(self, attempt: Any | None) -> tuple[StatusSection, str]:
        if attempt is None:
            return self._empty_section("atlas_retry_schedules"), StatusAvailability.EMPTY.value
        recovery = None
        recovery_failure: Exception | None = None
        try:
            recovery = await self._state_store.recovery_decisions.get_for_attempt(attempt.attempt_id)
        except Exception as exc:
            recovery_failure = exc
        try:
            rows = list(await self._state_store.retry_schedules.list_for_attempt(attempt.attempt_id, limit=self._max_retries + 1))
        except Exception as exc:
            section = self._section_from_failure("atlas_retry_schedules", exc)
            return section, section.state
        truncated = len(rows) > self._max_retries
        rows = rows[: self._max_retries]
        summaries = [
            {
                "schedule_id": str(item.schedule_id),
                "phase_run_id": str(item.phase_run_id),
                "predecessor_attempt_id": str(item.predecessor_attempt_id),
                "successor_attempt_id": getattr(item, "successor_attempt_id", None),
                "attempt_number": int(item.attempt_number),
                "state": str(getattr(item.state, "value", item.state)),
                "reason_code": str(item.reason_code),
                "error_code": str(item.error_code),
                "checkpoint_ref": getattr(item, "checkpoint_ref", None),
                "next_eligible_at": self._timestamp(item.next_eligible_at),
                "deadline_at": self._timestamp(item.deadline_at),
                "policy_id": str(item.policy_id),
                "policy_version": str(item.policy_version),
                "policy_digest": str(item.policy_digest),
                "decision_digest": str(item.decision_digest),
                "record_digest": str(item.record_digest),
            }
            for item in rows
        ]
        value = {
            "count": len(rows),
            "truncated": truncated,
            "items": summaries,
            "recovery": None
            if recovery is None
            else {
                "decision_id": str(recovery.decision_id),
                "disposition": str(getattr(recovery.disposition, "value", recovery.disposition)),
                "reason_code": str(recovery.reason_code),
                "effect_boundary": str(getattr(recovery.effect_boundary, "value", recovery.effect_boundary)),
                "next_action": str(recovery.next_action),
                "checkpoint_ref": getattr(recovery, "checkpoint_ref", None),
                "evaluated_at": self._timestamp(getattr(recovery, "evaluated_at", None)),
                "decision_digest": str(recovery.decision_digest),
            },
        }
        if summaries:
            value["action"] = summaries[0]["state"]
        if recovery_failure is not None:
            state = StatusAvailability.PARTIAL.value
            reason = f"recovery_read_{self._failure_state(recovery_failure)[0]}"
        else:
            state = StatusAvailability.PARTIAL.value if truncated else (StatusAvailability.COMPLETE.value if rows or recovery else StatusAvailability.EMPTY.value)
            reason = "retry_schedules_bounded" if truncated else None
        return StatusSection(state=state, authority="atlas_retry_schedules+atlas_recovery_decisions", value=value, reason=reason), state

    async def _work_section(self, phase_run_id: str) -> tuple[StatusSection, str]:
        try:
            rows = list(await self._state_store.work_items.list_phase(phase_run_id, limit=self._max_work_items + 1))
        except Exception as exc:
            section = self._section_from_failure("atlas_work_items", exc)
            return section, section.state
        truncated = len(rows) > self._max_work_items
        rows = rows[: self._max_work_items]
        counts: dict[str, int] = {}
        summaries: list[dict[str, Any]] = []
        for record in rows:
            state = str(record.item.state)
            counts[state] = counts.get(state, 0) + 1
            summaries.append(
                {
                    "work_item_id": str(record.item.work_item_id),
                    "ordinal": int(record.item.ordinal),
                    "state": state,
                    "required": bool(record.item.required),
                    "attempt_id": getattr(record.item, "attempt_id", None),
                    "result_digest": getattr(record.item, "result_digest", None),
                    "state_version": int(record.state_version),
                    "fencing_epoch": int(record.fencing_epoch),
                }
            )
        value = {"observed_count": len(rows), "truncated": truncated, "counts": dict(sorted(counts.items())), "items": summaries}
        state = StatusAvailability.PARTIAL.value if truncated else (StatusAvailability.COMPLETE.value if rows else StatusAvailability.EMPTY.value)
        return StatusSection(state=state, authority="atlas_work_items", value=value, reason="work_items_bounded" if truncated else None), state

    async def _pending_control_section(
        self,
        job_id: str,
        current: PhaseStatusV1 | None,
        degradations: list[str],
    ) -> StatusSection:
        phase_run_id = current.phase_run_id if current is not None else None
        attempt_id = current.attempt_id if current is not None else None
        controls: list[Any] = []
        commands: list[Any] = []
        failures: list[tuple[str, Exception]] = []
        try:
            controls = list(
                await self._state_store.controls.list_pending(
                    job_id=job_id,
                    phase_run_id=phase_run_id,
                    attempt_id=attempt_id,
                    limit=256,
                )
            )
        except Exception as exc:
            failures.append(("controls", exc))
        try:
            commands = list(await self._state_store.commands.list(job_id=job_id, state="pending", limit=256))
        except Exception as exc:
            failures.append(("commands", exc))
        if failures and not controls and not commands:
            state, reason = self._failure_state(failures[0][1])
            return StatusSection(state=state, authority="atlas_control_requests+atlas_commands", value={}, reason=reason)
        value = {
            "count": len(controls) + len(commands),
            "control_ids": [str(item.request_id) for item in controls],
            "command_ids": [str(item.command_id) for item in commands],
            "controls": [self._control_summary(item) for item in controls],
            "commands": [self._command_summary(item) for item in commands],
        }
        state = StatusAvailability.PARTIAL.value if failures else (StatusAvailability.COMPLETE.value if value["count"] else StatusAvailability.EMPTY.value)
        reason = ";".join(f"{name}_{self._failure_state(exc)[0]}" for name, exc in failures) or None
        return StatusSection(state=state, authority="atlas_control_requests+atlas_commands", value=value, reason=reason)

    @staticmethod
    def _control_summary(item: Any) -> dict[str, Any]:
        return {
            "request_id": str(item.request_id),
            "action": str(item.action),
            "scope": str(getattr(item.target, "scope", "unknown")),
            "phase_run_id": getattr(item.target, "phase_run_id", None),
            "attempt_id": getattr(item.target, "attempt_id", None),
            "state": str(getattr(item.state, "value", item.state)),
            "requested_at": StatusProjection._timestamp(item.requested_at),
            "checkpoint_ref": getattr(item, "checkpoint_ref", None),
            "record_digest": getattr(item, "record_digest", None),
        }

    @staticmethod
    def _command_summary(item: Any) -> dict[str, Any]:
        return {
            "command_id": str(item.command_id),
            "action": str(item.action),
            "scope": str(getattr(item.target, "scope", "unknown")),
            "state": str(getattr(item.state, "value", item.state)),
            "requested_at": StatusProjection._timestamp(item.requested_at),
            "expected_state": getattr(item, "expected_state", None),
            "expected_version": getattr(item, "expected_version", None),
            "record_digest": getattr(item, "record_digest", None),
        }

    async def _budget_section(self, job: Any, degradations: list[str]) -> StatusSection:
        try:
            scope = BudgetScope("job", str(job.job_id))
            rows = list(await self._state_store.resource_budgets.status((scope,), limit=256))
        except Exception as exc:
            section = self._section_from_failure("atlas_resource_budget_state", exc)
            return section
        value = {"scopes": [item.to_dict() for item in rows], "count": len(rows)}
        return StatusSection(
            state=StatusAvailability.COMPLETE.value if rows else StatusAvailability.EMPTY.value,
            authority="atlas_resource_budget_state",
            value=value,
        )

    async def _outbox_section(self, now: datetime, degradations: list[str]) -> StatusSection:
        try:
            value = dict(await self._state_store.durable_events.backlog(now=now))
        except Exception as exc:
            return self._section_from_failure("atlas_event_outbox", exc)
        return StatusSection(state=StatusAvailability.COMPLETE.value, authority="atlas_event_outbox", value=value)

    async def _events_section(self, job_id: str, degradations: list[str]) -> StatusSection:
        legacy_events: list[dict[str, Any]] = []
        durable_events: list[dict[str, Any]] = []
        failures: list[Exception] = []
        try:
            legacy_events = list(await self._state_store.events.list(job_id, limit=_STATUS_EVENT_LIMIT))
        except Exception as exc:
            failures.append(exc)
        try:
            durable_events = list(
                await self._state_store.durable_events.list(
                    stream_key=f"job:{job_id}",
                    limit=_STATUS_EVENT_LIMIT,
                )
            )
        except Exception as exc:
            failures.append(exc)
        if failures and not legacy_events and not durable_events:
            return self._section_from_failure("atlas_events+atlas_durable_events", failures[0])
        classes: dict[str, int] = {}
        for item in durable_events:
            name = str(item.get("event_class", "unknown"))
            classes[name] = classes.get(name, 0) + 1
        value = {
            "supplemental_only": True,
            "legacy_count": len(legacy_events),
            "durable_count": len(durable_events),
            "latest_sequence": max((int(item.get("local_sequence", 0)) for item in durable_events), default=None),
            "event_classes": dict(sorted(classes.items())),
        }
        return StatusSection(
            state=StatusAvailability.PARTIAL.value if failures else (StatusAvailability.COMPLETE.value if value["legacy_count"] or value["durable_count"] else StatusAvailability.EMPTY.value),
            authority="atlas_events+atlas_durable_events",
            value=value,
            reason="event_source_partial" if failures else None,
        )

    async def _provenance_section(self, job_id: str, degradations: list[str]) -> StatusSection:
        try:
            records = list(
                await self._state_store.evidence.list(
                    subject_kind="job",
                    subject_ref=job_id,
                    include_superseded=False,
                    limit=257,
                )
            )
        except Exception as exc:
            return self._section_from_failure("atlas_evidence_records", exc)
        truncated = len(records) > 256
        records = records[:256]
        value = {
            "record_count": len(records),
            "truncated": truncated,
            "complete_count": sum(1 for item in records if getattr(item, "provenance_complete", False)),
            "incomplete_count": sum(1 for item in records if not getattr(item, "provenance_complete", False)),
            "records": [
                {
                    "evidence_id": getattr(item, "evidence_id", None),
                    "record_digest": getattr(item, "record_digest", None),
                    "evidence_type": str(getattr(item, "evidence_type", "unknown")),
                    "status": str(getattr(item, "status", "unknown")),
                    "confidence": str(getattr(item, "confidence", "unknown")),
                    "citation_count": len(getattr(item, "citations", ())),
                    "provenance_complete": bool(getattr(item, "provenance_complete", False)),
                    "observed_at": self._timestamp(getattr(item, "observed_at", None)),
                }
                for item in records
            ],
        }
        complete = bool(records) and not truncated and value["incomplete_count"] == 0
        state = StatusAvailability.PARTIAL.value if truncated else (StatusAvailability.COMPLETE.value if complete else StatusAvailability.EMPTY.value)
        return StatusSection(
            state=state,
            authority="atlas_evidence_records",
            value=value,
            reason="no_job_scoped_provenance" if not records else ("provenance_bounded" if truncated else None),
        )

    async def _publication_section(self, job_id: str, degradations: list[str]) -> StatusSection:
        try:
            requests = list(await self._state_store.publications.list_requests(job_id, limit=257))
        except Exception as exc:
            return self._section_from_failure("atlas_publication_requests", exc)
        truncated = len(requests) > 256
        requests = requests[:256]
        summaries: list[dict[str, Any]] = []
        for request in requests:
            try:
                attempts = list(await self._state_store.publications.list_attempts(request.request_id, limit=64))
            except Exception:
                attempts = []
            summaries.append(
                {
                    "request_id": str(request.request_id),
                    "request_digest": getattr(request, "request_digest", None),
                    "destination_id": str(request.destination_id),
                    "adapter_id": str(request.adapter_id),
                    "content_id": str(request.content_id),
                    "attempt_count": len(attempts),
                    "attempts": [
                        {
                            "attempt_id": str(item.attempt_id),
                            "status": str(getattr(item.status, "value", item.status)),
                            "attempt_number": int(item.attempt_number),
                            "publication_id": getattr(item, "publication_id", None),
                            "error_code": getattr(item, "error_code", None),
                            "updated_at": self._timestamp(getattr(item, "updated_at", None)),
                            "record_digest": getattr(item, "record_digest", None),
                        }
                        for item in attempts
                    ],
                }
            )
        value = {"request_count": len(requests), "truncated": truncated, "requests": summaries}
        state = StatusAvailability.PARTIAL.value if truncated else (StatusAvailability.COMPLETE.value if requests else StatusAvailability.EMPTY.value)
        return StatusSection(state=state, authority="atlas_publication_requests+atlas_publication_attempts", value=value, reason="publication_bounded" if truncated else None)

    def _blocker_section(
        self,
        job: Any,
        current: PhaseStatusV1 | None,
        *,
        pending_control: StatusSection,
        provenance: StatusSection,
        budget: StatusSection,
        outbox: StatusSection,
        degradations: list[str],
        now: datetime,
    ) -> StatusSection:
        blockers: list[dict[str, Any]] = []
        job_state = self._value(getattr(job, "lifecycle_state", getattr(job, "status", "unknown")))
        if job_state == "blocked":
            blockers.append({"code": "job_blocked", "authority": "atlas_jobs", "phase": getattr(job, "phase", None)})
        if current is not None:
            if current.state in {"blocked", "waiting_review"}:
                blockers.append({"code": f"phase_{current.state}", "authority": "atlas_phase_runs", "phase_run_id": current.phase_run_id})
            if current.state == "retry_wait":
                blockers.append({"code": "retry_wait", "authority": "atlas_retry_schedules", "phase_run_id": current.phase_run_id})
            if current.claim.value.get("lease_expired"):
                blockers.append({"code": "claim_lease_expired", "authority": "atlas_claims", "attempt_id": current.attempt_id})
            if current.retry.value.get("action") in {"blocked", "reconciliation_required", "exhausted"}:
                blockers.append({"code": f"retry_{current.retry.value['action']}", "authority": "atlas_retry_schedules", "phase_run_id": current.phase_run_id})
            if current.work.value.get("counts", {}).get("blocked", 0):
                blockers.append({"code": "work_items_blocked", "authority": "atlas_work_items", "phase_run_id": current.phase_run_id})
        if pending_control.value.get("count", 0):
            blockers.append({"code": "pending_control", "authority": pending_control.authority})
        if self._value(getattr(job, "status", "unknown")) in {"completed", "succeeded"} and provenance.state != StatusAvailability.COMPLETE.value:
            blockers.append({"code": "provenance_incomplete", "authority": provenance.authority})
        if budget.value.get("scopes") and any(item.get("exceeded") for item in budget.value["scopes"]):
            blockers.append({"code": "budget_exceeded", "authority": budget.authority})
        if outbox.value.get("size", 0):
            blockers.append({"code": "outbox_backlog", "authority": outbox.authority, "size": outbox.value["size"]})
        for name in tuple(degradations):
            if name.endswith(("_corrupt", "_unavailable")):
                blockers.append({"code": "status_data_degraded", "authority": name})
        unique: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in blockers:
            code = str(item["code"])
            if code not in seen:
                unique.append(item)
                seen.add(code)
        return StatusSection(
            state=StatusAvailability.PARTIAL.value if any(item["code"] == "status_data_degraded" for item in unique) else StatusAvailability.COMPLETE.value,
            authority="atlas_jobs+atlas_phase_runs+status_authorities",
            value={"count": len(unique), "items": unique},
        )

    @staticmethod
    def _select_current_phase(job: Any, phases: tuple[PhaseStatusV1, ...]) -> PhaseStatusV1 | None:
        if not phases:
            return None
        desired = str(getattr(job, "phase", ""))
        matching = [item for item in phases if item.phase == desired]
        if matching:
            return matching[-1]
        active = [item for item in phases if item.state not in {"succeeded", "cancelled", "skipped", "degraded"}]
        return active[0] if active else phases[-1]

    @staticmethod
    def _projection_availability(*, phase_state: str, phase_count: int, degradations: list[str]) -> str:
        if phase_state == StatusAvailability.LEGACY.value:
            return StatusAvailability.LEGACY.value
        if phase_count == 0:
            return StatusAvailability.EMPTY.value
        if any(item.endswith(("_corrupt", "_unavailable")) for item in degradations):
            return StatusAvailability.PARTIAL.value
        if degradations:
            return StatusAvailability.PARTIAL.value
        return StatusAvailability.COMPLETE.value


__all__ = [
    "COMPATIBILITY_STATUS_PROJECTION_SCHEMA_VERSION",
    "CONTENT_STATUS_PROJECTION_SCHEMA_VERSION",
    "JOB_PROJECTION_SCHEMA_VERSION",
    "CompatibilityStatusProjection",
    "JobProgressProjection",
    "PhaseProgressInput",
    "StatusProjection",
    "SQLiteProgressService",
    "project_compatibility_status",
    "project_job_progress",
    "project_content_status",
]
