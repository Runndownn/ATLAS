"""Core-owned durable event recording inside caller-owned transactions."""

from __future__ import annotations

import hashlib
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any, Mapping

from atlas.events.models import DurableEvent, EventClass, OutboxRecord
from atlas.models.commands import CommandRequest
from atlas.models.controls import ControlRequest
from atlas.models.checkpoints import Checkpoint, ResumeDecision
from atlas.models.states import TransitionCommand
from atlas.persistence.base import StateStore, Transaction, TransitionReceipt
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.telemetry import TelemetryContext


def _value(value: Any) -> Any:
    return getattr(value, "value", value)


def _compat_json_value(value: Any) -> Any:
    """Normalize the compatibility event surface before strict event validation."""

    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if is_dataclass(value):
        return _compat_json_value(asdict(value))
    if isinstance(value, dict):
        return {str(key): _compat_json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_compat_json_value(item) for item in value]
    raise ValueError(f"compatibility event contains unsupported value type {type(value).__name__}")


def _bounded_extra(extra: Mapping[str, Any] | None) -> dict[str, Any]:
    if extra is None:
        return {}
    normalized = _compat_json_value(dict(extra))
    if not isinstance(normalized, dict):  # pragma: no cover - dict() above guarantees this
        raise ValueError("event extras must be a mapping")
    return normalized


class DurableEventRecorder:
    """Append required history and transport intent without owning commits.

    The caller must supply the active transaction that also contains the
    authoritative state mutation. This service never opens, commits, or
    independently retries a transaction.
    """

    def __init__(self, state_store: StateStore) -> None:
        self._state_store = state_store

    @staticmethod
    def _telemetry_headers(event: DurableEvent) -> dict[str, Any]:
        """Carry explicit correlation identity through every outbox record."""

        context = TelemetryContext(
            correlation_id=event.correlation_id,
            component="atlas.lifecycle",
            actor=event.actor,
            causation_id=event.causation_id,
            job_id=event.job_id,
            phase_id=event.phase_id,
            phase_run_id=event.phase_run_id,
            attempt_id=event.attempt_id,
            work_id=event.work_id,
            event_id=event.event_id,
        )
        return {
            "event_class": event.event_class,
            "schema_version": event.schema_version,
            "correlation_id": event.correlation_id,
            **context.to_headers(),
        }

    @staticmethod
    def _require_active_transaction(transaction: Transaction) -> None:
        if not getattr(transaction, "active", False):
            raise PersistenceError(
                PersistenceErrorCode.TRANSACTION_REQUIRED,
                operation="events.record",
                retryable=False,
                reason="durable event recording requires the active caller transaction",
            )

    @staticmethod
    def _evidence_digest(command: TransitionCommand) -> str | None:
        if not command.evidence_refs:
            return None
        return hashlib.sha256("\n".join(command.evidence_refs).encode("utf-8")).hexdigest()

    @staticmethod
    def _stream_key(receipt: TransitionReceipt, command: TransitionCommand) -> str:
        if receipt.job_id:
            return f"job:{receipt.job_id}"
        entity = str(_value(command.entity))
        return f"{entity}:{command.entity_id}"

    @staticmethod
    def _entity_references(receipt: TransitionReceipt, command: TransitionCommand) -> dict[str, str | None]:
        entity = str(_value(command.entity))
        return {
            "job_id": receipt.job_id or (command.entity_id if entity == "job" else None),
            "phase_id": command.entity_id if entity == "phase" else None,
            "phase_run_id": receipt.phase_run_id,
            "attempt_id": receipt.attempt_id or (command.entity_id if entity == "attempt" else None),
        }

    async def record_transition(
        self,
        command: TransitionCommand,
        receipt: TransitionReceipt,
        *,
        event_type: str,
        transaction: Transaction,
        payload_extra: Mapping[str, Any] | None = None,
    ) -> DurableEvent | None:
        """Record one newly applied transition and its outbox intent.

        Rejected, no-op, and idempotent replay receipts do not create a second
        lifecycle event. Rejection evidence remains in the transition audit;
        replay returns the original transition identity and original event.
        """

        self._require_active_transaction(transaction)
        if not receipt.accepted or receipt.outcome != "applied" or receipt.replayed:
            return None
        if not receipt.transition_id:
            raise ValueError("applied transitions require a transition identity")
        entity = str(_value(command.entity))
        stream_key = self._stream_key(receipt, command)
        now = datetime.now(UTC)
        payload: dict[str, Any] = {
            "event_type": event_type,
            "entity": entity,
            "entity_id": command.entity_id,
            "from_state": str(_value(command.current)),
            "to_state": str(_value(command.requested)),
            "reason": str(_value(command.reason)),
            "transition_id": receipt.transition_id,
            "outcome": receipt.outcome,
            "expected_version": command.expected_version,
            "resulting_version": receipt.resulting_version,
            "fencing_epoch": receipt.fencing_epoch,
            "evidence_digest": self._evidence_digest(command),
            "evidence_count": len(command.evidence_refs),
        }
        payload.update(_bounded_extra(payload_extra))
        references = self._entity_references(receipt, command)
        sequence = await self._state_store.durable_events.allocate_sequence(stream_key, transaction=transaction)
        event = DurableEvent.create(
            local_sequence=sequence,
            stream_key=stream_key,
            event_class=EventClass.STATE_TRANSITION,
            payload_version="1.0",
            occurred_at=now,
            recorded_at=now,
            correlation_id=command.correlation_id or receipt.transition_id,
            actor=command.actor,
            payload=payload,
            job_id=references["job_id"],
            phase_id=references["phase_id"],
            phase_run_id=references["phase_run_id"],
            attempt_id=references["attempt_id"],
        )
        outbox = OutboxRecord.create(
            event_id=event.event_id,
            destination="atlas.lifecycle",
            delivery_key=f"transition:{receipt.transition_id}",
            routing_key=event_type,
            transport_payload=event.to_dict(),
            transport_headers=self._telemetry_headers(event),

        )
        await self._state_store.durable_events.append(event, outbox, transaction=transaction)
        return event

    async def record_compatibility_event(
        self,
        *,
        legacy_event_id: str,
        job_id: str,
        routing_key: str,
        payload: Mapping[str, Any],
        queue: str,
        transaction: Transaction,
        created_at: datetime | None = None,
    ) -> DurableEvent:
        """Project the v0.1 event facade into durable history and the outbox."""

        self._require_active_transaction(transaction)
        normalized_payload = _compat_json_value(dict(payload))
        stream_key = f"job:{job_id}" if job_id else f"legacy:{legacy_event_id}"
        now = created_at.astimezone(UTC) if created_at is not None else datetime.now(UTC)
        sequence = await self._state_store.durable_events.allocate_sequence(stream_key, transaction=transaction)
        event = DurableEvent.create(
            local_sequence=sequence,
            stream_key=stream_key,
            event_class=EventClass.LIFECYCLE,
            payload_version="1.0",
            occurred_at=now,
            recorded_at=now,
            correlation_id=f"legacy:{legacy_event_id}",
            actor="legacy.event_adapter",
            payload={
                "legacy_event_id": legacy_event_id,
                "routing_key": routing_key,
                "queue": queue,
                "payload": normalized_payload,
            },
            job_id=job_id or None,
        )
        outbox = OutboxRecord.create(
            event_id=event.event_id,
            destination=queue,
            delivery_key=f"legacy:{legacy_event_id}",
            routing_key=routing_key,
            transport_payload=event.to_dict(),
            transport_headers=self._telemetry_headers(event),
        )
        await self._state_store.durable_events.append(event, outbox, transaction=transaction)
        return event

    async def record_control_event(
        self,
        request: ControlRequest,
        *,
        transaction: Transaction,
    ) -> DurableEvent:
        """Append one durable control-request or acknowledgement event."""

        self._require_active_transaction(transaction)
        now = datetime.now(UTC)
        payload = {
            "event_type": f"control.{request.action}.{request.state}",
            "request_id": request.request_id,
            "action": request.action,
            "target": request.target.to_dict(),
            "state": request.state,
            "expected_state": request.expected_state,
            "expected_version": request.expected_version,
            "reason": request.reason,
            "decision_reason": request.decision_reason,
            "checkpoint_ref": request.checkpoint_ref,
            "record_digest": request.record_digest,
        }
        stream_key = f"job:{request.target.job_id}"
        sequence = await self._state_store.durable_events.allocate_sequence(stream_key, transaction=transaction)
        event = DurableEvent.create(
            local_sequence=sequence,
            stream_key=stream_key,
            event_class=EventClass.CONTROL,
            payload_version="1.0",
            occurred_at=now,
            recorded_at=now,
            correlation_id=request.correlation_id,
            actor=request.decided_by or request.actor,
            payload=payload,
            job_id=request.target.job_id,
            phase_run_id=request.target.phase_run_id,
            attempt_id=request.target.attempt_id,
        )
        outbox = OutboxRecord.create(
            event_id=event.event_id,
            destination="atlas.lifecycle",
            delivery_key=f"control:{request.request_id}:{request.state}",
            routing_key=f"atlas.control.{request.action}.{request.state}",
            transport_payload=event.to_dict(),
            transport_headers=self._telemetry_headers(event),
        )
        await self._state_store.durable_events.append(event, outbox, transaction=transaction)
        return event

    async def record_command_event(
        self,
        command: CommandRequest,
        *,
        transaction: Transaction,
    ) -> DurableEvent:
        """Record command admission/settlement without serializing payloads."""

        self._require_active_transaction(transaction)
        now = datetime.now(UTC)
        job_id = command.target.job_id
        stream_key = f"job:{job_id}" if job_id else f"command:{command.command_id}"
        sequence = await self._state_store.durable_events.allocate_sequence(stream_key, transaction=transaction)
        payload = {
            "event_type": f"command.{command.action}.{command.state}",
            "command_id": command.command_id,
            "action": command.action,
            "target": command.target.to_dict(),
            "state": command.state,
            "expected_state": command.expected_state,
            "expected_version": command.expected_version,
            "reason": command.reason,
            "decision_reason": command.decision_reason,
            "result_code": command.result_code,
            "result_ref": command.result_ref,
            "payload_digest": command.payload_digest,
            "record_digest": command.record_digest,
        }
        event = DurableEvent.create(
            local_sequence=sequence,
            stream_key=stream_key,
            event_class=EventClass.CONTROL,
            payload_version="1.0",
            occurred_at=now,
            recorded_at=now,
            correlation_id=command.correlation_id,
            actor=command.decided_by or command.actor,
            payload=payload,
            job_id=job_id,
            phase_run_id=command.target.phase_run_id,
            attempt_id=command.target.attempt_id,
        )
        outbox = OutboxRecord.create(
            event_id=event.event_id,
            destination="atlas.lifecycle",
            delivery_key=f"command:{command.command_id}:{command.state}",
            routing_key=f"atlas.command.{command.action}.{command.state}",
            transport_payload=event.to_dict(),
            transport_headers=self._telemetry_headers(event),
        )
        await self._state_store.durable_events.append(event, outbox, transaction=transaction)
        return event

    async def record_checkpoint_event(
        self,
        checkpoint: Checkpoint,
        decision: ResumeDecision,
        *,
        transaction: Transaction,
    ) -> DurableEvent:
        """Record checkpoint creation/validation evidence without exposing its cursor."""

        self._require_active_transaction(transaction)
        now = datetime.now(UTC)
        stream_key = f"job:{checkpoint.job_id}"
        sequence = await self._state_store.durable_events.allocate_sequence(stream_key, transaction=transaction)
        payload = {
            "event_type": f"checkpoint.{decision.decision}",
            "checkpoint_id": checkpoint.checkpoint_id,
            "phase_run_id": checkpoint.phase_run_id,
            "attempt_id": checkpoint.attempt_id,
            "phase": checkpoint.phase,
            "operation": checkpoint.operation,
            "safe_point_class": checkpoint.safe_point_class,
            "fencing_epoch": checkpoint.fencing_epoch,
            "checkpoint_integrity_digest": checkpoint.integrity_digest,
            "decision": decision.decision,
            "decision_reason": decision.reason,
            "decision_record_digest": decision.record_digest,
        }
        event = DurableEvent.create(
            local_sequence=sequence,
            stream_key=stream_key,
            event_class=EventClass.DIAGNOSTIC,
            payload_version="1.0",
            occurred_at=now,
            recorded_at=now,
            correlation_id=f"checkpoint:{checkpoint.checkpoint_id}",
            actor="checkpoint_service",
            payload=payload,
            job_id=checkpoint.job_id,
            phase_run_id=checkpoint.phase_run_id,
            attempt_id=checkpoint.attempt_id,
        )
        outbox = OutboxRecord.create(
            event_id=event.event_id,
            destination="atlas.lifecycle",
            delivery_key=f"checkpoint:{checkpoint.checkpoint_id}:{decision.record_digest}",
            routing_key=f"atlas.checkpoint.{decision.decision}",
            transport_payload=event.to_dict(),
            transport_headers=self._telemetry_headers(event),
        )
        await self._state_store.durable_events.append(event, outbox, transaction=transaction)
        return event


__all__ = ["DurableEventRecorder"]
