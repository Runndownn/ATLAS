"""Core-owned immutable checkpoint creation and fail-closed resume decisions."""

from __future__ import annotations

import hashlib
import inspect
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from atlas.events.recorder import DurableEventRecorder
from atlas.models.attempts import AttemptRecord, PhaseRunRecord
from atlas.models.checkpoints import (
    Checkpoint,
    PhaseCheckpointPolicy,
    ResumeDecision,
    ResumeDecisionKind,
    SafePointClass,
    safe_point_at_least,
)
from atlas.models.contracts import bounded_text, redact_text
from atlas.persistence.base import StateStore, Transaction


_SHA256 = re.compile(r"^[0-9a-f]{64}$")
OutputReferenceValidator = Callable[[str], bool | Awaitable[bool]]


class CheckpointValidationError(ValueError):
    """Raised when a checkpoint cannot be safely created or consumed."""


@dataclass(frozen=True)
class CheckpointValidationContext:
    """Exact authority fields a resume candidate must match."""

    job_id: str
    phase_run_id: str
    attempt_id: str
    phase: str
    operation: str
    phase_version: str
    operation_version: str
    input_version: str
    config_version: str
    policy_version: str
    input_digest: str
    config_digest: str
    policy_digest: str
    backend_id: str
    plugin_version: str
    fencing_epoch: int
    required_safe_point_class: SafePointClass | str = SafePointClass.BATCH
    resume_mode: ResumeDecisionKind | str = ResumeDecisionKind.RESTART_PHASE

    def __post_init__(self) -> None:
        for field_name in (
            "job_id",
            "phase_run_id",
            "attempt_id",
            "phase",
            "operation",
            "phase_version",
            "operation_version",
            "input_version",
            "config_version",
            "policy_version",
            "backend_id",
            "plugin_version",
        ):
            object.__setattr__(self, field_name, bounded_text(getattr(self, field_name), field_name=field_name, maximum=256))
        for field_name in ("input_digest", "config_digest", "policy_digest"):
            object.__setattr__(self, field_name, _canonical_identity_digest(getattr(self, field_name)))
        if isinstance(self.fencing_epoch, bool) or not isinstance(self.fencing_epoch, int) or self.fencing_epoch < 0:
            raise ValueError("fencing_epoch must be a non-negative integer")
        safe_point = getattr(self.required_safe_point_class, "value", self.required_safe_point_class)
        if safe_point not in {item.value for item in SafePointClass}:
            raise ValueError("unsupported required safe-point class")
        object.__setattr__(self, "required_safe_point_class", safe_point)
        resume_mode = getattr(self.resume_mode, "value", self.resume_mode)
        if resume_mode not in {item.value for item in ResumeDecisionKind}:
            raise ValueError("unsupported resume mode")
        object.__setattr__(self, "resume_mode", resume_mode)

    @classmethod
    def from_records(
        cls,
        phase_run: PhaseRunRecord,
        attempt: AttemptRecord,
        *,
        policy: PhaseCheckpointPolicy,
        config_digest: str | None = None,
        policy_digest: str | None = None,
    ) -> "CheckpointValidationContext":
        return cls(
            job_id=phase_run.job_id,
            phase_run_id=phase_run.phase_run_id,
            attempt_id=attempt.attempt_id,
            phase=phase_run.phase,
            operation=policy.operation,
            phase_version=policy.phase_version,
            operation_version=policy.operation_version,
            input_version=policy.input_version,
            config_version=policy.config_version,
            policy_version=policy.policy_version,
            input_digest=phase_run.input_digest,
            config_digest=config_digest or phase_run.config_digest,
            policy_digest=policy_digest or phase_run.policy_digest,
            backend_id=attempt.backend_id,
            plugin_version=attempt.plugin_version or "none",
            fencing_epoch=attempt.fencing_epoch,
            required_safe_point_class=policy.checkpoint_granularity,
            resume_mode=policy.resume_mode,
        )


@dataclass(frozen=True)
class CheckpointEvaluation:
    """One checkpoint candidate and its persisted recovery decision."""

    checkpoint: Checkpoint | None
    decision: ResumeDecision


def _canonical_identity_digest(value: str) -> str:
    normalized = str(value)
    if _SHA256.fullmatch(normalized):
        return normalized
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


async def _reference_is_valid(
    reference: str,
    *,
    validator: OutputReferenceValidator | None,
    output_root: Path | None,
) -> bool:
    if validator is not None:
        result = validator(reference)
        return bool(await result) if inspect.isawaitable(result) else bool(result)
    if reference.startswith("cas:sha256:"):
        return bool(_SHA256.fullmatch(reference.removeprefix("cas:sha256:")))
    if reference.startswith("path:"):
        if output_root is None:
            return False
        relative = reference.removeprefix("path:")
        if not relative or Path(relative).is_absolute():
            return False
        root = output_root.resolve(strict=False)
        candidate = (root / relative).resolve(strict=False)
        try:
            contained = candidate.is_relative_to(root)
        except AttributeError:  # pragma: no cover - Python 3.10 compatibility guard
            contained = str(candidate).startswith(str(root))
        return contained and candidate.is_file() and not candidate.is_symlink()
    return False


class CheckpointService:
    """Create, validate, supersede, and query immutable checkpoint evidence."""

    def __init__(
        self,
        state_store: StateStore,
        *,
        validation_context: CheckpointValidationContext | None = None,
        policy: PhaseCheckpointPolicy | None = None,
        output_validator: OutputReferenceValidator | None = None,
        output_root: str | Path | None = None,
    ) -> None:
        self._state_store = state_store
        self._context = validation_context
        self._policy = policy or PhaseCheckpointPolicy()
        self._output_validator = output_validator
        self._output_root = Path(output_root).resolve(strict=False) if output_root is not None else None
        self._event_recorder = DurableEventRecorder(state_store)

    @property
    def policy(self) -> PhaseCheckpointPolicy:
        return self._policy

    async def create(
        self,
        checkpoint: Checkpoint,
        *,
        cancellation: Any | None = None,
    ) -> Checkpoint:
        """Validate and durably create one checkpoint in its own transaction."""

        self._check_cancelled(cancellation)
        async with self._state_store.transaction() as transaction:
            return await self.create_in_transaction(checkpoint, transaction=transaction, cancellation=cancellation)

    async def create_in_transaction(
        self,
        checkpoint: Checkpoint,
        *,
        transaction: Transaction,
        cancellation: Any | None = None,
    ) -> Checkpoint:
        """Create a checkpoint inside a caller-owned atomic safe-point transaction."""

        self._check_cancelled(cancellation)
        if not isinstance(checkpoint, Checkpoint):
            raise TypeError("checkpoint must be a Checkpoint")
        await self._validate_creation(checkpoint)
        accepted, _created = await self._state_store.checkpoints.create(checkpoint, transaction=transaction)
        return accepted

    async def create_boundary_in_transaction(
        self,
        *,
        checkpoint_id: str | None = None,
        cursor: dict[str, Any] | None = None,
        transaction: Transaction,
        cancellation: Any | None = None,
    ) -> Checkpoint:
        """Create the deterministic phase-boundary checkpoint used by controls."""

        context = self._context
        if context is None:
            raise CheckpointValidationError("boundary checkpoint creation requires an execution context")
        phase_run = await self._state_store.phase_runs.get(context.phase_run_id)
        attempt = await self._state_store.attempts.get(context.attempt_id)
        if phase_run is None or attempt is None:
            raise CheckpointValidationError("boundary checkpoint execution identity is unavailable")
        previous = await self._state_store.checkpoints.list(
            context.job_id,
            phase=context.phase,
            phase_run_id=context.phase_run_id,
            attempt_id=context.attempt_id,
            include_superseded=False,
            limit=1,
        )
        boundary_cursor = dict(cursor or {})
        boundary_cursor.setdefault("safe_point_class", self._policy.checkpoint_granularity)
        boundary_cursor.setdefault("recovery_rule", self._policy.resume_mode)
        boundary_cursor.setdefault("checkpoint_operation", self._policy.operation)
        checkpoint = Checkpoint(
            checkpoint_id=checkpoint_id or f"checkpoint-{uuid4()}",
            job_id=context.job_id,
            phase_run_id=context.phase_run_id,
            attempt_id=context.attempt_id,
            phase=context.phase,
            operation=context.operation,
            phase_version=context.phase_version,
            operation_version=context.operation_version,
            input_version=context.input_version,
            config_version=context.config_version,
            policy_version=context.policy_version,
            input_digest=_canonical_identity_digest(phase_run.input_digest),
            config_digest=context.config_digest,
            policy_digest=context.policy_digest,
            cursor=boundary_cursor,
            output_refs=(),
            safe_point_class=self._policy.checkpoint_granularity,
            backend_id=attempt.backend_id,
            plugin_version=attempt.plugin_version or "none",
            fencing_epoch=attempt.fencing_epoch,
            predecessor_checkpoint_id=previous[0].checkpoint_id if previous else None,
        )
        return await self.create_in_transaction(checkpoint, transaction=transaction, cancellation=cancellation)

    async def validate(
        self,
        checkpoint: Checkpoint,
        *,
        validation_context: CheckpointValidationContext | None = None,
    ) -> ResumeDecision:
        """Evaluate a candidate without recording a decision or event."""

        return await self._evaluate(checkpoint, validation_context or self._context)

    async def evaluate_resume(
        self,
        checkpoint_id: str,
        *,
        validation_context: CheckpointValidationContext | None = None,
    ) -> CheckpointEvaluation:
        """Persist the decision and diagnostic event for one checkpoint."""

        checkpoint = await self._state_store.checkpoints.get(checkpoint_id)
        if checkpoint is None:
            decision = self._decision(
                checkpoint_id,
                ResumeDecisionKind.REJECT,
                "checkpoint record is missing; execution must not resume",
            )
            return CheckpointEvaluation(None, decision)
        decision = await self._evaluate(checkpoint, validation_context or self._context)
        await self._record_decision(checkpoint, decision)
        return CheckpointEvaluation(checkpoint, decision)

    async def latest_compatible(
        self,
        job_id: str,
        *,
        phase: str | None = None,
        validation_context: CheckpointValidationContext | None = None,
        limit: int = 100,
    ) -> CheckpointEvaluation | None:
        """Return the newest non-superseded candidate that passes validation."""

        candidates = await self._state_store.checkpoints.list(job_id, phase=phase, limit=limit)
        if not candidates:
            return None
        last_evaluation: CheckpointEvaluation | None = None
        for candidate in candidates:
            decision = await self._evaluate(candidate, validation_context or self._context)
            await self._record_decision(candidate, decision)
            evaluation = CheckpointEvaluation(candidate, decision)
            last_evaluation = evaluation
            if decision.decision != ResumeDecisionKind.REJECT.value:
                return evaluation
        return last_evaluation

    async def supersede(self, checkpoint_id: str, superseded_by_id: str, *, reason: str) -> bool:
        async with self._state_store.transaction() as transaction:
            return await self._state_store.checkpoints.supersede(
                checkpoint_id,
                superseded_by_id,
                reason=reason,
                transaction=transaction,
            )

    async def list(self, job_id: str, *, phase: str | None = None, limit: int = 100) -> list[Checkpoint]:
        return await self._state_store.checkpoints.list(job_id, phase=phase, limit=limit)

    async def decisions(self, checkpoint_id: str, *, limit: int = 100) -> list[ResumeDecision]:
        return await self._state_store.checkpoints.list_decisions(checkpoint_id, limit=limit)

    async def _validate_creation(self, checkpoint: Checkpoint) -> None:
        context = self._context
        if context is not None:
            decision = await self._evaluate(checkpoint, context, for_creation=True)
            if decision.decision == ResumeDecisionKind.REJECT.value:
                raise CheckpointValidationError(decision.reason)
        phase_run = await self._state_store.phase_runs.get(checkpoint.phase_run_id)
        attempt = await self._state_store.attempts.get(checkpoint.attempt_id)
        job = await self._state_store.jobs.get(checkpoint.job_id)
        if job is None or phase_run is None or attempt is None:
            raise CheckpointValidationError("checkpoint identity is not bound to existing job, phase, and attempt")
        if phase_run.job_id != checkpoint.job_id or attempt.job_id != checkpoint.job_id or attempt.phase_run_id != checkpoint.phase_run_id:
            raise CheckpointValidationError("checkpoint identity crosses lifecycle ownership boundaries")
        if phase_run.phase != checkpoint.phase:
            raise CheckpointValidationError("checkpoint phase does not match the phase run")
        if phase_run.state not in {"running", "retry_wait"}:
            raise CheckpointValidationError("checkpoint can only be created at an active or retry-safe phase state")
        if attempt.state not in {"ready", "running", "cancelled"}:
            raise CheckpointValidationError("checkpoint attempt is not in a checkpointable state")
        if _canonical_identity_digest(phase_run.input_digest) != checkpoint.input_digest:
            raise CheckpointValidationError("checkpoint input identity does not match the phase run")
        if _canonical_identity_digest(phase_run.config_digest) != checkpoint.config_digest:
            raise CheckpointValidationError("checkpoint configuration identity does not match the phase run")
        if _canonical_identity_digest(phase_run.policy_digest) != checkpoint.policy_digest:
            raise CheckpointValidationError("checkpoint policy identity does not match the phase run")
        if _canonical_identity_digest(attempt.input_digest) != checkpoint.input_digest:
            raise CheckpointValidationError("checkpoint input identity does not match the attempt")
        if _canonical_identity_digest(attempt.config_digest) != checkpoint.config_digest:
            raise CheckpointValidationError("checkpoint configuration identity does not match the attempt")
        if _canonical_identity_digest(attempt.policy_digest) != checkpoint.policy_digest:
            raise CheckpointValidationError("checkpoint policy identity does not match the attempt")
        if attempt.backend_id != checkpoint.backend_id:
            raise CheckpointValidationError("checkpoint backend identity does not match the attempt")
        if (attempt.plugin_version or "none") != checkpoint.plugin_version:
            raise CheckpointValidationError("checkpoint plugin version does not match the attempt")
        if attempt.fencing_epoch != checkpoint.fencing_epoch:
            raise CheckpointValidationError("checkpoint fencing epoch is stale")
        if not safe_point_at_least(checkpoint.safe_point_class, self._policy.checkpoint_granularity):
            raise CheckpointValidationError("checkpoint safe point is weaker than the phase policy")
        await self._validate_outputs(checkpoint.output_refs)
        await self._validate_predecessor(checkpoint)

    async def _evaluate(
        self,
        checkpoint: Checkpoint,
        context: CheckpointValidationContext | None,
        *,
        for_creation: bool = False,
    ) -> ResumeDecision:
        reasons: list[str] = []
        try:
            phase_run = await self._state_store.phase_runs.get(checkpoint.phase_run_id)
            attempt = await self._state_store.attempts.get(checkpoint.attempt_id)
            job = await self._state_store.jobs.get(checkpoint.job_id)
            if job is None or phase_run is None or attempt is None:
                reasons.append("job, phase run, or attempt is missing")
            else:
                if phase_run.job_id != checkpoint.job_id or attempt.job_id != checkpoint.job_id or attempt.phase_run_id != checkpoint.phase_run_id:
                    reasons.append("checkpoint identity crosses lifecycle ownership boundaries")
                if phase_run.phase != checkpoint.phase:
                    reasons.append("phase identity mismatch")
                if phase_run.state not in {"running", "retry_wait"}:
                    reasons.append(f"phase run is {phase_run.state}, not a resumable state")
                if attempt.state not in {"running", "cancelled", "ready"}:
                    reasons.append(f"attempt is {attempt.state}, not a recoverable state")
                if _canonical_identity_digest(phase_run.input_digest) != checkpoint.input_digest:
                    reasons.append("input identity mismatch")
                if _canonical_identity_digest(phase_run.config_digest) != checkpoint.config_digest:
                    reasons.append("phase-run configuration identity mismatch")
                if _canonical_identity_digest(phase_run.policy_digest) != checkpoint.policy_digest:
                    reasons.append("phase-run policy identity mismatch")
                if _canonical_identity_digest(attempt.input_digest) != checkpoint.input_digest:
                    reasons.append("attempt input identity mismatch")
                if _canonical_identity_digest(attempt.config_digest) != checkpoint.config_digest:
                    reasons.append("attempt configuration identity mismatch")
                if _canonical_identity_digest(attempt.policy_digest) != checkpoint.policy_digest:
                    reasons.append("attempt policy identity mismatch")
                if attempt.backend_id != checkpoint.backend_id:
                    reasons.append("backend identity mismatch")
                if (attempt.plugin_version or "none") != checkpoint.plugin_version:
                    reasons.append("plugin version mismatch")
                if attempt.fencing_epoch != checkpoint.fencing_epoch:
                    reasons.append("fencing epoch is stale")
                if getattr(job, "lifecycle_state", getattr(job, "status", "")) in {"succeeded", "failed", "cancelled", "blocked"}:
                    reasons.append("job is terminal")
            if context is not None:
                comparisons = (
                    ("job identity", checkpoint.job_id, context.job_id),
                    ("phase-run identity", checkpoint.phase_run_id, context.phase_run_id),
                    ("attempt identity", checkpoint.attempt_id, context.attempt_id),
                    ("phase", checkpoint.phase, context.phase),
                    ("operation", checkpoint.operation, context.operation),
                    ("phase version", checkpoint.phase_version, context.phase_version),
                    ("operation version", checkpoint.operation_version, context.operation_version),
                    ("input version", checkpoint.input_version, context.input_version),
                    ("config version", checkpoint.config_version, context.config_version),
                    ("policy version", checkpoint.policy_version, context.policy_version),
                    ("input digest", checkpoint.input_digest, context.input_digest),
                    ("config digest", checkpoint.config_digest, context.config_digest),
                    ("policy digest", checkpoint.policy_digest, context.policy_digest),
                    ("backend", checkpoint.backend_id, context.backend_id),
                    ("plugin version", checkpoint.plugin_version, context.plugin_version),
                    ("fencing epoch", checkpoint.fencing_epoch, context.fencing_epoch),
                )
                reasons.extend(f"{label} mismatch" for label, actual, expected in comparisons if actual != expected)
                if not safe_point_at_least(checkpoint.safe_point_class, context.required_safe_point_class):
                    reasons.append("safe-point class is weaker than the current phase policy")
            await self._validate_outputs(checkpoint.output_refs)
            await self._validate_predecessor(checkpoint)
        except (CheckpointValidationError, ValueError, KeyError, TypeError) as exc:
            reasons.append(str(exc))
        if reasons:
            return self._decision(checkpoint.checkpoint_id, ResumeDecisionKind.REJECT, "; ".join(dict.fromkeys(reasons)))
        if for_creation:
            return self._decision(checkpoint.checkpoint_id, ResumeDecisionKind.RESUME, "checkpoint creation invariants are satisfied")
        resume_mode = context.resume_mode if context is not None else self._policy.resume_mode
        return self._decision(
            checkpoint.checkpoint_id,
            resume_mode,
            "checkpoint identity, versions, fencing, cursor, and referenced outputs remain compatible",
        )

    async def _validate_outputs(self, output_refs: tuple[str, ...]) -> None:
        for reference in output_refs:
            if not await _reference_is_valid(reference, validator=self._output_validator, output_root=self._output_root):
                raise CheckpointValidationError(f"referenced output is missing, corrupt, or outside its allowed identity boundary: {reference}")

    async def _validate_predecessor(self, checkpoint: Checkpoint) -> None:
        predecessor_id = checkpoint.predecessor_checkpoint_id
        if predecessor_id is None:
            return
        seen: set[str] = {checkpoint.checkpoint_id}
        current = predecessor_id
        for _ in range(64):
            if current in seen:
                raise CheckpointValidationError("checkpoint predecessor chain contains a cycle")
            seen.add(current)
            predecessor = await self._state_store.checkpoints.get(current)
            if predecessor is None:
                raise CheckpointValidationError("checkpoint predecessor is missing")
            if (predecessor.job_id, predecessor.phase_run_id, predecessor.attempt_id) != (
                checkpoint.job_id,
                checkpoint.phase_run_id,
                checkpoint.attempt_id,
            ):
                raise CheckpointValidationError("checkpoint predecessor crosses execution identity")
            if predecessor.created_at >= checkpoint.created_at:
                raise CheckpointValidationError("checkpoint predecessor is not older than its successor")
            current = predecessor.predecessor_checkpoint_id or ""
            if not current:
                return
        raise CheckpointValidationError("checkpoint predecessor chain exceeds the bounded validation depth")

    async def _record_decision(self, checkpoint: Checkpoint, decision: ResumeDecision) -> None:
        async with self._state_store.transaction() as transaction:
            await self._state_store.checkpoints.record_decision(decision, transaction=transaction)
            await self._event_recorder.record_checkpoint_event(checkpoint, decision, transaction=transaction)

    @staticmethod
    def _decision(checkpoint_id: str, decision: ResumeDecisionKind | str, reason: str) -> ResumeDecision:
        return ResumeDecision(
            checkpoint_id=checkpoint_id,
            decision=decision,
            reason=redact_text(reason, field_name="reason", maximum=1024),
            evaluated_at=datetime.now(UTC),
        )

    @staticmethod
    def _check_cancelled(cancellation: Any | None) -> None:
        if cancellation is not None and bool(getattr(cancellation, "is_cancelled", False)):
            raise CheckpointValidationError("checkpoint operation cancelled before persistence")


__all__ = [
    "CheckpointEvaluation",
    "CheckpointService",
    "CheckpointValidationContext",
    "CheckpointValidationError",
    "OutputReferenceValidator",
]
