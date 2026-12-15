"""Adaptive Task Lifecycle Engine for Staged Artifact Processing.

This module provides the core orchestration layer — a phase-based pipeline
engine that sequences work stages, tracks async job state, and emits
events for observability.

Designed for any multi-phase batch processing workflow.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from atlas.config.models import PipelineDefinitionV1
from atlas.config.phases import PhaseConfigSet
from atlas.core.checkpoint_service import CheckpointEvaluation, CheckpointService, CheckpointValidationContext
from atlas.core.context import PhaseContext, PhaseControlPolicy, PhaseServices
from atlas.core.control_service import ControlPointPolicy, ControlRequestService, PhaseControlRequested
from atlas.core.event_bus import EventBus, EventEnvelope
from atlas.core.job_store import JobRecord, JobStore, PhaseRecord
from atlas.core.lifecycle import LifecycleCoordinator, PhaseBlocked
from atlas.models.attempts import AttemptRecord, PhaseRunRecord
from atlas.models.checkpoints import Checkpoint, PhaseCheckpointPolicy
from atlas.models.states import (
    AttemptState,
    CANONICAL_PHASES,
    FailurePolicy,
    PhaseMode,
    PhaseState,
    PipelinePhase,
    PipelineStatus,
    StateEntity,
    TransitionCommand,
    TransitionReason,
)
from atlas.plugins.registry import RegistrySnapshot
from atlas.recovery.registry import OperationSemanticsRegistry
from atlas.resources import BudgetScope, ResourceBudgetManager
from atlas.status.projection import SQLiteProgressService
from atlas.telemetry import StructuredLogger, StructuredTelemetryService, TelemetryContext
logger = logging.getLogger("atlas.orchestrator")


def _stable_digest(value: Any) -> str:
    """Hash a canonical JSON projection without persisting the source payload."""

    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass
class PipelineConfig:
    """Compatibility facade for legacy callers and v1 definitions.

    New lifecycle authority lives in :class:`PipelineDefinitionV1`. The
    legacy fields remain available while the migration task moves callers to
    the versioned definition; a definition supplied here always wins over the
    legacy phase list and metadata.
    """

    pipeline_id: str
    name: str
    phases: list[PipelinePhase] = field(default_factory=list)
    source_path: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    definition: PipelineDefinitionV1 | None = None
    phase_configs: PhaseConfigSet | None = None

    def __post_init__(self) -> None:
        if self.definition is not None and not isinstance(self.definition, PipelineDefinitionV1):
            raise TypeError("definition must be a PipelineDefinitionV1")
        if self.phase_configs is not None and not isinstance(self.phase_configs, PhaseConfigSet):
            self.phase_configs = PhaseConfigSet.from_dict(self.phase_configs)

    @classmethod
    def from_definition(cls, definition: PipelineDefinitionV1) -> "PipelineConfig":
        """Build the compatibility facade from a validated v1 definition."""

        if not isinstance(definition, PipelineDefinitionV1):
            raise TypeError("definition must be a PipelineDefinitionV1")
        metadata = dict(definition.metadata)
        metadata["pipeline_definition_v1"] = definition.to_dict()
        metadata["pipeline_name"] = definition.name
        return cls(
            pipeline_id=definition.pipeline_id or str(uuid.uuid4()),
            name=definition.name,
            phases=list(CANONICAL_PHASES),
            source_path=definition.source_ref,
            metadata=metadata,
            definition=definition,
            phase_configs=definition.phase_configs,
        )

    def phase_config(self, phase: PipelinePhase) -> Any:
        """Return the typed configuration owned by one phase."""

        return (self.phase_configs or PhaseConfigSet.default()).for_phase(phase)

    @classmethod
    def default(cls, source_path: str, name: str = "default") -> "PipelineConfig":
        """Create a default config with all phases."""
        return cls(
            pipeline_id=str(uuid.uuid4()),
            name=name,
            phases=list(PipelinePhase),
            source_path=source_path,
        )


class PhaseHandler(Protocol):
    """Protocol for phase handlers (plugin interface).

    All handlers must accept job, config, and phase_record so that
    progress updates and phase-level state are propagated.
    """

    async def execute(
        self,
        job: JobRecord,
        config: PipelineConfig,
        phase_record: PhaseRecord,
    ) -> None:
        """Execute a phase for the given job."""
        ...


class PipelineOrchestrator:
    """Orchestrates multi-phase pipeline execution.

    Uses a generic phase and status model that supports pause, resume, and
    cancel semantics.
    """

    def __init__(
        self,
        job_store: JobStore,
        event_bus: EventBus,
        phase_handlers: dict[PipelinePhase, PhaseHandler] | None = None,
        registry_snapshot: RegistrySnapshot | None = None,
        budget_manager: ResourceBudgetManager | None = None,
        telemetry: StructuredLogger | None = None,
    ):
        self._job_store = job_store
        self._event_bus = event_bus
        self._phase_handlers = phase_handlers or {}
        if registry_snapshot is not None and not isinstance(registry_snapshot, RegistrySnapshot):
            raise TypeError("registry_snapshot must be a RegistrySnapshot")
        self._registry_snapshot = registry_snapshot
        if budget_manager is not None and not isinstance(budget_manager, ResourceBudgetManager):
            raise TypeError("budget_manager must be a ResourceBudgetManager or None")
        self._budget_manager = budget_manager
        if telemetry is not None and not isinstance(telemetry, StructuredLogger):
            raise TypeError("telemetry must be a StructuredLogger or None")
        self._telemetry = telemetry
        self._jobs: dict[str, JobRecord] = {}
        self._pipeline_configs: dict[str, PipelineConfig] = {}
        self._lock = asyncio.Lock()
        self._lifecycle = LifecycleCoordinator(job_store.state_store)

    async def start_pipeline(
        self,
        config: PipelineConfig | PipelineDefinitionV1,
        phases: list[PipelinePhase] | None = None,
    ) -> JobRecord:
        """Start a new pipeline run.

        A v1 definition is validated before the job row is created. Legacy
        ``PipelineConfig`` callers retain their current compatibility path
        until the explicit migration task completes.
        """
        if isinstance(config, PipelineDefinitionV1):
            if phases is not None:
                raise ValueError("explicit phase overrides are not allowed for PipelineDefinitionV1")
            config = PipelineConfig.from_definition(config)
        if not isinstance(config, PipelineConfig):
            raise TypeError("config must be PipelineConfig or PipelineDefinitionV1")
        self._validate_plugin_policy_version(config)
        definition = config.definition
        job_metadata = dict(config.metadata)
        if definition is not None:
            job_metadata = dict(definition.metadata)
            job_metadata["pipeline_definition_v1"] = definition.to_dict()
            job_metadata["pipeline_name"] = definition.name
        if self._registry_snapshot is not None:
            # Copy the immutable snapshot projection into the job payload so
            # the exact registry used for admission survives runtime restart.
            job_metadata["plugin_registry_snapshot"] = self._registry_snapshot.to_dict()
            job_metadata["plugin_registry_digest"] = self._registry_snapshot.registry_digest
            if self._registry_snapshot.policy_version is not None:
                job_metadata["plugin_policy_version"] = self._registry_snapshot.policy_version
            if self._registry_snapshot.policy_digest is not None:
                job_metadata["plugin_policy_digest"] = self._registry_snapshot.policy_digest
        job = JobRecord(
            job_id=config.pipeline_id,
            root_id=str(uuid.uuid4()),
            source_path=config.source_path,
            phase=CANONICAL_PHASES[0].value,
            status=PipelineStatus.PENDING,
            metadata=job_metadata,
        )

        async with self._lock:
            self._jobs[job.job_id] = job
            job.metadata.setdefault("pipeline_phases", [phase.value for phase in config.phases])
            self._pipeline_configs[job.job_id] = config
            await self._job_store.create_job(job)

        # Start execution in background
        run_metadata = (
            dict(definition.metadata)
            if definition is not None
            else dict(config.metadata)
        )
        if self._registry_snapshot is not None:
            run_metadata["plugin_registry_snapshot"] = self._registry_snapshot.to_dict()
            run_metadata["plugin_registry_digest"] = self._registry_snapshot.registry_digest
            if self._registry_snapshot.policy_version is not None:
                run_metadata["plugin_policy_version"] = self._registry_snapshot.policy_version
            if self._registry_snapshot.policy_digest is not None:
                run_metadata["plugin_policy_digest"] = self._registry_snapshot.policy_digest

        asyncio.create_task(
            self._run_pipeline(
                job,
                phases or config.phases,
                definition=definition,
                phase_configs=config.phase_configs,
                pipeline_metadata=run_metadata,
            )
        )

        return job

    async def _run_pipeline(
        self,
        job: JobRecord,
        phases: list[PipelinePhase],
        *,
        definition: PipelineDefinitionV1 | None = None,
        phase_configs: PhaseConfigSet | None = None,
        pipeline_metadata: dict[str, Any] | None = None,
        resume_checkpoint: Checkpoint | None = None,
    ) -> None:
        """Execute pipeline phases sequentially."""
        if job.lifecycle_state == "pending":
            await self._lifecycle.transition_job(
                TransitionCommand(
                    entity=StateEntity.JOB,
                    entity_id=job.job_id,
                    current="pending",
                    requested="running",
                    reason=TransitionReason.WORKER_CLAIMED,
                    expected_version=job.state_version,
                    correlation_id=str(uuid.uuid4()),
                    evidence_refs=(),
                ),
                job=job,
            )
        job.started_at = datetime.now(UTC)

        await self._job_store.update_job(job)
        await self._emit_job_event(job, "pipeline.started")

        for phase in phases:
            if job.lifecycle_state in {"cancelled", "paused"}:
                break

            job.phase = phase
            phase_policy = definition.phase_policy(phase) if definition is not None else None
            phase_config = PipelineConfig(
                pipeline_id=job.job_id,
                name=job.metadata.get("pipeline_name", "default"),
                phases=phases,
                source_path=job.source_path,
                metadata=dict(pipeline_metadata or {}),
                definition=definition,
                phase_configs=definition.phase_configs if definition is not None else phase_configs,
            )
            resuming_this_phase = resume_checkpoint is not None and phase is phases[0]
            phase_policy_payload = (
                phase_policy.to_dict()
                if phase_policy is not None
                else {"mode": PhaseMode.ENABLED.value}
            )
            phase_policy_payload.update(self._plugin_execution_binding(job))
            phase_run = self._phase_run_record(
                job,
                config=phase_config,
                phase=phase,
                ordinal=await self._next_phase_ordinal(job.job_id),
                state=PhaseState.PENDING,
                policy=phase_policy_payload,
                predecessor_phase_run_id=resume_checkpoint.phase_run_id if resuming_this_phase else None,
                predecessor_job_id=resume_checkpoint.job_id if resuming_this_phase else None,
                checkpoint_ref=resume_checkpoint.checkpoint_id if resuming_this_phase else None,
            )
            if phase_policy is not None and phase_policy.mode is not PhaseMode.ENABLED:
                phase_record = PhaseRecord(
                    phase_id=str(uuid.uuid4()),
                    job_id=job.job_id,
                    phase=phase.value,
                    status=PipelineStatus.PENDING.value,
                    error=phase_policy.reason,
                )
                await self._job_store.create_phase_execution(phase_record, phase_run)
                await self._lifecycle.transition_phase(
                    TransitionCommand(
                        entity=StateEntity.PHASE,
                        entity_id=phase_run.phase_run_id,
                        current=PhaseState.PENDING,
                        requested=PhaseState.SKIPPED,
                        reason=TransitionReason.RECONCILIATION,
                        expected_version=phase_run.state_version,
                        correlation_id=str(uuid.uuid4()),
                        evidence_refs=(phase_run.phase_run_id,),
                    ),
                    phase=phase_record,
                )
                phase_record.progress_percent = 100.0
                await self._job_store.update_phase_record(phase_record)
                await self._emit_job_event(
                    job,
                    f"phase.{phase.value}.skipped",
                    {"reason": phase_policy.reason, "mode": phase_policy.mode.value},
                )
                continue
            phase_record = PhaseRecord(
                phase_id=str(uuid.uuid4()),
                job_id=job.job_id,
                phase=phase.value,
                status=PipelineStatus.PENDING.value,
            )
            attempt = AttemptRecord(
                attempt_id=str(uuid.uuid4()),
                phase_run_id=phase_run.phase_run_id,
                job_id=job.job_id,
                ordinal=1,
                backend_id="orchestrator",
                plugin_id=self._handler_identity(phase),
                fencing_token=str(uuid.uuid4()),
                input_digest=phase_run.input_digest,
                config_digest=phase_run.config_digest,
                policy_digest=phase_run.policy_digest,
                predecessor_attempt_id=resume_checkpoint.attempt_id if resuming_this_phase else None,
                predecessor_phase_run_id=resume_checkpoint.phase_run_id if resuming_this_phase else None,
                predecessor_job_id=resume_checkpoint.job_id if resuming_this_phase else None,
                operation_semantics_id=phase_run.operation_semantics_id,
                operation_semantics_version=phase_run.operation_semantics_version,
                operation_semantics_digest=phase_run.operation_semantics_digest,
            )
            await self._job_store.create_phase_execution(phase_record, phase_run, attempt)
            phase_start = await self._lifecycle.transition_phase(
                TransitionCommand(
                    entity=StateEntity.PHASE,
                    entity_id=phase_run.phase_run_id,
                    current=PhaseState.PENDING,
                    requested=PhaseState.RUNNING,
                    reason=TransitionReason.WORKER_CLAIMED,
                    expected_version=phase_run.state_version,
                    correlation_id=str(uuid.uuid4()),
                    evidence_refs=(),
                ),
                phase=phase_record,
            )
            phase_record.started_at = datetime.now(UTC)
            await self._job_store.update_phase_record(phase_record)
            await self._emit_job_event(job, f"phase.{phase.value}.started")

            attempt_start = None
            handler = self._phase_handlers.get(phase)
            handler_control_policy = getattr(handler, "control_policy", None)
            if not isinstance(handler_control_policy, PhaseControlPolicy):
                handler_control_policy = PhaseControlPolicy()
            handler_checkpoint_policy = getattr(handler, "checkpoint_policy", None)
            if not isinstance(handler_checkpoint_policy, PhaseCheckpointPolicy):
                handler_checkpoint_policy = PhaseCheckpointPolicy()
            try:
                attempt_start = await self._lifecycle.transition_attempt(
                    TransitionCommand(
                        entity=StateEntity.ATTEMPT,
                        entity_id=attempt.attempt_id,
                        current=AttemptState.READY,
                        requested=AttemptState.RUNNING,
                        reason=TransitionReason.WORKER_CLAIMED,
                        expected_version=attempt.state_version,
                        correlation_id=str(uuid.uuid4()),
                        evidence_refs=(phase_run.phase_run_id,),
                        fencing_token=attempt.fencing_token,
                        expected_fencing_epoch=phase_run.fencing_epoch,
                    ),
                    outcome_class="execution_started",
                )
                checkpoint_attempt = await self._job_store.state_store.attempts.get(attempt.attempt_id)
                if checkpoint_attempt is None:
                    raise RuntimeError("attempt disappeared before checkpoint service binding")
                checkpoint_context = CheckpointValidationContext.from_records(
                    phase_run,
                    checkpoint_attempt,
                    policy=handler_checkpoint_policy,
                )
                checkpoint_service = CheckpointService(
                    self._job_store.state_store,
                    validation_context=checkpoint_context,
                    policy=handler_checkpoint_policy,
                )

                async def checkpoint_factory(request, transaction):
                    return await checkpoint_service.create_boundary_in_transaction(
                        cursor={"control_request_id": request.request_id},
                        transaction=transaction,
                    )

                control_service = ControlRequestService(
                    self._job_store.state_store,
                    job_id=job.job_id,
                    phase_run_id=phase_run.phase_run_id,
                    attempt_id=attempt.attempt_id,
                    job_record=job,
                    lifecycle=self._lifecycle,
                    policy=ControlPointPolicy(
                        max_latency_seconds=handler_control_policy.max_control_latency_seconds,
                        pauseable=handler_control_policy.pauseable,
                        cancellable=handler_control_policy.cancellable,
                    ),
                    checkpoint_factory=checkpoint_factory,
                )
                if handler:
                    # Bind phase record to handler so update_progress propagates
                    if hasattr(handler, "_bind"):
                        budget_handle = None
                        if self._budget_manager is not None:
                            budget_handle = self._budget_manager.handle(
                                (
                                    BudgetScope("job", job.job_id),
                                    BudgetScope("phase", phase_run.phase_run_id),
                                    BudgetScope("attempt", attempt.attempt_id),
                                ),
                                owner_id=f"orchestrator:{attempt.attempt_id}",
                                operation_id=f"phase:{phase.value}",
                            )
                        phase_context = PhaseContext.for_phase(
                            job,
                            phase_config,
                            phase_record,
                            phase,
                            phase_run_id=phase_run.phase_run_id,
                            attempt_id=attempt.attempt_id,
                            control_policy=handler_control_policy,
                            checkpoint_policy=handler_checkpoint_policy,
                            resume_checkpoint=resume_checkpoint if resuming_this_phase else None,
                            config_digest=phase_run.config_digest,
                            policy_digest=phase_run.policy_digest,
                            services=PhaseServices.with_progress_controls_and_checkpoints(
                                SQLiteProgressService(
                                    self._job_store.state_store,
                                    job_id=job.job_id,
                                    phase_run_id=phase_run.phase_run_id,
                                    attempt_id=attempt.attempt_id,
                                    job_record=job,
                                ),
                                control_service,
                                checkpoint_service,
                                budget=budget_handle,
                                telemetry=(
                                    None
                                    if self._telemetry is None
                                    else StructuredTelemetryService(
                                        self._telemetry,
                                        TelemetryContext(
                                            correlation_id=f"job:{job.job_id}",
                                            component="atlas.phase",
                                            actor="phase-worker",
                                            causation_id=phase_run.phase_run_id,
                                            job_id=job.job_id,
                                            phase_id=phase.value,
                                            phase_run_id=phase_run.phase_run_id,
                                            attempt_id=attempt.attempt_id,
                                        ),
                                    )
                                ),
                            ),
                        )
                        handler._bind(job, phase_record, context=phase_context)
                    await handler.execute(job, phase_config, phase_record)
                    control_result = await control_service.control_point()
                    if control_result is not None and control_result.state == "applied" and control_result.action in {
                        "pause",
                        "cancel",
                    }:
                        await self._record_applied_control(job, control_result.action)
                        await self._job_store.update_phase_record(phase_record)
                        await self._job_store.update_job(job)
                        continue
                    # Persist progress after handler returns
                    await self._job_store.update_phase_record(phase_record)
                    await self._job_store.update_job(job)
                else:
                    # Fail-closed: missing handler is an error, not a silent skip
                    raise RuntimeError(
                        f"No handler registered for phase '{phase.value}'. "
                        f"Use AtlasRuntime to ensure all handlers are wired."
                    )

                phase_record.progress_percent = 100.0
                result_digest = _stable_digest(
                    {
                        "phase_run_id": phase_run.phase_run_id,
                        "attempt_id": attempt.attempt_id,
                        "state": AttemptState.SUCCEEDED.value,
                    }
                )
                await self._lifecycle.transition_attempt(
                    TransitionCommand(
                        entity=StateEntity.ATTEMPT,
                        entity_id=attempt.attempt_id,
                        current=AttemptState.RUNNING,
                        requested=AttemptState.SUCCEEDED,
                        reason=TransitionReason.SUCCESS,
                        expected_version=attempt_start.resulting_version,
                        correlation_id=str(uuid.uuid4()),
                        evidence_refs=(phase_run.phase_run_id,),
                        fencing_token=attempt.fencing_token,
                        expected_fencing_epoch=attempt_start.fencing_epoch,
                        result_digest=result_digest,
                    ),
                    outcome_class="execution_succeeded",
                    result_digest=result_digest,
                )
                await self._lifecycle.transition_phase(
                    TransitionCommand(
                        entity=StateEntity.PHASE,
                        entity_id=phase_run.phase_run_id,
                        current=PhaseState.RUNNING,
                        requested=PhaseState.SUCCEEDED,
                        reason=TransitionReason.SUCCESS,
                        expected_version=phase_start.resulting_version,
                        correlation_id=str(uuid.uuid4()),
                        evidence_refs=(attempt.attempt_id,),
                        result_digest=result_digest,
                    ),
                    phase=phase_record,
                )
                await self._job_store.update_phase_record(phase_record)
                await self._emit_job_event(job, f"phase.{phase.value}.completed", {
                    "phase_id": phase_record.phase_id,
                })
            except PhaseBlocked as signal:
                logger.warning("Phase %s blocked: %s", phase.value, signal)
                job.error_count += 1
                job.last_error = signal.reason
                phase_record.error = signal.reason
                error_digest = _stable_digest({
                    "error_class": signal.code,
                    "phase_run_id": phase_run.phase_run_id,
                })
                if attempt_start is not None:
                    await self._lifecycle.transition_attempt(
                        TransitionCommand(
                            entity=StateEntity.ATTEMPT,
                            entity_id=attempt.attempt_id,
                            current=AttemptState.RUNNING,
                            requested=AttemptState.FAILED,
                            reason=TransitionReason.FAILURE,
                            expected_version=attempt_start.resulting_version,
                            correlation_id=str(uuid.uuid4()),
                            evidence_refs=(phase_run.phase_run_id, signal.code),
                            fencing_token=attempt.fencing_token,
                            expected_fencing_epoch=attempt_start.fencing_epoch,
                        ),
                        outcome_class="execution_blocked",
                        error_class=signal.code,
                        error_digest=error_digest,
                    )
                await self._lifecycle.block_phase(
                    phase_run_id=phase_run.phase_run_id,
                    expected_version=phase_start.resulting_version,
                    code=signal.code,
                    reason=signal.reason,
                    evidence_refs=(phase_run.phase_run_id, signal.code),
                    correlation_id=str(uuid.uuid4()),
                    phase=phase_record,
                    result_digest=error_digest,
                )
                await self._job_store.update_phase_record(phase_record)
                await self._emit_job_event(job, f"phase.{phase.value}.blocked", {
                    "phase_run_id": phase_run.phase_run_id,
                    "error_code": signal.code,
                    "error": signal.reason,
                })

                abort = (
                    definition.failure_policy is FailurePolicy.ABORT
                    if definition is not None
                    else job.metadata.get("abort_on_error", True)
                )
                if abort:
                    await self._lifecycle.transition_job(
                        TransitionCommand(
                            entity=StateEntity.JOB,
                            entity_id=job.job_id,
                            current="running",
                            requested="failed",
                            reason=TransitionReason.FAILURE,
                            expected_version=job.state_version,
                            correlation_id=str(uuid.uuid4()),
                            evidence_refs=(phase_run.phase_run_id, signal.code),
                        ),
                        job=job,
                    )
                    await self._job_store.update_job(job)
                    await self._emit_job_event(job, "pipeline.errored", {
                        "error_code": signal.code,
                        "error": signal.reason,
                    })
                    break
            except PhaseControlRequested as signal:
                # The durable request and job transition already committed at
                # the safe point. Do not classify an intentional stop as a
                # phase failure or overwrite its lifecycle state.
                await self._record_applied_control(job, signal.request.action)
                await self._job_store.update_phase_record(phase_record)
                await self._job_store.update_job(job)
                continue
            except Exception as exc:
                logger.error("Phase %s failed: %s", phase.value, exc, exc_info=True)
                job.error_count += 1
                job.last_error = str(exc)
                phase_record.error = str(exc)
                error_digest = _stable_digest({"error_class": type(exc).__name__, "phase_run_id": phase_run.phase_run_id})
                if attempt_start is not None:
                    await self._lifecycle.transition_attempt(
                        TransitionCommand(
                            entity=StateEntity.ATTEMPT,
                            entity_id=attempt.attempt_id,
                            current=AttemptState.RUNNING,
                            requested=AttemptState.FAILED,
                            reason=TransitionReason.FAILURE,
                            expected_version=attempt_start.resulting_version,
                            correlation_id=str(uuid.uuid4()),
                            evidence_refs=(phase_run.phase_run_id,),
                            fencing_token=attempt.fencing_token,
                            expected_fencing_epoch=attempt_start.fencing_epoch,
                        ),
                        outcome_class="execution_failed",
                        error_class=type(exc).__name__,
                        error_digest=error_digest,
                    )
                await self._lifecycle.transition_phase(
                    TransitionCommand(
                        entity=StateEntity.PHASE,
                        entity_id=phase_run.phase_run_id,
                        current=PhaseState.RUNNING,
                        requested=PhaseState.FAILED,
                        reason=TransitionReason.FAILURE,
                        expected_version=phase_start.resulting_version,
                        correlation_id=str(uuid.uuid4()),
                        evidence_refs=(attempt.attempt_id,),
                        error_class=type(exc).__name__,
                    ),
                    phase=phase_record,
                )
                await self._job_store.update_phase_record(phase_record)

                # Error handling: continue or abort
                abort = (
                    definition.failure_policy is FailurePolicy.ABORT
                    if definition is not None
                    else job.metadata.get("abort_on_error", True)
                )
                if abort:
                    await self._lifecycle.transition_job(
                        TransitionCommand(
                            entity=StateEntity.JOB,
                            entity_id=job.job_id,
                            current="running",
                            requested="failed",
                            reason=TransitionReason.FAILURE,
                            expected_version=job.state_version,
                            correlation_id=str(uuid.uuid4()),
                            evidence_refs=(phase_run.phase_run_id,),
                        ),
                        job=job,
                    )
                    await self._job_store.update_job(job)
                    await self._emit_job_event(job, "pipeline.errored", {"error": str(exc)})
                    break

        if job.lifecycle_state == "running":
            await self._lifecycle.transition_job(
                TransitionCommand(
                    entity=StateEntity.JOB,
                    entity_id=job.job_id,
                    current="running",
                    requested="succeeded",
                    reason=TransitionReason.SUCCESS,
                    expected_version=job.state_version,
                    correlation_id=str(uuid.uuid4()),
                    evidence_refs=(job.job_id,),
                ),
                job=job,
            )
            job.completed_at = datetime.now(UTC)

        await self._refresh_job_progress(job)
        await self._job_store.update_job(job)
        await self._emit_job_event(job, f"pipeline.{getattr(job.status, 'value', job.status)}")

    async def pause_pipeline(self, job_id: str) -> bool:
        """Submit a durable pause request for the active owner to apply."""
        async with self._lock:
            job = self._jobs.get(job_id) or await self._job_store.get_job(job_id)
            if job is None:
                return False
            request = await self._control_service_for_job(job).submit(
                action="pause",
                actor="orchestrator.api",
                reason="operator requested pause at the next declared safe point",
            )
            return request.state in {"pending", "applied"}

    async def resume_pipeline(self, job_id: str) -> bool:
        """Submit and apply a durable resume request from a paused job."""
        async with self._lock:
            job = self._jobs.get(job_id) or await self._job_store.get_job(job_id)
            if job is None:
                return False
            config = self._resume_config(job)
            if config is None:
                return False
            if self._plugin_execution_binding(job) != self._current_plugin_execution_binding():
                await self._emit_job_event(
                    job,
                    "pipeline.resume_rejected",
                    {"reason": "plugin_policy_drift"},
                )
                return False
            try:
                current_phase = PipelinePhase(job.phase)
                start_index = list(config.phases).index(current_phase)
            except (ValueError, TypeError):
                return False
            checkpoint_evaluation = await self._resume_checkpoint_evaluation(
                job,
                config,
                current_phase,
            )
            if (
                checkpoint_evaluation is None
                or checkpoint_evaluation.checkpoint is None
                or checkpoint_evaluation.decision.decision == "reject"
            ):
                await self._emit_job_event(
                    job,
                    "pipeline.resume_rejected",
                    {
                        "checkpoint_id": (
                            checkpoint_evaluation.decision.checkpoint_id
                            if checkpoint_evaluation is not None
                            else None
                        ),
                        "reason": (
                            checkpoint_evaluation.decision.reason
                            if checkpoint_evaluation is not None
                            else "no durable checkpoint is available"
                        ),
                    },
                )
                return False
            service = self._control_service_for_job(job)
            request = await service.submit(
                action="resume",
                actor="orchestrator.api",
                reason="operator requested resume from the durable paused boundary",
            )
            if request.state == "pending":
                request = await service.apply_at_safe_point(request.request_id)
            if request is None or request.state != "applied":
                return False
            job.resumed_at = datetime.now(UTC)
            await self._job_store.update_job(job)
            await self._emit_job_event(job, "pipeline.resumed")
            phases_from_current = list(config.phases)[start_index:]
            asyncio.create_task(
                self._run_pipeline(
                    job,
                    phases_from_current,
                    definition=config.definition,
                    phase_configs=config.phase_configs,
                    pipeline_metadata=dict(config.metadata),
                    resume_checkpoint=checkpoint_evaluation.checkpoint,
                )
            )
            return True

    async def cancel_pipeline(self, job_id: str) -> bool:
        """Submit a durable cancellation request for the active owner."""
        async with self._lock:
            job = self._jobs.get(job_id) or await self._job_store.get_job(job_id)
            if job is None:
                return False
            request = await self._control_service_for_job(job).submit(
                action="cancel",
                actor="orchestrator.api",
                reason="operator requested cancellation at the next declared safe point",
            )
            return request.state in {"pending", "applied"}

    def _control_service_for_job(self, job: JobRecord) -> ControlRequestService:
        """Bind a control service to the durable job identity."""

        return ControlRequestService(
            self._job_store.state_store,
            job_id=job.job_id,
            job_record=job,
            lifecycle=self._lifecycle,
            policy=ControlPointPolicy(),
        )

    async def _resume_checkpoint_evaluation(
        self,
        job: JobRecord,
        config: PipelineConfig,
        phase: PipelinePhase,
    ) -> CheckpointEvaluation | None:
        """Validate the latest paused-phase checkpoint before reopening work."""

        phase_runs = [
            item
            for item in await self._job_store.state_store.phase_runs.list(job.job_id)
            if item.phase == phase.value and item.state == PhaseState.RETRY_WAIT.value
        ]
        if not phase_runs:
            return None
        phase_run = phase_runs[-1]
        attempts = await self._job_store.state_store.attempts.list(phase_run.phase_run_id)
        if not attempts:
            return None
        attempt = attempts[-1]
        handler = self._phase_handlers.get(phase)
        policy = getattr(handler, "checkpoint_policy", None)
        if not isinstance(policy, PhaseCheckpointPolicy):
            policy = PhaseCheckpointPolicy()
        if config.definition is not None:
            definition_payload = config.definition.to_dict()
            plugin_binding = self._plugin_execution_binding(job)
            if plugin_binding:
                definition_payload["plugin_execution_binding"] = plugin_binding
            config_digest = _stable_digest(definition_payload)
            policy_payload = config.definition.phase_policy(phase).to_dict()
            policy_payload.update(self._plugin_execution_binding(job))
            policy_digest = _stable_digest(policy_payload)
        else:
            # Legacy configurations have no independently versioned definition;
            # retain the persisted phase-run identities rather than inventing a
            # new digest from compatibility metadata.
            config_digest = phase_run.config_digest
            policy_digest = phase_run.policy_digest
        context = CheckpointValidationContext.from_records(
            phase_run,
            attempt,
            policy=policy,
            config_digest=config_digest,
            policy_digest=policy_digest,
        )
        service = CheckpointService(
            self._job_store.state_store,
            validation_context=context,
            policy=policy,
        )
        return await service.latest_compatible(job.job_id, phase=phase.value, validation_context=context)

    def _resume_config(self, job: JobRecord) -> PipelineConfig | None:
        """Recover the persisted pipeline shape before accepting a resume."""

        config = self._pipeline_configs.get(job.job_id)
        if config is not None:
            return config
        definition_payload = job.metadata.get("pipeline_definition_v1")
        if isinstance(definition_payload, dict):
            try:
                config = PipelineConfig.from_definition(PipelineDefinitionV1.from_dict(definition_payload))
            except (TypeError, ValueError):
                return None
        else:
            phase_payload = job.metadata.get("pipeline_phases")
            if not isinstance(phase_payload, list) or not phase_payload:
                return None
            try:
                phases = [PipelinePhase(value) for value in phase_payload]
            except (TypeError, ValueError):
                return None
            config = PipelineConfig(
                pipeline_id=job.job_id,
                name=str(job.metadata.get("pipeline_name", "default")),
                phases=phases,
                source_path=job.source_path,
                metadata=dict(job.metadata),
            )
        self._pipeline_configs[job.job_id] = config
        return config

    async def _record_applied_control(self, job: JobRecord, action: str) -> None:
        """Project an applied control into compatibility timestamps/events."""

        if action == "pause":
            job.paused_at = job.paused_at or datetime.now(UTC)
            await self._emit_job_event(job, "pipeline.paused")
        elif action == "cancel":
            job.cancelled_at = job.cancelled_at or datetime.now(UTC)
            await self._emit_job_event(job, "pipeline.cancelled")

    async def get_job(self, job_id: str) -> JobRecord | None:
        """Get job by ID."""
        return self._jobs.get(job_id) or await self._job_store.get_job(job_id)

    async def list_jobs(self) -> list[JobRecord]:
        """List all tracked jobs."""
        return await self._job_store.list_jobs()

    @property
    def registry_snapshot(self) -> RegistrySnapshot | None:
        """Return the immutable plugin registry snapshot used for new jobs."""

        return self._registry_snapshot

    async def register_phase_handler(self, phase: PipelinePhase, handler: PhaseHandler) -> None:
        """Register a handler for a pipeline phase."""
        self._phase_handlers[phase] = handler

    async def _emit_job_event(
        self,
        job: JobRecord,
        event_type: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        """Emit a job lifecycle event."""
        payload = {
            "event_type": event_type,
            "category": "atlas",
            "job_id": job.job_id,
            "pipeline_id": job.job_id,
            "phase": job.phase,
            "status": getattr(job.status, "value", job.status),
            "progress_percent": job.progress_percent,
            "source_path": job.source_path,
        }
        if extra:
            payload.update(extra)

        envelope = EventEnvelope(
            routing_key=f"atlas.pipeline.{event_type}",
            queue="atlas.pipeline",
            payload=payload,
        )
        # Persist the compatibility projection before attempting transport.
        # The durable event/outbox write is authoritative; the bus is an
        # adapter and must not make an already-valid lifecycle transition fail.
        try:
            await self._job_store.store_event(
                job.job_id, envelope.routing_key, envelope.payload, envelope.queue
            )
        except Exception:
            logger.debug("Failed to persist event %s", envelope.routing_key, exc_info=True)
        try:
            await self._event_bus.publish(envelope)
        except Exception:
            logger.debug("Failed to publish event %s", envelope.routing_key, exc_info=True)

    async def _next_phase_ordinal(self, job_id: str) -> int:
        return len(await self._job_store.list_phase_runs(job_id))

    async def _refresh_job_progress(self, job: JobRecord) -> None:
        """Reconcile the durable projection with terminal phase states.

        A handler may complete without submitting a final progress update.
        The lifecycle transition is still authoritative for terminal phase
        semantics, so refresh the projection at the pipeline boundary before
        publishing the terminal job event.
        """

        async with self._job_store.state_store.transaction() as transaction:
            await self._job_store.state_store.progress.project_job(
                job.job_id,
                transaction=transaction,
            )
        projection = await self._job_store.state_store.progress.job_projection(job.job_id)
        if projection is None:
            return
        job.progress_percent = float(projection["progress_percent"])
        job.progress_sequence = int(projection["progress_sequence"])
        job.progress_generation = int(projection["progress_generation"])
        job.progress_updated_at = (
            datetime.fromisoformat(projection["progress_updated_at"])
            if projection.get("progress_updated_at")
            else None
        )
        if projection.get("updated_at"):
            job.updated_at = datetime.fromisoformat(projection["updated_at"])

    @staticmethod
    def _handler_identity(phase: PipelinePhase) -> str:
        return f"atlas.phase.{phase.value}"

    @staticmethod
    def _plugin_execution_binding(job: JobRecord) -> dict[str, str]:
        """Return the policy/registry identity that binds queued phase work."""

        binding: dict[str, str] = {}
        for key in ("plugin_registry_digest", "plugin_policy_version", "plugin_policy_digest"):
            value = job.metadata.get(key)
            if isinstance(value, str) and value:
                binding[key] = value
        return binding

    def _current_plugin_execution_binding(self) -> dict[str, str]:
        """Return the registry/policy identity currently admitted by runtime."""

        if self._registry_snapshot is None:
            return {}
        binding: dict[str, str] = {
            "plugin_registry_digest": self._registry_snapshot.registry_digest,
        }
        if self._registry_snapshot.policy_version is not None:
            binding["plugin_policy_version"] = self._registry_snapshot.policy_version
        if self._registry_snapshot.policy_digest is not None:
            binding["plugin_policy_digest"] = self._registry_snapshot.policy_digest
        return binding

    def _validate_plugin_policy_version(self, config: PipelineConfig) -> None:
        """Reject a phase definition authored for a different trust policy."""

        if self._registry_snapshot is None or self._registry_snapshot.policy_version is None:
            return
        configured = getattr(
            config.phase_config(PipelinePhase.DEEP_UNDERSTANDING),
            "plugin_policy_version",
            None,
        )
        if configured is not None and configured != self._registry_snapshot.policy_version:
            raise ValueError(
                "deep_understanding.plugin_policy_version does not match the admitted plugin trust policy"
            )

    def _phase_run_record(
        self,
        job: JobRecord,
        *,
        config: PipelineConfig,
        phase: PipelinePhase,
        ordinal: int,
        state: PhaseState,
        policy: dict[str, Any],
        phase_run_id: str | None = None,
        created_at: datetime | None = None,
        started_at: datetime | None = None,
        ended_at: datetime | None = None,
        error_class: str | None = None,
        result_digest: str | None = None,
        predecessor_phase_run_id: str | None = None,
        predecessor_job_id: str | None = None,
        checkpoint_ref: str | None = None,
    ) -> PhaseRunRecord:
        policy_payload = dict(policy)
        policy_payload.update(self._plugin_execution_binding(job))
        if config.definition is not None:
            definition_payload = config.definition.to_dict()
            plugin_binding = self._plugin_execution_binding(job)
            if plugin_binding:
                definition_payload["plugin_execution_binding"] = plugin_binding
        else:
            plugin_binding = self._plugin_execution_binding(job)
            definition_payload = {
                "pipeline_id": config.pipeline_id,
                "name": config.name,
                "phases": [item.value for item in config.phases],
                "metadata": config.metadata,
                "phase_configs": (config.phase_configs or PhaseConfigSet.default()).to_dict(),
            }
            if plugin_binding:
                definition_payload["plugin_execution_binding"] = plugin_binding
        semantics = OperationSemanticsRegistry.builtins().require(f"phase:{phase.value}")
        return PhaseRunRecord(
            phase_run_id=phase_run_id or str(uuid.uuid4()),
            job_id=job.job_id,
            phase=phase.value,
            ordinal=ordinal,
            state=state,
            input_digest=_stable_digest({"root_id": job.root_id, "source_path": job.source_path}),
            config_digest=_stable_digest(definition_payload),
            policy_digest=_stable_digest(policy_payload),
            created_at=created_at or datetime.now(UTC),
            started_at=started_at or (datetime.now(UTC) if state is PhaseState.RUNNING else None),
            ended_at=ended_at,
            error_class=error_class,
            checkpoint_ref=checkpoint_ref,
            result_digest=result_digest,
            predecessor_phase_run_id=predecessor_phase_run_id,
            predecessor_job_id=predecessor_job_id,
            operation_semantics_id=semantics.semantics_id,
            operation_semantics_version=semantics.semantics_version,
            operation_semantics_digest=semantics.semantics_digest,
        )

    def set_progress(
        self, job: JobRecord, phase_record: PhaseRecord, percent: float
    ) -> None:
        """Update progress for a phase and propagate to the job record.

        Call from within phase handlers via Phase.update_progress().
        """
        phase_record.progress_percent = percent
        phase_record.updated_at = datetime.now(UTC)
        job.progress_percent = percent
        job.updated_at = datetime.now(UTC)
