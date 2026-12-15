"""Lifecycle transition authority for ATLAS.

State definitions live in ``atlas.models.states`` so configuration, storage,
and the coordinator share one contract. This module is the core-owned
authority for mutation commands and delegates their durable compare-and-set
effects to the state-store transition repository; it does not perform
transport or worker side effects.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json

from atlas.execution.base import WorkResult, WorkResultValidation, WorkSpec, WorkValidationIssue
from atlas.execution.validation import (
    CoordinatorResultValidation,
    ResultValidationPolicy,
    validate_work_result,
)
from atlas.models.states import (
    AttemptState,
    PhaseState,
    STATE_TABLES,
    LegacyStateDecision,
    StateTable,
    StateEntity,
    TransitionCommand,
    TransitionError,
    TransitionErrorCode,
    TransitionPolicy,
    TransitionReason,
    TransitionResult,
    map_legacy_state,
    map_legacy_record,
    state_tables_document,
)
from atlas.models.claims import ClaimAuthorization, ClaimAuthority, ClaimHeartbeatOutcome
from atlas.events.recorder import DurableEventRecorder
from atlas.persistence.repositories.work_results import WorkResultEvidence, evidence_for_result
from atlas.persistence.base import StateStore, Transaction
from atlas.models.contracts import sha256_digest


def _legacy_job_status(state: str) -> str:
    return {
        "pending": "pending",
        "running": "running",
        "pause_requested": "running",
        "paused": "paused",
        "waiting_review": "running",
        "cancel_requested": "running",
        "succeeded": "completed",
        "failed": "error",
        "cancelled": "cancelled",
        "blocked": "error",
    }.get(state, "error")


def _legacy_phase_status(state: str) -> str:
    return {
        "pending": "pending",
        "running": "running",
        "retry_wait": "running",
        "waiting_review": "running",
        "succeeded": "completed",
        "degraded": "completed",
        "failed": "error",
        "blocked": "blocked",
        "cancelled": "cancelled",
        "skipped": "skipped",
    }.get(state, "error")


class PhaseBlocked(RuntimeError):
    """Stable signal for a phase that cannot safely enter its operation."""

    def __init__(self, code: str, reason: str) -> None:
        if not isinstance(code, str) or not code or len(code) > 128 or "\x00" in code:
            raise ValueError("phase block code must be a bounded non-empty string")
        if not isinstance(reason, str) or not reason or len(reason) > 512 or "\x00" in reason:
            raise ValueError("phase block reason must be a bounded non-empty string")
        self.code = code
        self.reason = reason
        super().__init__(f"{code}: {reason}")


@dataclass(frozen=True)
class WorkResultAcceptance:
    """Durable outcome of one coordinator result-admission attempt."""

    accepted: bool
    code: str
    duplicate: bool
    validation: WorkResultValidation
    evidence: WorkResultEvidence
    transition: TransitionResult | None = None


def _issue_from_evidence(payload: object) -> WorkValidationIssue:
    if not isinstance(payload, dict):
        return WorkValidationIssue("retained_validation_issue", "result", "retained validation issue was not an object", "malformed")
    return WorkValidationIssue(
        payload.get("code", "retained_validation_issue"),
        payload.get("field_name", "result"),
        payload.get("message", "retained validation issue"),
        payload.get("category", "malformed"),
    )


def _validation_from_evidence(evidence: WorkResultEvidence) -> WorkResultValidation:
    if evidence.accepted:
        return WorkResultValidation.ok()
    issues = tuple(_issue_from_evidence(item) for item in evidence.validation_issues)
    if not issues:
        issues = (WorkValidationIssue(evidence.validation_code, "result", "retained result was rejected", "commit"),)
    return WorkResultValidation.rejected(*issues)


class LifecycleCoordinator:
    """The sole production authority for durable lifecycle transitions."""

    def __init__(
        self,
        state_store: StateStore,
        *,
        policy: TransitionPolicy | None = None,
        require_claim: bool = False,
    ) -> None:
        self._state_store = state_store
        self._policy = policy or TransitionPolicy()
        self._event_recorder = DurableEventRecorder(state_store)
        self._require_claim = bool(require_claim)

    async def accept_work_result(
        self,
        spec: WorkSpec,
        result_or_payload: WorkResult | Mapping[str, object] | object,
        *,
        validation_policy: ResultValidationPolicy | None = None,
        now: datetime | None = None,
        claim: ClaimAuthority | None = None,
    ) -> WorkResultAcceptance:
        """Validate and atomically commit one terminal execution result.

        Backend output is never allowed to mutate lifecycle state directly.
        The coordinator loads the durable attempt inside its transaction,
        checks exact work/fence/configuration bindings and output authority,
        then commits the attempt transition, append-only outcome, durable
        event/outbox, and result evidence through one transaction boundary.
        Invalid, stale, and conflicting observations are retained as rejected
        evidence without publishing findings or outputs.
        """

        if not isinstance(spec, WorkSpec):
            raise TypeError("spec must be a WorkSpec")
        if now is not None and (now.tzinfo is None or now.utcoffset() is None):
            raise ValueError("now must be timezone-aware")
        parsed = result_or_payload if isinstance(result_or_payload, WorkResult) else WorkResult.parse(result_or_payload)
        parsed_result = parsed if isinstance(parsed, WorkResult) else parsed.result
        parsed_validation = WorkResultValidation.ok() if isinstance(parsed, WorkResult) else parsed.validation
        work_id = parsed_result.work_id if parsed_result is not None else spec.work_id
        result_digest = (
            parsed_result.result_digest
            if parsed_result is not None
            else hashlib.sha256(
                json.dumps(
                    {
                        "work_id": work_id,
                        "spec_digest": spec.spec_digest,
                        "issues": [item.to_dict() for item in parsed_validation.issues],
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
        )

        async with self._state_store.transaction() as transaction:
            existing = await self._state_store.work_results.get_exact(work_id, result_digest)
            if existing is not None:
                return WorkResultAcceptance(
                    accepted=existing.accepted,
                    code=existing.validation_code,
                    duplicate=True,
                    validation=_validation_from_evidence(existing),
                    evidence=existing,
                    transition=None,
                )

            prior = await self._state_store.work_results.list_by_work(work_id, limit=16)
            conflict = next((item for item in prior if item.result_digest != result_digest), None)
            attempt = await self._state_store.attempts.get(spec.attempt_id)
            if attempt is None:
                authority_validation = await validate_work_result(
                    result_or_payload,
                    spec,
                    None,
                    policy=validation_policy,
                    now=now,
                )
                evidence = evidence_for_result(
                    authority_validation.result,
                    spec_digest=spec.spec_digest,
                    attempt_id=spec.attempt_id,
                    phase_run_id=None,
                    job_id=None,
                    fencing_token=spec.fencing_token,
                    accepted=False,
                    validation_code=authority_validation.code,
                    validation_issues=tuple(item.to_dict() for item in authority_validation.validation.issues),
                    work_id=work_id,
                    malformed_payload_digest=result_digest,
                )
                stored = await self._state_store.work_results.append(evidence, transaction=transaction)
                return WorkResultAcceptance(False, authority_validation.code, False, authority_validation.validation, stored, None)

            claim_authorization = await self._check_claim_authority(
                claim,
                now=now,
                transaction=transaction,
            )
            if claim_authorization is not None and not claim_authorization.accepted:
                validation = WorkResultValidation.rejected(
                    WorkValidationIssue(
                        "claim_authority_rejected",
                        "claim",
                        "claim authority was not accepted for this result commit",
                        "authority",
                    )
                )
                evidence = evidence_for_result(
                    parsed_result,
                    spec_digest=spec.spec_digest,
                    attempt_id=attempt.attempt_id,
                    phase_run_id=attempt.phase_run_id,
                    job_id=attempt.job_id,
                    fencing_token=attempt.fencing_token,
                    accepted=False,
                    validation_code=claim_authorization.code,
                    validation_issues=tuple(item.to_dict() for item in validation.issues),
                    work_id=work_id,
                    malformed_payload_digest=result_digest,
                )
                stored = await self._state_store.work_results.append(evidence, transaction=transaction)
                return WorkResultAcceptance(False, claim_authorization.code, False, validation, stored, None)

            if conflict is not None:
                validation = WorkResultValidation.rejected(
                    WorkValidationIssue(
                        "conflicting_result",
                        "work_id",
                        "another result with the same work identity is already retained",
                        "foreign",
                    )
                )
                evidence = evidence_for_result(
                    parsed_result,
                    spec_digest=spec.spec_digest,
                    attempt_id=attempt.attempt_id,
                    phase_run_id=attempt.phase_run_id,
                    job_id=attempt.job_id,
                    fencing_token=attempt.fencing_token,
                    accepted=False,
                    validation_code=validation.code,
                    validation_issues=tuple(item.to_dict() for item in validation.issues),
                )
                stored = await self._state_store.work_results.append(evidence, transaction=transaction)
                return WorkResultAcceptance(False, validation.code, False, validation, stored, None)

            authority_validation: CoordinatorResultValidation = await validate_work_result(
                result_or_payload,
                spec,
                attempt,
                expected_backend_id=attempt.backend_id,
                content_lookup=self._state_store.content.get_identity,
                workspace_lookup=self._state_store.workspaces.get_for_attempt,
                policy=validation_policy,
                now=now,
            )
            if not authority_validation.accepted:
                evidence = evidence_for_result(
                    authority_validation.result,
                    spec_digest=spec.spec_digest,
                    attempt_id=attempt.attempt_id,
                    phase_run_id=attempt.phase_run_id,
                    job_id=attempt.job_id,
                    fencing_token=attempt.fencing_token,
                    accepted=False,
                    validation_code=authority_validation.code,
                    validation_issues=tuple(item.to_dict() for item in authority_validation.validation.issues),
                    work_id=work_id,
                    malformed_payload_digest=result_digest,
                )
                stored = await self._state_store.work_results.append(evidence, transaction=transaction)
                return WorkResultAcceptance(False, authority_validation.code, False, authority_validation.validation, stored, None)

            assert authority_validation.result is not None
            assert authority_validation.target_state is not None
            result = authority_validation.result
            reason = {
                AttemptState.SUCCEEDED: TransitionReason.SUCCESS,
                AttemptState.FAILED: TransitionReason.FAILURE,
                AttemptState.TIMED_OUT: TransitionReason.TIMEOUT,
                AttemptState.CANCELLED: TransitionReason.CANCEL_REQUESTED,
            }[authority_validation.target_state]
            command = TransitionCommand(
                entity=StateEntity.ATTEMPT,
                entity_id=attempt.attempt_id,
                current=AttemptState.RUNNING,
                requested=authority_validation.target_state,
                reason=reason,
                evidence_refs=(
                    spec.spec_digest,
                    result.result_digest,
                    *((claim.claim_id, str(claim.fencing_generation)) if claim is not None else ()),
                ),
                idempotency_key=f"work-result:{work_id}:{result.result_digest}",
                correlation_id=f"work:{work_id}",
                expected_version=attempt.state_version,
                fencing_token=attempt.fencing_token,
                expected_fencing_epoch=attempt.fencing_epoch,
                error_class=result.error_code,
                result_digest=result.result_digest,
            )
            try:
                transition = await self.transition_attempt_in_transaction(
                    command,
                    outcome_class=f"execution_{result.status}",
                    transaction=transaction,
                    allow_parallel_attempts=True,
                    error_class=result.error_code,
                    result_digest=result.result_digest,
                    evidence_digest=result.result_digest,
                    work_digest=spec.spec_digest,
                    claim=claim,
                    now=now,
                )
            except TransitionError as exc:
                validation = WorkResultValidation.rejected(
                    WorkValidationIssue(
                        "transition_rejected",
                        "attempt.state",
                        "durable attempt compare-and-set rejected the result commit",
                        "stale",
                    )
                )
                evidence = evidence_for_result(
                    result,
                    spec_digest=spec.spec_digest,
                    attempt_id=attempt.attempt_id,
                    phase_run_id=attempt.phase_run_id,
                    job_id=attempt.job_id,
                    fencing_token=attempt.fencing_token,
                    accepted=False,
                    validation_code=validation.code,
                    validation_issues=tuple(item.to_dict() for item in validation.issues),
                    transition_id=exc.transition_id,
                )
                stored = await self._state_store.work_results.append(evidence, transaction=transaction)
                return WorkResultAcceptance(False, validation.code, False, validation, stored, None)

            evidence = evidence_for_result(
                result,
                spec_digest=spec.spec_digest,
                attempt_id=attempt.attempt_id,
                phase_run_id=attempt.phase_run_id,
                job_id=attempt.job_id,
                fencing_token=attempt.fencing_token,
                accepted=True,
                validation_code="accepted",
                validation_issues=(),
                transition_id=transition.transition_id,
            )
            stored = await self._state_store.work_results.append(evidence, transaction=transaction)
            return WorkResultAcceptance(True, "accepted", False, WorkResultValidation.ok(), stored, transition)

    async def transition(self, command: TransitionCommand) -> TransitionResult:
        """Validate and atomically apply one versioned transition."""

        result: TransitionResult | None = None
        failure: TransitionError | None = None
        async with self._state_store.transaction() as transaction:
            try:
                result = await self.transition_in_transaction(command, transaction=transaction)
            except TransitionError as exc:
                # Keep the rejection audit committed, then expose the same
                # error to the caller after the transaction closes.
                failure = exc
        if failure is not None:
            raise failure
        if result is None:  # pragma: no cover - defensive transaction guard
            raise RuntimeError("lifecycle transition produced no result")
        return result

    async def transition_in_transaction(
        self,
        command: TransitionCommand,
        *,
        transaction: Transaction,
    ) -> TransitionResult:
        """Apply one lifecycle transition inside an existing store transaction.

        Control acknowledgements use this boundary to commit the request
        decision and the guarded lifecycle change atomically at a safe point.
        The caller owns the transaction and therefore also owns rollback.
        """

        if not command.entity_id or not command.correlation_id:
            raise TransitionError(
                TransitionErrorCode.INVALID_COMMAND,
                current=str(getattr(command.current, "value", command.current)),
                requested=str(getattr(command.requested, "value", command.requested)),
                message="entity_id and correlation_id are required for durable transitions",
            )
        expected = self._policy.validate(command)
        receipt = await self._state_store.transitions.apply(command, transaction=transaction)
        if receipt.accepted and receipt.outcome == "applied" and not receipt.replayed:
            await self._event_recorder.record_transition(
                command,
                receipt,
                event_type=expected.event_type,
                transaction=transaction,
            )
        if not receipt.accepted:
            code = next(
                (item for item in TransitionErrorCode if item.value == receipt.error_code),
                TransitionErrorCode.INVALID_COMMAND,
            )
            raise TransitionError(
                code,
                current=receipt.current_state,
                requested=str(getattr(command.requested, "value", command.requested)),
                message="compare-and-set transition was rejected",
                expected_version=command.expected_version,
                observed_version=receipt.current_version,
                fencing_epoch=receipt.fencing_epoch,
                transition_id=receipt.transition_id,
            )
        return TransitionResult(
            entity=expected.entity,
            current=expected.current,
            requested=expected.requested,
            changed=receipt.outcome == "applied",
            terminal=expected.terminal,
            event_type=expected.event_type,
            reason=expected.reason,
            transition_id=receipt.transition_id,
            expected_version=command.expected_version,
            resulting_version=receipt.resulting_version or command.expected_version,
            fencing_epoch=receipt.fencing_epoch,
        )

    async def transition_job(self, command: TransitionCommand, *, job: object | None = None) -> TransitionResult:
        result = await self.transition(command)
        if job is not None and result.changed:
            setattr(job, "lifecycle_state", result.requested)
            setattr(job, "state_version", result.resulting_version)
            if result.fencing_epoch is not None:
                setattr(job, "fencing_epoch", result.fencing_epoch)
            from atlas.models.states import PipelineStatus

            setattr(job, "status", PipelineStatus(_legacy_job_status(result.requested)))
        return result

    async def transition_phase(self, command: TransitionCommand, *, phase: object | None = None) -> TransitionResult:
        result = await self.transition(command)
        if phase is not None and result.changed:
            setattr(phase, "status", _legacy_phase_status(result.requested))
            if result.terminal:
                from datetime import UTC, datetime

                setattr(phase, "completed_at", datetime.now(UTC))
        return result

    async def close_phase_from_barrier(
        self,
        *,
        phase_run_id: str,
        expected_version: int,
        aggregate_digest: str,
        plan_digest: str,
        expected_fencing_epoch: int | None = None,
        correlation_id: str | None = None,
        phase: object | None = None,
    ) -> TransitionResult:
        """Close a running phase only from a validated deterministic barrier.

        Work-item repositories and aggregators may produce evidence, but they
        do not own lifecycle state.  This narrow helper keeps the phase close
        command construction in the coordinator and binds the transition to
        both the immutable plan and the aggregate result.
        """

        phase_run_id = str(phase_run_id)
        aggregate_digest = sha256_digest(aggregate_digest, field_name="aggregate_digest")
        plan_digest = sha256_digest(plan_digest, field_name="plan_digest")
        if not phase_run_id or len(phase_run_id) > 256:
            raise ValueError("phase_run_id must be a bounded non-empty string")
        return await self.transition_phase(
            TransitionCommand(
                entity=StateEntity.PHASE,
                entity_id=phase_run_id,
                current=PhaseState.RUNNING,
                requested=PhaseState.SUCCEEDED,
                reason=TransitionReason.SUCCESS,
                expected_version=expected_version,
                expected_fencing_epoch=expected_fencing_epoch,
                correlation_id=correlation_id or f"phase-barrier:{phase_run_id}:{aggregate_digest}",
                idempotency_key=f"phase-barrier:{phase_run_id}:{aggregate_digest}",
                evidence_refs=(plan_digest, aggregate_digest),
                result_digest=aggregate_digest,
            ),
            phase=phase,
        )

    async def block_phase(
        self,
        *,
        phase_run_id: str,
        expected_version: int,
        code: str,
        reason: str,
        evidence_refs: tuple[str, ...] = (),
        correlation_id: str | None = None,
        phase: object | None = None,
        result_digest: str | None = None,
    ) -> TransitionResult:
        """Apply the canonical running-to-blocked phase transition.

        Phase handlers report a bounded :class:`PhaseBlocked` signal; only
        this coordinator constructs the state mutation and its durable
        transition event. The phase run itself is the default audit anchor.
        """

        if not evidence_refs:
            evidence_refs = (phase_run_id,)
        return await self.transition_phase(
            TransitionCommand(
                entity=StateEntity.PHASE,
                entity_id=phase_run_id,
                current=PhaseState.RUNNING,
                requested=PhaseState.BLOCKED,
                reason=TransitionReason.RECONCILIATION,
                expected_version=expected_version,
                correlation_id=correlation_id or phase_run_id,
                evidence_refs=evidence_refs,
                error_class=code,
                result_digest=result_digest,
            ),
            phase=phase,
        )

    async def transition_attempt(
        self,
        command: TransitionCommand,
        *,
        outcome_class: str,
        error_class: str | None = None,
        error_digest: str | None = None,
        checkpoint_ref: str | None = None,
        work_digest: str | None = None,
        result_digest: str | None = None,
        evidence_digest: str | None = None,
        allow_parallel_attempts: bool = False,
        claim: ClaimAuthority | None = None,
        now: datetime | None = None,
    ) -> TransitionResult:
        """Apply an attempt transition and append its evidence atomically."""

        if command.entity != StateEntity.ATTEMPT and str(getattr(command.entity, "value", command.entity)) != StateEntity.ATTEMPT.value:
            raise TransitionError(
                TransitionErrorCode.INVALID_COMMAND,
                current=str(getattr(command.current, "value", command.current)),
                requested=str(getattr(command.requested, "value", command.requested)),
                message="attempt outcomes require an attempt transition command",
            )
        if not command.entity_id:
            raise TransitionError(
                TransitionErrorCode.INVALID_COMMAND,
                current=str(getattr(command.current, "value", command.current)),
                requested=str(getattr(command.requested, "value", command.requested)),
                message="attempt transition requires an entity_id",
            )
        expected = self._policy.validate(command)
        async with self._state_store.transaction() as transaction:
            await self._require_claim_authority(claim, now=now, transaction=transaction, expected=expected)
            receipt = await self._state_store.transitions.apply(
                command,
                transaction=transaction,
                allow_parallel_attempts=allow_parallel_attempts,
            )
            if receipt.accepted and receipt.outcome == "applied" and not receipt.replayed:
                attempt = await self._state_store.attempts.get(command.entity_id)
                if attempt is None:
                    raise TransitionError(
                        TransitionErrorCode.UNKNOWN_RECORD,
                        current=expected.current,
                        requested=expected.requested,
                        message="attempt disappeared while recording transition evidence",
                    )
                from atlas.models.attempts import AttemptOutcomeRecord

                await self._state_store.attempts.append_outcome(
                    AttemptOutcomeRecord(
                        outcome_id=receipt.transition_id,
                        attempt_id=attempt.attempt_id,
                        phase_run_id=attempt.phase_run_id,
                        job_id=attempt.job_id,
                        sequence=receipt.resulting_version or 1,
                        state=attempt.state if attempt.state == expected.requested else expected.requested,
                        outcome_class=outcome_class,
                        error_class=error_class,
                        error_digest=error_digest,
                        checkpoint_ref=checkpoint_ref,
                        work_digest=work_digest,
                        result_digest=result_digest,
                        evidence_digest=evidence_digest,
                    ),
                    transaction=transaction,
                )
                await self._event_recorder.record_transition(
                    command,
                    receipt,
                    event_type=expected.event_type,
                    transaction=transaction,
                    payload_extra={
                        "outcome_class": outcome_class,
                        "error_class": error_class,
                        "error_digest": error_digest,
                        "checkpoint_ref": checkpoint_ref,
                        "work_digest": work_digest,
                        "result_digest": result_digest,
                        "attempt_evidence_digest": evidence_digest,
                    },
                )
                await self._settle_claim_if_terminal(
                    claim,
                    expected=expected,
                    now=now,
                    transaction=transaction,
                )
        if not receipt.accepted:
            code = next(
                (item for item in TransitionErrorCode if item.value == receipt.error_code),
                TransitionErrorCode.INVALID_COMMAND,
            )
            raise TransitionError(
                code,
                current=receipt.current_state,
                requested=expected.requested,
                message="compare-and-set attempt transition was rejected",
                expected_version=command.expected_version,
                observed_version=receipt.current_version,
                fencing_epoch=receipt.fencing_epoch,
                transition_id=receipt.transition_id,
            )
        return TransitionResult(
            entity=expected.entity,
            current=expected.current,
            requested=expected.requested,
            changed=receipt.outcome == "applied",
            terminal=expected.terminal,
            event_type=expected.event_type,
            reason=expected.reason,
            transition_id=receipt.transition_id,
            expected_version=command.expected_version,
            resulting_version=receipt.resulting_version or command.expected_version,
            fencing_epoch=receipt.fencing_epoch,
        )

    async def transition_attempt_in_transaction(
        self,
        command: TransitionCommand,
        *,
        outcome_class: str,
        transaction: Transaction,
        error_class: str | None = None,
        error_digest: str | None = None,
        checkpoint_ref: str | None = None,
        work_digest: str | None = None,
        result_digest: str | None = None,
        evidence_digest: str | None = None,
        allow_parallel_attempts: bool = False,
        claim: ClaimAuthority | None = None,
        now: datetime | None = None,
    ) -> TransitionResult:
        """Apply an attempt transition in a caller-owned atomic boundary."""

        if command.entity != StateEntity.ATTEMPT and str(getattr(command.entity, "value", command.entity)) != StateEntity.ATTEMPT.value:
            raise TransitionError(
                TransitionErrorCode.INVALID_COMMAND,
                current=str(getattr(command.current, "value", command.current)),
                requested=str(getattr(command.requested, "value", command.requested)),
                message="attempt outcomes require an attempt transition command",
            )
        if not command.entity_id:
            raise TransitionError(
                TransitionErrorCode.INVALID_COMMAND,
                current=str(getattr(command.current, "value", command.current)),
                requested=str(getattr(command.requested, "value", command.requested)),
                message="attempt transition requires an entity_id",
            )
        expected = self._policy.validate(command)
        await self._require_claim_authority(claim, now=now, transaction=transaction, expected=expected)
        receipt = await self._state_store.transitions.apply(
            command,
            transaction=transaction,
            allow_parallel_attempts=allow_parallel_attempts,
        )
        if not receipt.accepted:
            raise TransitionError(
                next(
                    (item for item in TransitionErrorCode if item.value == receipt.error_code),
                    TransitionErrorCode.INVALID_COMMAND,
                ),
                current=receipt.current_state,
                requested=expected.requested,
                message="compare-and-set attempt transition was rejected",
                expected_version=command.expected_version,
                observed_version=receipt.current_version,
                fencing_epoch=receipt.fencing_epoch,
                transition_id=receipt.transition_id,
            )
        if receipt.outcome == "applied" and not receipt.replayed:
            attempt = await self._state_store.attempts.get(command.entity_id)
            if attempt is None:
                raise TransitionError(
                    TransitionErrorCode.UNKNOWN_RECORD,
                    current=expected.current,
                    requested=expected.requested,
                    message="attempt disappeared while recording transition evidence",
                )
            from atlas.models.attempts import AttemptOutcomeRecord

            await self._state_store.attempts.append_outcome(
                AttemptOutcomeRecord(
                    outcome_id=receipt.transition_id,
                    attempt_id=attempt.attempt_id,
                    phase_run_id=attempt.phase_run_id,
                    job_id=attempt.job_id,
                    sequence=receipt.resulting_version or 1,
                    state=expected.requested,
                    outcome_class=outcome_class,
                    error_class=error_class,
                    error_digest=error_digest,
                    checkpoint_ref=checkpoint_ref,
                    work_digest=work_digest,
                    result_digest=result_digest,
                    evidence_digest=evidence_digest,
                ),
                transaction=transaction,
            )
            await self._event_recorder.record_transition(
                command,
                receipt,
                event_type=expected.event_type,
                transaction=transaction,
                payload_extra={
                    "outcome_class": outcome_class,
                    "error_class": error_class,
                    "error_digest": error_digest,
                    "checkpoint_ref": checkpoint_ref,
                    "work_digest": work_digest,
                    "result_digest": result_digest,
                    "attempt_evidence_digest": evidence_digest,
                },
            )
            await self._settle_claim_if_terminal(
                claim,
                expected=expected,
                now=now,
                transaction=transaction,
            )
        return TransitionResult(
            entity=expected.entity,
            current=expected.current,
            requested=expected.requested,
            changed=receipt.outcome == "applied",
            terminal=expected.terminal,
            event_type=expected.event_type,
            reason=expected.reason,
            transition_id=receipt.transition_id,
            expected_version=command.expected_version,
            resulting_version=receipt.resulting_version or command.expected_version,
            fencing_epoch=receipt.fencing_epoch,
        )

    async def transition_history(self, entity_id: str, *, limit: int = 1000) -> list[dict[str, object]]:
        return await self._state_store.transitions.list(entity_id, limit=limit)

    async def _check_claim_authority(
        self,
        claim: ClaimAuthority | None,
        *,
        now: datetime | None,
        transaction: Transaction,
    ) -> ClaimAuthorization | None:
        if claim is None:
            if not self._require_claim:
                return None
            return ClaimAuthorization(False, "claim.required")
        current = now if now is not None else datetime.now(UTC)
        authorization = await self._state_store.claims.authorize(
            claim,
            now=current,
            transaction=transaction,
        )
        if not authorization.accepted:
            await self._state_store.claims.record_failure(
                claim,
                now=current,
                code=authorization.code,
                outcome=ClaimHeartbeatOutcome.STALE_RESULT.value,
                transaction=transaction,
            )
        return authorization

    async def _require_claim_authority(
        self,
        claim: ClaimAuthority | None,
        *,
        now: datetime | None,
        transaction: Transaction,
        expected: object,
    ) -> None:
        authorization = await self._check_claim_authority(claim, now=now, transaction=transaction)
        if authorization is not None and not authorization.accepted:
            raise TransitionError(
                TransitionErrorCode.UNAUTHORIZED_ACTOR,
                current=str(getattr(expected, "current", "unknown")),
                requested=str(getattr(expected, "requested", "unknown")),
                message=f"claim authority rejected: {authorization.code}",
                expected_version=getattr(expected, "expected_version", None),
                transition_id=claim.claim_id if claim is not None else None,
            )

    async def _settle_claim_if_terminal(
        self,
        claim: ClaimAuthority | None,
        *,
        expected: object,
        now: datetime | None,
        transaction: Transaction,
    ) -> None:
        if claim is None or not bool(getattr(expected, "terminal", False)):
            return
        current = now if now is not None else datetime.now(UTC)
        settled = await self._state_store.claims.release(
            claim,
            now=current,
            reason=f"attempt_terminal:{getattr(getattr(expected, 'requested', None), 'value', getattr(expected, 'requested', 'terminal'))}",
            final_state="completed",
            transaction=transaction,
        )
        if settled is None:
            raise TransitionError(
                TransitionErrorCode.UNAUTHORIZED_ACTOR,
                current=str(getattr(expected, "current", "unknown")),
                requested=str(getattr(expected, "requested", "unknown")),
                message="claim settlement was rejected after the terminal transition",
                expected_version=getattr(expected, "expected_version", None),
                transition_id=claim.claim_id,
            )

__all__ = [
    "PhaseBlocked",
    "STATE_TABLES",
    "LegacyStateDecision",
    "StateTable",
    "TransitionCommand",
    "TransitionError",
    "TransitionErrorCode",
    "TransitionPolicy",
    "TransitionResult",
    "LifecycleCoordinator",
    "WorkResultAcceptance",
    "map_legacy_state",
    "map_legacy_record",
    "state_tables_document",
]
