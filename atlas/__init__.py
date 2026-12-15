"""ATLAS — Adaptive Task Lifecycle Engine."""

from atlas.core.orchestrator import (
    PipelineConfig,
    PipelineOrchestrator,
    PipelinePhase,
    PipelineStatus,
)
from atlas.core.runtime import AtlasRuntime
from atlas.service.commands import CommandService
from atlas.service.shutdown import ShutdownCoordinator, ShutdownReport
from atlas.status.models import JobStatusPage, JobStatusV1, StatusAvailability, StatusSection
from atlas.status.projection import StatusProjection
from atlas.status.service import StatusService
from atlas.telemetry import ErrorCatalog, LogEnvelope, MetricsAdapter, Redactor, StructuredLogger, TelemetryContext, TraceAdapter

__all__ = [
    "PipelineConfig",
    "PipelineOrchestrator",
    "PipelinePhase",
    "PipelineStatus",
    "AtlasRuntime",
    "CommandService",
    "ShutdownCoordinator",
    "ShutdownReport",
    "StatusService",
    "StatusProjection",
    "JobStatusPage",
    "JobStatusV1",
    "StatusAvailability",
    "StatusSection",
    "ErrorCatalog",
    "LogEnvelope",
    "MetricsAdapter",
    "Redactor",
    "StructuredLogger",
    "TelemetryContext",
    "TraceAdapter",
]

__version__ = "0.1.0"
