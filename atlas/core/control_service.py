"""Core-owned durable control requests and safe-point application."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Awaitable, Callable
from uuid import uuid4

from atlas.core.context import CancellationToken
from atlas.core.job_store import JobRecord
from atlas.core.lifecycle import LifecycleCoordinator
from atlas.events.recorder import DurableEventRecorder
from atlas.models.checkpoints import Checkpoint
from atlas.models.commands import CommandState
from atlas.models.controls import ControlAction, ControlRequest, ControlRequestState, ControlTarget
from atlas.models.states import StateEntity, TransitionCommand, TransitionReason
from atlas.persistence.base import StateStore, Transaction


class ControlAuthorizationError(PermissionError):
    """Raised before a request is persisted when actor authorization fails."""


class ControlTargetError(ValueError):
    """Raised when a request target is not owned by the requested job."""


ControlAuthorizer = Callable[[str, str, ControlTarget], bool]
CheckpointFactory = Callable[[ControlRequest, Transaction], Awaitable[Checkpoint]]


class PhaseControlRequested(RuntimeError):
    """Signal that a phase reached a safe point and must stop its work."""

    def __init__(self, request: ControlRequest) -> None:
        self.request = request
        super().__init__(f"phase control applied: {request.action} ({request.request_id})")


@dataclass(frozen=True)
class ControlPointPolicy:
    """Bounded safe-point contract for one active phase."""

    max_latency_seconds: float = 30.0
    pauseable: bool = True
    cancellable: bool = True

    def __post_init__(self) -> None:
        if self.max_latency_seconds < 0:
            raise ValueError("max_latency_seconds must be non-negative")
        if not isinstance(self.pauseable, bool) or not isinstance(self.cancellable, bool):
            raise ValueError("pauseable and cancellable must be booleans")


class ControlRequestService:
    """Persist requests and apply them only at a core-owned safe point."""

    def __init__(
        self,
        state_store: StateStore,
        *,
        job_id: str,
        phase_run_id: str | None = None,
        attempt_id: str | None = None,
        job_record: JobRecord | None = None,
        lifecycle: LifecycleCoordinator | None = None,
        authorizer: ControlAuthorizer | None = None,
        owner_actor: str = "atlas.control",
        policy: ControlPointPolicy | None = None,
        checkpoint_factory: CheckpointFactory | None = None,
    ) -> None:
        self._state_store = state_store
        self._job_id = job_id
        self._phase_run_id = phase_run_id
        self._attempt_id = attempt_id
        self._job_record = job_record
        self._lifecycle = lifecycle or LifecycleCoordinator(state_store)
        self._authorizer = authorizer
        self._owner_actor = owner_actor
        self._event_recorder = DurableEventRecorder(state_store)
        self._policy = policy or ControlPointPolicy()
        self._checkpoint_factory = checkpoint_factory

    async def submit(
        self,
        *,
        action: ControlAction | str,
        actor: str,
        reason: str,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        target: ControlTarget | None = None,
        request_id: str | None = None,
    ) -> ControlRequest:
        """Create or replay an idempotent request after authorization checks."""

        async with self._state_store.transaction() as transaction:
            return await self.submit_in_transaction(
                action=action,
                actor=actor,
                reason=reason,
                correlation_id=correlation_id,
                idempotency_key=idempotency_key,
                target=target,
                request_id=request_id,
                transaction=transaction,
            )

    async def submit_in_transaction(
        self,
        *,
        action: ControlAction | str,
        actor: str,
        reason: str,
        transaction: Transaction,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        target: ControlTarget | None = None,
        request_id: str | None = None,
    ) -> ControlRequest:
        """Submit a control request inside a caller-owned transaction."""

        normalized_action = getattr(action, "value", action)
        target = target or ControlTarget(
            job_id=self._job_id,
            phase_run_id=self._phase_run_id,
            attempt_id=self._attempt_id,
            scope=("attempt" if self._attempt_id else "phase" if self._phase_run_id else "job"),
        )
        self._assert_bound_target(target)
        if self._authorizer is not None and not self._authorizer(actor, normalized_action, target):
            raise ControlAuthorizationError("control actor is not authorized for this action and target")
        request_id = request_id or str(uuid4())
        correlation_id = correlation_id or str(uuid4())
        idempotency_key = idempotency_key or f"control:{target.target_digest}:{normalized_action}"

        job = await self._state_store.jobs.get(target.job_id)
        await self._assert_target_exists(target)
        if job is None:
            raise ControlTargetError(f"control target job does not exist: {target.job_id}")
        request = ControlRequest(
            request_id=request_id,
            action=normalized_action,
            target=target,
            actor=actor,
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            reason=reason,
            expected_state=job.lifecycle_state,
            expected_version=job.state_version,
        )
        existing, created = await self._state_store.controls.create_or_get(request, transaction=transaction)
        if not created:
            return existing
        await self._record_control_event(existing, transaction=transaction)
        rejection = self._submission_rejection(existing, job)
        if rejection is None:
            return existing
        acknowledgement = existing.acknowledge(
            ControlRequestState.REJECTED,
            decided_by=self._owner_actor,
            reason=rejection,
        )
        acknowledged = await self._state_store.controls.acknowledge(
            existing,
            acknowledgement,
            transaction=transaction,
        )
        await self._record_control_event(acknowledged, transaction=transaction)
        return acknowledged

    async def get(self, request_id: str) -> ControlRequest | None:
        return await self._state_store.controls.get(request_id)

    async def poll(
        self,
        *,
        cancellation: CancellationToken | None = None,
        limit: int = 100,
    ) -> tuple[ControlRequest, ...]:
        if cancellation is not None and cancellation.is_cancelled:
            raise RuntimeError("control poll cancelled before persistence read")
        return tuple(
            await self._state_store.controls.list_pending(
                job_id=self._job_id,
                phase_run_id=self._phase_run_id,
                attempt_id=self._attempt_id,
                limit=limit,
            )
        )

    async def control_point(
        self,
        *,
        cancellation: CancellationToken | None = None,
    ) -> ControlRequest | None:
        """Apply pending controls in request order at one safe point."""

        if cancellation is not None and cancellation.is_cancelled:
            raise RuntimeError("control point cancelled before acknowledgement")
        selected: ControlRequest | None = None
        for request in await self.poll(cancellation=cancellation):
            selected = await self.apply_at_safe_point(request.request_id, cancellation=cancellation)
            if selected is not None and selected.state == ControlRequestState.APPLIED.value:
                # Cancel is terminal and must win over a same-point pause.
                if selected.action == ControlAction.CANCEL.value:
                    return selected
                if selected.action == ControlAction.PAUSE.value:
                    continue
        return selected

    async def apply_at_safe_point(
        self,
        request_id: str,
        *,
        cancellation: CancellationToken | None = None,
    ) -> ControlRequest | None:
        """Atomically acknowledge one pending request with lifecycle state."""

        if cancellation is not None and cancellation.is_cancelled:
            raise RuntimeError("control acknowledgement cancelled before persistence")
        try:
            async with self._state_store.transaction() as transaction:
                request = await self._state_store.controls.get(request_id)
                if request is None:
                    return None
                if request.state != ControlRequestState.PENDING.value:
                    return request
                self._assert_bound_target(request.target)
                job = await self._state_store.jobs.get(request.target.job_id)
                if job is None:
                    return await self._reject(request, "target job disappeared before the safe point", transaction=transaction)
                rejection = self._safe_point_rejection(request, job)
                if rejection is not None:
                    return await self._reject(request, rejection, transaction=transaction)
                checkpoint_ref = None
                if request.action == ControlAction.PAUSE.value and self._checkpoint_factory is not None:
                    checkpoint = await self._checkpoint_factory(request, transaction)
                    checkpoint_ref = checkpoint.checkpoint_id
                await self._apply_job_transition(
                    request,
                    job,
                    transaction=transaction,
                    checkpoint_ref=checkpoint_ref,
                )
                acknowledgement = request.acknowledge(
                    ControlRequestState.APPLIED,
                    decided_by=self._owner_actor,
                    reason="applied at the declared safe point",
                    checkpoint_ref=checkpoint_ref,
                )
                acknowledged = await self._state_store.controls.acknowledge(
                    request,
                    acknowledgement,
                    transaction=transaction,
                )
                await self._record_control_event(acknowledged, transaction=transaction)
        except ValueError as exc:
            # A transition failure must roll back the lifecycle mutation. The
            # rejection is recorded in a fresh transaction so operators see a
            # durable result without a partially applied control.
            current = await self._state_store.controls.get(request_id)
            if current is None or current.state != ControlRequestState.PENDING.value:
                raise
            acknowledged = await self._reject_persisted(
                request_id,
                f"safe-point transition rejected: {type(exc).__name__}",
            )
        await self._sync_job_record()
        return acknowledged

    async def _apply_job_transition(
        self,
        request: ControlRequest,
        job: JobRecord,
        *,
        transaction: Transaction,
        checkpoint_ref: str | None = None,
    ) -> None:
        action = request.action
        # LifecycleCoordinator intentionally accepts only its canonical owner;
        # the external actor remains on the durable control record.
        actor = "lifecycle_coordinator"
        evidence = (request.request_id, request.record_digest)

        if action == ControlAction.PAUSE.value:
            if not self._policy.pauseable:
                raise ValueError("phase policy does not allow pause")
            await self._lifecycle.transition_in_transaction(
                self._job_command(request, job, "pause_requested", TransitionReason.PAUSE_REQUESTED, actor, evidence),
                transaction=transaction,
            )
            await self._apply_execution_transition(
                request,
                requested_phase="retry_wait",
                phase_reason=TransitionReason.RETRY_SCHEDULED,
                requested_attempt="cancelled",
                outcome_class="control_pause_relinquished",
                transaction=transaction,
                checkpoint_ref=checkpoint_ref,
            )
            job.state_version += 1
            job.lifecycle_state = "pause_requested"
            await self._lifecycle.transition_in_transaction(
                self._job_command(request, job, "paused", TransitionReason.CHECKPOINT_REACHED, actor, evidence),
                transaction=transaction,
            )
            return
        if action == ControlAction.CANCEL.value:
            if not self._policy.cancellable:
                raise ValueError("phase policy does not allow cancel")
            current = job.lifecycle_state
            if current not in {"pending", "running", "paused", "pause_requested"}:
                raise ValueError(f"job state {current!r} cannot be cancelled")
            await self._lifecycle.transition_in_transaction(
                self._job_command(request, job, "cancel_requested", TransitionReason.CANCEL_REQUESTED, actor, evidence),
                transaction=transaction,
            )
            await self._apply_execution_transition(
                request,
                requested_phase="cancelled",
                phase_reason=TransitionReason.CANCEL_REQUESTED,
                requested_attempt="cancelled",
                outcome_class="control_cancelled",
                transaction=transaction,
            )
            job.state_version += 1
            job.lifecycle_state = "cancel_requested"
            await self._lifecycle.transition_in_transaction(
                self._job_command(request, job, "cancelled", TransitionReason.CANCEL_REQUESTED, actor, evidence),
                transaction=transaction,
            )
            return
        if action == ControlAction.RESUME.value:
            await self._lifecycle.transition_in_transaction(
                self._job_command(request, job, "pending", TransitionReason.RESUME_REQUESTED, actor, evidence),
                transaction=transaction,
            )
            job.state_version += 1
            job.lifecycle_state = "pending"
            await self._lifecycle.transition_in_transaction(
                self._job_command(request, job, "running", TransitionReason.WORKER_CLAIMED, actor, evidence),
                transaction=transaction,
            )
            return
        raise ValueError(f"unsupported control action {action!r}")

    async def _apply_execution_transition(
        self,
        request: ControlRequest,
        *,
        requested_phase: str,
        phase_reason: TransitionReason,
        requested_attempt: str,
        outcome_class: str,
        transaction: Transaction,
        checkpoint_ref: str | None = None,
    ) -> None:
        """Reconcile the active phase/attempt in the same control transaction."""

        phase_run_id = request.target.phase_run_id or self._phase_run_id
        attempt_id = request.target.attempt_id or self._attempt_id
        if phase_run_id is None:
            return
        phase_run = await self._state_store.phase_runs.get(phase_run_id)
        if phase_run is None or phase_run.job_id != request.target.job_id:
            raise ControlTargetError("active phase run is not owned by the control job")
        if phase_run.state == requested_phase:
            return
        if requested_phase == "retry_wait" and phase_run.state != "running":
            raise ValueError(f"pause requires a running phase run, observed {phase_run.state}")
        if requested_phase == "cancelled" and phase_run.state not in {"running", "retry_wait"}:
            raise ValueError(f"cancel cannot close phase run in state {phase_run.state}")
        await self._lifecycle.transition_in_transaction(
            TransitionCommand(
                entity=StateEntity.PHASE,
                entity_id=phase_run.phase_run_id,
                current=phase_run.state,
                requested=requested_phase,
                reason=phase_reason,
                actor="lifecycle_coordinator",
                evidence_refs=(request.request_id, request.record_digest),
                correlation_id=request.correlation_id,
                expected_version=phase_run.state_version,
                checkpoint_ref=checkpoint_ref,
            ),
            transaction=transaction,
        )
        if attempt_id is None:
            return
        attempt = await self._state_store.attempts.get(attempt_id)
        if attempt is None or attempt.phase_run_id != phase_run.phase_run_id or attempt.job_id != phase_run.job_id:
            raise ControlTargetError("active attempt is not owned by the control phase")
        if attempt.state == requested_attempt:
            return
        if attempt.state != "running" or requested_attempt != "cancelled":
            raise ValueError(f"control cannot reconcile attempt state {attempt.state}")
        await self._lifecycle.transition_attempt_in_transaction(
            TransitionCommand(
                entity=StateEntity.ATTEMPT,
                entity_id=attempt.attempt_id,
                current=attempt.state,
                requested=requested_attempt,
                reason=TransitionReason.CANCEL_REQUESTED,
                actor="lifecycle_coordinator",
                evidence_refs=(request.request_id, request.record_digest),
                correlation_id=request.correlation_id,
                expected_version=attempt.state_version,
                fencing_token=attempt.fencing_token,
                expected_fencing_epoch=attempt.fencing_epoch,
            ),
            outcome_class=outcome_class,
            transaction=transaction,
        )

    @staticmethod
    def _job_command(
        request: ControlRequest,
        job: JobRecord,
        requested: str,
        reason: TransitionReason,
        actor: str,
        evidence: tuple[str, ...],
    ) -> TransitionCommand:
        return TransitionCommand(
            entity=StateEntity.JOB,
            entity_id=job.job_id,
            current=job.lifecycle_state,
            requested=requested,
            reason=reason,
            actor=actor,
            evidence_refs=evidence,
            expected_version=job.state_version,
            correlation_id=request.correlation_id,
        )

    def _submission_rejection(self, request: ControlRequest, job: JobRecord) -> str | None:
        state = job.lifecycle_state
        if request.action == ControlAction.PAUSE.value and state != "running":
            return f"pause requires a running job, observed {state}"
        if request.action == ControlAction.RESUME.value and state != "paused":
            return f"resume requires a paused job, observed {state}"
        if request.action == ControlAction.CANCEL.value and state not in {"pending", "running", "paused", "pause_requested"}:
            return f"cancel cannot reopen terminal job state {state}"
        return None

    def _safe_point_rejection(self, request: ControlRequest, job: JobRecord) -> str | None:
        if request.expected_state != job.lifecycle_state or request.expected_version != job.state_version:
            # A cancel request submitted while running may safely supersede a
            # pause acknowledged at the same safe point.
            if not (
                request.action == ControlAction.CANCEL.value
                and request.expected_state == "running"
                and job.lifecycle_state in {"paused", "pause_requested"}
            ):
                return "expected job state/version is stale at the safe point"
        if request.action == ControlAction.PAUSE.value and job.lifecycle_state != "running":
            return f"pause requires a running job at the safe point, observed {job.lifecycle_state}"
        if request.action == ControlAction.RESUME.value and job.lifecycle_state != "paused":
            return f"resume requires a paused job at the safe point, observed {job.lifecycle_state}"
        if request.action == ControlAction.CANCEL.value and job.lifecycle_state not in {"pending", "running", "paused", "pause_requested"}:
            return f"cancel cannot reopen terminal job state {job.lifecycle_state}"
        return None

    async def _reject(self, request: ControlRequest, reason: str, *, transaction: Transaction) -> ControlRequest:
        acknowledgement = request.acknowledge(
            ControlRequestState.REJECTED,
            decided_by=self._owner_actor,
            reason=reason,
        )
        acknowledged = await self._state_store.controls.acknowledge(
            request,
            acknowledgement,
            transaction=transaction,
        )
        await self._record_control_event(acknowledged, transaction=transaction)
        return acknowledged

    async def _record_control_event(self, request: ControlRequest, *, transaction: Transaction) -> None:
        await self._event_recorder.record_control_event(request, transaction=transaction)
        commands = getattr(self._state_store, "commands", None)
        if commands is None or request.state == ControlRequestState.PENDING.value:
            return
        command = await commands.get(request.request_id)
        if command is None or not command.pending:
            return
        state = (
            CommandState.APPLIED
            if request.state == ControlRequestState.APPLIED.value
            else CommandState.REJECTED
        )
        settlement = command.settle(
            state,
            decided_by=request.decided_by or self._owner_actor,
            reason=request.decision_reason or "control request settled",
            result_code=f"control.{request.state}",
            result_ref=request.request_id,
        )
        settled = await commands.settle(command, settlement, transaction=transaction)
        await self._event_recorder.record_command_event(settled, transaction=transaction)

    async def _reject_persisted(self, request_id: str, reason: str) -> ControlRequest:
        async with self._state_store.transaction() as transaction:
            request = await self._state_store.controls.get(request_id)
            if request is None:
                raise ControlTargetError("control request disappeared before rejection")
            if request.state != ControlRequestState.PENDING.value:
                return request
            return await self._reject(request, reason, transaction=transaction)

    def _assert_bound_target(self, target: ControlTarget) -> None:
        if target.job_id != self._job_id:
            raise ControlTargetError("control target is outside the service job scope")
        if self._phase_run_id is not None and target.phase_run_id not in {None, self._phase_run_id}:
            raise ControlTargetError("control target is outside the service phase scope")
        if self._attempt_id is not None and target.attempt_id not in {None, self._attempt_id}:
            raise ControlTargetError("control target is outside the service attempt scope")

    async def _assert_target_exists(self, target: ControlTarget) -> None:
        """Validate target ownership through repository contracts."""

        if target.scope == "phase":
            phase_run = await self._state_store.phase_runs.get(target.phase_run_id or "")
            if phase_run is None or phase_run.job_id != target.job_id:
                raise ControlTargetError("control phase target is not owned by the job")
        elif target.scope == "attempt":
            attempt = await self._state_store.attempts.get(target.attempt_id or "")
            if attempt is None or attempt.phase_run_id != target.phase_run_id or attempt.job_id != target.job_id:
                raise ControlTargetError("control attempt target is not owned by the phase and job")

    async def _sync_job_record(self) -> None:
        if self._job_record is None:
            return
        current = await self._state_store.jobs.get(self._job_id)
        if current is not None:
            self._job_record.__dict__.update(current.__dict__)


__all__ = [
    "ControlAuthorizationError",
    "ControlAuthorizer",
    "CheckpointFactory",
    "ControlPointPolicy",
    "ControlRequestService",
    "ControlTargetError",
    "PhaseControlRequested",
]
