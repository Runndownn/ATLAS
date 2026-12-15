"""Pure startup-recovery classification over a durable snapshot."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from atlas.recovery.models import RecoveryDisposition, RecoveryEffectBoundary
from atlas.recovery.semantics import OperationSemantics, OperationSemanticsClass


@dataclass(frozen=True)
class CheckpointEvidence:
    """Checkpoint validation result supplied by the persistence-aware service."""

    checkpoint_ref: str | None = None
    valid: bool = False
    reason_code: str = "checkpoint.missing"
    reason: str = "no compatible checkpoint was found"
    evidence_refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReconciliationEvidence:
    """Pure decision output; it contains no lifecycle mutation."""

    disposition: RecoveryDisposition
    reason_code: str
    reason: str
    effect_boundary: RecoveryEffectBoundary
    next_action: str
    evidence_refs: tuple[str, ...] = ()
    checkpoint_ref: str | None = None


@dataclass(frozen=True)
class SubprocessRecoveryEvidence:
    """Typed, conservative observation of a child found during startup.

    ``ownership_proven`` is supplied by the process supervisor or an
    independent observer.  A PID alone is never treated as proof of identity;
    an explicit ``orphaned`` or ``unknown`` state therefore remains a
    reconciliation boundary rather than an automatic cleanup instruction.
    """

    pid: int | str
    state: str = "unknown"
    ownership_proven: bool = False
    work_id: str | None = None
    attempt_id: str | None = None
    fencing_token: str | None = None
    returncode: int | None = None

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "SubprocessRecoveryEvidence":
        if not isinstance(value, Mapping):
            raise TypeError("subprocess recovery evidence must be a mapping")
        return cls(
            pid=value.get("pid", "unknown"),
            state=str(value.get("state", "unknown")),
            ownership_proven=bool(value.get("ownership_proven", False)),
            work_id=value.get("work_id"),
            attempt_id=value.get("attempt_id"),
            fencing_token=value.get("fencing_token"),
            returncode=value.get("returncode"),
        )

    @property
    def classification(self) -> str:
        normalized = self.state.strip().lower()
        if normalized == "orphaned":
            return "orphaned"
        if normalized in {"unknown", "indeterminate"}:
            return "unknown"
        if normalized == "running" and not self.ownership_proven:
            return "ownership_uncertain"
        if normalized == "running":
            return "running"
        return "settled"

    @property
    def evidence_ref(self) -> str:
        return f"process:{self.pid}"

    def to_mapping(self) -> dict[str, Any]:
        return {
            "kind": "isolated_process",
            "pid": self.pid,
            "state": self.state,
            "ownership_proven": self.ownership_proven,
            "work_id": self.work_id,
            "attempt_id": self.attempt_id,
            "fencing_token": self.fencing_token,
            "returncode": self.returncode,
        }


def _dedupe(values: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(value for value in values if value))


def _effect_boundary(operation_id: str, semantics: OperationSemantics | None) -> RecoveryEffectBoundary:
    if operation_id.startswith("publication:"):
        return RecoveryEffectBoundary.PUBLICATION
    if operation_id.startswith("outbox:"):
        return RecoveryEffectBoundary.OUTBOX
    if operation_id == "content:cas_write":
        return RecoveryEffectBoundary.IDEMPOTENCY
    if operation_id == "phase:controlled_extraction":
        return RecoveryEffectBoundary.WORKSPACE
    if semantics is None:
        return RecoveryEffectBoundary.UNKNOWN
    if semantics.classification == OperationSemanticsClass.CHECKPOINT_RESUMABLE.value:
        return RecoveryEffectBoundary.CHECKPOINT
    if semantics.classification in {
        OperationSemanticsClass.EXTERNALLY_RECONCILABLE_SIDE_EFFECT.value,
        OperationSemanticsClass.IDEMPOTENT_SIDE_EFFECT.value,
    }:
        return RecoveryEffectBoundary.UNKNOWN
    return RecoveryEffectBoundary.NONE


class StartupReconciler:
    """Classify one nonterminal attempt using only supplied durable facts."""

    def decide(
        self,
        *,
        job: Any,
        phase_run: Any,
        attempt: Any,
        semantics: OperationSemantics | None,
        semantics_error: str | None,
        checkpoint: CheckpointEvidence,
        retry_schedules: Iterable[Any] = (),
        workspace: Any | None = None,
        idempotency_records: Iterable[Any] = (),
        outbox_records: Iterable[Mapping[str, Any]] = (),
        publication_attempts: Iterable[Any] = (),
        pending_controls: Iterable[Any] = (),
        work_items: Iterable[Any] = (),
        child_processes: Iterable[Mapping[str, Any]] = (),
    ) -> ReconciliationEvidence:
        """Return a conservative disposition without changing state."""

        job_state = str(getattr(job, "lifecycle_state", getattr(job, "status", "unknown")))
        phase_state = str(getattr(phase_run, "state", "unknown"))
        base_refs = [
            f"job:{job.job_id}",
            f"phase_run:{phase_run.phase_run_id}",
            f"attempt:{attempt.attempt_id}",
        ]
        boundary = _effect_boundary(
            semantics.operation_id if semantics is not None else "legacy.unknown",
            semantics,
        )

        controls = tuple(pending_controls)
        control_refs = [f"control:{item.request_id}" for item in controls]
        if any(getattr(item, "action", None) == "cancel" for item in controls):
            return ReconciliationEvidence(
                RecoveryDisposition.CANCELLED,
                "control.cancel_pending",
                "a pending durable cancellation targets this attempt; recovery must not claim work",
                boundary,
                "let the control service apply the cancellation and settle the attempt",
                _dedupe((*base_refs, *control_refs)),
                checkpoint.checkpoint_ref,
            )
        if any(getattr(item, "action", None) == "pause" for item in controls):
            return ReconciliationEvidence(
                RecoveryDisposition.PAUSED,
                "control.pause_pending",
                "a pending durable pause targets this attempt; recovery is held",
                boundary,
                "let the control service apply the pause before any recovery claim",
                _dedupe((*base_refs, *control_refs)),
                checkpoint.checkpoint_ref,
            )
        if controls:
            return ReconciliationEvidence(
                RecoveryDisposition.BLOCKED,
                "control.pending",
                "a pending lifecycle control request prevents an automatic recovery decision",
                boundary,
                "apply or reject the pending control request before continuing recovery",
                _dedupe((*base_refs, *control_refs)),
                checkpoint.checkpoint_ref,
            )

        process_evidence = tuple(
            SubprocessRecoveryEvidence.from_mapping(item)
            for item in child_processes
            if isinstance(item, Mapping)
        )
        process_refs = [item.evidence_ref for item in process_evidence]
        orphaned_processes = tuple(item for item in process_evidence if item.classification == "orphaned")
        if orphaned_processes:
            return ReconciliationEvidence(
                RecoveryDisposition.RECONCILIATION_REQUIRED,
                "process.orphaned",
                "startup observed a child explicitly marked orphaned; its owner and effects are not established",
                RecoveryEffectBoundary.UNKNOWN,
                "fence the stale owner and reconcile process exit and effect evidence before cleanup or retry",
                _dedupe((*base_refs, *process_refs)),
                checkpoint.checkpoint_ref,
            )
        unknown_processes = tuple(item for item in process_evidence if item.classification == "unknown")
        if unknown_processes:
            return ReconciliationEvidence(
                RecoveryDisposition.RECONCILIATION_REQUIRED,
                "process.identity_unknown",
                "startup observed a child whose lifecycle or ownership cannot be identified",
                RecoveryEffectBoundary.UNKNOWN,
                "retain the process evidence and establish identity, fence, and effect outcome before continuing",
                _dedupe((*base_refs, *process_refs)),
                checkpoint.checkpoint_ref,
            )
        uncertain_processes = tuple(
            item
            for item in process_evidence
            if item.classification in {"ownership_uncertain", "running"}
        )
        if uncertain_processes:
            return ReconciliationEvidence(
                RecoveryDisposition.RECONCILIATION_REQUIRED,
                "process.ownership_uncertain",
                "an observable child process is not proven to be settled or owned by the current recovery decision",
                RecoveryEffectBoundary.UNKNOWN,
                "inspect the child process identity, fence the stale owner, and retain its exit/effect evidence",
                _dedupe((*base_refs, *process_refs)),
                checkpoint.checkpoint_ref,
            )

        item_refs = [
            f"work_item:{item.item.work_item_id}"
            for item in work_items
            if getattr(getattr(item, "item", None), "work_item_id", None)
        ]
        active_items = tuple(
            item
            for item in work_items
            if getattr(getattr(item, "item", None), "state", None) == "running"
            or getattr(item, "claimed", False)
        )
        if active_items:
            return ReconciliationEvidence(
                RecoveryDisposition.RECONCILIATION_REQUIRED,
                "work_item.claim_uncertain",
                "a phase work item retains an active or fenced claim across startup",
                RecoveryEffectBoundary.UNKNOWN,
                "fence the prior work-item owner and reconcile its result before reclaiming the item",
                _dedupe((*base_refs, *item_refs)),
                checkpoint.checkpoint_ref,
            )

        if job_state in {"cancel_requested", "cancelled"}:
            return ReconciliationEvidence(
                RecoveryDisposition.CANCELLED,
                "control.cancel_requested",
                "startup observed a durable cancellation boundary; no recovery action may start",
                boundary,
                "retain the cancellation boundary and let the lifecycle coordinator settle the attempt",
                _dedupe((*base_refs, "control:cancel_requested")),
                checkpoint.checkpoint_ref,
            )
        if job_state in {"pause_requested", "paused"}:
            return ReconciliationEvidence(
                RecoveryDisposition.PAUSED,
                "control.pause_requested",
                "startup observed a durable pause boundary; recovery is held",
                boundary,
                "retain the pause boundary; operator resume is required before claiming work",
                _dedupe((*base_refs, "control:pause_requested")),
                checkpoint.checkpoint_ref,
            )
        if phase_state in {"succeeded", "failed", "cancelled", "skipped", "blocked", "degraded"}:
            return ReconciliationEvidence(
                RecoveryDisposition.BLOCKED,
                "lifecycle.phase_attempt_mismatch",
                "a nonterminal attempt is attached to a terminal phase; automatic recovery would cross a lifecycle boundary",
                RecoveryEffectBoundary.UNKNOWN,
                "freeze the attempt and reconcile the phase/attempt lifecycle records",
                _dedupe((*base_refs, f"phase_state:{phase_state}")),
                checkpoint.checkpoint_ref,
            )
        if semantics_error is not None or semantics is None:
            return ReconciliationEvidence(
                RecoveryDisposition.BLOCKED,
                semantics_error or "semantics.unregistered",
                "the persisted operation semantics cannot be resolved to one current declaration",
                RecoveryEffectBoundary.UNKNOWN,
                "operator must identify the exact operation semantics before continuation",
                _dedupe((*base_refs, f"semantics:{getattr(attempt, 'operation_semantics_id', 'unknown')}")),
                checkpoint.checkpoint_ref,
            )

        active_schedules = tuple(
            schedule
            for schedule in retry_schedules
            if getattr(schedule, "state", None) in {"scheduled", "claimed"}
        )
        if phase_state == "retry_wait":
            if not active_schedules:
                return ReconciliationEvidence(
                    RecoveryDisposition.BLOCKED,
                    "retry.schedule_missing",
                    "the phase is waiting for retry but no durable retry schedule remains",
                    RecoveryEffectBoundary.UNKNOWN,
                    "reconcile the retry lineage before creating or claiming a successor attempt",
                    _dedupe((*base_refs, "phase_state:retry_wait")),
                    checkpoint.checkpoint_ref,
                )
            schedule_refs = [f"retry_schedule:{item.schedule_id}" for item in active_schedules]
            return ReconciliationEvidence(
                RecoveryDisposition.RESUME,
                "retry.schedule_persisted",
                "a durable retry schedule and successor lineage are present; startup must preserve the schedule",
                RecoveryEffectBoundary.CHECKPOINT if checkpoint.valid else RecoveryEffectBoundary.NONE,
                "leave the schedule durable and allow the retry coordinator to claim it when eligible",
                    _dedupe((*base_refs, *schedule_refs, *item_refs)),
                checkpoint.checkpoint_ref,
            )

        if semantics.classification == OperationSemanticsClass.EXTERNALLY_RECONCILABLE_SIDE_EFFECT.value:
            refs = list(base_refs)
            if workspace is not None:
                refs.append(f"workspace:{workspace.workspace_id}")
                if getattr(workspace, "status", None) in {"orphaned", "blocked"}:
                    return ReconciliationEvidence(
                        RecoveryDisposition.RECONCILIATION_REQUIRED,
                        "workspace.ownership_uncertain",
                        "the attempt-owned workspace is orphaned or blocked and its effect boundary is not proven",
                        RecoveryEffectBoundary.WORKSPACE,
                        "inspect the workspace manifest and ownership evidence before resuming or cleaning it",
                        _dedupe((*refs, *item_refs, f"workspace_status:{workspace.status}")),
                        checkpoint.checkpoint_ref,
                    )
            refs.extend(f"idempotency:{item.idempotency_key}" for item in idempotency_records)
            refs.extend(f"outbox:{item['outbox_id']}" for item in outbox_records if "outbox_id" in item)
            refs.extend(f"publication_attempt:{item.attempt_id}" for item in publication_attempts)
            return ReconciliationEvidence(
                RecoveryDisposition.RECONCILIATION_REQUIRED,
                "effect.unknown_requires_reconciliation",
                "the operation may have crossed an external effect boundary; startup cannot infer success or absence",
                boundary,
                "query the external effect boundary and persist reconciliation evidence before any retry or resume",
                _dedupe((*refs, *item_refs)),
                checkpoint.checkpoint_ref,
            )

        if semantics.classification == OperationSemanticsClass.IDEMPOTENT_SIDE_EFFECT.value:
            records = tuple(idempotency_records)
            if any(getattr(item, "status", None) == "reserved" for item in records):
                return ReconciliationEvidence(
                    RecoveryDisposition.RECONCILIATION_REQUIRED,
                    "idempotency.reservation_unsettled",
                    "an idempotent effect reservation remains unsettled; duplicate execution is not yet proven safe",
                    RecoveryEffectBoundary.IDEMPOTENCY,
                    "reconcile the reservation and canonical result before retrying the operation",
                    _dedupe((*base_refs, *item_refs, *(f"idempotency:{item.idempotency_key}" for item in records))),
                    checkpoint.checkpoint_ref,
                )
            return ReconciliationEvidence(
                RecoveryDisposition.RESUME,
                "idempotency.effect_safe",
                "the operation declares duplicate-effect safety and may resume through its idempotency authority",
                RecoveryEffectBoundary.IDEMPOTENCY,
                "reconstruct the immutable operation identity and reserve or replay it before executing",
                _dedupe((*base_refs, *item_refs, *(f"idempotency:{item.idempotency_key}" for item in records))),
                checkpoint.checkpoint_ref,
            )

        if semantics.classification == OperationSemanticsClass.CHECKPOINT_RESUMABLE.value:
            if checkpoint.valid:
                return ReconciliationEvidence(
                    RecoveryDisposition.RESUME,
                    "checkpoint.compatible",
                    "the latest checkpoint matches the job, phase, attempt, configuration, plugin, and fencing identity",
                    RecoveryEffectBoundary.CHECKPOINT,
                    "resume only from the validated checkpoint through the phase coordinator",
                    _dedupe((*base_refs, *checkpoint.evidence_refs)),
                    checkpoint.checkpoint_ref,
                )
            return ReconciliationEvidence(
                RecoveryDisposition.BLOCKED,
                checkpoint.reason_code,
                checkpoint.reason,
                RecoveryEffectBoundary.CHECKPOINT,
                "operator must establish a compatible checkpoint or explicitly authorize a fresh phase attempt",
                _dedupe((*base_refs, *checkpoint.evidence_refs, *item_refs)),
                checkpoint.checkpoint_ref,
            )

        if semantics.classification == OperationSemanticsClass.PURE_RESTARTABLE.value:
            return ReconciliationEvidence(
                RecoveryDisposition.RESUME,
                "operation.pure_restartable",
                "the current operation declares no externally visible effect and is safe to restart",
                RecoveryEffectBoundary.NONE,
                "resume through the phase coordinator with the original immutable input and configuration identity",
                _dedupe((*base_refs, *item_refs)),
                checkpoint.checkpoint_ref,
            )

        return ReconciliationEvidence(
            RecoveryDisposition.BLOCKED,
            "operation.manual_recovery",
            "the operation does not declare a safe automatic startup continuation",
            boundary,
            "operator review and an explicit recovery decision are required",
            _dedupe(base_refs),
            checkpoint.checkpoint_ref,
        )


__all__ = [
    "CheckpointEvidence",
    "ReconciliationEvidence",
    "StartupReconciler",
    "SubprocessRecoveryEvidence",
]
