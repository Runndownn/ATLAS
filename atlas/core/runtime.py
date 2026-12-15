"""AtlasRuntime — canonical composition root for ATLAS.

Ensures every phase handler is registered at startup. Eliminates the
fail-open behavior where missing handlers cause phases to be silently
marked COMPLETED.

The composition root ensures the CLI and library use the same registered
built-in phase handlers.
"""

from __future__ import annotations

import logging
import tempfile
from collections.abc import Iterable
from pathlib import Path

from atlas.core.event_bus import EventBus, InMemoryEventBus
from atlas.core.job_store import JobStore
from atlas.core.orchestrator import (
    PipelineOrchestrator,
    PipelinePhase,
    PhaseHandler,
)
from atlas.phases.analysis import AnalysisPhase
from atlas.phases.extraction import ExtractionPhase
from atlas.phases.fingerprinting import FingerprintingPhase
from atlas.phases.reconnaissance import ReconnaissancePhase
from atlas.phases.review import ReviewPhase
from atlas.phases.structural_discovery import StructuralDiscoveryPhase
from atlas.intake import IntakeGenerationBuilder
from atlas.safety.archive_safety import ArchiveSafetyService
from atlas.safety.filesystem_discovery import FilesystemDiscovery
from atlas.artifacts.workspace import WorkspaceManager
from atlas.storage.hash_store import HashStore
from atlas.execution.base import ExecutionBackend
from atlas.execution.inprocess import InProcessBackend
from atlas.plugins.discovery import PluginCandidate, PluginDiscovery
from atlas.plugins.policy import PluginTrustPolicy
from atlas.plugins.registry import PluginRegistry
from atlas.recovery.service import RecoveryService, RecoverySummary
from atlas.service.claims import ClaimService
from atlas.service.commands import CommandService
from atlas.service.config import DaemonConfig, ServiceMode
from atlas.service.ownership import LocalOwnershipGuard, OwnershipMode
from atlas.telemetry import StructuredLogger, TelemetrySink

logger = logging.getLogger("atlas.runtime")


# Public compatibility name for callers that describe runtime composition
# explicitly.  The enum itself lives in the service configuration module so
# daemon and embedded construction use one vocabulary.
RuntimeMode = ServiceMode


class AtlasRuntime:
    """Canonical composition root.

    Creates and wires all shared services and phase handlers in one
    place. This is the single path through which the CLI, tests, and
    any future API layer should construct an orchestrator.

    Usage:
        runtime = AtlasRuntime(db_path=":memory:")
        orchestrator = runtime.orchestrator
        await orchestrator.start_pipeline(config)
    """

    def __init__(
        self,
        db_path: str = ":memory:",
        event_bus: EventBus | None = None,
        *,
        mode: RuntimeMode | str = RuntimeMode.EMBEDDED,
        manage_ownership: bool | None = None,
        ownership_lock_path: str | Path | None = None,
        service_state_dir: str | Path | None = None,
        max_uncompressed_bytes: int | None = None,
        max_members: int | None = None,
        plugin_candidates: Iterable[PluginCandidate] | None = None,
        plugin_discovery: PluginDiscovery | None = None,
        plugin_registry: PluginRegistry | None = None,
        plugin_trust_policy: PluginTrustPolicy | None = None,
        execution_backend: ExecutionBackend | None = None,
        telemetry: StructuredLogger | None = None,
        telemetry_sinks: Iterable[TelemetrySink] = (),
    ):
        self._db_path = db_path
        self._mode = RuntimeMode(mode)
        self._manage_ownership = self._mode is RuntimeMode.EMBEDDED if manage_ownership is None else bool(manage_ownership)
        self._ownership_guard: LocalOwnershipGuard | None = None
        self._ownership_config: DaemonConfig | None = None
        if self._manage_ownership and db_path != ":memory:":
            self._ownership_config = DaemonConfig(
                db_path=db_path,
                state_dir=service_state_dir,
                lock_path=ownership_lock_path,
            )
            self._ownership_guard = LocalOwnershipGuard(
                self._ownership_config.lock_path,
                actor=f"atlas-runtime:{self._mode.value}",
            )
        self._event_bus = event_bus or InMemoryEventBus()
        sink_tuple = tuple(telemetry_sinks)
        if telemetry is not None and sink_tuple:
            raise ValueError("provide telemetry or telemetry_sinks, not both")
        self._telemetry = telemetry or StructuredLogger("atlas.runtime", sink_tuple)
        self._job_store = JobStore(db_path)

        # Shared safety/storage services
        archive_kwargs: dict = {}
        if max_uncompressed_bytes is not None:
            archive_kwargs["max_uncompressed_bytes"] = max_uncompressed_bytes
        if max_members is not None:
            archive_kwargs["max_members"] = max_members

        self._filesystem_discovery = FilesystemDiscovery()
        self._intake_builder = IntakeGenerationBuilder(self._job_store.state_store)
        self._archive_safety = ArchiveSafetyService(**archive_kwargs)
        self._workspace_manager = WorkspaceManager(
            Path(tempfile.gettempdir()) / "atlas-workspaces",
            store=self._job_store.state_store,
        )
        self._path_safety = None  # Lazy: requires root_path; created on demand
        self._hash_store = HashStore(state_store=self._job_store.state_store)

        if plugin_registry is not None and (
            plugin_candidates is not None
            or plugin_discovery is not None
            or plugin_trust_policy is not None
        ):
            raise ValueError("provide plugin_registry or plugin_candidates/plugin_discovery/plugin_trust_policy, not both")
        if plugin_registry is None:
            if plugin_discovery is None:
                plugin_discovery = PluginDiscovery(builtins=tuple(plugin_candidates or ()))
            plugin_trust_policy = plugin_trust_policy or PluginTrustPolicy()
            plugin_registry = PluginRegistry.from_discovery(
                plugin_discovery,
                trust_policy=plugin_trust_policy,
            )
        self._plugin_registry = plugin_registry
        if execution_backend is not None and not isinstance(execution_backend, ExecutionBackend):
            raise TypeError("execution_backend must implement ExecutionBackend")
        self._execution_backend = execution_backend or InProcessBackend(plugin_registry)

        self._phase_handlers: dict[PipelinePhase, PhaseHandler] = {}
        self._build_default_handlers()
        self._recovery_service = RecoveryService(
            self._job_store.state_store,
            checkpoint_policy_resolver=self._checkpoint_policy_for_phase,
        )
        self._claim_service = ClaimService(self._job_store.state_store)
        self._command_service = CommandService(self._job_store.state_store)

        self._orchestrator: PipelineOrchestrator | None = None
        self._connected = False

    @property
    def mode(self) -> RuntimeMode:
        """Return whether this composition is embedded or daemon-bound."""

        return self._mode

    @property
    def db_path(self) -> str:
        return str(self._db_path)

    @property
    def connected(self) -> bool:
        return self._connected

    def prepare_for_daemon(self) -> None:
        """Bind an unconnected runtime to an external daemon owner."""

        if self._connected:
            raise RuntimeError("runtime mode cannot change after connect")
        self._mode = RuntimeMode.DAEMON
        self._manage_ownership = False
        self._ownership_guard = None
        self._ownership_config = None

    def _build_default_handlers(self) -> None:
        """Register all built-in phase handlers."""
        _eb = self._event_bus

        # Phase A — Reconnaissance
        self._phase_handlers[PipelinePhase.RECONNAISSANCE] = ReconnaissancePhase(
            discovery=self._filesystem_discovery,
            archive_safety=self._archive_safety,
            event_bus=_eb,
            intake_builder=self._intake_builder,
        )

        # Phase B — Fingerprinting
        self._phase_handlers[PipelinePhase.FINGERPRINTING] = FingerprintingPhase(
            hash_store=self._hash_store,
            event_bus=_eb,
            intake_store=self._job_store.state_store,
        )

        # Phase C — Structural Discovery (inspects archive structure, does NOT extract)
        self._phase_handlers[PipelinePhase.STRUCTURAL_DISCOVERY] = StructuralDiscoveryPhase(
            archive_safety=self._archive_safety,
            event_bus=_eb,
            intake_store=self._job_store.state_store,
        )

        # Phase D — Controlled Extraction
        self._phase_handlers[PipelinePhase.CONTROLLED_EXTRACTION] = ExtractionPhase(
            archive_safety=self._archive_safety,
            event_bus=_eb,
            intake_store=self._job_store.state_store,
            workspace_manager=self._workspace_manager,
        )

        # Phase E — Deep Understanding
        self._phase_handlers[PipelinePhase.DEEP_UNDERSTANDING] = AnalysisPhase(
            event_bus=_eb,
            intake_store=self._job_store.state_store,
        )

        # Phase F — Review / Promotion
        self._phase_handlers[PipelinePhase.REVIEW_PROMOTION] = ReviewPhase(
            event_bus=_eb,
            intake_store=self._job_store.state_store,
        )

    @property
    def orchestrator(self) -> PipelineOrchestrator:
        """Get the orchestrator with all handlers registered."""
        if self._orchestrator is not None:
            return self._orchestrator

        self._orchestrator = PipelineOrchestrator(
            job_store=self._job_store,
            event_bus=self._event_bus,
            phase_handlers=dict(self._phase_handlers),
            registry_snapshot=self._plugin_registry.snapshot,
            telemetry=self._telemetry,
        )
        return self._orchestrator

    @property
    def job_store(self) -> JobStore:
        return self._job_store

    @property
    def event_bus(self) -> EventBus:
        return self._event_bus

    @property
    def telemetry(self) -> StructuredLogger:
        """Return the runtime-owned structured telemetry adapter."""

        return self._telemetry

    @property
    def hash_store(self) -> HashStore:
        return self._hash_store

    @property
    def filesystem_discovery(self) -> FilesystemDiscovery:
        return self._filesystem_discovery

    @property
    def archive_safety(self) -> ArchiveSafetyService:
        return self._archive_safety

    @property
    def workspace_manager(self) -> WorkspaceManager:
        """Return the shared attempt-owned workspace authority."""

        return self._workspace_manager

    @property
    def phase_handlers(self) -> dict[PipelinePhase, PhaseHandler]:
        """Return a copy of the registered phase handlers."""
        return dict(self._phase_handlers)

    @property
    def plugin_registry(self) -> PluginRegistry:
        """Return the frozen registry composed before job admission."""

        return self._plugin_registry

    @property
    def plugin_trust_policy(self) -> PluginTrustPolicy | None:
        """Return the policy bound to the frozen plugin registry."""

        return self._plugin_registry.trust_policy

    @property
    def execution_backend(self) -> ExecutionBackend:
        """Return the backend composed before pipeline admission."""

        return self._execution_backend

    @property
    def recovery_service(self) -> RecoveryService:
        """Return the startup recovery decision authority."""

        return self._recovery_service

    @property
    def recovery_summary(self) -> RecoverySummary | None:
        """Return the most recent startup recovery summary, if connected."""

        return self._recovery_service.last_summary

    @property
    def claim_service(self) -> ClaimService:
        """Return the durable attempt-claim authority."""

        return self._claim_service

    @property
    def command_service(self) -> CommandService:
        """Return the canonical command admission service."""

        return self._command_service

    def _checkpoint_policy_for_phase(self, phase: str):
        try:
            phase_enum = PipelinePhase(phase)
        except ValueError:
            from atlas.models.checkpoints import PhaseCheckpointPolicy

            return PhaseCheckpointPolicy()
        handler = self._phase_handlers.get(phase_enum)
        policy = getattr(handler, "checkpoint_policy", None)
        if policy is None:
            from atlas.models.checkpoints import PhaseCheckpointPolicy

            return PhaseCheckpointPolicy()
        return policy

    async def connect(self) -> None:
        """Initialize the job store and event bus."""
        if self._connected:
            return
        acquired = False
        try:
            if self._ownership_guard is not None:
                # Embedded mode takes a shared local lease.  A daemon holds
                # the same anchor exclusively, so an embedded composition
                # cannot race a daemon against the same writable store.
                if self._ownership_config is None:
                    raise RuntimeError("runtime ownership configuration is missing")
                self._ownership_config.prepare_state()
                self._ownership_guard.acquire(OwnershipMode.SHARED)
                acquired = True
            await self._job_store.connect()
            # Reconcile any roots left by a previous process before admitting
            # new Phase-D work. Reconciliation is deliberately non-destructive.
            await self._workspace_manager.reconcile()
            # Persist startup recovery dispositions after workspace observation
            # and before any worker/claim path can start normal execution.
            await self._recovery_service.reconcile_startup()
            # InMemoryEventBus doesn't need explicit connect;
            # RabbitMQEventBus would be initialized here.
            self._connected = True
            self._telemetry.emit(
                "runtime.connected",
                "ATLAS runtime connected",
                attributes={"mode": self._mode.value, "db_path": self._db_path},
            )
            logger.info("AtlasRuntime connected (db=%s mode=%s)", self._db_path, self._mode.value)
        except BaseException:
            try:
                await self._job_store.close()
            finally:
                if acquired and self._ownership_guard is not None:
                    self._ownership_guard.release()
            raise

    async def close(self) -> None:
        """Clean up connections."""
        close_error: BaseException | None = None
        try:
            await self._job_store.close()
        except BaseException as exc:
            close_error = exc
        try:
            await self._event_bus.close()
        except BaseException as exc:
            close_error = close_error or exc
        finally:
            self._connected = False
            if self._ownership_guard is not None:
                self._ownership_guard.release()
            self._telemetry.emit(
                "runtime.closed",
                "ATLAS runtime closed",
                attributes={"mode": self._mode.value, "close_error": close_error is not None},
            )
        logger.info("AtlasRuntime closed (mode=%s)", self._mode.value)
        if close_error is not None:
            raise close_error

    async def __aenter__(self) -> "AtlasRuntime":
        await self.connect()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    def get_phase_handler(self, phase: PipelinePhase) -> PhaseHandler | None:
        """Retrieve a registered phase handler."""
        return self._phase_handlers.get(phase)

    def register_phase_handler(
        self, phase: PipelinePhase, handler: PhaseHandler
    ) -> None:
        """Override or add a phase handler."""
        self._phase_handlers[phase] = handler
        if self._orchestrator is not None:
            # Update orchestrator's handlers too
            import asyncio

            async def _update():
                await self._orchestrator.register_phase_handler(phase, handler)

            try:
                asyncio.get_running_loop().create_task(_update())
            except RuntimeError:
                # No running loop; sync update
                self._orchestrator._phase_handlers[phase] = handler


def default_runtime(db_path: str = "atlas_jobs.db", *, mode: RuntimeMode | str = RuntimeMode.EMBEDDED) -> AtlasRuntime:
    """Create a runtime with default services and all handlers wired.

    This is the function the CLI should use instead of manually
    constructing an orchestrator without handlers.
    """
    return AtlasRuntime(db_path=db_path, mode=mode)
