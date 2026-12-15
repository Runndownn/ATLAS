"""Canonical command admission shared by CLI, Python, and daemon owners."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from atlas.core.control_service import ControlRequestService
from atlas.events.recorder import DurableEventRecorder
from atlas.models.commands import (
    CommandAction,
    CommandConflictError,
    CommandRequest,
    CommandState,
    CommandTarget,
    CommandTargetScope,
)
from atlas.persistence.base import StateStore


class CommandTargetError(ValueError):
    """Raised when a command target is absent or outside its declared scope."""


class CommandPreconditionError(ValueError):
    """Raised when a caller's expected lifecycle version is stale."""

    code = "stale_expected_version"

    def __init__(
        self,
        *,
        expected_state: str,
        expected_version: int,
        observed_state: str,
        observed_version: int,
    ) -> None:
        self.expected_state = expected_state
        self.expected_version = expected_version
        self.observed_state = observed_state
        self.observed_version = observed_version
        super().__init__("command expected state/version is stale")


class CommandExecutionPending(RuntimeError):
    """Raised when an owner cannot prove whether a command side effect ran."""

    def __init__(self, command_id: str) -> None:
        self.command_id = command_id
        super().__init__(f"command {command_id} remains pending for reconciliation")


CommandExecutor = Callable[[], Awaitable[Any]]

_CONTROL_ACTIONS = frozenset(
    {
        CommandAction.PAUSE.value,
        CommandAction.RESUME.value,
        CommandAction.CANCEL.value,
    }
)


@dataclass(frozen=True)
class CommandAdmission:
    """Result of one command admission, including replay information."""

    command: CommandRequest
    created: bool


class CommandService:
    """Persist one typed command before an owner performs any side effect."""

    def __init__(self, state_store: StateStore, *, owner_actor: str = "atlas.command") -> None:
        self._state_store = state_store
        self._owner_actor = owner_actor
        self._events = DurableEventRecorder(state_store)

    @staticmethod
    def digest_payload(payload: Any) -> str:
        """Return a stable digest without retaining the payload itself."""

        normalized = _json_safe(payload)
        encoded = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    async def submit(
        self,
        *,
        action: CommandAction | str,
        actor: str,
        reason: str,
        target: CommandTarget | None = None,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        payload_digest: str | None = None,
        command_id: str | None = None,
        expected_state: str | None = None,
        expected_version: int | None = None,
    ) -> CommandRequest:
        admission = await self.admit(
            action=action,
            actor=actor,
            reason=reason,
            target=target,
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            payload_digest=payload_digest,
            command_id=command_id,
            expected_state=expected_state,
            expected_version=expected_version,
        )
        return admission.command

    async def admit(
        self,
        *,
        action: CommandAction | str,
        actor: str,
        reason: str,
        target: CommandTarget | None = None,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        payload_digest: str | None = None,
        command_id: str | None = None,
        expected_state: str | None = None,
        expected_version: int | None = None,
    ) -> CommandAdmission:
        normalized_action = getattr(action, "value", action)
        if normalized_action not in {item.value for item in CommandAction}:
            raise ValueError(f"unsupported command action {normalized_action!r}")
        target = target or CommandTarget()
        self._validate_action_target(normalized_action, target)
        if (expected_state is None) != (expected_version is None):
            raise ValueError("expected state and version must be supplied together")
        if target.scope == CommandTargetScope.SUBMISSION.value and (
            expected_state is not None or expected_version is not None
        ):
            raise CommandTargetError("submission commands cannot carry a lifecycle precondition")
        command_id = command_id or str(uuid4())
        correlation_id = correlation_id or str(uuid4())
        idempotency_key = idempotency_key or f"command:{target.target_digest}:{normalized_action}"

        async with self._state_store.transaction() as transaction:
            existing_lookup = getattr(self._state_store.commands, "get_by_idempotency", None)
            if callable(existing_lookup) and idempotency_key is not None:
                existing = await existing_lookup(idempotency_key)
                if existing is not None:
                    if not self._same_request(
                        existing,
                        action=normalized_action,
                        actor=actor,
                        reason=reason,
                        target=target,
                        payload_digest=payload_digest,
                        expected_state=expected_state,
                        expected_version=expected_version,
                    ):
                        raise CommandConflictError("command idempotency key conflicts with an existing request")
                    return CommandAdmission(existing, False)
            command = await self._build_command(
                action=normalized_action,
                actor=actor,
                reason=reason,
                target=target,
                correlation_id=correlation_id,
                idempotency_key=idempotency_key,
                payload_digest=payload_digest,
                command_id=command_id,
                expected_state=expected_state,
                expected_version=expected_version,
            )
            existing, created = await self._state_store.commands.create_or_get(command, transaction=transaction)
            if not created:
                return CommandAdmission(existing, False)
            await self._events.record_command_event(command, transaction=transaction)

            if normalized_action in _CONTROL_ACTIONS:
                control_service = ControlRequestService(
                    self._state_store,
                    job_id=target.job_id or "",
                    phase_run_id=target.phase_run_id,
                    attempt_id=target.attempt_id,
                    owner_actor=self._owner_actor,
                )
                control = await control_service.submit_in_transaction(
                    action=normalized_action,
                    actor=actor,
                    reason=reason,
                    correlation_id=correlation_id,
                    idempotency_key=idempotency_key,
                    target=target.to_control_target(),
                    request_id=command.command_id,
                    transaction=transaction,
                )
                if control.state != "pending":
                    current = await self._state_store.commands.get(command.command_id)
                    if current is not None and current.pending:
                        settlement = current.settle(
                            CommandState.APPLIED
                            if control.state == "applied"
                            else CommandState.REJECTED,
                            decided_by=control.decided_by or self._owner_actor,
                            reason=control.decision_reason or "control request settled",
                            result_code=f"control.{control.state}",
                            result_ref=control.request_id,
                        )
                        current = await self._state_store.commands.settle(
                            current,
                            settlement,
                            transaction=transaction,
                        )
                        await self._events.record_command_event(current, transaction=transaction)
                    if current is not None:
                        command = current
            return CommandAdmission(command, True)

    async def submit_pipeline(
        self,
        *,
        payload_digest: str,
        actor: str,
        reason: str,
        executor: CommandExecutor,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> CommandRequest:
        """Admit and execute a foreground submission exactly once locally.

        A replayed pending submission is never rerun: the caller receives a
        reconciliation-required error instead of risking a duplicate job.
        """

        admission = await self.admit(
            action=CommandAction.SUBMIT,
            actor=actor,
            reason=reason,
            payload_digest=payload_digest,
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
        )
        command = admission.command
        if not admission.created:
            if command.state == CommandState.PENDING.value:
                raise CommandExecutionPending(command.command_id)
            return command
        try:
            result = await executor()
        except BaseException as exc:
            raise CommandExecutionPending(command.command_id) from exc
        result_ref = getattr(result, "job_id", None)
        if result_ref is not None:
            result_ref = str(result_ref)
        return await self.apply(
            command.command_id,
            result_code="job_created",
            result_ref=result_ref,
            decided_by=self._owner_actor,
            reason="submission owner created the job",
        )

    async def apply(
        self,
        command_id: str,
        *,
        result_code: str,
        decided_by: str,
        reason: str,
        result_ref: str | None = None,
        result_digest: str | None = None,
    ) -> CommandRequest:
        return await self._settle(
            command_id,
            state=CommandState.APPLIED,
            result_code=result_code,
            result_ref=result_ref,
            result_digest=result_digest,
            decided_by=decided_by,
            reason=reason,
        )

    async def reject(
        self,
        command_id: str,
        *,
        result_code: str,
        decided_by: str,
        reason: str,
    ) -> CommandRequest:
        return await self._settle(
            command_id,
            state=CommandState.REJECTED,
            result_code=result_code,
            decided_by=decided_by,
            reason=reason,
        )

    async def get(self, command_id: str) -> CommandRequest | None:
        return await self._state_store.commands.get(command_id)

    async def list(
        self,
        *,
        job_id: str | None = None,
        state: str | None = None,
        limit: int = 100,
    ) -> tuple[CommandRequest, ...]:
        return tuple(await self._state_store.commands.list(job_id=job_id, state=state, limit=limit))

    async def _settle(
        self,
        command_id: str,
        *,
        state: CommandState,
        result_code: str,
        decided_by: str,
        reason: str,
        result_ref: str | None = None,
        result_digest: str | None = None,
    ) -> CommandRequest:
        async with self._state_store.transaction() as transaction:
            command = await self._state_store.commands.get(command_id)
            if command is None:
                raise CommandTargetError(f"command does not exist: {command_id}")
            if not command.pending:
                return command
            settlement = command.settle(
                state,
                decided_by=decided_by,
                reason=reason,
                result_code=result_code,
                result_ref=result_ref,
                result_digest=result_digest,
            )
            settled = await self._state_store.commands.settle(command, settlement, transaction=transaction)
            await self._events.record_command_event(settled, transaction=transaction)
            return settled

    async def _build_command(
        self,
        *,
        action: str,
        actor: str,
        reason: str,
        target: CommandTarget,
        correlation_id: str,
        idempotency_key: str,
        payload_digest: str | None,
        command_id: str,
        expected_state: str | None = None,
        expected_version: int | None = None,
    ) -> CommandRequest:
        requested_expected_state = expected_state
        requested_expected_version = expected_version
        expected_state = None
        expected_version = None
        if target.job_id is not None:
            job = await self._state_store.jobs.get(target.job_id)
            if job is None:
                raise CommandTargetError(f"command target job does not exist: {target.job_id}")
            if requested_expected_state is not None and (
                requested_expected_state != job.lifecycle_state
                or requested_expected_version != job.state_version
            ):
                raise CommandPreconditionError(
                    expected_state=requested_expected_state,
                    expected_version=requested_expected_version or 0,
                    observed_state=job.lifecycle_state,
                    observed_version=job.state_version,
                )
            expected_state = requested_expected_state or job.lifecycle_state
            expected_version = (
                requested_expected_version
                if requested_expected_version is not None
                else job.state_version
            )
            if target.scope == CommandTargetScope.PHASE.value:
                phase = await self._state_store.phase_runs.get(target.phase_run_id or "")
                if phase is None or phase.job_id != target.job_id:
                    raise CommandTargetError("command phase target is not owned by the job")
            if target.scope == CommandTargetScope.ATTEMPT.value:
                attempt = await self._state_store.attempts.get(target.attempt_id or "")
                if (
                    attempt is None
                    or attempt.job_id != target.job_id
                    or attempt.phase_run_id != target.phase_run_id
                ):
                    raise CommandTargetError("command attempt target is not owned by the phase and job")
        return CommandRequest(
            command_id=command_id,
            action=action,
            target=target,
            actor=actor,
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            reason=reason,
            expected_state=expected_state,
            expected_version=expected_version,
            payload_digest=payload_digest,
        )

    @staticmethod
    def _same_request(
        existing: CommandRequest,
        *,
        action: str,
        actor: str,
        reason: str,
        target: CommandTarget,
        payload_digest: str | None,
        expected_state: str | None,
        expected_version: int | None,
    ) -> bool:
        """Compare request identity while allowing local replay omission.

        Local callers historically omit expected state/version and let the
        command service capture the current values. External callers may send
        them explicitly; an explicit mismatch is a deterministic conflict.
        Correlation and command IDs are intentionally not part of the
        idempotency identity.
        """

        candidate = CommandRequest(
            command_id=existing.command_id,
            action=action,
            target=target,
            actor=actor,
            correlation_id=existing.correlation_id,
            idempotency_key=existing.idempotency_key,
            reason=reason,
            expected_state=existing.expected_state if expected_state is None else expected_state,
            expected_version=existing.expected_version if expected_version is None else expected_version,
            payload_digest=payload_digest,
            requested_at=existing.requested_at,
        )
        return (
            existing.action == candidate.action
            and existing.target.to_dict() == candidate.target.to_dict()
            and existing.actor == candidate.actor
            and existing.reason == candidate.reason
            and existing.expected_state == candidate.expected_state
            and existing.expected_version == candidate.expected_version
            and existing.payload_digest == candidate.payload_digest
        )

    @staticmethod
    def _validate_action_target(action: str, target: CommandTarget) -> None:
        if action == CommandAction.SUBMIT.value and target.scope != CommandTargetScope.SUBMISSION.value:
            raise CommandTargetError("submit commands require a submission target")
        if action != CommandAction.SUBMIT.value and target.scope == CommandTargetScope.SUBMISSION.value:
            raise CommandTargetError(f"{action} commands require a durable job target")


def _json_safe(value: Any, *, depth: int = 0) -> Any:
    if depth > 12:
        raise ValueError("command payload nesting exceeds the bound")
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, dict):
        return {str(key): _json_safe(item, depth=depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item, depth=depth + 1) for item in value]
    if hasattr(value, "to_dict"):
        return _json_safe(value.to_dict(), depth=depth + 1)
    return str(value)


__all__ = [
    "CommandAdmission",
    "CommandConflictError",
    "CommandExecutionPending",
    "CommandPreconditionError",
    "CommandService",
    "CommandTargetError",
]
