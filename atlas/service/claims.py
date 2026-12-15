"""Core-owned durable claim, lease, and fencing service."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

from atlas.core.lifecycle import LifecycleCoordinator
from atlas.models.attempts import AttemptState
from atlas.models.claims import (
    ClaimAuthorization,
    ClaimAuthority,
    ClaimHeartbeatOutcome,
    ClaimHeartbeatRecord,
    ClaimState,
    JobClaim,
)
from atlas.models.contracts import aware_utc, bounded_text, positive_integer
from atlas.models.states import PhaseState, StateEntity, TransitionCommand, TransitionReason
from atlas.persistence.base import StateStore, Transaction

MIN_LEASE_SECONDS = 1
MAX_LEASE_SECONDS = 7 * 24 * 60 * 60


class ClaimError(RuntimeError):
    """Base class for fail-closed claim errors."""


class ClaimValidationError(ClaimError):
    """A claim request is malformed or violates the lifecycle contract."""


class ClaimConflictError(ClaimError):
    """Another active claim already owns the attempt."""


class ClaimLostError(ClaimError):
    """The caller no longer has lease authority."""


class ClaimRecoveryRequired(ClaimError):
    """An expired/abandoned effect requires operation-specific reconciliation."""


@dataclass(frozen=True)
class ClaimExpiryResult:
    """Durable result of expiry observation and optional safe abandonment."""

    claim: JobClaim
    recovery_required: bool
    reconciled: bool
    attempt_state: str


class ClaimService:
    """Acquire and maintain one durable fenced lease per execution attempt."""

    def __init__(self, state_store: StateStore, *, lifecycle: LifecycleCoordinator | None = None) -> None:
        self._state_store = state_store
        self._lifecycle = lifecycle or LifecycleCoordinator(state_store)

    async def acquire(
        self,
        attempt_id: str,
        *,
        owner_id: str,
        lease_seconds: int,
        now: datetime,
    ) -> JobClaim:
        current = _now(now)
        owner = _owner(owner_id)
        lease = _lease_seconds(lease_seconds)
        deferred_failure: ClaimError | None = None
        result: JobClaim | None = None
        async with self._state_store.transaction() as transaction:
            try:
                result = await self._acquire_in_transaction(
                    attempt_id,
                    owner_id=owner,
                    lease_seconds=lease,
                    now=current,
                    transaction=transaction,
                )
            except ClaimRecoveryRequired as exc:
                deferred_failure = exc
        if deferred_failure is not None:
            raise deferred_failure
        if result is None:  # pragma: no cover - defensive transaction guard
            raise ClaimError("claim.acquire_no_result")
        return result

    async def acquire_next(
        self,
        *,
        owner_id: str,
        lease_seconds: int,
        now: datetime,
    ) -> JobClaim | None:
        """Select the next runnable attempt in deterministic order and claim it."""

        current = _now(now)
        owner = _owner(owner_id)
        lease = _lease_seconds(lease_seconds)
        deferred_failure: ClaimError | None = None
        result: JobClaim | None = None
        async with self._state_store.transaction() as transaction:
            jobs = sorted(await self._state_store.jobs.list(), key=lambda item: (item.created_at, item.job_id))
            for job in jobs:
                if job.lifecycle_state != "running":
                    continue
                phases = sorted(await self._state_store.phase_runs.list(job.job_id), key=lambda item: (item.ordinal, item.phase_run_id))
                for phase in phases:
                    if phase.state != PhaseState.RUNNING.value:
                        continue
                    attempts = sorted(await self._state_store.attempts.list(phase.phase_run_id), key=lambda item: (item.ordinal, item.attempt_id))
                    for attempt in attempts:
                        if attempt.state != AttemptState.READY.value:
                            continue
                        try:
                            result = await self._acquire_in_transaction(
                                attempt.attempt_id,
                                owner_id=owner,
                                lease_seconds=lease,
                                now=current,
                                transaction=transaction,
                            )
                            break
                        except ClaimConflictError:
                            # A claim acquired by another worker is not a
                            # reason to stop the deterministic scan.
                            continue
                        except ClaimRecoveryRequired as exc:
                            deferred_failure = exc
                            break
                    if result is not None or deferred_failure is not None:
                        break
                if result is not None or deferred_failure is not None:
                    break
        if deferred_failure is not None:
            raise deferred_failure
        return result

    async def renew(
        self,
        authority: ClaimAuthority,
        *,
        lease_seconds: int,
        now: datetime,
    ) -> JobClaim:
        current = _now(now)
        lease = _lease_seconds(lease_seconds)
        deferred_failure: ClaimLostError | None = None
        result: JobClaim | None = None
        async with self._state_store.transaction() as transaction:
            claim = await self._state_store.claims.get(authority.claim_id)
            if claim is None:
                deferred_failure = ClaimLostError("claim.not_found")
            elif current < claim.acquired_at or current < claim.last_heartbeat_at:
                await self._record_failure(authority, current, "claim.clock_regression", transaction)
                deferred_failure = ClaimLostError("claim.clock_regression")
            elif claim.state == ClaimState.ACTIVE.value and claim.lease_expires_at <= current:
                expired = await self._expire_active_claim(
                    claim,
                    now=current,
                    reason="claim.lease_expired",
                    final_state=ClaimState.EXPIRED.value,
                    transaction=transaction,
                )
                if expired is not None:
                    deferred_failure = ClaimLostError("claim.lease_expired")
            if deferred_failure is None:
                authorization = await self._state_store.claims.authorize(
                    authority,
                    now=current,
                    transaction=transaction,
                )
                if not authorization.accepted:
                    await self._record_failure(authority, current, authorization.code, transaction)
                    deferred_failure = ClaimLostError(authorization.code)
                else:
                    result = await self._state_store.claims.renew(
                        authority.claim_id,
                        owner_id=authority.owner_id,
                        fencing_generation=authority.fencing_generation,
                        fencing_token=authority.fencing_token,
                        expected_state_version=authority.state_version,
                        now=current,
                        lease_expires_at=current + timedelta(seconds=lease),
                        transaction=transaction,
                    )
                    if result is None:
                        await self._record_failure(authority, current, "claim.renewal_rejected", transaction)
                        deferred_failure = ClaimLostError("claim.renewal_rejected")
                    else:
                        await self._append_heartbeat(
                            result,
                            now=current,
                            outcome=ClaimHeartbeatOutcome.RENEWED,
                            reason=None,
                            transaction=transaction,
                        )
        if deferred_failure is not None:
            raise deferred_failure
        if result is None:  # pragma: no cover - defensive transaction guard
            raise ClaimLostError("claim.renewal_no_result")
        return result

    async def release(
        self,
        authority: ClaimAuthority,
        *,
        reason: str,
        now: datetime,
        final_state: ClaimState | str = ClaimState.RELEASED,
    ) -> JobClaim:
        current = _now(now)
        bounded_reason = bounded_text(reason, field_name="reason", maximum=2048)
        requested_state = getattr(final_state, "value", final_state)
        deferred_failure: ClaimError | None = None
        result: JobClaim | None = None
        async with self._state_store.transaction() as transaction:
            authorization = await self._state_store.claims.authorize(
                authority,
                now=current,
                transaction=transaction,
            )
            if not authorization.accepted or authorization.claim is None:
                await self._record_failure(authority, current, authorization.code, transaction)
                deferred_failure = ClaimLostError(authorization.code)
            else:
                attempt = await self._state_store.attempts.get(authority.attempt_id)
                if attempt is None:
                    deferred_failure = ClaimValidationError("claim.attempt_not_found")
                else:
                    terminal = attempt.state in {
                        AttemptState.SUCCEEDED.value,
                        AttemptState.FAILED.value,
                        AttemptState.TIMED_OUT.value,
                        AttemptState.CANCELLED.value,
                        AttemptState.ABANDONED.value,
                    }
                    if not terminal and requested_state != ClaimState.FENCED.value:
                        updated = await self._state_store.claims.release(
                            authority,
                            now=current,
                            reason=bounded_reason,
                            final_state=ClaimState.FENCED.value,
                            transaction=transaction,
                        )
                        if updated is not None:
                            await self._append_heartbeat(
                                updated,
                                now=current,
                                outcome=ClaimHeartbeatOutcome.FENCED,
                                reason="claim.release_requires_reconciliation",
                                transaction=transaction,
                            )
                        deferred_failure = ClaimRecoveryRequired("claim.release_requires_reconciliation")
                    else:
                        result = await self._state_store.claims.release(
                            authority,
                            now=current,
                            reason=bounded_reason,
                            final_state=requested_state,
                            transaction=transaction,
                        )
                        if result is None:
                            deferred_failure = ClaimLostError("claim.release_rejected")
                        else:
                            await self._append_heartbeat(
                                result,
                                now=current,
                                outcome=(ClaimHeartbeatOutcome.FENCED if requested_state == ClaimState.FENCED.value else ClaimHeartbeatOutcome.RELEASED),
                                reason=bounded_reason,
                                transaction=transaction,
                            )
        if deferred_failure is not None:
            raise deferred_failure
        if result is None:  # pragma: no cover - defensive transaction guard
            raise ClaimLostError("claim.release_no_result")
        return result

    async def complete(self, authority: ClaimAuthority, *, now: datetime, reason: str = "attempt.completed") -> JobClaim:
        current = _now(now)
        bounded_reason = bounded_text(reason, field_name="reason", maximum=2048)
        deferred_failure: ClaimError | None = None
        result: JobClaim | None = None
        async with self._state_store.transaction() as transaction:
            claim = await self._state_store.claims.get(authority.claim_id)
            attempt = await self._state_store.attempts.get(authority.attempt_id)
            if claim is None or attempt is None:
                deferred_failure = ClaimLostError("claim.not_found")
            elif attempt.state not in {
                AttemptState.SUCCEEDED.value,
                AttemptState.FAILED.value,
                AttemptState.TIMED_OUT.value,
                AttemptState.CANCELLED.value,
                AttemptState.ABANDONED.value,
            }:
                deferred_failure = ClaimRecoveryRequired("claim.completion_requires_terminal_attempt")
            else:
                result = await self._state_store.claims.release(
                    authority,
                    now=current,
                    reason=bounded_reason,
                    final_state=ClaimState.COMPLETED,
                    transaction=transaction,
                )
                if result is None:
                    deferred_failure = ClaimLostError("claim.completion_rejected")
                else:
                    await self._append_heartbeat(
                        result,
                        now=current,
                        outcome=ClaimHeartbeatOutcome.RELEASED,
                        reason=bounded_reason,
                        transaction=transaction,
                    )
        if deferred_failure is not None:
            raise deferred_failure
        if result is None:  # pragma: no cover - defensive transaction guard
            raise ClaimLostError("claim.completion_no_result")
        return result

    async def expire(
        self,
        claim_id: str,
        *,
        now: datetime,
        reason: str = "claim.lease_expired",
        safe_to_abandon: bool = False,
        reconciliation_evidence: tuple[str, ...] = (),
    ) -> ClaimExpiryResult:
        current = _now(now)
        bounded_reason = bounded_text(reason, field_name="reason", maximum=2048)
        async with self._state_store.transaction() as transaction:
            claim = await self._state_store.claims.get(claim_id)
            if claim is None:
                raise ClaimValidationError("claim.not_found")
            if claim.state != ClaimState.ACTIVE.value:
                attempt = await self._state_store.attempts.get(claim.attempt_id)
                return ClaimExpiryResult(claim, False, True, attempt.state if attempt else "unknown")
            if claim.lease_expires_at > current:
                raise ClaimValidationError("claim.lease_not_expired")
            attempt = await self._state_store.attempts.get(claim.attempt_id)
            if attempt is None:
                raise ClaimValidationError("claim.attempt_not_found")
            reconciled = False
            final_state = ClaimState.EXPIRED.value
            if safe_to_abandon and attempt.state == AttemptState.RUNNING.value and reconciliation_evidence:
                await self._lifecycle.transition_attempt_in_transaction(
                    TransitionCommand(
                        entity=StateEntity.ATTEMPT,
                        entity_id=attempt.attempt_id,
                        current=AttemptState.RUNNING,
                        requested=AttemptState.ABANDONED,
                        reason=TransitionReason.LEASE_EXPIRED,
                        evidence_refs=(claim.claim_id, *reconciliation_evidence),
                        idempotency_key=f"claim-expiry:{claim.claim_id}",
                        correlation_id=f"claim-expiry:{claim.claim_id}",
                        expected_version=attempt.state_version,
                        fencing_token=attempt.fencing_token,
                        expected_fencing_epoch=attempt.fencing_epoch,
                    ),
                    outcome_class="claim_expired_reconciled",
                    transaction=transaction,
                    allow_parallel_attempts=True,
                    evidence_digest=claim.record_digest,
                )
                reconciled = True
                final_state = ClaimState.FENCED.value
            updated = await self._state_store.claims.expire(
                claim.claim_id,
                now=current,
                reason=bounded_reason if reconciled else "claim.recovery_required",
                final_state=final_state,
                expected_generation=claim.fencing_generation,
                transaction=transaction,
            )
            if updated is None:
                raise ClaimLostError("claim.expiry_rejected")
            await self._append_heartbeat(
                updated,
                now=current,
                outcome=ClaimHeartbeatOutcome.EXPIRED if not reconciled else ClaimHeartbeatOutcome.FENCED,
                reason=bounded_reason if reconciled else "claim.recovery_required",
                transaction=transaction,
            )
            return ClaimExpiryResult(
                updated,
                recovery_required=not reconciled and attempt.state == AttemptState.RUNNING.value,
                reconciled=reconciled,
                attempt_state=(AttemptState.ABANDONED.value if reconciled else attempt.state),
            )

    async def get(self, claim_id: str) -> JobClaim | None:
        return await self._state_store.claims.get(claim_id)

    async def list_heartbeats(self, claim_id: str, *, limit: int = 100) -> list[ClaimHeartbeatRecord]:
        return await self._state_store.claims.list_heartbeats(claim_id, limit=limit)

    async def authorize(self, authority: ClaimAuthority, *, now: datetime) -> ClaimAuthorization:
        current = _now(now)
        async with self._state_store.transaction() as transaction:
            return await self._state_store.claims.authorize(authority, now=current, transaction=transaction)

    async def _acquire_in_transaction(
        self,
        attempt_id: str,
        *,
        owner_id: str,
        lease_seconds: int,
        now: datetime,
        transaction: Transaction,
    ) -> JobClaim:
        lease_seconds = _lease_seconds(lease_seconds)
        attempt = await self._state_store.attempts.get(attempt_id)
        if attempt is None:
            raise ClaimValidationError("claim.attempt_not_found")
        phase = await self._state_store.phase_runs.get(attempt.phase_run_id)
        job = await self._state_store.jobs.get(attempt.job_id)
        if phase is None or job is None or phase.job_id != attempt.job_id:
            raise ClaimValidationError("claim.scope_not_found")
        if job.lifecycle_state != "running" or phase.state != PhaseState.RUNNING.value:
            raise ClaimValidationError("claim.scope_not_runnable")
        existing = await self._state_store.claims.get_active_for_attempt(attempt.attempt_id)
        if existing is not None:
            if existing.lease_expires_at <= now:
                expired = await self._expire_active_claim(
                    existing,
                    now=now,
                    reason="claim.recovery_required",
                    final_state=ClaimState.EXPIRED.value,
                    transaction=transaction,
                )
                if expired is not None:
                    raise ClaimRecoveryRequired(f"claim.recovery_required:{existing.claim_id}")
            raise ClaimConflictError(f"claim.active:{existing.claim_id}")
        if attempt.state != AttemptState.READY.value:
            raise ClaimValidationError("claim.attempt_not_ready")
        generation = await self._state_store.claims.next_generation(attempt.attempt_id, transaction=transaction)
        claim_id = f"claim:{attempt.attempt_id}:{generation}:{uuid4().hex}"
        await self._lifecycle.transition_attempt_in_transaction(
            TransitionCommand(
                entity=StateEntity.ATTEMPT,
                entity_id=attempt.attempt_id,
                current=AttemptState.READY,
                requested=AttemptState.RUNNING,
                reason=TransitionReason.WORKER_CLAIMED,
                evidence_refs=(claim_id, str(generation)),
                idempotency_key=f"claim-start:{claim_id}",
                correlation_id=f"claim:{claim_id}",
                expected_version=attempt.state_version,
                fencing_token=attempt.fencing_token,
                expected_fencing_epoch=phase.fencing_epoch,
            ),
            outcome_class="claim_acquired",
            transaction=transaction,
            evidence_digest=attempt.input_digest,
        )
        running = await self._state_store.attempts.get(attempt.attempt_id)
        if running is None or running.state != AttemptState.RUNNING.value:
            raise ClaimValidationError("claim.attempt_start_not_durable")
        acquired = JobClaim(
            claim_id=claim_id,
            job_id=running.job_id,
            phase_run_id=running.phase_run_id,
            attempt_id=running.attempt_id,
            owner_id=owner_id,
            fencing_generation=generation,
            fencing_token=secrets.token_hex(32),
            state_version=running.state_version,
            attempt_fencing_epoch=running.fencing_epoch,
            state=ClaimState.ACTIVE,
            acquired_at=now,
            lease_expires_at=now + timedelta(seconds=lease_seconds),
            last_heartbeat_at=now,
        )
        await self._state_store.claims.create(acquired, transaction=transaction)
        await self._append_heartbeat(
            acquired,
            now=now,
            outcome=ClaimHeartbeatOutcome.ACQUIRED,
            reason=None,
            transaction=transaction,
        )
        return acquired

    async def _expire_active_claim(
        self,
        claim: JobClaim,
        *,
        now: datetime,
        reason: str,
        final_state: str,
        transaction: Transaction,
    ) -> JobClaim | None:
        updated = await self._state_store.claims.expire(
            claim.claim_id,
            now=now,
            reason=reason,
            final_state=final_state,
            expected_generation=claim.fencing_generation,
            transaction=transaction,
        )
        if updated is not None:
            await self._append_heartbeat(
                updated,
                now=now,
                outcome=ClaimHeartbeatOutcome.EXPIRED,
                reason=reason,
                transaction=transaction,
            )
        return updated

    async def _append_heartbeat(
        self,
        claim: JobClaim,
        *,
        now: datetime,
        outcome: ClaimHeartbeatOutcome,
        reason: str | None,
        transaction: Transaction,
    ) -> None:
        sequence = await self._state_store.claims.next_heartbeat_sequence(claim.claim_id, transaction=transaction)
        await self._state_store.claims.append_heartbeat(
            ClaimHeartbeatRecord(
                heartbeat_id=f"{claim.claim_id}:heartbeat:{sequence}:{uuid4().hex}",
                claim_id=claim.claim_id,
                job_id=claim.job_id,
                phase_run_id=claim.phase_run_id,
                attempt_id=claim.attempt_id,
                owner_id=claim.owner_id,
                fencing_generation=claim.fencing_generation,
                sequence=sequence,
                observed_at=now,
                lease_expires_at=claim.lease_expires_at,
                state_version=claim.state_version,
                outcome=outcome,
                reason=reason,
            ),
            transaction=transaction,
        )

    async def _record_failure(self, authority: ClaimAuthority, now: datetime, code: str, transaction: Transaction) -> None:
        await self._state_store.claims.record_failure(
            authority,
            now=now,
            code=code,
            outcome=ClaimHeartbeatOutcome.RENEWAL_REJECTED.value,
            transaction=transaction,
        )


def _now(value: datetime) -> datetime:
    return aware_utc(value, field_name="now")


def _owner(value: object) -> str:
    normalized = bounded_text(value, field_name="owner_id", maximum=256)
    if any(character.isspace() for character in normalized):
        raise ClaimValidationError("owner_id must not contain whitespace")
    return normalized


def _lease_seconds(value: object) -> int:
    try:
        normalized = positive_integer(value, field_name="lease_seconds")
    except ValueError as exc:
        raise ClaimValidationError(str(exc)) from exc
    if not MIN_LEASE_SECONDS <= normalized <= MAX_LEASE_SECONDS:
        raise ClaimValidationError("lease_seconds is outside the bounded lease interval")
    return normalized


__all__ = [
    "ClaimConflictError",
    "ClaimError",
    "ClaimExpiryResult",
    "ClaimLostError",
    "ClaimRecoveryRequired",
    "ClaimService",
    "ClaimValidationError",
]
