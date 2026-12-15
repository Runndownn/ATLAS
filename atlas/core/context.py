"""Least-authority execution context exposed to ATLAS phases and plugins."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Protocol, TYPE_CHECKING
from collections.abc import Mapping

from atlas.models.checkpoints import Checkpoint, PhaseCheckpointPolicy, SafePointClass
from atlas.models.contracts import bounded_text, document_digest, finite_number
from atlas.models.controls import ControlRequest
from atlas.models.progress import ProgressSnapshot, ProgressUpdate
from atlas.resources import BudgetDecision

if TYPE_CHECKING:
    from atlas.core.job_store import JobRecord, PhaseRecord
    from atlas.core.orchestrator import PipelineConfig, PipelinePhase


class CancellationToken(Protocol):
    """Minimal cancellation observation surface; no lifecycle mutation."""

    @property
    def is_cancelled(self) -> bool:
        """Whether the caller has requested cooperative cancellation."""


class ProgressService(Protocol):
    """Persist current progress and optionally create a sampled history ref.

    The implementation owns transaction and sequence allocation.  A phase
    may request cancellation before the write, but it cannot choose a
    durable sequence or mutate lifecycle state through this contract.
    """

    async def report(
        self,
        update: ProgressUpdate,
        *,
        cancellation: CancellationToken | None = None,
    ) -> ProgressSnapshot:
        """Record one current-progress update."""


class ControlService(Protocol):
    """Observe and apply controls through a core-owned safe-point boundary."""

    async def poll(
        self,
        *,
        cancellation: CancellationToken | None = None,
    ) -> tuple[ControlRequest, ...]:
        """Return controls visible to this phase at a safe point."""

    async def control_point(
        self,
        *,
        cancellation: CancellationToken | None = None,
    ) -> ControlRequest | None:
        """Apply pending controls atomically at this declared safe point."""


class CheckpointService(Protocol):
    """Persist a validated reference-based checkpoint."""

    async def create(
        self,
        checkpoint: Checkpoint,
        *,
        cancellation: CancellationToken | None = None,
    ) -> Checkpoint:
        """Persist and return the accepted checkpoint."""


class ResultService(Protocol):
    """Write a bounded output reference without owning lifecycle state."""

    async def write(
        self,
        *,
        output_ref: str,
        output_digest: str,
        cancellation: CancellationToken | None = None,
    ) -> None:
        """Record one already-materialized output reference."""


class TelemetryService(Protocol):
    """Emit bounded diagnostics that are never lifecycle authority."""

    async def emit(
        self,
        name: str,
        fields: Mapping[str, str | int | float | bool],
        *,
        cancellation: CancellationToken | None = None,
    ) -> None:
        """Emit one structured, non-authoritative diagnostic."""


class BudgetService(Protocol):
    """Scoped resource reservation/accounting handle exposed to one phase."""

    async def reserve(
        self,
        requested: Mapping[str, float],
        *,
        idempotency_key: str,
        ttl_seconds: int = 300,
    ) -> BudgetDecision:
        """Reserve requested resources through the core budget authority."""

    async def commit(self, reservation_id: str, used: Mapping[str, float]) -> BudgetDecision:
        """Commit measured usage and release the reservation counters."""

    async def release(self, reservation_id: str) -> BudgetDecision:
        """Release an active reservation without claiming usage."""


class ExecutionKind(str, Enum):
    """Whether a context is intended for built-in code or a plugin."""

    BUILTIN = "builtin"
    PLUGIN = "plugin"


@dataclass(frozen=True)
class PhaseControlPolicy:
    """Per-phase control responsiveness and safe-point requirements."""

    safe_point_class: SafePointClass | str = SafePointClass.BATCH
    max_control_latency_seconds: float = 30.0
    pauseable: bool = True
    cancellable: bool = True
    checkpoint_interval_seconds: float | None = None
    schema_version: str = "1.0"

    def __post_init__(self) -> None:
        safe_point = getattr(self.safe_point_class, "value", self.safe_point_class)
        if safe_point not in {item.value for item in SafePointClass}:
            raise ValueError("unsupported phase safe-point class")
        object.__setattr__(self, "safe_point_class", safe_point)
        object.__setattr__(
            self,
            "max_control_latency_seconds",
            finite_number(self.max_control_latency_seconds, field_name="max_control_latency_seconds", minimum=0.0),
        )
        if not isinstance(self.pauseable, bool) or not isinstance(self.cancellable, bool):
            raise ValueError("pauseable and cancellable must be booleans")
        if self.checkpoint_interval_seconds is not None:
            object.__setattr__(
                self,
                "checkpoint_interval_seconds",
                finite_number(self.checkpoint_interval_seconds, field_name="checkpoint_interval_seconds", minimum=0.0),
            )
        if self.schema_version != "1.0":
            raise ValueError(f"unsupported phase control policy version {self.schema_version!r}")

    def to_dict(self) -> dict[str, Any]:
        document = {
            "safe_point_class": self.safe_point_class,
            "max_control_latency_seconds": self.max_control_latency_seconds,
            "pauseable": self.pauseable,
            "cancellable": self.cancellable,
            "checkpoint_interval_seconds": self.checkpoint_interval_seconds,
            "schema_version": self.schema_version,
        }
        document["policy_digest"] = document_digest(document)
        return document


@dataclass(frozen=True)
class PhaseServices:
    """The only side-effect services a ``PhaseContext`` may expose."""

    progress: ProgressService
    controls: ControlService
    checkpoints: CheckpointService
    results: ResultService
    telemetry: TelemetryService
    budget: BudgetService | None = None

    def __post_init__(self) -> None:
        if self.budget is None:
            object.__setattr__(self, "budget", _UNAVAILABLE)

    @classmethod
    def with_progress(
        cls,
        progress: ProgressService,
        *,
        budget: BudgetService | None = None,
        telemetry: TelemetryService | None = None,
    ) -> "PhaseServices":
        """Build runtime services while leaving unimplemented owners fail-closed."""

        return cls(
            progress=progress,
            controls=_UNAVAILABLE,
            checkpoints=_UNAVAILABLE,
            results=_UNAVAILABLE,
            telemetry=telemetry or _UNAVAILABLE,
            budget=budget,
        )

    @classmethod
    def with_progress_and_controls(
        cls,
        progress: ProgressService,
        controls: ControlService,
        *,
        budget: BudgetService | None = None,
        telemetry: TelemetryService | None = None,
    ) -> "PhaseServices":
        """Build the runtime bundle for a phase with durable controls wired."""

        return cls(
            progress=progress,
            controls=controls,
            checkpoints=_UNAVAILABLE,
            results=_UNAVAILABLE,
            telemetry=telemetry or _UNAVAILABLE,
            budget=budget,
        )

    @classmethod
    def with_progress_controls_and_checkpoints(
        cls,
        progress: ProgressService,
        controls: ControlService,
        checkpoints: CheckpointService,
        *,
        budget: BudgetService | None = None,
        telemetry: TelemetryService | None = None,
    ) -> "PhaseServices":
        """Build the full runtime bundle for durable progress, controls, and checkpoints."""

        return cls(
            progress=progress,
            controls=controls,
            checkpoints=checkpoints,
            results=_UNAVAILABLE,
            telemetry=telemetry or _UNAVAILABLE,
            budget=budget,
        )

    @classmethod
    def unavailable(cls) -> "PhaseServices":
        """Build an intentionally unwired service bundle for compatibility callers."""

        return cls(
            progress=_UNAVAILABLE,
            controls=_UNAVAILABLE,
            checkpoints=_UNAVAILABLE,
            results=_UNAVAILABLE,
            telemetry=_UNAVAILABLE,
        )


class _UnavailableServices:
    """Fail closed when a context is constructed before runtime wiring."""

    async def report(self, update: ProgressUpdate, *, cancellation: CancellationToken | None = None) -> ProgressSnapshot:
        raise RuntimeError("phase progress service is not wired")

    async def poll(self, *, cancellation: CancellationToken | None = None) -> tuple[ControlRequest, ...]:
        raise RuntimeError("phase control service is not wired")

    async def control_point(self, *, cancellation: CancellationToken | None = None) -> ControlRequest | None:
        raise RuntimeError("phase control service is not wired")

    async def create(self, checkpoint: Checkpoint, *, cancellation: CancellationToken | None = None) -> Checkpoint:
        raise RuntimeError("phase checkpoint service is not wired")

    async def write(self, *, output_ref: str, output_digest: str, cancellation: CancellationToken | None = None) -> None:
        raise RuntimeError("phase result service is not wired")

    async def emit(
        self,
        name: str,
        fields: Mapping[str, str | int | float | bool],
        *,
        cancellation: CancellationToken | None = None,
    ) -> None:
        raise RuntimeError("phase telemetry service is not wired")

    async def reserve(
        self,
        requested: Mapping[str, float],
        *,
        idempotency_key: str,
        ttl_seconds: int = 300,
    ) -> BudgetDecision:
        raise RuntimeError("phase resource budget service is not wired")

    async def commit(self, reservation_id: str, used: Mapping[str, float]) -> BudgetDecision:
        raise RuntimeError("phase resource budget service is not wired")

    async def release(self, reservation_id: str) -> BudgetDecision:
        raise RuntimeError("phase resource budget service is not wired")


_UNAVAILABLE = _UnavailableServices()


@dataclass(frozen=True)
class PhaseContext:
    """Least-authority context for one phase execution.

    The context contains immutable execution identity and typed service
    interfaces only.  It intentionally does not expose ``StateStore``,
    ``JobStore``, raw filesystem access, lifecycle transition methods, or the
    mutable legacy job/phase records.
    """

    job_id: str
    phase_run_id: str
    attempt_id: str | None
    phase: str
    phase_config: Any
    services: PhaseServices
    control_policy: PhaseControlPolicy = PhaseControlPolicy()
    checkpoint_policy: PhaseCheckpointPolicy = PhaseCheckpointPolicy()
    resume_checkpoint: Checkpoint | None = None
    execution_kind: ExecutionKind | str = ExecutionKind.BUILTIN
    config_digest: str | None = None
    policy_digest: str | None = None

    def __post_init__(self) -> None:
        for field_name in ("job_id", "phase_run_id", "phase"):
            object.__setattr__(self, field_name, bounded_text(getattr(self, field_name), field_name=field_name))
        if self.attempt_id is not None:
            object.__setattr__(self, "attempt_id", bounded_text(self.attempt_id, field_name="attempt_id"))
        if not isinstance(self.services, PhaseServices):
            raise TypeError("services must be a PhaseServices instance")
        if not isinstance(self.control_policy, PhaseControlPolicy):
            raise TypeError("control_policy must be a PhaseControlPolicy instance")
        if not isinstance(self.checkpoint_policy, PhaseCheckpointPolicy):
            raise TypeError("checkpoint_policy must be a PhaseCheckpointPolicy instance")
        execution_kind = getattr(self.execution_kind, "value", self.execution_kind)
        if execution_kind not in {item.value for item in ExecutionKind}:
            raise ValueError("unsupported execution kind")
        object.__setattr__(self, "execution_kind", execution_kind)
        for field_name in ("config_digest", "policy_digest"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, bounded_text(value, field_name=field_name, maximum=128))

    @classmethod
    def for_phase(
        cls,
        job: "JobRecord",
        config: "PipelineConfig",
        phase_record: "PhaseRecord",
        phase: "PipelinePhase",
        *,
        phase_run_id: str | None = None,
        attempt_id: str | None = None,
        services: PhaseServices | None = None,
        control_policy: PhaseControlPolicy | None = None,
        checkpoint_policy: PhaseCheckpointPolicy | None = None,
        resume_checkpoint: Checkpoint | None = None,
        execution_kind: ExecutionKind | str = ExecutionKind.BUILTIN,
        config_digest: str | None = None,
        policy_digest: str | None = None,
    ) -> "PhaseContext":
        """Build a context from legacy records without retaining those records."""

        phase_value = getattr(phase, "value", phase)
        typed_config = config.phase_config(phase)
        service_bundle = services or PhaseServices.unavailable()
        return cls(
            job_id=job.job_id,
            phase_run_id=phase_run_id or phase_record.phase_id,
            attempt_id=attempt_id,
            phase=phase_value,
            phase_config=typed_config,
            services=service_bundle,
            control_policy=control_policy or PhaseControlPolicy(),
            checkpoint_policy=checkpoint_policy or PhaseCheckpointPolicy(),
            resume_checkpoint=resume_checkpoint,
            execution_kind=execution_kind,
            config_digest=config_digest,
            policy_digest=policy_digest,
        )

    async def report_progress(
        self,
        update: ProgressUpdate,
        *,
        cancellation: CancellationToken | None = None,
    ) -> ProgressSnapshot:
        """Report current progress through the progress owner."""

        if not isinstance(update, ProgressUpdate):
            raise TypeError("update must be a ProgressUpdate")
        return await self.services.progress.report(update, cancellation=cancellation)

    async def poll_control(
        self,
        *,
        cancellation: CancellationToken | None = None,
    ) -> tuple[ControlRequest, ...]:
        """Read controls at a safe point; acknowledgement remains core-owned."""

        return await self.services.controls.poll(cancellation=cancellation)

    async def control_point(
        self,
        *,
        cancellation: CancellationToken | None = None,
    ) -> ControlRequest | None:
        """Apply pending controls through the core-owned safe-point service."""

        return await self.services.controls.control_point(cancellation=cancellation)

    async def checkpoint(
        self,
        checkpoint: Checkpoint,
        *,
        cancellation: CancellationToken | None = None,
    ) -> Checkpoint:
        """Create a reference-based checkpoint through the checkpoint owner."""

        if not isinstance(checkpoint, Checkpoint):
            raise TypeError("checkpoint must be a Checkpoint")
        return await self.services.checkpoints.create(checkpoint, cancellation=cancellation)

    async def write_result(
        self,
        *,
        output_ref: str,
        output_digest: str,
        cancellation: CancellationToken | None = None,
    ) -> None:
        """Write a bounded result reference without changing lifecycle state."""

        return await self.services.results.write(
            output_ref=output_ref,
            output_digest=output_digest,
            cancellation=cancellation,
        )

    async def emit_telemetry(
        self,
        name: str,
        fields: Mapping[str, str | int | float | bool],
        *,
        cancellation: CancellationToken | None = None,
    ) -> None:
        """Emit bounded observability data through the telemetry owner."""

        await self.services.telemetry.emit(name, fields, cancellation=cancellation)

    @property
    def budget(self) -> BudgetService:
        """Return the scoped budget handle; unwired contexts fail closed."""

        return self.services.budget  # type: ignore[return-value]

    @property
    def has_budget(self) -> bool:
        """Whether the context carries a wired scoped budget handle."""

        return not isinstance(self.services.budget, _UnavailableServices)


__all__ = [
    "CancellationToken",
    "CheckpointService",
    "ControlService",
    "BudgetService",
    "ExecutionKind",
    "PhaseContext",
    "PhaseControlPolicy",
    "PhaseServices",
    "ProgressService",
    "ResultService",
    "TelemetryService",
]
