"""Base phase implementation for ATLAS pipeline phases.

Uses a bounded dispatch pattern that is shared by every pipeline phase.
Phases are plugin-implementable.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Protocol

from atlas.core.event_bus import EventBus, EventEnvelope
from atlas.core.context import BudgetService, PhaseContext, PhaseControlPolicy
from atlas.core.control_service import PhaseControlRequested
from atlas.core.job_store import JobRecord, PhaseRecord
from atlas.models.controls import ControlAction, ControlRequest, ControlRequestState
from atlas.models.checkpoints import PhaseCheckpointPolicy
from atlas.core.orchestrator import PipelineConfig
from atlas.models.progress import ProgressSnapshot, ProgressUpdate
from atlas.telemetry import TelemetryContext

logger = logging.getLogger("atlas.phases.base")


@dataclass
class PhaseProgress:
    """Progress state for a phase."""

    percent: float = 0.0
    processed: int = 0
    total: int = 0
    message: str = ""


class Phase(ABC):
    """Abstract base class for pipeline phases.

    Each phase processes artifacts from the discovery phase and emits
    events for observability. Phases are designed to be independently
    runnable and pausable.

    To implement a custom phase, subclass Phase and implement execute().
    """

    #: The phase name (must match PipelinePhase or a custom phase ID)
    name: str = "base"

    #: Whether this phase can be safely retried after failure
    retryable: bool = True
    #: Built-in phases poll at every durable progress boundary; this is the
    #: maximum declared interval for the safe-point contract.
    control_policy: PhaseControlPolicy = PhaseControlPolicy(max_control_latency_seconds=30.0)
    checkpoint_policy: PhaseCheckpointPolicy = PhaseCheckpointPolicy(
        checkpoint_granularity="batch",
        resume_mode="restart_phase",
        operation="phase-boundary",
    )

    def __init__(self, event_bus: EventBus | None = None):
        self._event_bus = event_bus
        self._progress = PhaseProgress()
        self._phase_record: PhaseRecord | None = None
        self._job: JobRecord | None = None
        self._context: PhaseContext | None = None

    @abstractmethod
    async def execute(
        self,
        job: JobRecord,
        config: PipelineConfig,
        phase_record: PhaseRecord,
    ) -> None:
        """Execute the phase logic.

        Args:
            job: The current pipeline job record.
            config: Pipeline configuration (source path, phases, metadata).
            phase_record: The phase record to update with progress.

        Raises:
            Exception: Any error during execution. The orchestrator will
                       record the error and handle retry/abort.
        """
        ...

    def _bind(
        self,
        job: JobRecord,
        phase_record: PhaseRecord,
        *,
        context: PhaseContext | None = None,
    ) -> None:
        """Bind this phase to its job and phase record for progress propagation."""
        self._job = job
        self._phase_record = phase_record
        self._context = context
        self._progress = PhaseProgress()

    @property
    def progress(self) -> PhaseProgress:
        """Current progress of this phase."""
        return self._progress

    @property
    def budget(self) -> BudgetService | None:
        """Return the orchestrator-provided scoped budget handle, if wired."""

        if self._context is None or not self._context.has_budget:
            return None
        return self._context.budget

    def update_progress(
        self,
        percent: float,
        processed: int | None = None,
        total: int | None = None,
        message: str | None = None,
    ) -> None:
        """Update phase progress (call from within execute).

        Updates both the PhaseProgress instance and the bound
        PhaseRecord so progress is persisted.
        """
        self._progress.percent = percent
        if processed is not None:
            self._progress.processed = processed
        if total is not None:
            self._progress.total = total
        if message is not None:
            self._progress.message = message

        # Propagate to PhaseRecord so it persists via update_phase_record
        if self._phase_record is not None:
            self._phase_record.progress_percent = percent
            if message is not None:
                self._phase_record.error = None  # Clear error on progress

    async def report_progress(
        self,
        percent: float,
        processed: int | None = None,
        total: int | None = None,
        message: str | None = None,
        *,
        message_code: str | None = None,
        resource_counters: dict[str, int | float] | None = None,
    ) -> ProgressSnapshot | None:
        """Persist current progress through the bound least-authority context.

        ``update_progress`` remains a synchronous compatibility method for
        external legacy handlers. Built-in phases use this async method so
        intermediate progress is visible before the handler returns.
        """

        current_processed = self._progress.processed if processed is None else processed
        current_total = self._progress.total if total is None else total
        current_message = self._progress.message if message is None else message
        if self._context is None:
            self.update_progress(
                percent=percent,
                processed=current_processed,
                total=current_total,
                message=current_message,
            )
            return None
        update = ProgressUpdate(
            percent=percent,
            processed=current_processed,
            total=current_total if current_total > 0 else None,
            message=current_message,
            message_code=message_code,
            resource_counters=resource_counters or {},
        )
        snapshot = await self._context.report_progress(update)
        request = await self.control_point()
        if request is not None and request.state == ControlRequestState.APPLIED.value and request.action in {
            ControlAction.PAUSE.value,
            ControlAction.CANCEL.value,
        }:
            raise PhaseControlRequested(request)
        # The repository may coalesce this write and return the last durable
        # snapshot. Keep the phase's local observation at the submitted value
        # so a later threshold/terminal update cannot lose work counts.
        self._progress.percent = update.percent
        self._progress.processed = update.processed
        self._progress.total = update.total or 0
        self._progress.message = update.message
        if self._phase_record is not None:
            self._phase_record.progress_percent = update.percent
            if update.message:
                self._phase_record.error = None
        return snapshot

    async def control_point(self) -> ControlRequest | None:
        """Apply pending controls at the phase's declared safe point.

        The core service performs the acknowledgement and lifecycle mutation;
        this method only exposes the resulting immutable request snapshot to a
        phase implementation.
        """

        if self._context is None:
            return None
        return await self._context.control_point()

    async def emit_event(
        self,
        job: JobRecord,
        event_type: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        """Emit a phase lifecycle event."""
        if self._event_bus is None:
            return

        full_payload = {
            "event_type": event_type,
            "category": "atlas.phase",
            "job_id": job.job_id,
            "phase": self.name,
            "progress": self._progress.percent,
        }
        if payload:
            full_payload.update(payload)

        telemetry_context = TelemetryContext(
            correlation_id=f"job:{job.job_id}",
            component="atlas.phase",
            actor="phase-worker",
            job_id=job.job_id,
            phase_id=self.name,
            phase_run_id=self._context.phase_run_id if self._context else None,
            attempt_id=self._context.attempt_id if self._context else None,
        )
        envelope = EventEnvelope(
            routing_key=f"atlas.phase.{self.name}.{event_type}",
            queue="atlas.phase",
            payload=full_payload,
            headers={"correlation_id": telemetry_context.correlation_id, **telemetry_context.to_headers()},
        )
        await self._event_bus.publish(envelope)


class PhaseHandler(Protocol):
    """Protocol for phase handlers compatible with PipelineOrchestrator.

    Matches the Phase ABC execute() signature: three arguments.
    """

    async def execute(
        self,
        job: JobRecord,
        config: PipelineConfig,
        phase_record: PhaseRecord,
    ) -> None:
        """Execute the phase."""
        ...


__all__ = ["Phase", "PhaseContext", "PhaseHandler", "PhaseProgress"]
