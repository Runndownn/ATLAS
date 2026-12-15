"""Authoritative local ATLAS daemon lifecycle."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Any, AsyncIterator, Callable, Protocol, Sequence

from atlas.models.claims import ClaimAuthority, ClaimState
from atlas.service.config import DaemonConfig
from atlas.service.ownership import LocalOwnershipGuard, OwnershipError, OwnershipMode
from atlas.service.shutdown import (
    ClaimReleaseResult,
    ProcessContainmentResult,
    ProcessIdentity,
    ShutdownCoordinator,
    ShutdownPolicy,
    ShutdownReport,
    StartupRecoveryReport,
    process_start_token,
)

logger = logging.getLogger("atlas.daemon")
DAEMON_PROTOCOL_VERSION = "1.0"

ProcessObserver = Callable[[], Sequence[ProcessIdentity]]
ProcessTerminator = Callable[[ProcessIdentity], bool]


class DaemonState(str, Enum):
    """Persist-free service lifecycle states exposed to supervisors."""

    STARTING = "starting"
    RECOVERING = "recovering"
    READY = "ready"
    DRAINING = "draining"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


class DaemonLifecycleError(RuntimeError):
    """A lifecycle operation is invalid for the current daemon state."""


class DaemonStartupError(RuntimeError):
    """Startup did not reach readiness."""


class RuntimeLifecycle(Protocol):
    async def connect(self) -> None: ...

    async def close(self) -> None: ...


@dataclass(frozen=True)
class DaemonStatus:
    """Secret-free, deterministic supervisor-facing daemon projection."""

    state: DaemonState
    ready: bool
    accepting_work: bool
    service_name: str
    mode: str
    owner_id: str | None
    started_at: datetime | None
    active_operations: int
    failure_code: str | None = None
    recovery_digest: str | None = None
    last_actor: str | None = None
    last_action: str | None = None
    transition_history: tuple[str, ...] = ()

    @property
    def readiness(self) -> bool:
        return self.ready

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "ready": self.ready,
            "readiness": self.ready,
            "accepting_work": self.accepting_work,
            "service_name": self.service_name,
            "mode": self.mode,
            "owner_id": self.owner_id,
            "started_at": None if self.started_at is None else self.started_at.isoformat(),
            "active_operations": self.active_operations,
            "failure_code": self.failure_code,
            "recovery_digest": self.recovery_digest,
            "last_actor": self.last_actor,
            "last_action": self.last_action,
            "transition_history": list(self.transition_history),
        }


_ALLOWED_TRANSITIONS: dict[DaemonState, frozenset[DaemonState]] = {
    DaemonState.STOPPED: frozenset({DaemonState.STARTING}),
    DaemonState.STARTING: frozenset({DaemonState.RECOVERING, DaemonState.FAILED, DaemonState.STOPPING}),
    DaemonState.RECOVERING: frozenset({DaemonState.READY, DaemonState.DRAINING, DaemonState.FAILED, DaemonState.STOPPING}),
    DaemonState.READY: frozenset({DaemonState.DRAINING, DaemonState.STOPPING, DaemonState.FAILED}),
    DaemonState.DRAINING: frozenset({DaemonState.STOPPING, DaemonState.FAILED}),
    DaemonState.STOPPING: frozenset({DaemonState.STOPPED, DaemonState.FAILED}),
    DaemonState.FAILED: frozenset({DaemonState.STOPPING, DaemonState.STOPPED}),
}


def _bounded_text(value: str, *, field_name: str, maximum: int = 256) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or any(char in value for char in "\x00\r\n"):
        raise ValueError(f"{field_name} must be bounded single-line text")
    return value.strip()


class AtlasDaemon:
    """Own one local writable runtime and expose explicit lifecycle gates.

    This task deliberately does not invent durable claims.  ``acquire_work``
    is the service-level admission gate that the subsequent claims task will
    call after it acquires a durable claim and fencing token.  No work is
    admitted while startup, drain, shutdown, or failure is in progress.
    """

    def __init__(
        self,
        config: DaemonConfig | None = None,
        *,
        runtime: RuntimeLifecycle | None = None,
        process_observer: ProcessObserver | None = None,
        process_terminator: ProcessTerminator | None = None,
    ) -> None:
        self._config = config or DaemonConfig()
        self._config.validate_paths()
        if runtime is None:
            from atlas.core.runtime import AtlasRuntime, RuntimeMode

            runtime = AtlasRuntime(
                db_path=self._config.db_path,
                mode=RuntimeMode.DAEMON,
                manage_ownership=False,
                ownership_lock_path=self._config.lock_path,
            )
        elif hasattr(runtime, "prepare_for_daemon"):
            # An injected AtlasRuntime may have been composed for embedded
            # use.  Rebind it before the daemon takes the exclusive guard.
            runtime.prepare_for_daemon()  # type: ignore[attr-defined]
        self._runtime = runtime
        self._owner = LocalOwnershipGuard(
            self._config.lock_path,
            actor=self._config.service_name,
            protocol_version=DAEMON_PROTOCOL_VERSION,
        )
        self._shutdown_coordinator = ShutdownCoordinator(
            ShutdownPolicy.from_timeout(self._config.shutdown_timeout_seconds)
        )
        self._process_observer = process_observer
        self._process_terminator = process_terminator
        self._owned_processes: dict[str, ProcessIdentity] = {}
        self._state = DaemonState.STOPPED
        self._state_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        self._shutdown_requested = False
        self._started_at: datetime | None = None
        self._failure_code: str | None = None
        self._last_actor: str | None = None
        self._last_action: str | None = None
        self._active_operations = 0
        self._transition_history: list[str] = [DaemonState.STOPPED.value]
        self._signal_loop: asyncio.AbstractEventLoop | None = None
        self._installed_signals: list[signal.Signals] = []
        self._last_shutdown_report: ShutdownReport | None = None
        self._startup_recovery_report: StartupRecoveryReport | None = None

    @property
    def config(self) -> DaemonConfig:
        return self._config

    @property
    def runtime(self) -> RuntimeLifecycle:
        return self._runtime

    @property
    def state(self) -> DaemonState:
        return self._state

    @property
    def ready(self) -> bool:
        return self._state is DaemonState.READY

    @property
    def readiness(self) -> bool:
        """Supervisor-friendly alias for :attr:`ready`."""

        return self.ready

    @property
    def accepting_work(self) -> bool:
        return self.ready and not self._shutdown_requested

    @property
    def owner_id(self) -> str | None:
        return self._owner.owner_id if self._owner.held else None

    @property
    def recovery_summary(self) -> Any | None:
        return getattr(self._runtime, "recovery_summary", None)

    @property
    def startup_recovery_report(self) -> StartupRecoveryReport | None:
        return self._startup_recovery_report

    @property
    def shutdown_report(self) -> ShutdownReport | None:
        return self._last_shutdown_report

    @property
    def active_operations(self) -> int:
        return self._active_operations

    def status(self) -> DaemonStatus:
        recovery = self.recovery_summary
        digest = getattr(recovery, "summary_digest", None)
        return DaemonStatus(
            state=self._state,
            ready=self.ready,
            accepting_work=self.accepting_work,
            service_name=self._config.service_name,
            mode="daemon",
            owner_id=self.owner_id,
            started_at=self._started_at,
            active_operations=self._active_operations,
            failure_code=self._failure_code,
            recovery_digest=digest,
            last_actor=self._last_actor,
            last_action=self._last_action,
            transition_history=tuple(self._transition_history),
        )

    def _transition(self, target: DaemonState) -> None:
        if target is self._state:
            return
        if target not in _ALLOWED_TRANSITIONS[self._state]:
            raise DaemonLifecycleError(f"cannot transition daemon from {self._state.value} to {target.value}")
        self._state = target
        self._transition_history.append(target.value)
        del self._transition_history[:-16]

    async def start(self) -> DaemonStatus:
        """Acquire ownership and reach READY only after runtime recovery."""

        async with self._state_lock:
            if self._state is DaemonState.READY:
                return self.status()
            if self._state is not DaemonState.STOPPED:
                raise DaemonLifecycleError(f"daemon cannot start from {self._state.value}")
            self._transition(DaemonState.STARTING)
            self._started_at = datetime.now(UTC)
            self._failure_code = None
            self._shutdown_requested = False
            self._stop_event.clear()

        try:
            self._config.prepare_state()
            previous_owner = self._owner.read_owner_record()
            self._owner.acquire(OwnershipMode.EXCLUSIVE)
            async with self._state_lock:
                self._transition(DaemonState.RECOVERING)
            await self._runtime.connect()
            self._startup_recovery_report = await self._build_startup_recovery_report(previous_owner)
            if self._startup_recovery_report is not None and not self._startup_recovery_report.completed:
                raise RuntimeError("startup recovery fencing is blocked")
            async with self._state_lock:
                if self._shutdown_requested:
                    self._transition(DaemonState.DRAINING)
                else:
                    self._transition(DaemonState.READY)
            if self._shutdown_requested:
                await self.shutdown(actor="startup", reason="shutdown requested during startup")
        except BaseException as exc:
            self._failure_code = self._failure_code_for(exc)
            async with self._state_lock:
                if self._state is not DaemonState.FAILED:
                    if self._state is DaemonState.STOPPED:
                        self._transition(DaemonState.STARTING)
                    self._transition(DaemonState.FAILED)
            await self._close_runtime_safely()
            self._owner.release()
            self._stop_event.set()
            if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                raise
            raise DaemonStartupError(f"ATLAS daemon did not reach readiness ({self._failure_code})") from exc
        return self.status()

    async def _build_startup_recovery_report(
        self,
        previous_owner: dict[str, str | int] | None,
    ) -> StartupRecoveryReport | None:
        """Fence claims from the previous diagnostic owner before readiness."""

        summary = self.recovery_summary
        previous_owner_id = previous_owner.get("owner_id") if previous_owner else None
        previous_protocol = previous_owner.get("protocol_version") if previous_owner else None
        version_changed = bool(previous_protocol and previous_protocol != DAEMON_PROTOCOL_VERSION)
        claims_seen = 0
        claims_fenced = 0
        blocked: list[str] = []
        actions: list[str] = []
        owner_fenced = previous_owner_id is not None
        if previous_owner_id is not None and previous_owner_id != self.owner_id:
            result = await self._fence_previous_owner_claims(str(previous_owner_id))
            claims_seen = result.seen
            claims_fenced = result.fenced
            blocked.extend(result.blocked_items)
            if result.blocked:
                actions.append("reconcile claims from the previous owner before accepting new work")
        if version_changed:
            actions.append("review recovery decisions before resuming work after a daemon protocol change")
        if summary is not None:
            actions.extend(summary.operator_actions)
        return StartupRecoveryReport(
            completed=not blocked,
            owner_fenced=owner_fenced,
            version_changed=version_changed,
            claims_seen=claims_seen,
            claims_fenced=claims_fenced,
            decision_count=len(summary.decisions) if summary is not None else 0,
            nonterminal_attempts=summary.nonterminal_attempts if summary is not None else 0,
            recovery_digest=getattr(summary, "summary_digest", None),
            decision_digests=tuple(item.decision_digest for item in summary.decisions) if summary is not None else (),
            blocked_items=tuple(dict.fromkeys(blocked)),
            operator_actions=tuple(dict.fromkeys(actions)),
        )

    async def _fence_previous_owner_claims(self, previous_owner_id: str) -> ClaimReleaseResult:
        """Fence only claims carrying the prior owner identity.

        A failure to list or mutate these claims is returned as a blocked
        result.  Startup then remains non-ready; it never treats a database
        outage as proof that old work has stopped.
        """

        claim_service = getattr(self._runtime, "claim_service", None)
        job_store = getattr(self._runtime, "job_store", None)
        state_store = getattr(job_store, "state_store", None)
        claims_repository = getattr(state_store, "claims", None)
        if claim_service is None or claims_repository is None:
            return ClaimReleaseResult()
        try:
            claims = await claims_repository.list_for_owner(previous_owner_id, active_only=True, limit=4096)
        except BaseException:
            return ClaimReleaseResult(blocked_items=("claims:previous_owner_list_unavailable",))
        fenced = 0
        blocked: list[str] = []
        for claim in claims:
            authority = ClaimAuthority(
                claim_id=claim.claim_id,
                attempt_id=claim.attempt_id,
                job_id=claim.job_id,
                phase_run_id=claim.phase_run_id,
                owner_id=claim.owner_id,
                fencing_generation=claim.fencing_generation,
                fencing_token=claim.fencing_token,
                state_version=claim.state_version,
                attempt_fencing_epoch=claim.attempt_fencing_epoch,
            )
            try:
                await claim_service.release(
                    authority,
                    reason="daemon.restart.previous_owner_fenced",
                    now=datetime.now(UTC),
                    final_state=ClaimState.FENCED,
                )
                fenced += 1
            except BaseException:
                blocked.append(f"claim:{claim.attempt_id}:previous_owner_fence_failed")
        return ClaimReleaseResult(
            seen=len(claims),
            fenced=fenced,
            blocked_items=tuple(blocked),
        )

    @staticmethod
    def _failure_code_for(exc: BaseException) -> str:
        if isinstance(exc, OwnershipError):
            return f"ownership.{exc.code}"
        return f"startup.{type(exc).__name__.lower()}"

    async def _close_runtime_safely(self) -> None:
        try:
            await self._runtime.close()
        except BaseException as exc:  # pragma: no cover - defensive shutdown path
            logger.warning("ATLAS runtime close failed during lifecycle cleanup (%s)", type(exc).__name__)

    def request_drain(self, *, actor: str = "operator", reason: str = "") -> DaemonStatus:
        """Synchronously disable new work admission for signal-safe callers."""

        _bounded_text(actor, field_name="actor")
        if reason:
            _bounded_text(reason, field_name="reason")
        self._last_actor = actor.strip()
        self._last_action = "drain_requested"
        self._shutdown_requested = self._shutdown_requested or self._state in {
            DaemonState.DRAINING,
            DaemonState.STOPPING,
        }
        if self._state is DaemonState.READY:
            self._transition(DaemonState.DRAINING)
        elif self._state in {DaemonState.STARTING, DaemonState.RECOVERING}:
            self._shutdown_requested = True
        self._stop_event.set()
        return self.status()

    def request_shutdown(self, *, actor: str = "operator", reason: str = "") -> DaemonStatus:
        """Request an orderly drain; repeated requests are idempotent."""

        return self.request_drain(actor=actor, reason=reason)

    async def acquire_work(self) -> bool:
        """Admit one future durable claim only while the daemon is READY."""

        async with self._state_lock:
            if not self.accepting_work:
                return False
            self._active_operations += 1
            return True

    async def release_work(self) -> None:
        async with self._state_lock:
            if self._active_operations <= 0:
                raise DaemonLifecycleError("work-release-without-admission")
            self._active_operations -= 1

    @asynccontextmanager
    async def work_slot(self) -> AsyncIterator[None]:
        if not await self.acquire_work():
            raise DaemonLifecycleError("daemon is not accepting work")
        try:
            yield
        finally:
            await self.release_work()

    def register_child_process(self, identity: ProcessIdentity) -> None:
        """Register one attempt-bound child for later safe reconciliation."""

        owner_id = self.owner_id
        if owner_id is None:
            raise DaemonLifecycleError("child registration requires daemon ownership")
        if identity.owner_id != owner_id:
            raise DaemonLifecycleError("child identity belongs to another daemon owner")
        if identity.attempt_id in self._owned_processes:
            raise DaemonLifecycleError("child identity is already registered for the attempt")
        self._owned_processes[identity.attempt_id] = identity

    def unregister_child_process(self, identity: ProcessIdentity) -> bool:
        """Forget a child only when the complete identity still matches."""

        existing = self._owned_processes.get(identity.attempt_id)
        if existing is None or existing.identity_digest != identity.identity_digest:
            return False
        del self._owned_processes[identity.attempt_id]
        return True

    async def _observe_owned_processes(self) -> tuple[ProcessIdentity, ...]:
        if self._process_observer is not None:
            observed = self._process_observer()
            if asyncio.iscoroutine(observed):
                observed = await observed
            return tuple(observed)
        observed: list[ProcessIdentity] = []
        for expected in tuple(self._owned_processes.values()):
            token = process_start_token(expected.pid)
            if token is None and expected.platform_handle is None:
                continue
            try:
                if token is None:
                    # A platform-handle-only identity must be supplied by a
                    # platform observer; the default observer cannot infer it.
                    continue
                observed.append(
                    ProcessIdentity(
                        attempt_id=expected.attempt_id,
                        owner_id=expected.owner_id,
                        pid=expected.pid,
                        start_token=token,
                        platform_handle=expected.platform_handle,
                        workspace_id=expected.workspace_id,
                    )
                )
            except ValueError:
                continue
        return tuple(observed)

    async def _terminate_owned_process(self, identity: ProcessIdentity) -> bool:
        if self._process_terminator is not None:
            result = self._process_terminator(identity)
            if asyncio.iscoroutine(result):
                return bool(await result)
            return bool(result)
        current_token = process_start_token(identity.pid)
        if identity.start_token is not None and current_token != identity.start_token:
            return False
        if identity.start_token is None and identity.platform_handle is None:
            return False
        try:
            os.kill(identity.pid, signal.SIGTERM)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        deadline = asyncio.get_running_loop().time() + self._shutdown_coordinator.policy.child_timeout_seconds
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(self._shutdown_coordinator.policy.poll_interval_seconds)
            token = process_start_token(identity.pid)
            if token is None:
                return True
            if identity.start_token is not None and token != identity.start_token:
                return False
        return False

    async def _reconcile_children(self) -> ProcessContainmentResult:
        expected = tuple(self._owned_processes.values())
        observed = await self._observe_owned_processes()
        result = await self._shutdown_coordinator.reconcile_processes(
            expected,
            observed,
            terminator=self._terminate_owned_process,
        )
        if not result.blocked:
            for identity in expected:
                self._owned_processes.pop(identity.attempt_id, None)
        return result

    async def _release_owned_claims(self) -> ClaimReleaseResult:
        """Release/fence this daemon's active claims after safe-point drain."""

        owner_id = self.owner_id
        if owner_id is None or getattr(self._runtime, "connected", True) is False:
            return ClaimReleaseResult()
        claim_service = getattr(self._runtime, "claim_service", None)
        job_store = getattr(self._runtime, "job_store", None)
        state_store = getattr(job_store, "state_store", None)
        claims_repository = getattr(state_store, "claims", None)
        attempts_repository = getattr(state_store, "attempts", None)
        if claim_service is None or claims_repository is None:
            return ClaimReleaseResult()
        try:
            claims = await claims_repository.list_for_owner(owner_id, active_only=True, limit=4096)
        except BaseException:
            return ClaimReleaseResult(blocked_items=("claims:database_unavailable",))
        released = 0
        fenced = 0
        blocked: list[str] = []
        terminal_states = {
            "succeeded",
            "failed",
            "timed_out",
            "cancelled",
            "abandoned",
        }
        for claim in claims:
            final_state = ClaimState.FENCED
            if attempts_repository is not None:
                try:
                    attempt = await attempts_repository.get(claim.attempt_id)
                    if attempt is not None and attempt.state in terminal_states:
                        final_state = ClaimState.RELEASED
                except BaseException:
                    blocked.append(f"claim:{claim.attempt_id}:attempt_state_unavailable")
                    continue
            authority = ClaimAuthority(
                claim_id=claim.claim_id,
                attempt_id=claim.attempt_id,
                job_id=claim.job_id,
                phase_run_id=claim.phase_run_id,
                owner_id=claim.owner_id,
                fencing_generation=claim.fencing_generation,
                fencing_token=claim.fencing_token,
                state_version=claim.state_version,
                attempt_fencing_epoch=claim.attempt_fencing_epoch,
            )
            try:
                await claim_service.release(
                    authority,
                    reason="daemon.shutdown.safe_point",
                    now=datetime.now(UTC),
                    final_state=final_state,
                )
            except BaseException:
                blocked.append(f"claim:{claim.attempt_id}:release_failed")
            else:
                if final_state is ClaimState.FENCED:
                    fenced += 1
                else:
                    released += 1
        return ClaimReleaseResult(
            seen=len(claims),
            released=released,
            fenced=fenced,
            blocked_items=tuple(blocked),
        )

    async def drain(self, *, timeout: float | None = None) -> bool:
        """Disable claims and wait for admitted work to reach safe completion."""

        if timeout is None:
            timeout = self._config.shutdown_timeout_seconds
        if timeout < 0:
            raise ValueError("timeout must be non-negative")
        self.request_drain(actor="operator", reason="drain")
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            if self._active_operations == 0:
                return True
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(self._config.drain_poll_interval_seconds, remaining))

    async def shutdown(
        self,
        *,
        actor: str = "operator",
        reason: str = "shutdown",
        timeout: float | None = None,
        force: bool = False,
    ) -> bool:
        """Drain safely, reconcile effects, close, and release ownership.

        ``force`` records operator intent and is used for restart evidence; it
        does not authorize terminating unknown work or bypassing an unresolved
        safe point.  A forced shutdown with admitted work therefore remains
        blocked until the active operation is classified by its owner.
        """

        _bounded_text(actor, field_name="actor")
        if reason:
            _bounded_text(reason, field_name="reason")
        if self._state is DaemonState.STOPPED:
            return True
        if self._state in {DaemonState.STARTING, DaemonState.RECOVERING}:
            self.request_shutdown(actor=actor, reason=reason)
            return False
        self.request_shutdown(actor=actor, reason=reason)
        self._last_actor = actor.strip()
        self._last_action = "shutdown_requested"
        selected_timeout = self._config.shutdown_timeout_seconds if timeout is None else timeout
        coordinator = ShutdownCoordinator(ShutdownPolicy.from_timeout(selected_timeout))
        self._shutdown_coordinator = coordinator
        report = await coordinator.coordinate(
            forced=force,
            request_drain=lambda: self.request_drain(actor=actor, reason=reason),
            drain=lambda phase_timeout: self.drain(timeout=phase_timeout),
            active_operations=lambda: self._active_operations,
            reconcile_children=self._reconcile_children,
            flush_checkpoints=None,
            release_claims=self._release_owned_claims,
            close_runtime=self._runtime.close,
            mark_stopping=self._mark_stopping,
            release_authority=self._owner.release,
            startup_recovery_digest=getattr(self.recovery_summary, "summary_digest", None),
        )
        self._last_shutdown_report = report
        if not report.completed:
            if report.failure_code:
                self._failure_code = report.failure_code
            return False
        async with self._state_lock:
            if self._state is not DaemonState.STOPPED:
                if self._state is DaemonState.FAILED:
                    self._transition(DaemonState.STOPPING)
                if self._state is DaemonState.STOPPING:
                    self._transition(DaemonState.STOPPED)
                elif self._state is DaemonState.DRAINING:
                    self._transition(DaemonState.STOPPING)
                    self._transition(DaemonState.STOPPED)
        self._stop_event.set()
        return True

    def _mark_stopping(self) -> None:
        if self._state is DaemonState.FAILED:
            self._transition(DaemonState.STOPPING)
        elif self._state is DaemonState.DRAINING:
            self._transition(DaemonState.STOPPING)

    async def force_restart(
        self,
        *,
        actor: str = "operator",
        reason: str = "forced restart",
        timeout: float | None = None,
    ) -> DaemonStatus | None:
        """Restart only after forced shutdown and recovery fencing complete."""

        stopped = await self.shutdown(actor=actor, reason=reason, timeout=timeout, force=True)
        if not stopped:
            return None
        return await self.start()

    async def serve_forever(self) -> DaemonStatus:
        """Start if needed and wait until an orderly shutdown is requested."""

        if self._state is DaemonState.STOPPED:
            await self.start()
        await self._stop_event.wait()
        if self._state is not DaemonState.STOPPED:
            await self.shutdown(actor="supervisor", reason="service stop requested")
        return self.status()

    async def run(self) -> DaemonStatus:
        """Compatibility alias for :meth:`serve_forever`."""

        return await self.serve_forever()

    async def stop(self, *, actor: str = "operator", reason: str = "stop", timeout: float | None = None) -> bool:
        """Compatibility alias for an orderly :meth:`shutdown`."""

        return await self.shutdown(actor=actor, reason=reason, timeout=timeout)

    def install_signal_handlers(self, *, loop: asyncio.AbstractEventLoop | None = None) -> None:
        """Install SIGINT/SIGTERM handlers without opening a network listener."""

        selected_loop = loop or asyncio.get_running_loop()
        self._signal_loop = selected_loop
        for candidate in (signal.SIGINT, signal.SIGTERM):
            try:
                selected_loop.add_signal_handler(candidate, self.request_shutdown, actor="signal", reason=candidate.name)
            except (NotImplementedError, RuntimeError):
                # Windows and non-main event loops may not support handlers;
                # supervision can still call request_shutdown explicitly.
                continue
            self._installed_signals.append(candidate)

    def remove_signal_handlers(self) -> None:
        if self._signal_loop is None:
            return
        for candidate in self._installed_signals:
            self._signal_loop.remove_signal_handler(candidate)
        self._installed_signals.clear()
        self._signal_loop = None

    async def __aenter__(self) -> "AtlasDaemon":
        await self.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        self.remove_signal_handlers()
        await self.shutdown(actor="context", reason="context exit")


__all__ = [
    "AtlasDaemon",
    "DAEMON_PROTOCOL_VERSION",
    "DaemonLifecycleError",
    "DaemonStartupError",
    "DaemonState",
    "DaemonStatus",
]
