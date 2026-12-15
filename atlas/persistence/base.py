"""Narrow asynchronous StateStore and repository contracts.

The contract intentionally does not expose a database connection or raw SQL.
Write methods require the transaction object yielded by ``StateStore``; the
store owns commit and rollback at the context boundary. Nested independent
transactions are prohibited by the reference contract until a backend
explicitly advertises savepoints.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, AsyncContextManager, AsyncIterator, Protocol, TYPE_CHECKING

if TYPE_CHECKING:
    from atlas.models.commands import CommandRequest
    from atlas.artifacts import (
        ArtifactOccurrence,
        BlobLease,
        BlobObservation,
        BlobRecord,
        ContentIdentity,
        ExtractionOutput,
        ExtractionOutputPage,
        ExtractionRecord,
        IntakeGeneration,
        OccurrenceContentLink,
        OccurrenceContentLinkPage,
        DerivationRecord,
        StructuralReuseRecord,
        DeterministicReuseUse,
        DeterministicResultRecord,
        StructuralMemberPage,
        StructuralReport,
        SourceRoot,
    )
    from atlas.artifacts.store import QuotaDecision, QuotaLimit
    from atlas.core.job_store import JobRecord, PhaseRecord
    from atlas.events import DurableEvent, OutboxRecord
    from atlas.models.attempts import AttemptOutcomeRecord, AttemptRecord, PhaseRunRecord
    from atlas.models.claims import ClaimAuthorization, ClaimAuthority, ClaimHeartbeatRecord, JobClaim
    from atlas.persistence.repositories.work_results import WorkResultEvidence
    from atlas.persistence.repositories.work_items import WorkItemRecord
    from atlas.models.controls import ControlRequest
    from atlas.models.checkpoints import Checkpoint, ResumeDecision
    from atlas.models.evidence import EvidenceRecord
    from atlas.models.findings import AnalysisFinding, AnalysisFindingPage
    from atlas.models.review import PromotionDecision
    from atlas.models.publication import DestinationPublication, PublicationAttempt, PublicationRequest
    from atlas.models.webhooks import WebhookDelivery, WebhookDeliveryAttempt, WebhookSubscription
    from atlas.retention.models import (
        CleanupAttempt,
        RetentionHold,
        RetentionObject,
        RetentionPlan,
        RetentionPlanItem,
        RetentionPolicy,
        RetentionTombstone,
    )
    from atlas.recovery.models import RecoveryDecision
    from atlas.recovery.idempotency import IdempotencyRecord, IdempotencyReservation
    from atlas.recovery.policy import RetrySchedule
    from atlas.models.progress import ProgressSnapshot, ProgressUpdate
    from atlas.models.states import TransitionCommand
    from atlas.artifacts.workspace import WorkspaceRecord
    from atlas.resources import (
        BudgetDecision,
        BudgetPolicy,
        BudgetReconciliation,
        BudgetReservation,
        BudgetScope,
        BudgetScopeStatus,
    )


@dataclass(frozen=True)
class StoreCapabilities:
    """Backend facts that callers may inspect but must not infer."""

    backend: str
    schema_version: str
    supports_transactions: bool = True
    supports_savepoints: bool = False
    isolation: str = "serializable"
    foreign_keys: bool = True
    journal_mode: str = "unknown"
    synchronous: str = "unknown"
    busy_timeout_ms: int = 0
    schema_fingerprint: str = "unknown"


@dataclass(frozen=True)
class TransitionReceipt:
    """Backend-neutral result of one compare-and-set transition attempt."""

    accepted: bool
    outcome: str
    transition_id: str
    current_state: str
    current_version: int
    resulting_version: int | None = None
    fencing_epoch: int | None = None
    error_code: str | None = None
    replayed: bool = False
    job_id: str | None = None
    phase_run_id: str | None = None
    attempt_id: str | None = None


class Transaction(Protocol):
    """A store-owned transaction scope; implementations hide connections."""

    @property
    def active(self) -> bool:
        """Whether this scope currently owns an active transaction."""
        ...

    async def __aenter__(self) -> "Transaction":
        """Enter the scope and acquire the backend transaction."""
        ...

    async def __aexit__(self, exc_type: Any, exc: BaseException | None, traceback: Any) -> None:
        """Commit on clean exit or roll back on every exceptional exit."""
        ...


class JobRepository(Protocol):
    """Read jobs and mutate them only inside the supplied transaction."""

    async def create(self, job: "JobRecord", *, transaction: Transaction) -> None: ...

    async def update(self, job: "JobRecord", *, transaction: Transaction) -> None: ...

    async def get(self, job_id: str) -> "JobRecord | None": ...

    async def list(self) -> list["JobRecord"]: ...

    async def list_page(
        self,
        *,
        limit: int = 100,
        after_created_at: datetime | None = None,
        after_job_id: str | None = None,
        state: str | None = None,
        phase: str | None = None,
    ) -> list["JobRecord"]: ...


class PhaseRepository(Protocol):
    """Read phase runs and mutate them only inside the supplied transaction."""

    async def add(self, phase: "PhaseRecord", *, transaction: Transaction) -> None: ...

    async def update(self, phase: "PhaseRecord", *, transaction: Transaction) -> None: ...

    async def list(self, job_id: str) -> list["PhaseRecord"]: ...


class ProgressRepository(Protocol):
    """Current phase progress and deterministic job projection authority."""

    async def record(
        self,
        *,
        job_id: str,
        phase_run_id: str,
        attempt_id: str,
        update: "ProgressUpdate",
        retry_generation: int = 0,
        transaction: Transaction,
    ) -> "ProgressSnapshot": ...

    async def get(self, phase_run_id: str) -> "ProgressSnapshot | None": ...

    async def list(self, job_id: str) -> list["ProgressSnapshot"]: ...

    async def project_job(
        self,
        job_id: str,
        *,
        transaction: Transaction,
        allow_generation_reset: bool = False,
    ) -> dict[str, Any]: ...

    async def job_projection(self, job_id: str) -> dict[str, Any] | None: ...


class ControlRequestRepository(Protocol):
    """Durable idempotent control requests and safe-point acknowledgements."""

    async def create_or_get(
        self,
        request: "ControlRequest",
        *,
        transaction: Transaction,
    ) -> tuple["ControlRequest", bool]: ...

    async def get(self, request_id: str) -> "ControlRequest | None": ...

    async def list_pending(
        self,
        *,
        job_id: str,
        phase_run_id: str | None = None,
        attempt_id: str | None = None,
        limit: int = 100,
    ) -> list["ControlRequest"]: ...

    async def acknowledge(
        self,
        request: "ControlRequest",
        acknowledgement: "ControlRequest",
        *,
        transaction: Transaction,
    ) -> "ControlRequest": ...


class CommandRepository(Protocol):
    """Versioned command admission and settlement authority."""

    async def create_or_get(
        self,
        command: "CommandRequest",
        *,
        transaction: Transaction,
    ) -> tuple["CommandRequest", bool]: ...

    async def get(self, command_id: str) -> "CommandRequest | None": ...

    async def get_by_idempotency(self, idempotency_key: str) -> "CommandRequest | None": ...

    async def list(
        self,
        *,
        job_id: str | None = None,
        state: str | None = None,
        limit: int = 100,
    ) -> list["CommandRequest"]: ...

    async def settle(
        self,
        command: "CommandRequest",
        settlement: "CommandRequest",
        *,
        transaction: Transaction,
    ) -> "CommandRequest": ...


class CheckpointRepository(Protocol):
    """Immutable checkpoint evidence and deterministic resume decisions."""

    async def create(
        self,
        checkpoint: "Checkpoint",
        *,
        transaction: Transaction,
    ) -> tuple["Checkpoint", bool]: ...

    async def get(self, checkpoint_id: str) -> "Checkpoint | None": ...

    async def list(
        self,
        job_id: str,
        *,
        phase: str | None = None,
        phase_run_id: str | None = None,
        attempt_id: str | None = None,
        include_superseded: bool = False,
        limit: int = 100,
    ) -> list["Checkpoint"]: ...

    async def supersede(
        self,
        checkpoint_id: str,
        superseded_by_id: str,
        *,
        reason: str,
        transaction: Transaction,
    ) -> bool: ...

    async def record_decision(
        self,
        decision: "ResumeDecision",
        *,
        transaction: Transaction,
    ) -> "ResumeDecision": ...

    async def list_decisions(
        self,
        checkpoint_id: str,
        *,
        limit: int = 100,
    ) -> list["ResumeDecision"]: ...


class EventRepository(Protocol):
    """Persist and query lifecycle events through the store boundary."""

    async def store(
        self,
        job_id: str,
        routing_key: str,
        payload: dict[str, Any],
        *,
        transaction: Transaction,
        queue: str = "atlas.events",
        created_at: datetime | None = None,
    ) -> str: ...

    async def list(self, job_id: str | None = None, *, limit: int = 1000) -> list[dict[str, Any]]: ...


class DurableEventRepository(Protocol):
    """Append-only durable event history plus transaction-bound outbox intent."""

    async def allocate_sequence(self, stream_key: str, *, transaction: Transaction) -> int: ...

    async def append(
        self,
        event: "DurableEvent",
        outbox: "OutboxRecord",
        *,
        transaction: Transaction,
    ) -> None: ...

    async def list(
        self,
        *,
        stream_key: str | None = None,
        after_sequence: int = 0,
        include_archived: bool = False,
        limit: int = 1000,
    ) -> list[dict[str, Any]]: ...

    async def list_outbox(self, *, status: str | None = None, limit: int = 1000) -> list[dict[str, Any]]: ...

    async def claim_outbox(
        self,
        *,
        destinations: tuple[str, ...],
        owner: str,
        now: datetime,
        lease_seconds: int,
        limit: int,
        transaction: Transaction,
    ) -> list["OutboxRecord"]: ...

    async def settle_outbox(
        self,
        *,
        outbox_id: str,
        lease_token: str,
        status: str,
        disposition: str,
        now: datetime,
        error: str | None,
        next_attempt_at: datetime | None,
        transaction: Transaction,
    ) -> bool: ...

    async def retry_dead_letter(
        self,
        outbox_id: str,
        *,
        now: datetime,
        transaction: Transaction,
    ) -> bool: ...

    async def backlog(
        self,
        *,
        destinations: tuple[str, ...] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]: ...

    async def list_delivery_attempts(self, *, outbox_id: str | None = None, limit: int = 1000) -> list[dict[str, Any]]: ...

    async def archive_eligible(
        self,
        *,
        stream_key: str | None = None,
        cutoff: datetime,
        required_event_classes: tuple[str, ...],
        actor: str,
        reason: str,
        limit: int,
        transaction: Transaction,
    ) -> int: ...

    async def retention_watermark(self, *, stream_key: str | None = None) -> int | None: ...

    async def list_retention_actions(self, *, stream_key: str | None = None, limit: int = 1000) -> list[dict[str, Any]]: ...


class PhaseRunRepository(Protocol):
    """Canonical phase-run identity and state records."""

    async def create(self, phase_run: "PhaseRunRecord", *, transaction: Transaction) -> None: ...

    async def get(self, phase_run_id: str) -> "PhaseRunRecord | None": ...

    async def list(self, job_id: str) -> list["PhaseRunRecord"]: ...

    async def legacy_status(self, phase_run_id: str) -> str | None: ...


class AttemptRepository(Protocol):
    """Immutable attempt identity and append-only outcome evidence."""

    async def create(self, attempt: "AttemptRecord", *, transaction: Transaction) -> None: ...

    async def link_successor(
        self,
        predecessor_attempt_id: str,
        successor: "AttemptRecord",
        *,
        transaction: Transaction,
    ) -> None: ...

    async def get(self, attempt_id: str) -> "AttemptRecord | None": ...

    async def list(self, phase_run_id: str) -> list["AttemptRecord"]: ...

    async def append_outcome(self, outcome: "AttemptOutcomeRecord", *, transaction: Transaction) -> None: ...

    async def list_outcomes(self, attempt_id: str) -> list["AttemptOutcomeRecord"]: ...


class IdempotencyRepository(Protocol):
    """Atomic operation reservation and canonical-result authority."""

    async def reserve(
        self,
        candidate: "IdempotencyRecord",
        *,
        transaction: Transaction,
        now: datetime,
    ) -> "IdempotencyReservation": ...

    async def finalize(
        self,
        *,
        idempotency_key: str,
        identity_digest: str,
        owner_id: str,
        result_digest: str,
        result_payload: dict[str, Any] | None,
        transaction: Transaction,
        now: datetime,
    ) -> "IdempotencyRecord": ...

    async def get(self, idempotency_key: str) -> "IdempotencyRecord | None": ...

    async def list(
        self,
        *,
        operation_id: str | None = None,
        status: str | None = None,
        limit: int = 1000,
    ) -> list["IdempotencyRecord"]: ...


class RetryScheduleRepository(Protocol):
    """Durable retry schedule and restart-safe eligibility state."""

    async def create(self, schedule: "RetrySchedule", *, transaction: Transaction) -> "RetrySchedule": ...

    async def get(self, schedule_id: str) -> "RetrySchedule | None": ...

    async def list_due(self, *, now: datetime, limit: int = 100) -> list["RetrySchedule"]: ...

    async def list_for_attempt(self, attempt_id: str, *, limit: int = 100) -> list["RetrySchedule"]: ...

    async def claim_due(
        self,
        schedule_id: str,
        *,
        owner_id: str,
        now: datetime,
        transaction: Transaction,
    ) -> "RetrySchedule | None": ...

    async def cancel(
        self,
        schedule_id: str,
        *,
        reason_code: str,
        now: datetime,
        transaction: Transaction,
    ) -> "RetrySchedule | None": ...

    async def complete(
        self,
        schedule_id: str,
        *,
        owner_id: str,
        now: datetime,
        transaction: Transaction,
    ) -> "RetrySchedule | None": ...


class RecoveryDecisionRepository(Protocol):
    """Write-once startup recovery decisions keyed by attempt identity."""

    async def create_or_get(
        self,
        decision: "RecoveryDecision",
        *,
        transaction: Transaction,
    ) -> tuple["RecoveryDecision", bool]: ...

    async def get(self, decision_id: str) -> "RecoveryDecision | None": ...

    async def get_for_attempt(self, attempt_id: str) -> "RecoveryDecision | None": ...

    async def list(
        self,
        *,
        job_id: str | None = None,
        disposition: str | None = None,
        limit: int = 1000,
    ) -> list["RecoveryDecision"]: ...


class ClaimRepository(Protocol):
    """Durable attempt claims and append-only lease observations."""

    async def get(self, claim_id: str) -> "JobClaim | None": ...

    async def get_active_for_attempt(self, attempt_id: str) -> "JobClaim | None": ...

    async def list_for_attempt(self, attempt_id: str, *, limit: int = 100) -> list["JobClaim"]: ...

    async def list_for_owner(
        self,
        owner_id: str,
        *,
        active_only: bool = False,
        limit: int = 100,
    ) -> list["JobClaim"]: ...

    async def next_generation(self, attempt_id: str, *, transaction: Transaction) -> int: ...

    async def create(self, claim: "JobClaim", *, transaction: Transaction) -> "JobClaim": ...

    async def renew(
        self,
        claim_id: str,
        *,
        owner_id: str,
        fencing_generation: int,
        fencing_token: str,
        expected_state_version: int,
        now: datetime,
        lease_expires_at: datetime,
        transaction: Transaction,
    ) -> "JobClaim | None": ...

    async def release(
        self,
        authority: "ClaimAuthority",
        *,
        now: datetime,
        reason: str,
        final_state: str,
        transaction: Transaction,
    ) -> "JobClaim | None": ...

    async def expire(
        self,
        claim_id: str,
        *,
        now: datetime,
        reason: str,
        final_state: str,
        expected_generation: int | None = None,
        transaction: Transaction,
    ) -> "JobClaim | None": ...

    async def next_heartbeat_sequence(self, claim_id: str, *, transaction: Transaction) -> int: ...

    async def append_heartbeat(self, heartbeat: "ClaimHeartbeatRecord", *, transaction: Transaction) -> None: ...

    async def list_heartbeats(self, claim_id: str, *, limit: int = 100) -> list["ClaimHeartbeatRecord"]: ...

    async def authorize(
        self,
        authority: "ClaimAuthority",
        *,
        now: datetime,
        transaction: Transaction,
    ) -> "ClaimAuthorization": ...

    async def record_failure(
        self,
        authority: "ClaimAuthority",
        *,
        now: datetime,
        code: str,
        outcome: str,
        transaction: Transaction,
    ) -> None: ...


class WorkResultRepository(Protocol):
    """Append-only coordinator evidence for one backend result identity."""

    async def get_exact(self, work_id: str, result_digest: str) -> "WorkResultEvidence | None": ...

    async def list_by_work(self, work_id: str, *, limit: int = 100) -> list["WorkResultEvidence"]: ...

    async def append(self, evidence: "WorkResultEvidence", *, transaction: Transaction) -> "WorkResultEvidence": ...


class WorkItemRepository(Protocol):
    """Bounded durable phase-local plans, claims, and item observations."""

    async def create_plan(self, plan: object, *, transaction: Transaction) -> bool: ...

    async def get_plan(self, phase_run_id: str) -> object | None: ...

    async def get(self, work_item_id: str) -> "WorkItemRecord | None": ...

    async def list_phase(
        self,
        phase_run_id: str,
        *,
        state: str | None = None,
        limit: int = 100,
        after_ordinal: int | None = None,
    ) -> list["WorkItemRecord"]: ...

    async def list_ready(
        self,
        phase_run_id: str,
        *,
        limit: int = 100,
        after_ordinal: int | None = None,
        now: datetime | None = None,
    ) -> list["WorkItemRecord"]: ...

    async def claim(
        self,
        work_item_id: str,
        *,
        owner: str,
        claim_token: str,
        attempt_id: str,
        lease_seconds: int,
        expected_state_version: int | None = None,
        transaction: Transaction,
    ) -> "WorkItemRecord | None": ...

    async def finish(
        self,
        work_item_id: str,
        *,
        owner: str,
        claim_token: str,
        state: str,
        result_ref: str | None = None,
        result_digest: str | None = None,
        expected_state_version: int | None = None,
        retry: bool = False,
        transaction: Transaction,
    ) -> "WorkItemRecord | None": ...

    async def release(
        self,
        work_item_id: str,
        *,
        owner: str,
        claim_token: str,
        expected_state_version: int | None = None,
        transaction: Transaction,
    ) -> "WorkItemRecord | None": ...

    async def reclaim_expired(
        self,
        *,
        phase_run_id: str | None = None,
        now: datetime | None = None,
        limit: int = 100,
        transaction: Transaction,
    ) -> int: ...


class IntakeRepository(Protocol):
    """Registered-source, generation, and occurrence persistence authority."""

    async def create_source_root(self, source_root: "SourceRoot", *, transaction: Transaction) -> None: ...

    async def get_source_root(self, source_root_id: str) -> "SourceRoot | None": ...

    async def create_generation(self, generation: "IntakeGeneration", *, transaction: Transaction) -> None: ...

    async def get_generation(self, generation_id: str) -> "IntakeGeneration | None": ...

    async def has_superseding_generation(self, source_root_id: str, generation_id: str) -> bool: ...

    async def update_generation(self, generation: "IntakeGeneration", *, transaction: Transaction) -> None: ...

    async def append_occurrence(self, occurrence: "ArtifactOccurrence", *, transaction: Transaction) -> None: ...

    async def get_occurrence(self, occurrence_id: str) -> "ArtifactOccurrence | None": ...

    async def list_occurrences(self, generation_id: str) -> list["ArtifactOccurrence"]: ...

    def iter_occurrences(self, generation_id: str) -> AsyncIterator["ArtifactOccurrence"]: ...


class ContentRepository(Protocol):
    """Persistent content identity and occurrence-read provenance authority."""

    async def get_identity(self, content_id: str) -> "ContentIdentity | None": ...

    async def get_identity_by_digest(self, algorithm: str, digest: str) -> "ContentIdentity | None": ...

    async def create_or_get_identity(
        self,
        identity: "ContentIdentity",
        *,
        transaction: Transaction,
    ) -> "ContentIdentity": ...

    async def get_occurrence_link(self, occurrence_id: str, attempt_id: str) -> "OccurrenceContentLink | None": ...

    async def append_occurrence_link(
        self,
        link: "OccurrenceContentLink",
        *,
        transaction: Transaction,
    ) -> None: ...

    async def list_occurrence_links(self, occurrence_id: str) -> list["OccurrenceContentLink"]: ...

    async def list_occurrence_links_by_content(
        self,
        content_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
        algorithm_version: str | None = None,
        config_digest: str | None = None,
    ) -> "OccurrenceContentLinkPage": ...

    async def update_managed_status(
        self,
        content_id: str,
        *,
        blob_retained: bool,
        replayable: bool,
        transaction: Transaction,
    ) -> "ContentIdentity": ...


class BlobRepository(Protocol):
    """Durable provider provenance, reference, lease, and quota authority."""

    async def get(self, content_id: str, *, provider: str = "local") -> "BlobRecord | None": ...

    async def upsert(self, record: "BlobRecord", *, transaction: Transaction) -> "BlobRecord": ...

    async def observe(self, observation: "BlobObservation", *, transaction: Transaction) -> "BlobRecord | None": ...

    async def reserve(
        self,
        content_id: str,
        provider: str,
        size_bytes: int,
        *,
        limits: tuple["QuotaLimit", ...] = (),
        ttl_seconds: int = 900,
        transaction: Transaction,
    ) -> "QuotaDecision": ...

    async def finalize_reservation(
        self,
        reservation_id: str,
        *,
        committed: bool,
        actual_size: int | None = None,
        transaction: Transaction,
    ) -> None: ...

    async def reconcile_reservations(self, *, transaction: Transaction, now: datetime | None = None) -> int: ...

    async def add_reference(
        self,
        content_id: str,
        provider: str,
        *,
        reference_id: str,
        owner_id: str,
        reference_kind: str,
        transaction: Transaction,
    ) -> "BlobRecord": ...

    async def release_reference(self, reference_id: str, *, transaction: Transaction) -> "BlobRecord | None": ...

    async def acquire_lease(
        self,
        content_id: str,
        provider: str,
        *,
        owner_id: str,
        ttl_seconds: int,
        transaction: Transaction,
    ) -> "BlobLease": ...

    async def release_lease(self, lease_id: str, *, transaction: Transaction) -> "BlobRecord | None": ...

    async def list(self, *, provider: str | None = None, status: str | None = None, limit: int = 1000) -> list["BlobRecord"]: ...


class RetentionRepository(Protocol):
    """Durable retention policy, hold, plan, and cleanup evidence authority."""

    async def upsert_object(self, record: "RetentionObject", *, transaction: Transaction) -> None: ...

    async def get_object(self, object_id: str) -> "RetentionObject | None": ...

    async def list_objects(self, *, limit: int = 1000) -> list["RetentionObject"]: ...

    async def update_object_status(
        self,
        object_id: str,
        *,
        status: str,
        transaction: Transaction,
    ) -> "RetentionObject | None": ...

    async def add_hold(self, hold: "RetentionHold", *, transaction: Transaction) -> None: ...

    async def release_hold(self, hold_id: str, *, released_at: datetime, transaction: Transaction) -> "RetentionHold | None": ...

    async def list_holds(self, object_id: str, *, active_only: bool = True) -> list["RetentionHold"]: ...

    async def save_policy(self, policy: "RetentionPolicy", *, transaction: Transaction) -> None: ...

    async def get_policy(self, policy_digest: str) -> "RetentionPolicy | None": ...

    async def create_plan(
        self,
        plan: "RetentionPlan",
        items: tuple["RetentionPlanItem", ...],
        *,
        transaction: Transaction,
    ) -> None: ...

    async def get_plan(self, plan_id: str) -> "RetentionPlan | None": ...

    async def list_plan_items(self, plan_id: str) -> list["RetentionPlanItem"]: ...

    async def update_plan(self, plan: "RetentionPlan", *, transaction: Transaction) -> None: ...

    async def update_plan_item(self, item: "RetentionPlanItem", *, transaction: Transaction) -> None: ...

    async def next_attempt_number(self, item_id: str) -> int: ...

    async def append_attempt(self, attempt: "CleanupAttempt", *, transaction: Transaction) -> None: ...

    async def update_attempt(self, attempt: "CleanupAttempt", *, transaction: Transaction) -> None: ...

    async def append_tombstone(self, tombstone: "RetentionTombstone", *, transaction: Transaction) -> None: ...

    async def list_attempts(self, *, item_id: str | None = None, limit: int = 1000) -> list["CleanupAttempt"]: ...


class TransitionRepository(Protocol):
    """Compare-and-set lifecycle mutations and bounded transition audit."""

    async def apply(
        self,
        command: "TransitionCommand",
        *,
        transaction: Transaction,
        allow_parallel_attempts: bool = False,
    ) -> TransitionReceipt: ...

    async def list(self, entity_id: str, *, limit: int = 1000) -> list[dict[str, Any]]: ...


class WorkspaceRepository(Protocol):
    """Durable attempt-owned workspace lifecycle records."""

    async def create(self, workspace: "WorkspaceRecord", *, transaction: Transaction) -> None: ...

    async def update(self, workspace: "WorkspaceRecord", *, transaction: Transaction) -> None: ...

    async def get(self, workspace_id: str) -> "WorkspaceRecord | None": ...

    async def get_for_attempt(self, attempt_id: str) -> "WorkspaceRecord | None": ...

    async def list(
        self,
        *,
        status: str | None = None,
        limit: int = 1000,
    ) -> list["WorkspaceRecord"]: ...


class DerivationRepository(Protocol):
    """Immutable parent-to-child materialization lineage authority."""

    async def append(self, derivation: "DerivationRecord", *, transaction: Transaction) -> None: ...

    async def get(self, derivation_id: str) -> "DerivationRecord | None": ...

    async def list_by_parent(self, parent_content_id: str, *, limit: int = 1000, offset: int = 0) -> list["DerivationRecord"]: ...

    async def list_by_child(self, child_content_id: str, *, limit: int = 1000, offset: int = 0) -> list["DerivationRecord"]: ...

    async def list_by_attempt(self, attempt_id: str, *, limit: int = 1000, offset: int = 0) -> list["DerivationRecord"]: ...

    async def verify_lineage(self) -> int: ...


class StructuralReuseRepository(Protocol):
    """Immutable provenance for exact-key structural report reuse."""

    async def append(self, record: "StructuralReuseRecord", *, transaction: Transaction) -> None: ...

    async def get(self, reuse_id: str) -> "StructuralReuseRecord | None": ...

    async def list_by_report(self, report_id: str, *, limit: int = 1000, offset: int = 0) -> list["StructuralReuseRecord"]: ...

    async def list_by_attempt(self, attempt_id: str, *, limit: int = 1000, offset: int = 0) -> list["StructuralReuseRecord"]: ...


class DeterministicResultRepository(Protocol):
    """Exact-key reusable result evidence and current-attempt decisions."""

    async def append(self, record: "DeterministicResultRecord", *, transaction: Transaction) -> "DeterministicResultRecord": ...

    async def get(self, result_id: str) -> "DeterministicResultRecord | None": ...

    async def find_by_key(self, reuse_key: str, *, limit: int = 100, offset: int = 0) -> list["DeterministicResultRecord"]: ...

    async def invalidate(
        self,
        result_id: str,
        *,
        reason: str,
        incident: bool = False,
        transaction: Transaction,
    ) -> "DeterministicResultRecord | None": ...

    async def record_decision(self, use: "DeterministicReuseUse", *, transaction: Transaction) -> "DeterministicReuseUse": ...

    async def list_decisions(
        self,
        *,
        attempt_id: str | None = None,
        reuse_key: str | None = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> list["DeterministicReuseUse"]: ...


class ResourceBudgetRepository(Protocol):
    """Durable hierarchical resource reservation and accounting authority."""

    async def upsert_policy(self, policy: "BudgetPolicy", *, transaction: Transaction) -> "BudgetPolicy": ...

    async def get_policy(self, scope: "BudgetScope") -> "BudgetPolicy | None": ...

    async def list_policies(self) -> list["BudgetPolicy"]: ...

    async def reserve(
        self,
        reservation: "BudgetReservation",
        *,
        policies: tuple["BudgetPolicy", ...],
        transaction: Transaction,
    ) -> "BudgetDecision": ...

    async def commit(
        self,
        reservation_id: str,
        *,
        owner_id: str,
        used: dict[str, float],
        now: datetime,
        transaction: Transaction,
    ) -> "BudgetDecision": ...

    async def release(
        self,
        reservation_id: str,
        *,
        owner_id: str,
        now: datetime,
        transaction: Transaction,
    ) -> "BudgetDecision": ...

    async def reconcile(
        self,
        *,
        live_owner_ids: frozenset[str],
        now: datetime,
        transaction: Transaction,
    ) -> "BudgetReconciliation": ...

    async def status(
        self,
        scopes: tuple["BudgetScope", ...],
        *,
        limit: int = 1000,
    ) -> list["BudgetScopeStatus"]: ...


class FindingRepository(Protocol):
    """Immutable normalized analyzer observations and typed relationships."""

    async def append(
        self,
        finding: "AnalysisFinding",
        *,
        transaction: Transaction,
    ) -> "AnalysisFinding": ...

    async def append_many(
        self,
        findings: tuple["AnalysisFinding", ...] | list["AnalysisFinding"],
        *,
        transaction: Transaction,
    ) -> tuple["AnalysisFinding", ...]: ...

    async def get(self, finding_id: str) -> "AnalysisFinding | None": ...

    async def list(
        self,
        *,
        job_id: str | None = None,
        phase_run_id: str | None = None,
        attempt_id: str | None = None,
        input_content_ref: str | None = None,
        source_occurrence_id: str | None = None,
        subject_ref: str | None = None,
        include_superseded: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> "AnalysisFindingPage": ...

    async def list_by_attempt(
        self,
        attempt_id: str,
        *,
        include_superseded: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> "AnalysisFindingPage": ...

    async def list_by_content(
        self,
        input_content_ref: str,
        *,
        include_superseded: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> "AnalysisFindingPage": ...

    async def verify(self, finding_id: str) -> "AnalysisFinding": ...


class EvidenceRepository(Protocol):
    """Immutable provenance-complete evidence and current-policy views."""

    async def append(
        self,
        record: "EvidenceRecord",
        *,
        transaction: Transaction,
    ) -> "EvidenceRecord": ...

    async def append_many(
        self,
        records: tuple["EvidenceRecord", ...] | list["EvidenceRecord"],
        *,
        transaction: Transaction,
    ) -> tuple["EvidenceRecord", ...]: ...

    async def get(self, evidence_id: str) -> "EvidenceRecord | None": ...

    async def list(
        self,
        *,
        subject_kind: str | None = None,
        subject_ref: str | None = None,
        include_superseded: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple["EvidenceRecord", ...]: ...

    async def list_by_subject(
        self,
        subject_kind: str,
        subject_ref: str,
        *,
        include_superseded: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple["EvidenceRecord", ...]: ...

    async def has_successor(self, evidence_id: str) -> bool: ...

    async def is_current(self, evidence_id: str, *, now: datetime | None = None) -> bool: ...

    async def verify(self, evidence_id: str, *, require_current_sources: bool = False) -> "EvidenceRecord": ...

    async def assert_current(self, evidence_id: str) -> "EvidenceRecord": ...


class ReviewRepository(Protocol):
    """Guarded promotion-decision history and one-current-head authority."""

    async def get(self, decision_id: str) -> "PromotionDecision | None": ...

    async def get_by_command(self, command_id: str) -> "PromotionDecision | None": ...

    async def get_current(
        self,
        *,
        subject_kind: str,
        subject_ref: str,
        policy_id: str,
        policy_scope: str,
    ) -> "PromotionDecision | None": ...

    async def list_history(
        self,
        *,
        subject_kind: str,
        subject_ref: str,
        policy_id: str,
        policy_scope: str,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple["PromotionDecision", ...]: ...

    async def append_guarded(
        self,
        decision: "PromotionDecision",
        *,
        expected_current_decision_id: str | None,
        expected_lifecycle_version: int,
        transaction: Transaction,
    ) -> tuple["PromotionDecision", bool]: ...


class PublicationRepository(Protocol):
    """Durable publication intents, fenced attempts, effects, and lineage."""

    async def create_or_get_request(
        self,
        request: "PublicationRequest",
        *,
        transaction: Transaction,
    ) -> tuple["PublicationRequest", bool]: ...

    async def get_request(self, request_id: str) -> "PublicationRequest | None": ...

    async def list_requests(self, job_id: str, *, limit: int = 1000) -> tuple["PublicationRequest", ...]: ...

    async def get_request_by_idempotency(self, idempotency_key: str) -> "PublicationRequest | None": ...

    async def create_attempt(
        self,
        attempt: "PublicationAttempt",
        *,
        transaction: Transaction,
        reason_code: str = "attempt_planned",
    ) -> "PublicationAttempt": ...

    async def get_attempt(self, attempt_id: str) -> "PublicationAttempt | None": ...

    async def list_attempts(self, request_id: str, *, limit: int = 1000) -> tuple["PublicationAttempt", ...]: ...

    async def list_unresolved_attempts(self, *, limit: int = 1000) -> tuple["PublicationAttempt", ...]: ...

    async def transition_attempt(
        self,
        attempt: "PublicationAttempt",
        *,
        expected_state_version: int,
        transaction: Transaction,
        reason_code: str,
    ) -> "PublicationAttempt": ...

    async def get_publication(self, publication_id: str) -> "DestinationPublication | None": ...

    async def get_publication_by_idempotency(self, idempotency_key: str) -> "DestinationPublication | None": ...

    async def create_publication(
        self,
        publication: "DestinationPublication",
        *,
        transaction: Transaction,
    ) -> "DestinationPublication": ...

    async def list_events(self, attempt_id: str, *, limit: int = 1000) -> tuple[dict[str, Any], ...]: ...

    async def forward_lineage(self, content_id: str, *, limit: int = 100) -> tuple[dict[str, Any], ...]: ...

    async def reverse_lineage(self, publication_id: str) -> dict[str, Any] | None: ...


class WebhookRepository(Protocol):
    """Durable webhook policy, delivery identity, and bounded attempt evidence."""

    async def create_subscription(
        self,
        subscription: "WebhookSubscription",
        *,
        transaction: Transaction,
    ) -> "WebhookSubscription": ...

    async def get_subscription(self, subscription_id: str) -> "WebhookSubscription | None": ...

    async def list_subscriptions(
        self,
        *,
        status: str | None = "active",
        limit: int = 1000,
    ) -> tuple["WebhookSubscription", ...]: ...

    async def update_subscription(
        self,
        subscription: "WebhookSubscription",
        *,
        transaction: Transaction,
    ) -> "WebhookSubscription": ...

    async def create_or_get_delivery(
        self,
        delivery: "WebhookDelivery",
        *,
        transaction: Transaction,
    ) -> tuple["WebhookDelivery", bool]: ...

    async def get_delivery(self, delivery_id: str) -> "WebhookDelivery | None": ...

    async def update_delivery(
        self,
        delivery: "WebhookDelivery",
        *,
        transaction: Transaction,
    ) -> "WebhookDelivery": ...

    async def create_attempt(
        self,
        attempt: "WebhookDeliveryAttempt",
        *,
        transaction: Transaction,
    ) -> "WebhookDeliveryAttempt": ...

    async def update_attempt(
        self,
        attempt: "WebhookDeliveryAttempt",
        *,
        transaction: Transaction,
    ) -> "WebhookDeliveryAttempt": ...

    async def list_attempts(
        self,
        delivery_id: str,
        *,
        limit: int = 1000,
    ) -> tuple["WebhookDeliveryAttempt", ...]: ...


class StructuralRepository(Protocol):
    """Immutable exact-byte structural report and manifest authority."""

    async def append(self, report: "StructuralReport", *, transaction: Transaction) -> "StructuralReport": ...

    async def get(self, report_id: str, *, include_members: bool = False) -> "StructuralReport | None": ...

    async def get_by_reuse_key(self, reuse_key: str, *, include_members: bool = False) -> "StructuralReport | None": ...

    async def has_superseding(self, report_id: str) -> bool: ...

    async def list_by_parent(self, parent_content_id: str, *, limit: int = 100, offset: int = 0) -> list["StructuralReport"]: ...

    async def list_members(self, report_id: str, *, limit: int = 100, offset: int = 0) -> "StructuralMemberPage": ...

    async def verify(self, report_id: str) -> "StructuralReport": ...


class ExtractionRepository(Protocol):
    """Immutable extraction attempts and deterministic output-manifest authority."""

    async def append(
        self,
        record: "ExtractionRecord",
        outputs: tuple["ExtractionOutput", ...] = (),
        *,
        transaction: Transaction,
    ) -> "ExtractionRecord": ...

    async def get(self, extraction_id: str) -> "ExtractionRecord | None": ...

    async def get_with_outputs(
        self,
        extraction_id: str,
        *,
        limit: int = 1000,
    ) -> tuple["ExtractionRecord", tuple["ExtractionOutput", ...]] | None: ...

    async def list_outputs(
        self,
        extraction_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> "ExtractionOutputPage": ...

    async def get_output(self, output_id: str) -> "ExtractionOutput | None": ...

    async def list_outputs_by_child(
        self,
        child_content_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list["ExtractionOutput"]: ...

    async def list_outputs_by_derivation(
        self,
        derivation_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list["ExtractionOutput"]: ...

    async def list_by_parent(
        self,
        parent_content_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list["ExtractionRecord"]: ...

    async def list_by_attempt(
        self,
        attempt_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list["ExtractionRecord"]: ...

    async def verify(self, extraction_id: str) -> "ExtractionRecord": ...


class StateStore(Protocol):
    """The sole persistence authority exposed to lifecycle services."""

    @property
    def capabilities(self) -> StoreCapabilities: ...

    @property
    def jobs(self) -> JobRepository: ...

    @property
    def phases(self) -> PhaseRepository: ...

    @property
    def progress(self) -> ProgressRepository: ...

    @property
    def controls(self) -> ControlRequestRepository: ...

    @property
    def commands(self) -> CommandRepository: ...

    @property
    def checkpoints(self) -> CheckpointRepository: ...

    @property
    def events(self) -> EventRepository: ...

    @property
    def durable_events(self) -> DurableEventRepository: ...

    @property
    def phase_runs(self) -> PhaseRunRepository: ...

    @property
    def attempts(self) -> AttemptRepository: ...

    @property
    def idempotency(self) -> IdempotencyRepository: ...

    @property
    def retry_schedules(self) -> RetryScheduleRepository: ...

    @property
    def recovery_decisions(self) -> "RecoveryDecisionRepository": ...

    @property
    def claims(self) -> ClaimRepository: ...

    @property
    def work_results(self) -> WorkResultRepository: ...

    @property
    def work_items(self) -> WorkItemRepository: ...

    @property
    def intake(self) -> IntakeRepository: ...

    @property
    def content(self) -> ContentRepository: ...

    @property
    def blobs(self) -> BlobRepository: ...

    @property
    def transitions(self) -> TransitionRepository: ...

    @property
    def workspaces(self) -> WorkspaceRepository: ...

    @property
    def derivations(self) -> DerivationRepository: ...

    @property
    def structures(self) -> StructuralRepository: ...

    @property
    def extractions(self) -> ExtractionRepository: ...

    @property
    def reuses(self) -> StructuralReuseRepository: ...

    @property
    def deterministic_results(self) -> DeterministicResultRepository: ...

    @property
    def resource_budgets(self) -> ResourceBudgetRepository: ...

    @property
    def findings(self) -> FindingRepository: ...

    @property
    def evidence(self) -> EvidenceRepository: ...

    @property
    def reviews(self) -> ReviewRepository: ...

    @property
    def publications(self) -> PublicationRepository: ...

    @property
    def webhooks(self) -> WebhookRepository: ...

    @property
    def retention(self) -> RetentionRepository: ...

    def transaction(self) -> AsyncContextManager[Transaction]:
        """Return one store-owned transaction context; nesting is explicit."""
        ...

    async def connect(self) -> None: ...

    async def close(self) -> None: ...


__all__ = [
    "DurableEventRepository",
    "EventRepository",
    "AttemptRepository",
    "IdempotencyRepository",
    "RetryScheduleRepository",
    "RecoveryDecisionRepository",
    "ClaimRepository",
    "WorkResultRepository",
    "WorkItemRepository",
    "ContentRepository",
    "BlobRepository",
    "RetentionRepository",
    "ControlRequestRepository",
    "CommandRepository",
    "CheckpointRepository",
    "IntakeRepository",
    "JobRepository",
    "PhaseRepository",
    "ProgressRepository",
    "PhaseRunRepository",
    "StateStore",
    "StoreCapabilities",
    "Transaction",
    "TransitionReceipt",
    "TransitionRepository",
    "StructuralRepository",
    "ExtractionRepository",
    "WorkspaceRepository",
    "DerivationRepository",
    "DeterministicResultRepository",
    "ResourceBudgetRepository",
    "FindingRepository",
    "EvidenceRepository",
    "ReviewRepository",
    "PublicationRepository",
    "WebhookRepository",
    "StructuralReuseRepository",
]
