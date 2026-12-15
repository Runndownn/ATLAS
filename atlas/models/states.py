"""Authoritative lifecycle enums and transition tables.

The existing ``PipelineStatus`` enum is retained for the v0.1 compatibility
surface.  The explicit state machines below are the v1 lifecycle contract and
are intentionally data-first so they can be reviewed, serialized, and tested
before mutation code consumes them.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping


class PipelinePhase(str, Enum):
    """The immutable A-F semantic phase spine."""

    RECONNAISSANCE = "reconnaissance"
    FINGERPRINTING = "fingerprinting"
    STRUCTURAL_DISCOVERY = "structural_discovery"
    CONTROLLED_EXTRACTION = "controlled_extraction"
    DEEP_UNDERSTANDING = "deep_understanding"
    REVIEW_PROMOTION = "review_promotion"


CANONICAL_PHASES: tuple[PipelinePhase, ...] = tuple(PipelinePhase)


class FailurePolicy(str, Enum):
    """The one authoritative policy for a phase failure."""

    ABORT = "abort"
    CONTINUE = "continue"


class PhaseMode(str, Enum):
    """Whether a canonical phase executes or is explicitly skipped."""

    ENABLED = "enabled"
    DISABLED = "disabled"
    INAPPLICABLE = "inapplicable"


class RetentionMode(str, Enum):
    """Policy for whether verified source bytes must be retained."""

    REQUIRED = "required"
    PREFERRED = "preferred"
    IDENTITY_ONLY = "identity_only"


class BlobIntegrity(str, Enum):
    """Provider observation states; identity existence is not blob presence."""

    ABSENT = "absent"
    CORRUPT = "corrupt"
    UNKNOWN = "unknown"
    VERIFIED = "verified"


class PipelineStatus(str, Enum):
    """Pipeline and durable phase lifecycle statuses."""

    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    SKIPPED = "skipped"
    COMPLETED = "completed"
    ERROR = "error"
    CANCELLED = "cancelled"


STATE_SCHEMA_VERSION = "1.0"
LIFECYCLE_OWNER = "lifecycle_coordinator"


class StateEntity(str, Enum):
    """The four independently persisted lifecycle state machines."""

    JOB = "job"
    PHASE = "phase"
    ATTEMPT = "attempt"
    CONTROL_REQUEST = "control_request"


class JobState(str, Enum):
    """Durable job state, including explicit safe-boundary requests."""

    PENDING = "pending"
    RUNNING = "running"
    PAUSE_REQUESTED = "pause_requested"
    PAUSED = "paused"
    WAITING_REVIEW = "waiting_review"
    CANCEL_REQUESTED = "cancel_requested"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    BLOCKED = "blocked"


class PhaseState(str, Enum):
    """Phase-run outcome with skip, blocked, and degraded distinctions."""

    PENDING = "pending"
    RUNNING = "running"
    RETRY_WAIT = "retry_wait"
    WAITING_REVIEW = "waiting_review"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"
    BLOCKED = "blocked"
    DEGRADED = "degraded"


class AttemptState(str, Enum):
    """Fenced execution-attempt state."""

    READY = "ready"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    ABANDONED = "abandoned"


class ControlRequestState(str, Enum):
    """Idempotent operator/control-request state."""

    PENDING = "pending"
    APPLIED = "applied"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"


class TransitionReason(str, Enum):
    """Stable reason vocabulary attached to every legal transition."""

    WORKER_CLAIMED = "worker_claimed"
    PAUSE_REQUESTED = "pause_requested"
    CHECKPOINT_REACHED = "checkpoint_reached"
    RESUME_REQUESTED = "resume_requested"
    REVIEW_HOLD = "review_hold"
    REVIEW_RESOLVED = "review_resolved"
    CANCEL_REQUESTED = "cancel_requested"
    SUCCESS = "success"
    FAILURE = "failure"
    RETRY_SCHEDULED = "retry_scheduled"
    TIMEOUT = "timeout"
    LEASE_EXPIRED = "lease_expired"
    CONTROL_APPLIED = "control_applied"
    CONTROL_REJECTED = "control_rejected"
    CONTROL_SUPERSEDED = "control_superseded"
    RECONCILIATION = "reconciliation"


class TransitionErrorCode(str, Enum):
    """Machine-readable transition rejection reasons."""

    UNKNOWN_ENTITY = "E_LIFECYCLE_UNKNOWN_ENTITY"
    UNKNOWN_STATE = "E_LIFECYCLE_UNKNOWN_STATE"
    INVALID_TRANSITION = "E_LIFECYCLE_INVALID_TRANSITION"
    MISSING_EVIDENCE = "E_LIFECYCLE_MISSING_EVIDENCE"
    UNAUTHORIZED_ACTOR = "E_LIFECYCLE_UNAUTHORIZED_ACTOR"
    TERMINAL_IMMUTABLE = "E_LIFECYCLE_TERMINAL_IMMUTABLE"
    INVALID_COMMAND = "E_LIFECYCLE_INVALID_COMMAND"
    MISSING_FENCE = "E_LIFECYCLE_MISSING_FENCE"
    STALE_VERSION = "E_LIFECYCLE_STALE_VERSION"
    STALE_FENCE = "E_LIFECYCLE_STALE_FENCE"
    DUPLICATE_COMMAND = "E_LIFECYCLE_DUPLICATE_COMMAND"
    UNKNOWN_RECORD = "E_LIFECYCLE_UNKNOWN_RECORD"


def _value(value: str | Enum) -> str:
    return str(getattr(value, "value", value))


@dataclass(frozen=True)
class TransitionRule:
    """One legal edge in a state machine."""

    source: str
    target: str
    reason: TransitionReason
    event_type: str
    requires_evidence: bool = False
    terminal: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "reason": self.reason.value,
            "event_type": self.event_type,
            "requires_evidence": self.requires_evidence,
            "terminal": self.terminal,
        }


@dataclass(frozen=True)
class StateTable:
    """Complete machine-readable state and transition table."""

    entity: StateEntity
    owner: str
    states: tuple[str, ...]
    terminal_states: frozenset[str]
    transitions: tuple[TransitionRule, ...]

    def __post_init__(self) -> None:
        if len(set(self.states)) != len(self.states):
            raise ValueError(f"duplicate states in {self.entity.value} table")
        if not self.terminal_states.issubset(self.states):
            raise ValueError(f"terminal state is not declared in {self.entity.value} table")
        edges: set[tuple[str, str]] = set()
        for transition in self.transitions:
            edge = (transition.source, transition.target)
            if edge in edges:
                raise ValueError(f"duplicate transition in {self.entity.value} table: {edge}")
            edges.add(edge)
            if transition.source not in self.states or transition.target not in self.states:
                raise ValueError(f"transition references unknown state in {self.entity.value} table")
            if transition.terminal != (transition.target in self.terminal_states):
                raise ValueError(f"terminal flag mismatch in {self.entity.value} table")

    def successors(self, state: str | Enum) -> tuple[str, ...]:
        source = _value(state)
        return tuple(item.target for item in self.transitions if item.source == source)

    def predecessors(self, state: str | Enum) -> tuple[str, ...]:
        target = _value(state)
        return tuple(item.source for item in self.transitions if item.target == target)

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity": self.entity.value,
            "owner": self.owner,
            "states": list(self.states),
            "terminal_states": [state for state in self.states if state in self.terminal_states],
            "transitions": [item.to_dict() for item in self.transitions],
        }


def _rule(
    source: Enum,
    target: Enum,
    reason: TransitionReason,
    event_type: str,
    *,
    requires_evidence: bool = False,
    terminal: bool = False,
) -> TransitionRule:
    return TransitionRule(
        source=_value(source),
        target=_value(target),
        reason=reason,
        event_type=event_type,
        requires_evidence=requires_evidence,
        terminal=terminal,
    )


_JOB_TERMINAL = frozenset({JobState.SUCCEEDED.value, JobState.FAILED.value, JobState.CANCELLED.value, JobState.BLOCKED.value})
_PHASE_TERMINAL = frozenset({PhaseState.SUCCEEDED.value, PhaseState.FAILED.value, PhaseState.CANCELLED.value, PhaseState.SKIPPED.value, PhaseState.BLOCKED.value, PhaseState.DEGRADED.value})
_ATTEMPT_TERMINAL = frozenset({AttemptState.SUCCEEDED.value, AttemptState.FAILED.value, AttemptState.TIMED_OUT.value, AttemptState.CANCELLED.value, AttemptState.ABANDONED.value})
_CONTROL_TERMINAL = frozenset({ControlRequestState.APPLIED.value, ControlRequestState.REJECTED.value, ControlRequestState.SUPERSEDED.value})


STATE_TABLES: Mapping[str, StateTable] = MappingProxyType(
    {
        StateEntity.JOB.value: StateTable(
            entity=StateEntity.JOB,
            owner=LIFECYCLE_OWNER,
            states=tuple(item.value for item in JobState),
            terminal_states=_JOB_TERMINAL,
            transitions=(
                _rule(JobState.PENDING, JobState.RUNNING, TransitionReason.WORKER_CLAIMED, "job.started"),
                _rule(JobState.PENDING, JobState.CANCEL_REQUESTED, TransitionReason.CANCEL_REQUESTED, "job.cancel_requested"),
                _rule(JobState.RUNNING, JobState.PAUSE_REQUESTED, TransitionReason.PAUSE_REQUESTED, "job.pause_requested"),
                _rule(JobState.RUNNING, JobState.CANCEL_REQUESTED, TransitionReason.CANCEL_REQUESTED, "job.cancel_requested"),
                _rule(JobState.RUNNING, JobState.WAITING_REVIEW, TransitionReason.REVIEW_HOLD, "job.waiting_review", requires_evidence=True),
                _rule(JobState.RUNNING, JobState.SUCCEEDED, TransitionReason.SUCCESS, "job.succeeded", requires_evidence=True, terminal=True),
                _rule(JobState.RUNNING, JobState.FAILED, TransitionReason.FAILURE, "job.failed", requires_evidence=True, terminal=True),
                _rule(JobState.PAUSE_REQUESTED, JobState.PAUSED, TransitionReason.CHECKPOINT_REACHED, "job.paused", requires_evidence=True),
                _rule(JobState.PAUSE_REQUESTED, JobState.CANCEL_REQUESTED, TransitionReason.CANCEL_REQUESTED, "job.cancel_requested"),
                _rule(JobState.PAUSE_REQUESTED, JobState.FAILED, TransitionReason.FAILURE, "job.failed", requires_evidence=True, terminal=True),
                _rule(JobState.PAUSED, JobState.PENDING, TransitionReason.RESUME_REQUESTED, "job.resumed", requires_evidence=True),
                _rule(JobState.PAUSED, JobState.CANCEL_REQUESTED, TransitionReason.CANCEL_REQUESTED, "job.cancel_requested"),
                _rule(JobState.WAITING_REVIEW, JobState.RUNNING, TransitionReason.REVIEW_RESOLVED, "job.review_resolved", requires_evidence=True),
                _rule(JobState.WAITING_REVIEW, JobState.CANCEL_REQUESTED, TransitionReason.CANCEL_REQUESTED, "job.cancel_requested"),
                _rule(JobState.WAITING_REVIEW, JobState.FAILED, TransitionReason.FAILURE, "job.failed", requires_evidence=True, terminal=True),
                _rule(JobState.CANCEL_REQUESTED, JobState.CANCELLED, TransitionReason.CANCEL_REQUESTED, "job.cancelled", requires_evidence=True, terminal=True),
                _rule(JobState.CANCEL_REQUESTED, JobState.FAILED, TransitionReason.FAILURE, "job.failed", requires_evidence=True, terminal=True),
            ),
        ),
        StateEntity.PHASE.value: StateTable(
            entity=StateEntity.PHASE,
            owner=LIFECYCLE_OWNER,
            states=tuple(item.value for item in PhaseState),
            terminal_states=_PHASE_TERMINAL,
            transitions=(
                _rule(PhaseState.PENDING, PhaseState.RUNNING, TransitionReason.WORKER_CLAIMED, "phase.started"),
                _rule(PhaseState.PENDING, PhaseState.SKIPPED, TransitionReason.RECONCILIATION, "phase.skipped", requires_evidence=True, terminal=True),
                _rule(PhaseState.PENDING, PhaseState.BLOCKED, TransitionReason.RECONCILIATION, "phase.blocked", requires_evidence=True, terminal=True),
                _rule(PhaseState.PENDING, PhaseState.CANCELLED, TransitionReason.CANCEL_REQUESTED, "phase.cancelled", requires_evidence=True, terminal=True),
                _rule(PhaseState.RUNNING, PhaseState.SUCCEEDED, TransitionReason.SUCCESS, "phase.succeeded", requires_evidence=True, terminal=True),
                _rule(PhaseState.RUNNING, PhaseState.RETRY_WAIT, TransitionReason.RETRY_SCHEDULED, "phase.retry_wait", requires_evidence=True),
                _rule(PhaseState.RUNNING, PhaseState.WAITING_REVIEW, TransitionReason.REVIEW_HOLD, "phase.waiting_review", requires_evidence=True),
                _rule(PhaseState.RUNNING, PhaseState.FAILED, TransitionReason.FAILURE, "phase.failed", requires_evidence=True, terminal=True),
                _rule(PhaseState.RUNNING, PhaseState.BLOCKED, TransitionReason.RECONCILIATION, "phase.blocked", requires_evidence=True, terminal=True),
                _rule(PhaseState.RUNNING, PhaseState.CANCELLED, TransitionReason.CANCEL_REQUESTED, "phase.cancelled", requires_evidence=True, terminal=True),
                _rule(PhaseState.RUNNING, PhaseState.DEGRADED, TransitionReason.SUCCESS, "phase.degraded", requires_evidence=True, terminal=True),
                _rule(PhaseState.RETRY_WAIT, PhaseState.RUNNING, TransitionReason.RETRY_SCHEDULED, "phase.retry_started", requires_evidence=True),
                _rule(PhaseState.RETRY_WAIT, PhaseState.BLOCKED, TransitionReason.RECONCILIATION, "phase.blocked", requires_evidence=True, terminal=True),
                _rule(PhaseState.RETRY_WAIT, PhaseState.CANCELLED, TransitionReason.CANCEL_REQUESTED, "phase.cancelled", requires_evidence=True, terminal=True),
                _rule(PhaseState.WAITING_REVIEW, PhaseState.SUCCEEDED, TransitionReason.REVIEW_RESOLVED, "phase.succeeded", requires_evidence=True, terminal=True),
                _rule(PhaseState.WAITING_REVIEW, PhaseState.FAILED, TransitionReason.FAILURE, "phase.failed", requires_evidence=True, terminal=True),
                _rule(PhaseState.WAITING_REVIEW, PhaseState.CANCELLED, TransitionReason.CANCEL_REQUESTED, "phase.cancelled", requires_evidence=True, terminal=True),
                _rule(PhaseState.WAITING_REVIEW, PhaseState.BLOCKED, TransitionReason.RECONCILIATION, "phase.blocked", requires_evidence=True, terminal=True),
            ),
        ),
        StateEntity.ATTEMPT.value: StateTable(
            entity=StateEntity.ATTEMPT,
            owner=LIFECYCLE_OWNER,
            states=tuple(item.value for item in AttemptState),
            terminal_states=_ATTEMPT_TERMINAL,
            transitions=(
                _rule(AttemptState.READY, AttemptState.RUNNING, TransitionReason.WORKER_CLAIMED, "attempt.started", requires_evidence=True),
                _rule(AttemptState.RUNNING, AttemptState.SUCCEEDED, TransitionReason.SUCCESS, "attempt.succeeded", requires_evidence=True, terminal=True),
                _rule(AttemptState.RUNNING, AttemptState.FAILED, TransitionReason.FAILURE, "attempt.failed", requires_evidence=True, terminal=True),
                _rule(AttemptState.RUNNING, AttemptState.TIMED_OUT, TransitionReason.TIMEOUT, "attempt.timed_out", requires_evidence=True, terminal=True),
                _rule(AttemptState.RUNNING, AttemptState.CANCELLED, TransitionReason.CANCEL_REQUESTED, "attempt.cancelled", requires_evidence=True, terminal=True),
                _rule(AttemptState.RUNNING, AttemptState.ABANDONED, TransitionReason.LEASE_EXPIRED, "attempt.abandoned", requires_evidence=True, terminal=True),
            ),
        ),
        StateEntity.CONTROL_REQUEST.value: StateTable(
            entity=StateEntity.CONTROL_REQUEST,
            owner=LIFECYCLE_OWNER,
            states=tuple(item.value for item in ControlRequestState),
            terminal_states=_CONTROL_TERMINAL,
            transitions=(
                _rule(ControlRequestState.PENDING, ControlRequestState.APPLIED, TransitionReason.CONTROL_APPLIED, "control.applied", requires_evidence=True, terminal=True),
                _rule(ControlRequestState.PENDING, ControlRequestState.REJECTED, TransitionReason.CONTROL_REJECTED, "control.rejected", requires_evidence=True, terminal=True),
                _rule(ControlRequestState.PENDING, ControlRequestState.SUPERSEDED, TransitionReason.CONTROL_SUPERSEDED, "control.superseded", requires_evidence=True, terminal=True),
            ),
        ),
    }
)


@dataclass(frozen=True)
class TransitionCommand:
    """A lifecycle transition request presented to the sole owner."""

    entity: StateEntity | str
    current: str | Enum
    requested: str | Enum
    reason: TransitionReason | str
    actor: str = LIFECYCLE_OWNER
    evidence_refs: tuple[str, ...] = ()
    idempotency_key: str | None = None
    entity_id: str | None = None
    expected_version: int = 0
    correlation_id: str | None = None
    fencing_token: str | None = None
    expected_fencing_epoch: int | None = None
    error_class: str | None = None
    checkpoint_ref: str | None = None
    result_digest: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "evidence_refs", tuple(str(item) for item in self.evidence_refs))
        if not isinstance(self.expected_version, int) or isinstance(self.expected_version, bool) or self.expected_version < 0:
            raise ValueError("expected_version must be a non-negative integer")
        if self.expected_fencing_epoch is not None and (
            not isinstance(self.expected_fencing_epoch, int)
            or isinstance(self.expected_fencing_epoch, bool)
            or self.expected_fencing_epoch < 0
        ):
            raise ValueError("expected_fencing_epoch must be a non-negative integer")
        for field_name in ("error_class", "checkpoint_ref", "result_digest"):
            value = getattr(self, field_name)
            if value is not None and (not isinstance(value, str) or not value or len(value) > 128 or "\x00" in value):
                raise ValueError(f"{field_name} must be a bounded non-empty string")

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity": _value(self.entity),
            "current": _value(self.current),
            "requested": _value(self.requested),
            "reason": _value(self.reason),
            "actor": self.actor,
            "evidence_refs": list(self.evidence_refs),
            "idempotency_key": self.idempotency_key,
            "entity_id": self.entity_id,
            "expected_version": self.expected_version,
            "correlation_id": self.correlation_id,
            "fencing_token": self.fencing_token,
            "expected_fencing_epoch": self.expected_fencing_epoch,
            "error_class": self.error_class,
            "checkpoint_ref": self.checkpoint_ref,
            "result_digest": self.result_digest,
        }


@dataclass(frozen=True)
class TransitionResult:
    """Validated transition outcome returned after durable coordination."""

    entity: str
    current: str
    requested: str
    changed: bool
    terminal: bool
    event_type: str
    reason: str
    transition_id: str | None = None
    expected_version: int = 0
    resulting_version: int = 0
    fencing_epoch: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity": self.entity,
            "current": self.current,
            "requested": self.requested,
            "changed": self.changed,
            "terminal": self.terminal,
            "event_type": self.event_type,
            "reason": self.reason,
            "transition_id": self.transition_id,
            "expected_version": self.expected_version,
            "resulting_version": self.resulting_version,
            "fencing_epoch": self.fencing_epoch,
        }


class TransitionError(ValueError):
    """Stable rejection with current and requested state context."""

    def __init__(
        self,
        code: TransitionErrorCode,
        *,
        current: str | None,
        requested: str | None,
        message: str,
        expected_version: int | None = None,
        observed_version: int | None = None,
        fencing_epoch: int | None = None,
        transition_id: str | None = None,
    ) -> None:
        self.code = code
        self.current = current
        self.requested = requested
        self.message = message
        self.expected_version = expected_version
        self.observed_version = observed_version
        self.fencing_epoch = fencing_epoch
        self.transition_id = transition_id
        super().__init__(f"{code.value}: {message}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "current": self.current,
            "requested": self.requested,
            "message": self.message,
            "expected_version": self.expected_version,
            "observed_version": self.observed_version,
            "fencing_epoch": self.fencing_epoch,
            "transition_id": self.transition_id,
        }


class TransitionPolicy:
    """Validate transitions against immutable tables and owner/evidence guards."""

    def __init__(self, tables: Mapping[str, StateTable] = STATE_TABLES, *, owner: str = LIFECYCLE_OWNER) -> None:
        self._tables = tables
        self._owner = owner

    def table(self, entity: StateEntity | str) -> StateTable:
        key = _value(entity)
        table = self._tables.get(key)
        if table is None:
            raise TransitionError(
                TransitionErrorCode.UNKNOWN_ENTITY,
                current=None,
                requested=None,
                message=f"no lifecycle table is registered for {key!r}",
            )
        return table

    def successors(self, entity: StateEntity | str, state: str | Enum) -> tuple[str, ...]:
        table = self.table(entity)
        normalized = _value(state)
        if normalized not in table.states:
            raise TransitionError(TransitionErrorCode.UNKNOWN_STATE, current=normalized, requested=None, message="current state is not in the registered table")
        return table.successors(normalized)

    def validate(self, command: TransitionCommand) -> TransitionResult:
        table = self.table(command.entity)
        current = _value(command.current)
        requested = _value(command.requested)
        if current not in table.states or requested not in table.states:
            raise TransitionError(TransitionErrorCode.UNKNOWN_STATE, current=current, requested=requested, message="state is not in the registered table")
        if command.actor != self._owner:
            raise TransitionError(TransitionErrorCode.UNAUTHORIZED_ACTOR, current=current, requested=requested, message="only the lifecycle owner may author a transition")
        if current == requested:
            return TransitionResult(table.entity.value, current, requested, False, current in table.terminal_states, "lifecycle.noop", "idempotent_noop")
        if current in table.terminal_states:
            raise TransitionError(TransitionErrorCode.TERMINAL_IMMUTABLE, current=current, requested=requested, message="terminal state cannot be rewritten")
        rule = next((item for item in table.transitions if item.source == current and item.target == requested), None)
        if rule is None:
            raise TransitionError(TransitionErrorCode.INVALID_TRANSITION, current=current, requested=requested, message="requested state edge is not legal")
        if _value(command.reason) != rule.reason.value:
            raise TransitionError(TransitionErrorCode.INVALID_COMMAND, current=current, requested=requested, message="transition reason does not match the registered edge")
        if rule.requires_evidence and (not command.evidence_refs or not all(item.strip() for item in command.evidence_refs)):
            raise TransitionError(TransitionErrorCode.MISSING_EVIDENCE, current=current, requested=requested, message="this transition requires at least one non-empty evidence reference")
        if table.entity is StateEntity.ATTEMPT and (command.fencing_token is None or command.expected_fencing_epoch is None):
            raise TransitionError(
                TransitionErrorCode.MISSING_FENCE,
                current=current,
                requested=requested,
                message="attempt transitions require a fencing token and expected epoch",
            )
        return TransitionResult(table.entity.value, current, requested, True, rule.terminal, rule.event_type, rule.reason.value)

    def document(self) -> dict[str, Any]:
        return {"schema_version": STATE_SCHEMA_VERSION, "tables": {key: table.to_dict() for key, table in self._tables.items()}}


@dataclass(frozen=True)
class LegacyStateDecision:
    """Explicit migration or blocked result for one legacy state value."""

    entity: str
    raw_state: str
    state: str | None
    action: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity": self.entity,
            "raw_state": self.raw_state,
            "state": self.state,
            "action": self.action,
            "reason": self.reason,
        }


_LEGACY_MAP: Mapping[str, Mapping[str, str]] = MappingProxyType(
    {
        StateEntity.JOB.value: MappingProxyType(
            {
                "pending": JobState.PENDING.value,
                "running": JobState.RUNNING.value,
                "paused": JobState.PAUSED.value,
                "completed": JobState.SUCCEEDED.value,
                "succeeded": JobState.SUCCEEDED.value,
                "error": JobState.FAILED.value,
                "failed": JobState.FAILED.value,
                "cancelled": JobState.CANCELLED.value,
            }
        ),
        StateEntity.PHASE.value: MappingProxyType(
            {
                "pending": PhaseState.PENDING.value,
                "running": PhaseState.RUNNING.value,
                "completed": PhaseState.SUCCEEDED.value,
                "succeeded": PhaseState.SUCCEEDED.value,
                "error": PhaseState.FAILED.value,
                "failed": PhaseState.FAILED.value,
                "cancelled": PhaseState.CANCELLED.value,
                "skipped": PhaseState.SKIPPED.value,
            }
        ),
        StateEntity.ATTEMPT.value: MappingProxyType(
            {
                "pending": AttemptState.READY.value,
                "ready": AttemptState.READY.value,
                "running": AttemptState.RUNNING.value,
                "completed": AttemptState.SUCCEEDED.value,
                "succeeded": AttemptState.SUCCEEDED.value,
                "error": AttemptState.FAILED.value,
                "failed": AttemptState.FAILED.value,
                "timed_out": AttemptState.TIMED_OUT.value,
                "cancelled": AttemptState.CANCELLED.value,
                "abandoned": AttemptState.ABANDONED.value,
            }
        ),
        StateEntity.CONTROL_REQUEST.value: MappingProxyType(
            {
                "pending": ControlRequestState.PENDING.value,
                "applied": ControlRequestState.APPLIED.value,
                "rejected": ControlRequestState.REJECTED.value,
                "superseded": ControlRequestState.SUPERSEDED.value,
            }
        ),
    }
)


def map_legacy_state(entity: StateEntity | str, raw_state: str) -> LegacyStateDecision:
    """Map known v0.1 values or block unknown values without guessing."""

    entity_value = _value(entity)
    raw_value = str(raw_state).strip().lower()
    mapped = _LEGACY_MAP.get(entity_value, {}).get(raw_value)
    if mapped is None:
        return LegacyStateDecision(entity_value, str(raw_state), None, "blocked", "legacy state is not safely representable")
    return LegacyStateDecision(entity_value, str(raw_state), mapped, "migrate", "legacy state has an explicit compatibility mapping")


def map_legacy_record(
    entity: StateEntity | str,
    raw_state: str,
    *,
    related_states: Mapping[str, str] | None = None,
) -> LegacyStateDecision:
    """Map a legacy value and block known contradictory record combinations."""

    decision = map_legacy_state(entity, raw_state)
    if decision.action == "blocked" or related_states is None:
        return decision
    related = {str(key): str(value).strip().lower() for key, value in related_states.items()}
    if decision.entity == StateEntity.JOB.value and decision.state in {
        JobState.SUCCEEDED.value,
        JobState.FAILED.value,
        JobState.CANCELLED.value,
    } and related.get("phase") in {PhaseState.PENDING.value, PhaseState.RUNNING.value, PhaseState.RETRY_WAIT.value, PhaseState.WAITING_REVIEW.value}:
        return LegacyStateDecision(decision.entity, decision.raw_state, None, "blocked", "terminal legacy job conflicts with an active phase")
    if decision.entity == StateEntity.PHASE.value and decision.state in _PHASE_TERMINAL and related.get("attempt") == AttemptState.RUNNING.value:
        return LegacyStateDecision(decision.entity, decision.raw_state, None, "blocked", "terminal legacy phase conflicts with a running attempt")
    return decision


def state_tables_document() -> dict[str, Any]:
    """Return a JSON-ready immutable-contract projection."""

    return TransitionPolicy().document()
