"""Reconnaissance phase — filesystem discovery + safety assessment.

Maps to the reconnaissance phase.
Discovers files, computes risk flags, and emits discovery events.
"""

from __future__ import annotations

import logging
from uuid import NAMESPACE_URL, uuid4, uuid5

from atlas.artifacts import SourceAccessPolicy, SourceProvider, SourceRoot, normalize_local_locator
from atlas.core.event_bus import EventBus
from atlas.core.job_store import JobRecord, PhaseRecord
from atlas.core.orchestrator import PipelineConfig, PipelinePhase
from atlas.models.checkpoints import PhaseCheckpointPolicy
from atlas.phases.base import Phase
from atlas.safety.archive_safety import ArchiveSafetyService
from atlas.safety.filesystem_discovery import FilesystemDiscovery
from atlas.intake import IntakeGenerationBuilder

logger = logging.getLogger("atlas.phases.reconnaissance")


class ReconnaissancePhase(Phase):
    """Phase A — Reconnaissance.

    Discovers all files under the source path, computes risk flags,
    assesses archives for safety, and records findings.
    """

    name = "reconnaissance"
    retryable = True
    checkpoint_policy = PhaseCheckpointPolicy(operation="reconnaissance-boundary")

    def __init__(
        self,
        discovery: FilesystemDiscovery | None = None,
        archive_safety: ArchiveSafetyService | None = None,
        event_bus: EventBus | None = None,
        intake_builder: IntakeGenerationBuilder | None = None,
    ):
        super().__init__(event_bus=event_bus)
        self._discovery = discovery or FilesystemDiscovery()
        self._archive_safety = archive_safety or ArchiveSafetyService()
        self._intake_builder = intake_builder

    async def execute(
        self,
        job: JobRecord,
        config: PipelineConfig,
        phase_record: PhaseRecord,
    ) -> None:
        """Execute reconnaissance phase."""
        source_path = config.source_path or job.source_path
        if not source_path:
            raise ValueError("No source_path configured for pipeline")

        settings = config.phase_config(PipelinePhase.RECONNAISSANCE)

        if self._intake_builder is not None:
            normalized_locator = normalize_local_locator(str(source_path))
            source_root = SourceRoot(
                source_root_id=str(uuid5(NAMESPACE_URL, f"atlas:source-root:{normalized_locator}")),
                provider_type=SourceProvider.LOCAL_FILESYSTEM,
                normalized_locator=normalized_locator,
                allowed_root_policy=SourceAccessPolicy(
                    follow_symlinks=settings.follow_symlinks,
                    max_depth=settings.max_depth,
                    max_entries=settings.max_files,
                    max_bytes=settings.max_bytes,
                ),
            )
            intake = await self._intake_builder.build(source_root, generation_id=str(uuid4()))

            def record_intake_metadata(generation) -> None:
                job.metadata["intake_generation"] = {
                    "source_root_id": source_root.source_root_id,
                    "job_id": job.job_id,
                    "generation_id": generation.generation_id,
                    "state": generation.state,
                    "manifest_digest": generation.manifest_digest,
                    "observed_entry_count": generation.observed_entry_count,
                    "included_entry_count": generation.included_entry_count,
                    "excluded_entry_count": generation.excluded_entry_count,
                    "error_count": generation.error_count,
                    "total_bytes": generation.total_bytes,
                    "failure_reason": generation.failure_reason,
                }

            if not intake.complete:
                record_intake_metadata(intake.generation)
                if any(phase != PipelinePhase.RECONNAISSANCE for phase in config.phases):
                    raise ValueError(
                        "intake traversal did not complete within its safety boundary: "
                        f"state={intake.generation.state} reason={intake.generation.failure_reason}"
                    )
            else:
                accepted = await self._intake_builder.accept(intake.generation.generation_id)
                record_intake_metadata(accepted)
                if accepted.state != "accepted" and any(
                    phase != PipelinePhase.RECONNAISSANCE for phase in config.phases
                ):
                    raise ValueError(
                        "intake generation was not accepted: "
                        f"state={accepted.state} reason={accepted.failure_reason}"
                    )

        discovery = self._discovery
        if config.definition is not None:
            discovery = FilesystemDiscovery(
                max_depth=settings.max_depth,
                follow_symlinks=settings.follow_symlinks,
            )

        await self.emit_event(job, "discovering", {"path": source_path})

        result = discovery.discover(source_path)
        if config.definition is not None and (
            result.stats.total_files > settings.max_files
            or result.stats.total_bytes > settings.max_bytes
        ):
            raise ValueError(
                "reconnaissance resource budget exceeded: "
                f"files={result.stats.total_files}/{settings.max_files}, "
                f"bytes={result.stats.total_bytes}/{settings.max_bytes}"
            )

        await self.report_progress(
            percent=50.0 if result.errors else 100.0,
            processed=result.stats.total_files,
            total=result.stats.total_files,
            message=f"Discovered {result.stats.total_files} files",
        )

        # Assess archives found during discovery
        archive_count = 0
        archive_reports: list[dict] = []
        for file_info in result.files:
            if file_info.extension in {".zip", ".tar", ".tar.gz", ".tgz"}:
                archive_count += 1
                report = self._archive_safety.assess_archive(file_info.path)
                archive_reports.append({
                    "path": file_info.path,
                    "safe": report.safe,
                    "members": report.member_count,
                    "suspicious": report.suspicious_patterns,
                })

        await self.emit_event(job, "discovery_complete", {
            "total_files": result.stats.total_files,
            "total_bytes": result.stats.total_bytes,
            "archives": archive_count,
            "errors": result.errors[:10],  # Truncate for event
        })

        # Store discovery result in job metadata
        job.metadata["discovery"] = {
            "total_files": result.stats.total_files,
            "total_bytes": result.stats.total_bytes,
            "archive_count": archive_count,
            "risky_files": [f.path for f in result.files if f.risk_flags],
            "errors": result.errors,
        }

        await self.report_progress(percent=100.0, message="Recon complete")


def create_handler(
    discovery: FilesystemDiscovery | None = None,
    archive_safety: ArchiveSafetyService | None = None,
    intake_builder: IntakeGenerationBuilder | None = None,
) -> ReconnaissancePhase:
    """Create a phase handler factory (for orchestrator registration)."""
    return ReconnaissancePhase(
        discovery=discovery,
        archive_safety=archive_safety,
        intake_builder=intake_builder,
    )
