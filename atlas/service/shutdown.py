"""Fail-closed daemon shutdown, process containment, and recovery reports.

The shutdown coordinator is deliberately callback based.  It owns ordering and
failure policy, while the daemon/runtime remain the authorities for admission,
claims, checkpoints, and the process owner lock.  This keeps a shutdown report
useful in tests and in a future worker loop without making this module a second
state store.
"""

from __future__ import annotations

import asyncio
import inspect
import os
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    document_digest,
    finite_number,
    optional_bounded_text,
    sha256_digest,
)


SHUTDOWN_SCHEMA_VERSION = "1.0"
PROCESS_IDENTITY_SCHEMA_VERSION = "1.0"


class ShutdownPhase(str, Enum):
    """Ordered phases of a daemon shutdown attempt."""

    RUNNING = "running"
    DRAINING = "draining"
    CHILDREN_RECONCILING = "children_reconciling"
    CHECKPOINTING = "checkpointing"
    CLAIMS_RELEASING = "claims_releasing"
    RUNTIME_CLOSING = "runtime_closing"
    COMPLETE = "complete"
    BLOCKED = "blocked"


class ProcessDisposition(str, Enum):
    """Safe classification of one expected child observation."""

    ABSENT = "absent"
    OWNED = "owned"
    UNRELATED = "unrelated"
    UNPROVEN = "unproven"


def _bounded_code(value: str, *, field_name: str, maximum: int = 256) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=maximum)
    if any(character.isspace() for character in normalized):
        raise ValueError(f"{field_name} must not contain whitespace")
    return normalized


def _bounded_items(values: Iterable[str], *, field_name: str, maximum: int = 64) -> tuple[str, ...]:
    items = tuple(bounded_text(value, field_name=field_name, maximum=512) for value in values)
    if len(items) > maximum:
        raise ValueError(f"{field_name} contains too many entries")
    if len(set(items)) != len(items):
        raise ValueError(f"{field_name} must not contain duplicates")
    return items


def process_start_token(pid: int) -> str | None:
    """Return a platform process-start identity when the platform exposes one.

    Linux ``/proc/<pid>/stat`` start time is the kernel identity used here.  A
    PID by itself is never returned as sufficient evidence.  Other platforms
    return ``None`` and callers must provide a platform handle through the
    explicit process-identity contract.
    """

    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise ValueError("pid must be a positive integer")
    if not os.path.exists(f"/proc/{pid}/stat"):
        return None
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            raw = handle.read()
    except (OSError, UnicodeError):
        return None
    closing = raw.rfind(")")
    if closing < 0:
        return None
    fields = raw[closing + 1 :].split()
    # After the comm field, fields[0] is stat field 3.  starttime is field 22.
    if len(fields) <= 19:
        return None
    token = fields[19]
    return token if token else None


@dataclass(frozen=True)
class ProcessIdentity:
    """Attempt-bound process identity suitable for a destructive signal.

    ``pid`` is only a locator.  A start token or platform handle is mandatory,
    and the attempt and owner identities must also match before termination is
    permitted.  Command lines, executable paths, and environment values are
    intentionally not part of the operator-facing projection.
    """

    attempt_id: str
    owner_id: str
    pid: int
    start_token: str | None = None
    platform_handle: str | None = None
    workspace_id: str | None = None
    schema_version: str = PROCESS_IDENTITY_SCHEMA_VERSION
    identity_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "attempt_id", bounded_text(self.attempt_id, field_name="attempt_id", maximum=256))
        object.__setattr__(self, "owner_id", bounded_text(self.owner_id, field_name="owner_id", maximum=256))
        if isinstance(self.pid, bool) or not isinstance(self.pid, int) or self.pid <= 0:
            raise ValueError("pid must be a positive integer")
        object.__setattr__(
            self,
            "start_token",
            optional_bounded_text(self.start_token, field_name="start_token", maximum=256),
        )
        object.__setattr__(
            self,
            "platform_handle",
            optional_bounded_text(self.platform_handle, field_name="platform_handle", maximum=512),
        )
        object.__setattr__(
            self,
            "workspace_id",
            optional_bounded_text(self.workspace_id, field_name="workspace_id", maximum=256),
        )
        if self.start_token is None and self.platform_handle is None:
            raise ValueError("process identity requires a start token or platform handle")
        if self.schema_version != PROCESS_IDENTITY_SCHEMA_VERSION:
            raise ValueError("unsupported process identity schema")
        object.__setattr__(self, "identity_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "attempt_id": self.attempt_id,
            "owner_id": self.owner_id,
            "pid": self.pid,
            "start_token": self.start_token,
            "platform_handle": self.platform_handle,
            "workspace_id": self.workspace_id,
            "schema_version": self.schema_version,
        }

    def to_dict(self) -> dict[str, Any]:
        """Return a bounded projection without raw platform identity values."""

        return {
            "attempt_id": self.attempt_id,
            "owner_id": self.owner_id,
            "pid": self.pid,
            "has_start_token": self.start_token is not None,
            "has_platform_handle": self.platform_handle is not None,
            "workspace_id": self.workspace_id,
            "schema_version": self.schema_version,
            "identity_digest": self.identity_digest,
        }

    def matches(self, observed: "ProcessIdentity") -> bool:
        """Require all supplied identity proofs to match; never PID-only."""

        if not isinstance(observed, ProcessIdentity):
            return False
        if (self.attempt_id, self.owner_id, self.pid) != (
            observed.attempt_id,
            observed.owner_id,
            observed.pid,
        ):
            return False
        if self.start_token is not None and self.start_token != observed.start_token:
            return False
        if self.platform_handle is not None and self.platform_handle != observed.platform_handle:
            return False
        return (self.start_token is not None and observed.start_token is not None) or (
            self.platform_handle is not None and observed.platform_handle is not None
        )


def classify_process_identity(
    expected: ProcessIdentity,
    observed: ProcessIdentity | None,
) -> "ProcessContainmentDecision":
    """Classify a process without ever authorizing a PID-only action."""

    if observed is None:
        return ProcessContainmentDecision(
            attempt_id=expected.attempt_id,
            disposition=ProcessDisposition.ABSENT,
            termination_allowed=False,
            reason_code="process.not_observed",
            expected_digest=expected.identity_digest,
        )
    if expected.matches(observed):
        return ProcessContainmentDecision(
            attempt_id=expected.attempt_id,
            disposition=ProcessDisposition.OWNED,
            termination_allowed=True,
            reason_code="process.identity_match",
            expected_digest=expected.identity_digest,
            observed_digest=observed.identity_digest,
        )
    same_locator = (expected.attempt_id, expected.pid) == (observed.attempt_id, observed.pid)
    return ProcessContainmentDecision(
        attempt_id=expected.attempt_id,
        disposition=ProcessDisposition.UNRELATED if not same_locator else ProcessDisposition.UNPROVEN,
        termination_allowed=False,
        reason_code=("process.unrelated_identity" if not same_locator else "process.identity_mismatch"),
        expected_digest=expected.identity_digest,
        observed_digest=observed.identity_digest,
    )


@dataclass(frozen=True)
class ProcessContainmentDecision:
    """Redacted decision for one expected child process."""

    attempt_id: str
    disposition: ProcessDisposition | str
    termination_allowed: bool
    reason_code: str
    expected_digest: str
    observed_digest: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "attempt_id", bounded_text(self.attempt_id, field_name="attempt_id", maximum=256))
        object.__setattr__(self, "disposition", getattr(self.disposition, "value", self.disposition))
        if self.disposition not in {item.value for item in ProcessDisposition}:
            raise ValueError("unsupported process disposition")
        object.__setattr__(self, "reason_code", _bounded_code(self.reason_code, field_name="reason_code"))
        for field_name in ("expected_digest", "observed_digest"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, sha256_digest(value, field_name=field_name))

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt_id": self.attempt_id,
            "disposition": self.disposition,
            "termination_allowed": self.termination_allowed,
            "reason_code": self.reason_code,
            "expected_digest": self.expected_digest,
            "observed_digest": self.observed_digest,
        }


@dataclass(frozen=True)
class ProcessContainmentResult:
    """Bounded result of child observation and safe termination attempts."""

    seen: int = 0
    terminated: int = 0
    reconciled: int = 0
    blocked_items: tuple[str, ...] = ()
    decisions: tuple[ProcessContainmentDecision, ...] = ()

    def __post_init__(self) -> None:
        for field_name in ("seen", "terminated", "reconciled"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field_name} must be a non-negative integer")
        object.__setattr__(self, "blocked_items", _bounded_items(self.blocked_items, field_name="blocked_items"))
        if len(self.decisions) > 256:
            raise ValueError("decisions contains too many entries")
        if any(not isinstance(item, ProcessContainmentDecision) for item in self.decisions):
            raise TypeError("decisions must contain ProcessContainmentDecision records")

    @property
    def blocked(self) -> bool:
        return bool(self.blocked_items)


@dataclass(frozen=True)
class ClaimReleaseResult:
    """Bounded result returned by the daemon's claim-release adapter."""

    seen: int = 0
    released: int = 0
    fenced: int = 0
    blocked_items: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for field_name in ("seen", "released", "fenced"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field_name} must be a non-negative integer")
        object.__setattr__(self, "blocked_items", _bounded_items(self.blocked_items, field_name="blocked_items"))

    @property
    def blocked(self) -> bool:
        return bool(self.blocked_items)


@dataclass(frozen=True)
class ShutdownPolicy:
    """Independent bounded deadlines for each shutdown phase."""

    drain_timeout_seconds: float = 30.0
    child_timeout_seconds: float = 30.0
    checkpoint_timeout_seconds: float = 30.0
    claim_timeout_seconds: float = 30.0
    runtime_close_timeout_seconds: float = 30.0
    poll_interval_seconds: float = 0.05

    def __post_init__(self) -> None:
        for field_name in (
            "drain_timeout_seconds",
            "child_timeout_seconds",
            "checkpoint_timeout_seconds",
            "claim_timeout_seconds",
            "runtime_close_timeout_seconds",
        ):
            object.__setattr__(
                self,
                field_name,
                finite_number(getattr(self, field_name), field_name=field_name, minimum=0.0),
            )
        object.__setattr__(
            self,
            "poll_interval_seconds",
            finite_number(self.poll_interval_seconds, field_name="poll_interval_seconds", minimum=0.001),
        )

    @classmethod
    def from_timeout(cls, timeout: float) -> "ShutdownPolicy":
        bounded = finite_number(timeout, field_name="timeout", minimum=0.0)
        return cls(
            drain_timeout_seconds=bounded,
            child_timeout_seconds=bounded,
            checkpoint_timeout_seconds=bounded,
            claim_timeout_seconds=bounded,
            runtime_close_timeout_seconds=bounded,
        )


@dataclass(frozen=True)
class ShutdownReport:
    """Secret-free, immutable shutdown/recovery evidence."""

    phase: ShutdownPhase | str
    completed: bool
    forced: bool
    active_operations: int
    checkpoint_status: str
    claims_seen: int = 0
    claims_released: int = 0
    claims_fenced: int = 0
    children_seen: int = 0
    children_terminated: int = 0
    children_reconciled: int = 0
    recovery_required: bool = False
    blocked_items: tuple[str, ...] = ()
    operator_actions: tuple[str, ...] = ()
    failure_code: str | None = None
    startup_recovery_digest: str | None = None
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    completed_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = SHUTDOWN_SCHEMA_VERSION
    report_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "phase", getattr(self.phase, "value", self.phase))
        if self.phase not in {item.value for item in ShutdownPhase}:
            raise ValueError("unsupported shutdown phase")
        if isinstance(self.active_operations, bool) or not isinstance(self.active_operations, int) or self.active_operations < 0:
            raise ValueError("active_operations must be a non-negative integer")
        for field_name in (
            "claims_seen",
            "claims_released",
            "claims_fenced",
            "children_seen",
            "children_terminated",
            "children_reconciled",
        ):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field_name} must be a non-negative integer")
        object.__setattr__(self, "checkpoint_status", _bounded_code(self.checkpoint_status, field_name="checkpoint_status"))
        object.__setattr__(self, "blocked_items", _bounded_items(self.blocked_items, field_name="blocked_items"))
        object.__setattr__(self, "operator_actions", _bounded_items(self.operator_actions, field_name="operator_actions"))
        if self.failure_code is not None:
            object.__setattr__(self, "failure_code", _bounded_code(self.failure_code, field_name="failure_code"))
        object.__setattr__(self, "startup_recovery_digest", self.startup_recovery_digest)
        object.__setattr__(self, "started_at", aware_utc(self.started_at, field_name="started_at"))
        object.__setattr__(self, "completed_at", aware_utc(self.completed_at, field_name="completed_at"))
        if self.schema_version != SHUTDOWN_SCHEMA_VERSION:
            raise ValueError("unsupported shutdown report schema")
        object.__setattr__(self, "report_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "completed": self.completed,
            "forced": self.forced,
            "active_operations": self.active_operations,
            "checkpoint_status": self.checkpoint_status,
            "claims_seen": self.claims_seen,
            "claims_released": self.claims_released,
            "claims_fenced": self.claims_fenced,
            "children_seen": self.children_seen,
            "children_terminated": self.children_terminated,
            "children_reconciled": self.children_reconciled,
            "recovery_required": self.recovery_required,
            "blocked_items": list(self.blocked_items),
            "operator_actions": list(self.operator_actions),
            "failure_code": self.failure_code,
            "startup_recovery_digest": self.startup_recovery_digest,
            "started_at": self.started_at.isoformat(),
            "completed_at": self.completed_at.isoformat(),
            "schema_version": self.schema_version,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "report_digest": self.report_digest}


@dataclass(frozen=True)
class StartupRecoveryReport:
    """Startup evidence combining durable recovery and stale-owner fencing."""

    completed: bool
    owner_fenced: bool
    version_changed: bool
    claims_seen: int
    claims_fenced: int
    decision_count: int
    nonterminal_attempts: int
    recovery_digest: str | None
    decision_digests: tuple[str, ...] = ()
    blocked_items: tuple[str, ...] = ()
    operator_actions: tuple[str, ...] = ()
    schema_version: str = SHUTDOWN_SCHEMA_VERSION
    report_digest: str = field(init=False)

    def __post_init__(self) -> None:
        for field_name in ("claims_seen", "claims_fenced", "decision_count", "nonterminal_attempts"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field_name} must be a non-negative integer")
        object.__setattr__(self, "blocked_items", _bounded_items(self.blocked_items, field_name="blocked_items"))
        object.__setattr__(self, "operator_actions", _bounded_items(self.operator_actions, field_name="operator_actions"))
        decision_digests = _bounded_items(self.decision_digests, field_name="decision_digests", maximum=256)
        object.__setattr__(
            self,
            "decision_digests",
            tuple(sha256_digest(value, field_name="decision_digest") for value in decision_digests),
        )
        if self.schema_version != SHUTDOWN_SCHEMA_VERSION:
            raise ValueError("unsupported startup recovery report schema")
        object.__setattr__(self, "report_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "completed": self.completed,
            "owner_fenced": self.owner_fenced,
            "version_changed": self.version_changed,
            "claims_seen": self.claims_seen,
            "claims_fenced": self.claims_fenced,
            "decision_count": self.decision_count,
            "nonterminal_attempts": self.nonterminal_attempts,
            "recovery_digest": self.recovery_digest,
            "decision_digests": list(self.decision_digests),
            "blocked_items": list(self.blocked_items),
            "operator_actions": list(self.operator_actions),
            "schema_version": self.schema_version,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "report_digest": self.report_digest}


AsyncAction = Callable[[], Awaitable[Any]]
DrainAction = Callable[[float], Awaitable[bool]]
ProcessObserver = Callable[[], Awaitable[Sequence[ProcessIdentity]] | Sequence[ProcessIdentity]]
ProcessTerminator = Callable[[ProcessIdentity], Awaitable[bool] | bool]


class ShutdownCoordinator:
    """Execute shutdown phases and keep authority until all are classified."""

    def __init__(self, policy: ShutdownPolicy | None = None) -> None:
        self._policy = policy or ShutdownPolicy()

    @property
    def policy(self) -> ShutdownPolicy:
        return self._policy

    async def reconcile_processes(
        self,
        expected: Sequence[ProcessIdentity],
        observed: Sequence[ProcessIdentity],
        *,
        terminator: ProcessTerminator | None = None,
    ) -> ProcessContainmentResult:
        """Reconcile children and terminate only exact identity matches."""

        expected_by_attempt = {item.attempt_id: item for item in expected}
        observed_by_attempt = {item.attempt_id: item for item in observed}
        decisions: list[ProcessContainmentDecision] = []
        blocked: list[str] = []
        terminated = 0
        reconciled = 0
        for item in expected:
            decision = classify_process_identity(item, observed_by_attempt.get(item.attempt_id))
            if decision.disposition == ProcessDisposition.ABSENT.value:
                reconciled += 1
            elif decision.termination_allowed and terminator is not None:
                result = terminator(item)
                if inspect.isawaitable(result):
                    result = await result
                if bool(result):
                    terminated += 1
                    reconciled += 1
                else:
                    blocked.append(f"process:{item.attempt_id}:termination_failed")
            elif decision.termination_allowed:
                blocked.append(f"process:{item.attempt_id}:termination_unavailable")
            else:
                blocked.append(f"process:{item.attempt_id}:{decision.reason_code}")
            decisions.append(decision)

        for attempt_id in sorted(set(observed_by_attempt) - set(expected_by_attempt)):
            # An observed process with no durable expected identity is never
            # killed.  It remains an operator/recovery item.
            blocked.append(f"process:{attempt_id}:unowned_observation")
        return ProcessContainmentResult(
            seen=len(expected) + len(set(observed_by_attempt) - set(expected_by_attempt)),
            terminated=terminated,
            reconciled=reconciled,
            blocked_items=tuple(blocked),
            decisions=tuple(decisions),
        )

    async def coordinate(
        self,
        *,
        forced: bool,
        request_drain: Callable[[], Any],
        drain: DrainAction,
        active_operations: Callable[[], int],
        close_runtime: AsyncAction,
        release_authority: Callable[[], Any],
        mark_stopping: Callable[[], Any] | None = None,
        reconcile_children: AsyncAction | None = None,
        flush_checkpoints: AsyncAction | None = None,
        release_claims: AsyncAction | None = None,
        startup_recovery_digest: str | None = None,
    ) -> ShutdownReport:
        """Run the ordered shutdown protocol.

        A false/failed phase returns ``BLOCKED``.  In particular, runtime
        close and owner release are not attempted after a drain, checkpoint,
        claim, or child-containment uncertainty.
        """

        started_at = datetime.now(UTC)
        phase = ShutdownPhase.RUNNING
        checkpoint_status = "not_required"
        claims = ClaimReleaseResult()
        children = ProcessContainmentResult()
        blocked: list[str] = []
        actions: list[str] = []

        def report(
            *,
            completed: bool,
            failure_code: str | None = None,
            recovery_required: bool | None = None,
        ) -> ShutdownReport:
            all_blocked = tuple(dict.fromkeys(blocked))
            all_actions = tuple(dict.fromkeys(actions))
            return ShutdownReport(
                phase=ShutdownPhase.COMPLETE if completed else ShutdownPhase.BLOCKED,
                completed=completed,
                forced=forced,
                active_operations=max(0, int(active_operations())),
                checkpoint_status=checkpoint_status,
                claims_seen=claims.seen,
                claims_released=claims.released,
                claims_fenced=claims.fenced,
                children_seen=children.seen,
                children_terminated=children.terminated,
                children_reconciled=children.reconciled,
                recovery_required=(bool(all_blocked) if recovery_required is None else recovery_required),
                blocked_items=all_blocked,
                operator_actions=all_actions,
                failure_code=failure_code,
                startup_recovery_digest=startup_recovery_digest,
                started_at=started_at,
                completed_at=datetime.now(UTC),
            )

        try:
            phase = ShutdownPhase.DRAINING
            request_drain()
            if not await drain(self._policy.drain_timeout_seconds):
                blocked.append("drain:timeout")
                actions.append("wait for admitted work to reach a safe point, then retry shutdown")
                return report(completed=False)

            phase = ShutdownPhase.CHILDREN_RECONCILING
            if reconcile_children is not None:
                result = await _bounded_action(reconcile_children, self._policy.child_timeout_seconds)
                if not isinstance(result, ProcessContainmentResult):
                    blocked.append("children:invalid_result")
                    actions.append("inspect child ownership evidence before retrying")
                    return report(completed=False)
                children = result
                if children.blocked:
                    blocked.extend(children.blocked_items)
                    actions.append("reconcile or stop only children with a matching attempt and process identity")
                    return report(completed=False)

            phase = ShutdownPhase.CHECKPOINTING
            if flush_checkpoints is not None:
                result = await _bounded_action(flush_checkpoints, self._policy.checkpoint_timeout_seconds)
                if result is False:
                    checkpoint_status = "blocked"
                    blocked.append("checkpoint:flush_failed")
                    actions.append("inspect the checkpoint/effect boundary before releasing claims")
                    return report(completed=False)
                checkpoint_status = "flushed"
            else:
                checkpoint_status = "not_required"

            phase = ShutdownPhase.CLAIMS_RELEASING
            if release_claims is not None:
                result = await _bounded_action(release_claims, self._policy.claim_timeout_seconds)
                if not isinstance(result, ClaimReleaseResult):
                    blocked.append("claims:invalid_result")
                    actions.append("reconcile durable claims before releasing the daemon owner")
                    return report(completed=False)
                claims = result
                if claims.blocked:
                    blocked.extend(claims.blocked_items)
                    actions.append("reconcile blocked claim effects before retrying shutdown")
                    return report(completed=False)

            phase = ShutdownPhase.RUNTIME_CLOSING
            if mark_stopping is not None:
                mark_stopping()
            try:
                await _bounded_action(close_runtime, self._policy.runtime_close_timeout_seconds)
            except asyncio.TimeoutError:
                blocked.append("runtime:close_timeout")
                actions.append("verify runtime connections and side-effect state before releasing ownership")
                return report(completed=False)
            except BaseException as exc:
                blocked.append("runtime:close_failed")
                actions.append("inspect the bounded runtime close failure; ownership remains held")
                return report(completed=False, failure_code=f"shutdown.{type(exc).__name__.lower()}")

            try:
                release_authority()
            except BaseException as exc:
                blocked.append("owner:release_failed")
                actions.append("retain the process and repair the owner-lock release path")
                return report(completed=False, failure_code=f"shutdown.{type(exc).__name__.lower()}")
            phase = ShutdownPhase.COMPLETE
            return report(completed=True, recovery_required=False)
        except asyncio.TimeoutError:
            blocked.append(f"{phase.value}:timeout")
            actions.append("inspect the phase evidence and retry from the last durable boundary")
            return report(completed=False)
        except BaseException as exc:
            blocked.append(f"{phase.value}:failed")
            actions.append("inspect the bounded shutdown report before any manual cleanup")
            return report(completed=False, failure_code=f"shutdown.{type(exc).__name__.lower()}")


async def _bounded_action(action: AsyncAction, timeout: float) -> Any:
    """Run one phase action under its deadline without exposing its payload."""

    return await asyncio.wait_for(action(), timeout=timeout)


__all__ = [
    "ClaimReleaseResult",
    "ProcessContainmentDecision",
    "ProcessContainmentResult",
    "ProcessDisposition",
    "ProcessIdentity",
    "SHUTDOWN_SCHEMA_VERSION",
    "ShutdownCoordinator",
    "ShutdownPhase",
    "ShutdownPolicy",
    "ShutdownReport",
    "StartupRecoveryReport",
    "classify_process_identity",
    "process_start_token",
]
