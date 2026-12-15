"""Structural Discovery phase — inspect archive structure without extraction.

Maps to the structural-discovery phase.
Analyzes archive members, nested archives, compression ratios, and
suspicious patterns — but does NOT extract content. That is the job
of Controlled Extraction (Phase D).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from atlas.artifacts import (
    ArtifactEntryType,
    StructuralReusePolicy,
    StructuralReport as DurableStructuralReport,
    binding_digests,
)
from atlas.core.event_bus import EventBus
from atlas.core.job_store import JobRecord, PhaseRecord
from atlas.core.orchestrator import PipelineConfig, PipelinePhase
from atlas.models.checkpoints import PhaseCheckpointPolicy
from atlas.phases.base import Phase
from atlas.phases.legacy_compat import LegacyFilesystemDiscoveryAdapter
from atlas.safety.archive_safety import ArchiveSafetyService, BudgetedArchiveSafetyService
from atlas.intake import accepted_generation_context_for_job, iter_accepted_occurrences
from atlas.persistence.base import StateStore

logger = logging.getLogger("atlas.phases.structural_discovery")


@dataclass
class ArchiveStructuralReport:
    """Structural report for a single archive."""

    path: str
    member_count: int
    suspicious_patterns: list[str]
    nested_archive_count: int
    safe: bool
    error: str | None = None
    report_id: str | None = None
    complete: bool = True
    unknown: bool = False
    partial: bool = False
    decisions: list[dict[str, Any]] = field(default_factory=list)
    budget: dict[str, Any] = field(default_factory=dict)


class StructuralDiscoveryPhase(Phase):
    """Phase C — Structural Discovery.

    Inspects archive structure (member count, compression ratio, nested
    archives, suspicious paths) without extracting content. Produces
    a structural report that feeds into Controlled Extraction (Phase D).
    """

    name = "structural_discovery"
    retryable = True
    checkpoint_policy = PhaseCheckpointPolicy(operation="structural-discovery-boundary")

    _ARCHIVE_SUFFIXES = (".zip", ".tar.gz", ".tgz", ".tar", ".tar.bz2",
                         ".tar.xz", ".tar.lz", ".tar.lzma", ".gz", ".bz2", ".xz")

    def __init__(
        self,
        archive_safety: ArchiveSafetyService | None = None,
        event_bus: EventBus | None = None,
        intake_store: StateStore | None = None,
        structure_store: StateStore | None = None,
        reuse_policy: StructuralReusePolicy | None = None,
    ):
        super().__init__(event_bus=event_bus)
        self._archive_safety = archive_safety or ArchiveSafetyService()
        self._intake_store = intake_store
        self._structure_store = structure_store or intake_store
        self._reuse_policy = reuse_policy or StructuralReusePolicy()

    def _is_archive(self, path: str) -> bool:
        """Check if a path is an archive, handling compound extensions."""
        return Path(path).name.lower().endswith(self._ARCHIVE_SUFFIXES)

    async def execute(
        self,
        job: JobRecord,
        config: PipelineConfig,
        phase_record: PhaseRecord,
    ) -> None:
        """Execute structural discovery phase."""
        discovery = job.metadata.get("discovery", {})
        settings = config.phase_config(PipelinePhase.STRUCTURAL_DISCOVERY)
        config_digest, policy_digest = binding_digests(
            config,
            PipelinePhase.STRUCTURAL_DISCOVERY,
            context=self._context,
            job_independent=True,
        )
        archive_safety = self._archive_safety
        if config.definition is not None:
            archive_safety = ArchiveSafetyService(
                max_members=settings.max_members,
                max_nested_depth=settings.max_nested_depth,
                max_compression_ratio=settings.max_compression_ratio,
                max_uncompressed_bytes=settings.max_declared_bytes,
                max_compressed_bytes=settings.max_compressed_bytes,
                max_actual_bytes=settings.max_actual_bytes,
                max_inspection_seconds=settings.max_inspection_seconds,
                max_cpu_seconds=settings.max_cpu_seconds,
                max_temp_bytes=settings.max_temp_bytes,
                max_inspection_queue=settings.max_inspection_queue,
            )
        budgeted_archive_safety = BudgetedArchiveSafetyService(archive_safety, self.budget) if self.budget is not None else None

        archive_occurrence_ids: dict[str, str] = {}
        archive_occurrences: dict[str, object] = {}
        source_root = None
        generation = None
        intake_metadata = job.metadata.get("intake_generation", {})
        intake_generation_id = intake_metadata.get("generation_id")
        if self._intake_store is not None and (
            intake_generation_id or PipelinePhase.RECONNAISSANCE in config.phases
        ):
            generation, source_root = await accepted_generation_context_for_job(
                self._intake_store,
                job.job_id,
                intake_metadata,
            )
            archive_paths: list[str] = []
            async for occurrence in iter_accepted_occurrences(self._intake_store, intake_generation_id):
                if occurrence.entry_type != ArtifactEntryType.FILE.value:
                    continue
                if self._is_archive(occurrence.relative_path):
                    archive_paths.append(occurrence.relative_path)
                    archive_occurrence_ids[occurrence.relative_path] = occurrence.occurrence_id
                    archive_occurrences[occurrence.relative_path] = occurrence
        else:
            risky_files = discovery.get("risky_files", [])
            archive_paths = [p for p in risky_files if self._is_archive(p)]

            # Compatibility path for callers without accepted intake context.
            source_path = config.source_path or job.source_path
            if source_path and not archive_paths:
                legacy_files = LegacyFilesystemDiscoveryAdapter().files_for(source_path)
                for file_info in legacy_files:
                    if self._is_archive(file_info.path) and not file_info.is_dir:
                        archive_paths.append(file_info.path)

        if not archive_paths:
            await self.emit_event(job, "no_archives_to_inspect")
            await self.report_progress(percent=100.0, message="No archives found")
            return

        total = len(archive_paths)
        processed = 0
        reports: list[dict] = []
        unsafe_count = 0

        fingerprint_occurrences = job.metadata.get("fingerprinting", {}).get("occurrence_ids", {})
        content_by_occurrence = {
            occurrence_id: content_id
            for content_id, occurrence_ids in fingerprint_occurrences.items()
            if isinstance(occurrence_ids, list)
            for occurrence_id in occurrence_ids
        }

        await self.emit_event(job, "structural_discovery_started", {"total_archives": total})

        for archive_path in archive_paths:
            occurrence = archive_occurrences.get(archive_path)
            occurrence_id = archive_occurrence_ids.get(archive_path)
            content_id = content_by_occurrence.get(occurrence_id) if occurrence_id else None
            reuse_result = None
            durable_report = None
            if (
                self._structure_store is not None
                and content_id is not None
                and occurrence is not None
                and source_root is not None
                and generation is not None
                and self._context is not None
                and self._context.attempt_id is not None
            ):
                reuse_result = await self._reuse_policy.resolve_and_record(
                    self._structure_store,
                    parent_content_id=content_id,
                    occurrence_id=occurrence.occurrence_id,
                    generation_id=generation.generation_id,
                    source_root_id=source_root.source_root_id,
                    config_digest=config_digest,
                    policy_digest=policy_digest,
                    job_id=job.job_id,
                    phase_run_id=self._context.phase_run_id,
                    attempt_id=self._context.attempt_id,
                )
                if reuse_result.report is not None:
                    durable_report = reuse_result.report

            if durable_report is None:
                if occurrence is not None and source_root is not None:
                    if budgeted_archive_safety is not None:
                        report = await budgeted_archive_safety.inspect_occurrence(
                            source_root,
                            occurrence,
                            inspect_nested=settings.inspect_nested,
                        )
                    else:
                        report = archive_safety.inspect_occurrence(
                            source_root,
                            occurrence,
                            inspect_nested=settings.inspect_nested,
                        )
                else:
                    if budgeted_archive_safety is not None:
                        report = await budgeted_archive_safety.inspect_archive(
                            archive_path,
                            inspect_nested=settings.inspect_nested,
                        )
                    else:
                        report = archive_safety.inspect_archive(
                            archive_path,
                            inspect_nested=settings.inspect_nested,
                        )
                if self._structure_store is not None and content_id is not None:
                    durable_report = DurableStructuralReport.from_inspection(
                        report,
                        parent_content_id=content_id,
                        inspector_name=self._reuse_policy.inspector_name,
                        inspector_version=self._reuse_policy.inspector_version,
                        operation_version=self._reuse_policy.operation_version,
                        config_digest=config_digest,
                        policy_digest=policy_digest,
                        deterministic=self._reuse_policy.deterministic,
                        capability_version=self._reuse_policy.capability_version,
                    )
                    async with self._structure_store.transaction() as transaction:
                        await self._structure_store.structures.append(durable_report, transaction=transaction)
            else:
                report = None

            evidence_report = durable_report if durable_report is not None else report
            assert evidence_report is not None
            if durable_report is not None:
                reasons = list(durable_report.warnings)
                reasons.extend(
                    item.reason
                    for item in durable_report.decisions
                    if item.decision != "accepted" and item.reason not in reasons
                )
                structural = ArchiveStructuralReport(
                    path=archive_path,
                    member_count=durable_report.member_count,
                    suspicious_patterns=reasons,
                    nested_archive_count=durable_report.nested_archive_count,
                    safe=durable_report.safe,
                    error=durable_report.error,
                    report_id=durable_report.report_id,
                    complete=durable_report.complete,
                    unknown=durable_report.unknown,
                    partial=durable_report.partial,
                    decisions=[item.to_dict() for item in durable_report.decisions],
                    budget=durable_report.budget.to_dict(),
                )
            else:
                reasons = list(report.warnings)
                reasons.extend(
                    item.reason
                    for item in report.decisions
                    if item.decision != "accepted" and item.reason not in reasons
                )
                structural = ArchiveStructuralReport(
                    path=archive_path,
                    member_count=report.budget.members,
                    suspicious_patterns=reasons,
                    nested_archive_count=report.nested_archive_count,
                    safe=report.safe,
                    error=report.error,
                    report_id=report.report_id,
                    complete=report.complete,
                    unknown=report.unknown,
                    partial=report.partial,
                    decisions=[item.to_dict() for item in report.decisions],
                    budget=report.budget.to_dict(),
                )
            unsafe_count += 1 if not structural.safe else 0
            report_id = durable_report.report_id if durable_report is not None else structural.report_id
            report_payload = (
                durable_report.header().to_dict()
                if durable_report is not None
                else report.to_dict()
            )
            reports.append({
                "path": structural.path,
                "job_id": job.job_id,
                "occurrence_id": occurrence_id,
                "generation_id": occurrence.generation_id if occurrence is not None else None,
                "source_root_id": occurrence.source_root_id if occurrence is not None else None,
                "member_count": structural.member_count,
                "suspicious": structural.suspicious_patterns,
                "nested_archives": structural.nested_archive_count,
                "safe": structural.safe,
                "error": structural.error,
                "report_id": report_id,
                "complete": structural.complete,
                "unknown": structural.unknown,
                "partial": structural.partial,
                # Member evidence is retained in atlas_structural_members and
                # is fetched through the bounded repository page API.  Do not
                # copy an unbounded manifest into job metadata.
                "decisions": [] if durable_report is not None else structural.decisions,
                "budget": structural.budget,
                "warnings": list(evidence_report.warnings),
                "schema_version": evidence_report.schema_version,
                "content_id": content_id,
                "config_digest": config_digest,
                "policy_digest": policy_digest,
                "structural_report": report_payload,
                "reused": bool(reuse_result is not None and reuse_result.report is not None),
                "reuse_id": reuse_result.record.reuse_id if reuse_result is not None and reuse_result.record is not None else None,
                "durable": durable_report is not None,
                "member_manifest_digest": (
                    durable_report.member_manifest_digest
                    if durable_report is not None
                    else None
                ),
            })

            processed += 1
            await self.report_progress(
                percent=(processed / total) * 100 if total > 0 else 100,
                processed=processed,
                total=total,
                message=f"Inspected {processed}/{total} archives",
            )

        await self.emit_event(job, "structural_discovery_complete", {
            "total_archives": total,
            "safe_archives": total - unsafe_count,
            "unsafe_archives": unsafe_count,
            "reports": [
                {
                    "report_id": item.get("report_id"),
                    "occurrence_id": item.get("occurrence_id"),
                    "content_id": item.get("content_id"),
                    "safe": item.get("safe"),
                    "complete": item.get("complete"),
                    "unknown": item.get("unknown"),
                    "partial": item.get("partial"),
                    "member_count": item.get("member_count"),
                    "nested_archives": item.get("nested_archives"),
                    "durable": item.get("durable", False),
                    "reused": item.get("reused", False),
                    "reuse_id": item.get("reuse_id"),
                }
                for item in reports
            ],
        })

        job.metadata["structural_discovery"] = {
            "total_archives": total,
            "safe_archives": total - unsafe_count,
            "unsafe_archives": unsafe_count,
            "config_digest": config_digest,
            "policy_digest": policy_digest,
            "reports": reports,
        }

        await self.report_progress(percent=100.0, message="Structural discovery complete")


def create_handler(
    archive_safety: ArchiveSafetyService | None = None,
    intake_store: StateStore | None = None,
    structure_store: StateStore | None = None,
    reuse_policy: StructuralReusePolicy | None = None,
) -> StructuralDiscoveryPhase:
    """Create a phase handler factory."""
    return StructuralDiscoveryPhase(
        archive_safety=archive_safety,
        intake_store=intake_store,
        structure_store=structure_store,
        reuse_policy=reuse_policy,
    )
