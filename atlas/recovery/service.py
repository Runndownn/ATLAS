"""Single startup-recovery decision authority for ATLAS."""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
import inspect

from atlas.core.checkpoint_service import CheckpointService, CheckpointValidationContext
from atlas.models.checkpoints import Checkpoint, PhaseCheckpointPolicy, ResumeDecisionKind
from atlas.models.contracts import aware_utc, document_digest
from atlas.models.states import AttemptState
from atlas.persistence.base import StateStore
from atlas.recovery.models import (
    RecoveryDecision,
    RecoveryDisposition,
)
from atlas.recovery.reconcilers import CheckpointEvidence, ReconciliationEvidence, StartupReconciler
from atlas.recovery.registry import OperationSemanticsRegistry
from atlas.recovery.semantics import (
    DEFAULT_OPERATION_SEMANTICS_ID,
    OperationSemantics,
    SemanticsRegistryError,
)
from atlas.status.projection import RecoveryStatusProjection, project_recovery_status


logger = logging.getLogger("atlas.recovery")

STARTUP_RECOVERY_POLICY_ID = "atlas.recovery.startup"
STARTUP_RECOVERY_POLICY_VERSION = "1.0.0"
STARTUP_RECOVERY_POLICY_DIGEST = document_digest(
    {
        "policy_id": STARTUP_RECOVERY_POLICY_ID,
        "policy_version": STARTUP_RECOVERY_POLICY_VERSION,
        "rules": (
            "scan durable lifecycle identities under one StateStore transaction",
            "validate current semantics and checkpoint identity before continuation",
            "treat external or unknown effects as reconciliation-required",
            "persist one immutable decision per attempt before action",
        ),
    }
)

_NONTERMINAL_ATTEMPTS = frozenset({AttemptState.READY.value, AttemptState.RUNNING.value})
_UNRESOLVED_OUTBOX_STATES = frozenset({"pending", "retry", "leased", "dead_letter"})


@dataclass(frozen=True)
class RecoverySummary:
    """Bounded operator-facing result of one startup reconciliation scan."""

    startup_generation: str
    scanned_jobs: int
    scanned_phase_runs: int
    scanned_attempts: int
    nonterminal_attempts: int
    newly_persisted_decisions: int
    decisions: tuple[RecoveryDecision, ...]
    completed_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = "1.0"
    summary_digest: str = field(init=False)

    def __post_init__(self) -> None:
        if not self.startup_generation or len(self.startup_generation) > 128:
            raise ValueError("startup_generation must be a bounded non-empty string")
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
        object.__setattr__(self, "completed_at", aware_utc(self.completed_at, field_name="completed_at"))
        if self.schema_version != "1.0":
            raise ValueError(f"unsupported recovery summary schema {self.schema_version!r}")
        object.__setattr__(self, "summary_digest", document_digest(self._unsigned_dict()))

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
                decision.next_action
                for decision in self.decisions
                if decision.disposition in {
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
            "completed_at": self.completed_at.isoformat(),
            "schema_version": self.schema_version,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            **self._unsigned_dict(),
            "disposition_counts": self.disposition_counts,
            "operator_actions": list(self.operator_actions),
            "decisions": [item.to_dict() for item in self.decisions],
            "summary_digest": self.summary_digest,
        }

    def status_projection(self) -> RecoveryStatusProjection:
        return project_recovery_status(
            self.decisions,
            startup_generation=self.startup_generation,
            scanned_jobs=self.scanned_jobs,
            scanned_phase_runs=self.scanned_phase_runs,
            scanned_attempts=self.scanned_attempts,
            nonterminal_attempts=self.nonterminal_attempts,
            newly_persisted_decisions=self.newly_persisted_decisions,
            projected_at=self.completed_at,
        )


class RecoveryService:
    """Scan and persist deterministic startup dispositions before claims."""

    def __init__(
        self,
        state_store: StateStore,
        *,
        semantics_registry: OperationSemanticsRegistry | None = None,
        reconciler: StartupReconciler | None = None,
        checkpoint_policy_resolver: Callable[[str], PhaseCheckpointPolicy] | None = None,
        child_process_observer: Callable[[str], Any] | None = None,
    ) -> None:
        self._state_store = state_store
        self._semantics = semantics_registry or OperationSemanticsRegistry.builtins()
        self._reconciler = reconciler or StartupReconciler()
        self._checkpoint_policy_resolver = checkpoint_policy_resolver or (lambda _phase: PhaseCheckpointPolicy())
        self._child_process_observer = child_process_observer
        self._last_summary: RecoverySummary | None = None

    @property
    def last_summary(self) -> RecoverySummary | None:
        return self._last_summary

    async def reconcile_startup(self, *, now: datetime | None = None) -> RecoverySummary:
        """Persist one decision for every currently nonterminal attempt.

        The complete scan and decision insertions run under one store-owned
        transaction.  A normal worker claim therefore cannot interleave with
        the snapshot or observe only part of the recovery decision set.
        """

        evaluated_at = aware_utc(now or datetime.now(UTC), field_name="now")
        generation = f"startup-{uuid.uuid4().hex}"
        decisions: list[RecoveryDecision] = []
        newly_persisted = 0
        scanned_jobs = 0
        scanned_phase_runs = 0
        scanned_attempts = 0
        nonterminal_attempts = 0

        async with self._state_store.transaction() as transaction:
            jobs = sorted(await self._state_store.jobs.list(), key=lambda item: item.job_id)
            scanned_jobs = len(jobs)
            outbox_records = await self._unresolved_outbox()
            publication_attempts = await self._state_store.publications.list_unresolved_attempts(limit=1_000)
            for job in jobs:
                phase_runs = sorted(
                    await self._state_store.phase_runs.list(job.job_id),
                    key=lambda item: (item.ordinal, item.phase_run_id),
                )
                scanned_phase_runs += len(phase_runs)
                for phase_run in phase_runs:
                    attempts = sorted(
                        await self._state_store.attempts.list(phase_run.phase_run_id),
                        key=lambda item: (item.ordinal, item.attempt_id),
                    )
                    scanned_attempts += len(attempts)
                    for attempt in attempts:
                        if attempt.state not in _NONTERMINAL_ATTEMPTS:
                            continue
                        nonterminal_attempts += 1
                        existing = await self._state_store.recovery_decisions.get_for_attempt(attempt.attempt_id)
                        if existing is not None:
                            decisions.append(existing)
                            continue
                        evidence = await self._reconcile_attempt(
                            job=job,
                            phase_run=phase_run,
                            attempt=attempt,
                            outbox_records=outbox_records,
                            publication_attempts=publication_attempts,
                        )
                        decision = self._decision(
                            job=job,
                            phase_run=phase_run,
                            attempt=attempt,
                            evidence=evidence,
                            startup_generation=generation,
                            evaluated_at=evaluated_at,
                        )
                        persisted, created = await self._state_store.recovery_decisions.create_or_get(
                            decision,
                            transaction=transaction,
                        )
                        decisions.append(persisted)
                        newly_persisted += int(created)

        summary = RecoverySummary(
            startup_generation=generation,
            scanned_jobs=scanned_jobs,
            scanned_phase_runs=scanned_phase_runs,
            scanned_attempts=scanned_attempts,
            nonterminal_attempts=nonterminal_attempts,
            newly_persisted_decisions=newly_persisted,
            decisions=tuple(sorted(decisions, key=lambda item: (item.job_id, item.phase, item.attempt_id))),
            completed_at=evaluated_at,
        )
        self._last_summary = summary
        logger.info(
            "ATLAS startup recovery reconciled jobs=%d phase_runs=%d attempts=%d nonterminal=%d decisions=%s",
            scanned_jobs,
            scanned_phase_runs,
            scanned_attempts,
            nonterminal_attempts,
            summary.disposition_counts,
        )
        return summary

    async def _unresolved_outbox(self) -> tuple[Mapping[str, Any], ...]:
        rows = await self._state_store.durable_events.list_outbox(limit=10_000)
        return tuple(item for item in rows if item.get("status") in _UNRESOLVED_OUTBOX_STATES)

    async def _reconcile_attempt(
        self,
        *,
        job: Any,
        phase_run: Any,
        attempt: Any,
        outbox_records: tuple[Mapping[str, Any], ...],
        publication_attempts: tuple[Any, ...],
    ) -> ReconciliationEvidence:
        semantics, semantics_error = self._resolve_semantics(phase_run, attempt)
        operation_id = semantics.operation_id if semantics is not None else "legacy.unknown"
        checkpoint = await self._checkpoint_evidence(job=job, phase_run=phase_run, attempt=attempt)
        schedules = await self._state_store.retry_schedules.list_for_attempt(attempt.attempt_id)
        workspace = await self._state_store.workspaces.get_for_attempt(attempt.attempt_id)
        idempotency_records = (
            tuple(await self._state_store.idempotency.list(operation_id=operation_id, limit=10_000))
            if semantics is not None
            else ()
        )
        operation_outbox = outbox_records if operation_id == "outbox:dispatch" else ()
        operation_publications = publication_attempts if operation_id.startswith("publication:") else ()
        pending_controls = await self._state_store.controls.list_pending(
            job_id=job.job_id,
            phase_run_id=phase_run.phase_run_id,
            attempt_id=attempt.attempt_id,
            limit=100,
        )
        work_items = await self._state_store.work_items.list_phase(
            phase_run.phase_run_id,
            limit=4096,
        )
        child_processes = await self._observed_child_processes(attempt.attempt_id)
        return self._reconciler.decide(
            job=job,
            phase_run=phase_run,
            attempt=attempt,
            semantics=semantics,
            semantics_error=semantics_error,
            checkpoint=checkpoint,
            retry_schedules=schedules,
            workspace=workspace,
            idempotency_records=idempotency_records,
            outbox_records=operation_outbox,
            publication_attempts=operation_publications,
            pending_controls=pending_controls,
            work_items=work_items,
            child_processes=child_processes,
        )

    async def _observed_child_processes(self, attempt_id: str) -> tuple[Mapping[str, Any], ...]:
        """Use an explicitly supplied observer; absence is not proof of no process."""

        if self._child_process_observer is None:
            return ()
        observed = self._child_process_observer(attempt_id)
        if inspect.isawaitable(observed):
            observed = await observed
        if observed is None:
            return ()
        return tuple(item for item in observed if isinstance(item, Mapping))

    def _resolve_semantics(self, phase_run: Any, attempt: Any) -> tuple[OperationSemantics | None, str | None]:
        phase_reference = (
            phase_run.operation_semantics_id,
            phase_run.operation_semantics_version,
            phase_run.operation_semantics_digest,
        )
        attempt_reference = (
            attempt.operation_semantics_id,
            attempt.operation_semantics_version,
            attempt.operation_semantics_digest,
        )
        if phase_reference != attempt_reference:
            return None, "semantics.identity_mismatch"
        if phase_run.operation_semantics_id == DEFAULT_OPERATION_SEMANTICS_ID:
            return None, "semantics.legacy_unknown"
        try:
            return self._semantics.resolve_reference(*phase_reference), None
        except (SemanticsRegistryError, ValueError):
            return None, "semantics.stale_or_unregistered"

    async def _checkpoint_evidence(self, *, job: Any, phase_run: Any, attempt: Any) -> CheckpointEvidence:
        candidate: Checkpoint | None = None
        if phase_run.checkpoint_ref:
            candidate = await self._state_store.checkpoints.get(phase_run.checkpoint_ref)
            if candidate is None:
                return CheckpointEvidence(
                    checkpoint_ref=phase_run.checkpoint_ref,
                    reason_code="checkpoint.reference_missing",
                    reason="the phase references a checkpoint that is not present in durable state",
                    evidence_refs=(f"checkpoint:{phase_run.checkpoint_ref}",),
                )
        else:
            candidates = await self._state_store.checkpoints.list(
                job.job_id,
                phase=phase_run.phase,
                phase_run_id=phase_run.phase_run_id,
                attempt_id=attempt.attempt_id,
                include_superseded=False,
                limit=1,
            )
            candidate = candidates[0] if candidates else None
        if candidate is None:
            return CheckpointEvidence(
                reason_code="checkpoint.missing",
                reason="no compatible checkpoint was found for the nonterminal attempt",
                evidence_refs=("checkpoint:none",),
            )
        try:
            policy = self._checkpoint_policy_resolver(phase_run.phase)
            context = CheckpointValidationContext.from_records(phase_run, attempt, policy=policy)
            service = CheckpointService(
                self._state_store,
                validation_context=context,
                policy=policy,
            )
            evaluation = await service.validate(candidate, validation_context=context)
        except (TypeError, ValueError, KeyError) as exc:
            return CheckpointEvidence(
                checkpoint_ref=candidate.checkpoint_id,
                reason_code="checkpoint.validation_error",
                reason=f"checkpoint validation could not establish safe continuation: {exc}",
                evidence_refs=(f"checkpoint:{candidate.checkpoint_id}",),
            )
        valid = evaluation.decision != ResumeDecisionKind.REJECT.value
        return CheckpointEvidence(
            checkpoint_ref=candidate.checkpoint_id,
            valid=valid,
            reason_code="checkpoint.compatible" if valid else "checkpoint.incompatible",
            reason=evaluation.reason,
            evidence_refs=(f"checkpoint:{candidate.checkpoint_id}",),
        )

    @staticmethod
    def _decision(
        *,
        job: Any,
        phase_run: Any,
        attempt: Any,
        evidence: ReconciliationEvidence,
        startup_generation: str,
        evaluated_at: datetime,
    ) -> RecoveryDecision:
        semantics_id = attempt.operation_semantics_id
        operation_id = "legacy.unknown" if semantics_id == DEFAULT_OPERATION_SEMANTICS_ID else semantics_id.replace("atlas.", "", 1).replace(".", ":", 1)
        decision_id = "recovery-" + hashlib.sha256(attempt.attempt_id.encode("utf-8")).hexdigest()
        return RecoveryDecision(
            decision_id=decision_id,
            job_id=job.job_id,
            phase_run_id=phase_run.phase_run_id,
            attempt_id=attempt.attempt_id,
            phase=phase_run.phase,
            phase_state=phase_run.state,
            attempt_state=attempt.state,
            operation_id=operation_id,
            operation_semantics_id=attempt.operation_semantics_id,
            operation_semantics_version=attempt.operation_semantics_version,
            operation_semantics_digest=attempt.operation_semantics_digest,
            policy_id=STARTUP_RECOVERY_POLICY_ID,
            policy_version=STARTUP_RECOVERY_POLICY_VERSION,
            policy_digest=STARTUP_RECOVERY_POLICY_DIGEST,
            disposition=evidence.disposition,
            reason_code=evidence.reason_code,
            reason=evidence.reason,
            evidence_refs=evidence.evidence_refs,
            effect_boundary=evidence.effect_boundary,
            next_action=evidence.next_action,
            checkpoint_ref=evidence.checkpoint_ref,
            startup_generation=startup_generation,
            evaluated_at=evaluated_at,
        )


__all__ = [
    "RecoveryService",
    "RecoverySummary",
    "STARTUP_RECOVERY_POLICY_DIGEST",
    "STARTUP_RECOVERY_POLICY_ID",
    "STARTUP_RECOVERY_POLICY_VERSION",
]
