"""Core-owned retry scheduling and successor-attempt coordination."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from atlas.core.lifecycle import LifecycleCoordinator
from atlas.errors import AtlasError
from atlas.models.attempts import AttemptRecord, AttemptState
from atlas.models.claims import JobClaim
from atlas.models.states import PhaseState, StateEntity, TransitionCommand, TransitionReason
from atlas.persistence.base import StateStore
from atlas.recovery.idempotency import IdempotencyIdentity, validate_idempotency_key
from atlas.recovery.policy import (
    RetryDecision,
    RetryDisposition,
    RetryPolicy,
    RetryPolicyResolver,
    RetrySchedule,
)
from atlas.service.claims import ClaimService


class RetryCoordinationError(RuntimeError):
    """A retry could not be admitted without violating durable ownership."""


@dataclass(frozen=True)
class RetrySchedulingResult:
    """Decision plus durable schedule/attempt created by one atomic call."""

    decision: RetryDecision
    schedule: RetrySchedule | None
    successor_attempt: AttemptRecord | None
    phase_transition_id: str | None
    created: bool


@dataclass(frozen=True)
class RetryClaimResult:
    """A retry successor admitted through the durable claim authority."""

    attempt: AttemptRecord
    claim: JobClaim


class RetryCoordinator:
    """Create and claim retries through lifecycle and StateStore boundaries."""

    def __init__(
        self,
        state_store: StateStore,
        *,
        resolver: RetryPolicyResolver | None = None,
        lifecycle: LifecycleCoordinator | None = None,
        claim_service: ClaimService | None = None,
    ) -> None:
        self._state_store = state_store
        self._resolver = resolver or RetryPolicyResolver()
        self._lifecycle = lifecycle or LifecycleCoordinator(state_store)
        self._claim_service = claim_service or ClaimService(state_store, lifecycle=self._lifecycle)

    async def schedule_retry(
        self,
        *,
        job_id: str,
        phase_run_id: str,
        predecessor_attempt_id: str,
        operation_id: str,
        error: AtlasError | BaseException,
        started_at: datetime,
        now: datetime,
        policy: RetryPolicy | None = None,
        attempt_started_at: datetime | None = None,
        idempotency_key: str | None = None,
        checkpoint_ref: str | None = None,
        phase_expected_version: int | None = None,
        cancellation_requested: bool = False,
        pause_requested: bool = False,
        dependency_failure_count: int = 0,
        dependency_failure_window_seconds: float | None = None,
        retry_spent_seconds: float = 0.0,
    ) -> RetrySchedulingResult:
        """Evaluate and, if admitted, persist one successor attempt atomically."""

        selected_policy = policy or RetryPolicy()
        evaluated_at = _aware(now, "now")
        async with self._state_store.transaction() as transaction:
            phase = await self._state_store.phase_runs.get(phase_run_id)
            attempt = await self._state_store.attempts.get(predecessor_attempt_id)
            if phase is None or phase.job_id != job_id:
                raise RetryCoordinationError("phase run is not owned by the requested job")
            if attempt is None or attempt.phase_run_id != phase_run_id or attempt.job_id != job_id:
                raise RetryCoordinationError("predecessor attempt is not owned by the requested phase and job")
            if phase_expected_version is not None and phase.state_version != phase_expected_version:
                raise RetryCoordinationError("phase state version is stale before retry scheduling")
            if attempt.state not in {
                AttemptState.FAILED.value,
                AttemptState.TIMED_OUT.value,
                AttemptState.ABANDONED.value,
            }:
                raise RetryCoordinationError("only a terminal failed, timed-out, or abandoned attempt may be retried")

            derived_key, _identity_digest = self._operation_identity(
                operation_id=operation_id,
                phase_run_id=phase_run_id,
                job_id=job_id,
                attempt=attempt,
            )
            if idempotency_key is None:
                idempotency_key = derived_key
            elif validate_idempotency_key(idempotency_key) != derived_key:
                raise RetryCoordinationError("supplied idempotency key does not match immutable operation identity")
            persisted_attempt_start = attempt_started_at or attempt.started_at
            if persisted_attempt_start is not None and persisted_attempt_start.tzinfo is None:
                persisted_attempt_start = persisted_attempt_start.replace(tzinfo=UTC)
            decision = self._resolver.decide(
                operation_id=operation_id,
                error=error,
                attempt_number=attempt.ordinal,
                started_at=started_at,
                now=evaluated_at,
                policy=selected_policy,
                attempt_started_at=persisted_attempt_start,
                idempotency_key=idempotency_key,
                checkpoint_ref=checkpoint_ref,
                cancellation_requested=cancellation_requested,
                pause_requested=pause_requested,
                dependency_failure_count=dependency_failure_count,
                dependency_failure_window_seconds=dependency_failure_window_seconds,
                retry_spent_seconds=retry_spent_seconds,
            )
            if decision.disposition != RetryDisposition.RETRY.value:
                return RetrySchedulingResult(decision, None, None, None, False)
            if phase.state not in {PhaseState.RUNNING.value, PhaseState.RETRY_WAIT.value}:
                raise RetryCoordinationError(f"phase state {phase.state!r} cannot admit a retry")

            observed_error = error if isinstance(error, AtlasError) else AtlasError.from_exception(error, operation_id=operation_id)
            schedule_probe = RetrySchedule.from_decision(
                decision,
                job_id=job_id,
                phase_run_id=phase_run_id,
                predecessor_attempt_id=predecessor_attempt_id,
                error_digest=observed_error.record_digest,
            )
            existing = await self._state_store.retry_schedules.get(schedule_probe.schedule_id)
            if existing is not None:
                successor = await self._state_store.attempts.get(existing.successor_attempt_id or "")
                return RetrySchedulingResult(decision, existing, successor, None, False)

            successor_id = f"{schedule_probe.schedule_id}:attempt"
            fence = f"{schedule_probe.schedule_id}:fence"
            schedule = RetrySchedule.from_decision(
                decision,
                job_id=job_id,
                phase_run_id=phase_run_id,
                predecessor_attempt_id=predecessor_attempt_id,
                successor_attempt_id=successor_id,
                error_digest=observed_error.record_digest,
                schedule_id=schedule_probe.schedule_id,
            )
            successor = AttemptRecord(
                attempt_id=successor_id,
                phase_run_id=phase_run_id,
                job_id=job_id,
                ordinal=attempt.ordinal + 1,
                backend_id=attempt.backend_id,
                plugin_id=attempt.plugin_id,
                plugin_version=attempt.plugin_version,
                fencing_token=fence,
                input_digest=attempt.input_digest,
                config_digest=attempt.config_digest,
                policy_digest=selected_policy.policy_digest,
                state=AttemptState.READY,
                predecessor_attempt_id=attempt.attempt_id,
                predecessor_phase_run_id=attempt.phase_run_id,
                predecessor_job_id=attempt.job_id,
                operation_semantics_id=decision.semantics_id or attempt.operation_semantics_id,
                operation_semantics_version=decision.semantics_version or attempt.operation_semantics_version,
                operation_semantics_digest=decision.semantics_digest or attempt.operation_semantics_digest,
                created_at=evaluated_at,
            )
            phase_transition_id: str | None = None
            if phase.state == PhaseState.RUNNING.value:
                transition = await self._lifecycle.transition_in_transaction(
                    TransitionCommand(
                        entity=StateEntity.PHASE,
                        entity_id=phase.phase_run_id,
                        current=PhaseState.RUNNING,
                        requested=PhaseState.RETRY_WAIT,
                        reason=TransitionReason.RETRY_SCHEDULED,
                        evidence_refs=(schedule.decision_digest, schedule.schedule_id),
                        idempotency_key=f"retry-phase:{schedule.schedule_id}",
                        correlation_id=f"retry:{schedule.schedule_id}",
                        expected_version=phase.state_version,
                        checkpoint_ref=checkpoint_ref,
                        error_class=decision.error_code,
                        result_digest=decision.decision_digest,
                    ),
                    transaction=transaction,
                )
                phase_transition_id = transition.transition_id
            await self._state_store.attempts.create(successor, transaction=transaction)
            await self._state_store.attempts.link_successor(predecessor_attempt_id, successor, transaction=transaction)
            await self._state_store.retry_schedules.create(schedule, transaction=transaction)
            return RetrySchedulingResult(decision, schedule, successor, phase_transition_id, True)

    async def claim_due_retry(
        self,
        schedule_id: str,
        *,
        owner_id: str,
        now: datetime,
        durable_claim: bool = False,
        lease_seconds: int = 300,
    ) -> AttemptRecord | None:
        """Claim one due retry and transition phase/attempt in one transaction.

        A paused job is left scheduled.  A cancellation already visible in
        durable state cancels the schedule and never starts its successor.
        """

        current = _aware(now, "now")
        async with self._state_store.transaction() as transaction:
            schedule = await self._state_store.retry_schedules.get(schedule_id)
            if schedule is None:
                return None
            phase = await self._state_store.phase_runs.get(schedule.phase_run_id)
            if phase is None:
                raise RetryCoordinationError("retry schedule references a missing phase run")
            job = await self._state_store.jobs.get(schedule.job_id)
            if job is None:
                raise RetryCoordinationError("retry schedule references a missing job")
            if job.lifecycle_state in {"paused", "pause_requested"}:
                return None
            if job.lifecycle_state in {"cancel_requested", "cancelled"} or phase.state == PhaseState.CANCELLED.value:
                await self._state_store.retry_schedules.cancel(
                    schedule_id,
                    reason_code="control.cancel_requested",
                    now=current,
                    transaction=transaction,
                )
                return None
            if job.lifecycle_state != "running":
                return None
            claimed = await self._state_store.retry_schedules.claim_due(
                schedule_id,
                owner_id=owner_id,
                now=current,
                transaction=transaction,
            )
            if claimed is None:
                return None
            if phase.state != PhaseState.RETRY_WAIT.value:
                raise RetryCoordinationError(f"retry schedule requires retry_wait phase, observed {phase.state!r}")
            successor = await self._state_store.attempts.get(claimed.successor_attempt_id or "")
            if successor is None:
                raise RetryCoordinationError("retry schedule successor attempt is missing")
            await self._lifecycle.transition_in_transaction(
                TransitionCommand(
                    entity=StateEntity.PHASE,
                    entity_id=phase.phase_run_id,
                    current=PhaseState.RETRY_WAIT,
                    requested=PhaseState.RUNNING,
                    reason=TransitionReason.RETRY_SCHEDULED,
                    evidence_refs=(claimed.record_digest, claimed.decision_digest),
                    idempotency_key=f"retry-start-phase:{claimed.schedule_id}",
                    correlation_id=f"retry-start:{claimed.schedule_id}",
                    expected_version=phase.state_version,
                    checkpoint_ref=claimed.checkpoint_ref,
                    result_digest=claimed.decision_digest,
                ),
                transaction=transaction,
            )
            if durable_claim:
                await self._claim_service._acquire_in_transaction(
                    successor.attempt_id,
                    owner_id=owner_id,
                    lease_seconds=lease_seconds,
                    now=current,
                    transaction=transaction,
                )
            else:
                await self._lifecycle.transition_attempt_in_transaction(
                    TransitionCommand(
                        entity=StateEntity.ATTEMPT,
                        entity_id=successor.attempt_id,
                        current=AttemptState.READY,
                        requested=AttemptState.RUNNING,
                        reason=TransitionReason.WORKER_CLAIMED,
                        evidence_refs=(claimed.record_digest, claimed.decision_digest),
                        idempotency_key=f"retry-start-attempt:{claimed.schedule_id}",
                        correlation_id=f"retry-start:{claimed.schedule_id}",
                        expected_version=successor.state_version,
                        fencing_token=successor.fencing_token,
                        expected_fencing_epoch=phase.fencing_epoch,
                    ),
                    outcome_class="retry_attempt_started",
                    checkpoint_ref=claimed.checkpoint_ref,
                    transaction=transaction,
                )
            return await self._state_store.attempts.get(successor.attempt_id)

    async def claim_due_retry_with_claim(
        self,
        schedule_id: str,
        *,
        owner_id: str,
        now: datetime,
        lease_seconds: int = 300,
    ) -> RetryClaimResult | None:
        """Admit a due retry and return its internal durable claim authority."""

        attempt = await self.claim_due_retry(
            schedule_id,
            owner_id=owner_id,
            now=now,
            durable_claim=True,
            lease_seconds=lease_seconds,
        )
        if attempt is None:
            return None
        claim = await self._state_store.claims.get_active_for_attempt(attempt.attempt_id)
        if claim is None:
            raise RetryCoordinationError("durable retry claim disappeared after commit")
        return RetryClaimResult(attempt=attempt, claim=claim)

    async def complete_retry(self, schedule_id: str, *, owner_id: str, now: datetime) -> RetrySchedule | None:
        async with self._state_store.transaction() as transaction:
            return await self._state_store.retry_schedules.complete(
                schedule_id,
                owner_id=owner_id,
                now=_aware(now, "now"),
                transaction=transaction,
            )

    def _operation_identity(
        self,
        *,
        operation_id: str,
        phase_run_id: str,
        job_id: str,
        attempt: AttemptRecord,
    ) -> tuple[str, str]:
        semantics = self._resolver.semantics_registry.current(operation_id)
        identity = IdempotencyIdentity(
            operation_id=operation_id,
            operation_version=semantics.semantics_version if semantics else "1.0.0",
            job_id=job_id,
            phase_run_id=phase_run_id,
            input_digest=attempt.input_digest,
            config_digest=attempt.config_digest,
            immutable_inputs={
                "backend_id": attempt.backend_id,
                "plugin_id": attempt.plugin_id,
                "plugin_version": attempt.plugin_version,
            },
            semantics_id=semantics.semantics_id if semantics else attempt.operation_semantics_id,
            semantics_version=semantics.semantics_version if semantics else attempt.operation_semantics_version,
            semantics_digest=semantics.semantics_digest if semantics else attempt.operation_semantics_digest,
        )
        return identity.key, identity.identity_digest


def _aware(value: datetime, field_name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


__all__ = ["RetryClaimResult", "RetryCoordinationError", "RetryCoordinator", "RetrySchedulingResult"]
