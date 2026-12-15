"""Extraction phase — safe archive extraction.

Maps to the controlled-extraction phase.
Safely extracts archive contents after safety assessment passes.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from atlas.artifacts import (
    ArtifactEntryType,
    ContentIdentity,
    DerivationDisposition,
    DerivationIntegrityError,
    DerivationRecord,
    ExtractionCleanupStatus,
    ExtractionIntegrityError,
    ExtractionOutput,
    ExtractionRecord,
    ExtractionStatus,
    MaterializationCode,
    MaterializationError,
    MaterializationPlan,
    MaterializationService,
    ValidatedStructuralBinding,
    binding_digests,
    extraction_output_manifest_digest,
    validate_structural_binding,
)
from atlas.artifacts.workspace import WorkspaceManager
from atlas.core.event_bus import EventBus
from atlas.core.job_store import JobRecord, PhaseRecord
from atlas.core.lifecycle import PhaseBlocked
from atlas.core.orchestrator import PipelineConfig, PipelinePhase
from atlas.models.checkpoints import PhaseCheckpointPolicy
from atlas.models.contracts import document_digest
from atlas.phases.base import Phase
from atlas.safety.archive_safety import (
    ArchiveMaterializer,
    ArchiveSafetyService,
    extract_manifest,
)
from atlas.intake import accepted_generation_context_for_job, iter_accepted_occurrences
from atlas.persistence.base import StateStore

logger = logging.getLogger("atlas.phases.extraction")


class ExtractionPhase(Phase):
    """Phase D — Controlled Extraction.

    Extracts archive contents safely. Only extracts after safety
    assessment passes. Prevents archive bombs and path traversal.
    """

    name = "controlled_extraction"
    retryable = True
    checkpoint_policy = PhaseCheckpointPolicy(operation="controlled-extraction-boundary")

    # Compound archive extensions (checked with endswith, not suffix)
    _ARCHIVE_SUFFIXES = (".zip", ".tar.gz", ".tgz", ".tar", ".tar.bz2",
                         ".tar.xz", ".tar.lz", ".tar.lzma", ".gz", ".bz2", ".xz")

    def __init__(
        self,
        archive_safety: ArchiveSafetyService | None = None,
        event_bus: EventBus | None = None,
        intake_store: StateStore | None = None,
        workspace_manager: WorkspaceManager | None = None,
        materialization_service: MaterializationService | None = None,
    ):
        super().__init__(event_bus=event_bus)
        self._archive_safety = archive_safety or ArchiveSafetyService()
        self._intake_store = intake_store
        self._workspace_manager = workspace_manager
        self._materialization_service = materialization_service or MaterializationService()

    def _is_archive(self, path: str) -> bool:
        """Check if a path is an archive, handling compound extensions."""
        name_lower = Path(path).name.lower()
        return name_lower.endswith(self._ARCHIVE_SUFFIXES)

    async def execute(
        self,
        job: JobRecord,
        config: PipelineConfig,
        phase_record: PhaseRecord,
    ) -> None:
        """Execute extraction phase."""
        discovery = job.metadata.get("discovery", {})
        risky_files = discovery.get("risky_files", [])
        settings = config.phase_config(PipelinePhase.CONTROLLED_EXTRACTION)
        config_digest, policy_digest = binding_digests(
            config,
            PipelinePhase.CONTROLLED_EXTRACTION,
            context=self._context,
        )
        structural_metadata = job.metadata.get("structural_discovery", {})
        structural_config_digest = structural_metadata.get("config_digest")
        structural_policy_digest = structural_metadata.get("policy_digest")
        if config.definition is not None and not (
            isinstance(structural_config_digest, str) and isinstance(structural_policy_digest, str)
        ):
            structural_config_digest, structural_policy_digest = binding_digests(
                config,
                PipelinePhase.STRUCTURAL_DISCOVERY,
                job_independent=True,
            )
        archive_safety = self._archive_safety
        if config.definition is not None:
            archive_safety = ArchiveSafetyService(
                max_uncompressed_bytes=settings.max_uncompressed_bytes,
                max_members=settings.max_members,
            )

        intake_metadata = job.metadata.get("intake_generation", {})
        intake_generation_id = intake_metadata.get("generation_id")
        accepted_occurrences = []
        source_root = None
        if self._intake_store is not None and (
            intake_generation_id or PipelinePhase.RECONNAISSANCE in config.phases
        ):
            _, source_root = await accepted_generation_context_for_job(
                self._intake_store,
                job.job_id,
                intake_metadata,
            )
            async for occurrence in iter_accepted_occurrences(self._intake_store, intake_generation_id):
                if occurrence.entry_type != ArtifactEntryType.FILE.value:
                    continue
                if self._is_archive(occurrence.relative_path):
                    accepted_occurrences.append(occurrence)
            archive_paths: list[str] = []
        else:
            # Compatibility path for callers without accepted intake context.
            archive_paths = [p for p in risky_files if self._is_archive(p)]

        if not accepted_occurrences and not archive_paths:
            await self.emit_event(job, "no_archives_to_extract")
            await self.report_progress(percent=100.0, message="No archives found")
            return

        total = len(accepted_occurrences) + len(archive_paths)
        processed = 0
        extracted_count = 0
        errors: list[str] = []
        materialization_results: list[dict] = []
        derivation_ids: list[str] = []
        pending_extractions: list[tuple[dict[str, object], tuple[ExtractionOutput, ...]]] = []

        structural_reports = {
            item.get("occurrence_id") or item.get("path"): item
            for item in job.metadata.get("structural_discovery", {}).get("reports", [])
            if isinstance(item, dict) and (item.get("occurrence_id") or item.get("path"))
        }

        await self.emit_event(job, "extraction_started", {"total_archives": total})

        validated_bindings: dict[str, ValidatedStructuralBinding] = {}
        preflight_blocked: set[str] = set()
        extraction_created_at_by_occurrence: dict[str, datetime] = {}
        if accepted_occurrences:
            assert source_root is not None
            assert intake_generation_id is not None
            for index, occurrence in enumerate(accepted_occurrences):
                extraction_created_at = datetime.now(UTC)
                extraction_created_at_by_occurrence[occurrence.occurrence_id] = extraction_created_at
                report_entry = structural_reports.get(occurrence.occurrence_id)
                try:
                    binding = await validate_structural_binding(
                        self._intake_store,
                        job_id=job.job_id,
                        occurrence=occurrence,
                        source_root=source_root,
                        report_entry=report_entry,
                        expected_generation_id=intake_generation_id,
                        expected_source_root_id=source_root.source_root_id,
                        structural_config_digest=structural_config_digest,
                        structural_policy_digest=structural_policy_digest,
                        config_digest=config_digest,
                        policy_digest=policy_digest,
                        archive_index=index,
                        max_output_bytes=settings.max_workspace_bytes,
                        max_output_files=settings.max_members,
                        allow_overwrite=settings.allow_overwrite,
                        materialization_service=self._materialization_service,
                    )
                    validated_bindings[occurrence.occurrence_id] = binding
                except MaterializationError as exc:
                    preflight_blocked.add(occurrence.occurrence_id)
                    extraction_id = self._extraction_id(
                        job=job,
                        occurrence=occurrence,
                        archive_label=occurrence.relative_path,
                        archive_index=index,
                    )
                    pending_extractions.append(
                        await self._blocked_extraction_spec(
                            extraction_id=extraction_id,
                            created_at=extraction_created_at,
                            report_entry=report_entry,
                            occurrence=occurrence,
                            workspace=None,
                            error_code=exc.code.value,
                            error=exc.reason,
                        )
                    )
                    materialization_results.append({
                        "schema_version": "1.0",
                        "status": ExtractionStatus.BLOCKED.value,
                        "path": occurrence.relative_path,
                        "occurrence_id": occurrence.occurrence_id,
                        "report_id": report_entry.get("report_id") if isinstance(report_entry, dict) else None,
                        "error_code": exc.code.value,
                        "error": exc.reason,
                        "workspace_created": False,
                    })
                    errors.append(
                        f"Materialization blocked for {occurrence.relative_path}: "
                        f"{exc.code.value} — {exc.reason}"
                    )
                    await self.emit_event(job, "extraction_blocked", {
                        "occurrence_id": occurrence.occurrence_id,
                        "error_code": exc.code.value,
                        "error": exc.reason,
                        "workspace_created": False,
                    })
                except Exception as exc:
                    # A malformed or unavailable authority is still a stable
                    # pre-workspace block; it must never fall through to a
                    # live-path or best-effort extraction.
                    preflight_blocked.add(occurrence.occurrence_id)
                    extraction_id = self._extraction_id(
                        job=job,
                        occurrence=occurrence,
                        archive_label=occurrence.relative_path,
                        archive_index=index,
                    )
                    stable_error = self._bounded_error(
                        "structural binding validation failed",
                        type(exc).__name__,
                    )
                    pending_extractions.append(
                        await self._blocked_extraction_spec(
                            extraction_id=extraction_id,
                            created_at=extraction_created_at,
                            report_entry=report_entry,
                            occurrence=occurrence,
                            workspace=None,
                            error_code=MaterializationCode.REPORT_MISMATCH.value,
                            error=stable_error,
                        )
                    )
                    materialization_results.append({
                        "schema_version": "1.0",
                        "status": ExtractionStatus.BLOCKED.value,
                        "path": occurrence.relative_path,
                        "occurrence_id": occurrence.occurrence_id,
                        "report_id": report_entry.get("report_id") if isinstance(report_entry, dict) else None,
                        "error_code": MaterializationCode.REPORT_MISMATCH.value,
                        "error": stable_error,
                        "workspace_created": False,
                    })
                    errors.append(f"Materialization blocked for {occurrence.relative_path}: {stable_error}")
                    await self.emit_event(job, "extraction_blocked", {
                        "occurrence_id": occurrence.occurrence_id,
                        "error_code": MaterializationCode.REPORT_MISMATCH.value,
                        "error": stable_error,
                        "workspace_created": False,
                    })

        workspace = None
        if validated_bindings:
            if self._workspace_manager is None or self._context is None or self._context.attempt_id is None:
                raise RuntimeError("accepted extraction requires an attempt-owned workspace and bound attempt")
            if hasattr(self._workspace_manager, "create_for_attempt"):
                workspace = await self._workspace_manager.create_for_attempt(
                    job.job_id,
                    self.name,
                    self._context.attempt_id,
                    phase_run_id=self._context.phase_run_id,
                    source_root=source_root.normalized_locator,
                    quota_bytes=settings.max_workspace_bytes if config.definition is not None else None,
                )
            else:
                # Compatibility adapter for an explicitly supplied path-only
                # manager from pre-durable callers.
                workspace = self._workspace_manager.create(
                    job.job_id,
                    self.name,
                    self._context.attempt_id,
                    source_root=source_root.normalized_locator,
                )
        materializer = ArchiveMaterializer(archive_safety) if archive_paths else None

        for index, archive_input in enumerate((*accepted_occurrences, *archive_paths)):
            occurrence = archive_input if not isinstance(archive_input, str) else None
            archive_label = occurrence.relative_path if occurrence is not None else archive_input
            report_entry = None
            plan = None
            result = None
            extraction_created_at = extraction_created_at_by_occurrence.get(
                occurrence.occurrence_id if occurrence is not None else "",
                datetime.now(UTC),
            )
            extraction_id = (
                self._extraction_id(
                    job=job,
                    occurrence=occurrence,
                    archive_label=archive_label,
                    archive_index=index,
                )
                if occurrence is not None
                else None
            )
            if occurrence is not None and occurrence.occurrence_id not in validated_bindings:
                # This occurrence already has a durable blocked record from
                # the no-workspace preflight pass.  Do not create a second
                # attempt, re-read the source, or enter the write authority.
                processed += 1
                await self.report_progress(
                    percent=(processed / total) * 100 if total > 0 else 100,
                    processed=processed,
                    total=total,
                    message=f"Processed {processed}/{total} archives",
                )
                continue
            try:
                if occurrence is not None:
                    binding = validated_bindings[occurrence.occurrence_id]
                    report_entry = dict(binding.report_entry)
                    report = binding.report
                    plan = binding.plan
                    assert workspace is not None
                    result = self._materialization_service.materialize(
                        plan,
                        workspace,
                        source_root=source_root,
                        occurrence=occurrence,
                        config_digest=config_digest,
                        policy_digest=policy_digest,
                    )
                    result_payload = result.to_dict()
                    result_payload.update({
                        "path": archive_label,
                        "occurrence_id": occurrence.occurrence_id,
                        "archive_index": index,
                        "binding_validation_digest": binding.validation_digest,
                        "preflight": {
                            "content_id": binding.preflight.content_id,
                            "members_seen": binding.preflight.members_seen,
                            "output_files": binding.preflight.output_files,
                            "output_bytes": binding.preflight.output_bytes,
                        },
                    })
                    materialization_results.append(result_payload)
                    extracted = result.files_written
                    extracted_count += extracted
                    if result.status != "complete":
                        errors.append(
                            f"Materialization {result.status} for {archive_label}: "
                            f"{result.error_code or 'unknown'} — {result.error or 'no further detail'}"
                        )
                    result_derivation_ids = await self._persist_derivation_evidence(
                        job=job,
                        occurrence=occurrence,
                        plan=plan,
                        result=result,
                        workspace=workspace,
                    )
                    derivation_ids.extend(result_derivation_ids)
                    result_payload["derivation_ids"] = result_derivation_ids
                    assert extraction_id is not None
                    output_manifest = await self._build_extraction_outputs(
                        extraction_id=extraction_id,
                        result=result,
                        derivation_ids=result_derivation_ids,
                    )
                    pending_extractions.append(
                        self._extraction_spec(
                            extraction_id=extraction_id,
                            created_at=extraction_created_at,
                            report_entry=report_entry,
                            plan=plan,
                            result=result,
                            occurrence=occurrence,
                            workspace=workspace,
                            outputs=output_manifest,
                        )
                    )
                    if hasattr(self._workspace_manager, "account"):
                        workspace = await self._workspace_manager.account(workspace)
                    await self.emit_event(job, "archive_extracted", {
                        "path": archive_label,
                        "occurrence_id": occurrence.occurrence_id,
                        "members": result.members_seen,
                        "extracted": extracted,
                        "materialization_status": result.status,
                        "materialization_plan_digest": result.plan_digest,
                    })
                else:
                    report = archive_safety.assess_archive(archive_input)
                    if not report.safe:
                        errors.append(
                            f"Archive unsafe: {archive_label} — {report.error or report.suspicious_patterns}"
                        )
                        logger.warning("Skipping unsafe archive: %s", archive_label)
                        processed += 1
                        continue
                    members = extract_manifest(archive_input, safe_only=False)
                    extract_dir = Path(archive_input).parent / f"{Path(archive_input).stem}_extracted"
                    if materializer is None:
                        raise RuntimeError("legacy extraction materializer is not initialized")
                    extracted = materializer.extract_archive(
                        archive_input,
                        extract_dir,
                        allow_overwrite=settings.allow_overwrite if config.definition is not None else True,
                        max_workspace_bytes=settings.max_workspace_bytes if config.definition is not None else None,
                    )
                    extracted_count += extracted

                    await self.emit_event(job, "archive_extracted", {
                        "path": archive_label,
                        "occurrence_id": None,
                        "members": len(members),
                        "extracted": extracted,
                    })
            except MaterializationError as exc:
                materialization_results.append({
                    "schema_version": "1.0",
                    "status": "blocked",
                    "path": archive_label,
                    "occurrence_id": occurrence.occurrence_id if occurrence is not None else None,
                    "report_id": report_entry.get("report_id") if occurrence is not None and report_entry else None,
                    "error_code": exc.code.value,
                    "error": exc.reason,
                })
                errors.append(f"Materialization failed for {archive_label}: {exc.code.value} — {exc.reason}")
                logger.warning("Materialization rejected for %s: %s", archive_label, exc)
                if occurrence is not None and extraction_id is not None:
                    pending_extractions.append(
                        await self._blocked_extraction_spec(
                            extraction_id=extraction_id,
                            created_at=extraction_created_at,
                            report_entry=report_entry,
                            occurrence=occurrence,
                            workspace=workspace,
                            error_code=exc.code.value,
                            error=exc.reason,
                        )
                    )
            except DerivationIntegrityError:
                logger.error("Derivation evidence could not be persisted for %s", archive_label, exc_info=True)
                raise
            except Exception as exc:
                errors.append(f"Extraction failed for {archive_label}: {exc}")
                logger.error("Extraction failed: %s", exc, exc_info=True)
                if occurrence is not None and extraction_id is not None:
                    pending_extractions.append(
                        self._failed_extraction_spec(
                            extraction_id=extraction_id,
                            created_at=extraction_created_at,
                            report_entry=report_entry,
                            plan=plan,
                            result=result,
                            occurrence=occurrence,
                            workspace=workspace,
                            error_code="extraction.error",
                            error=str(exc),
                        )
                    )

            processed += 1
            await self.report_progress(
                percent=(processed / total) * 100 if total > 0 else 100,
                processed=processed,
                total=total,
                message=f"Processed {processed}/{total} archives",
            )

        workspace_seal_error: str | None = None
        if workspace is not None and hasattr(self._workspace_manager, "seal"):
            try:
                if workspace.record.status == "ACTIVE":
                    workspace = await self._workspace_manager.seal(workspace)
            except Exception as exc:
                workspace_seal_error = self._bounded_error("workspace sealing failed", str(exc))
                errors.append(workspace_seal_error)
                logger.error("Workspace sealing failed: %s", exc, exc_info=True)

        extraction_record_ids = await self._persist_extraction_records(
            pending_extractions,
            workspace=workspace,
            cleanup_error=workspace_seal_error,
        )

        await self.emit_event(job, "extraction_complete", {
            "total": total,
            "extracted": extracted_count,
            "errors": errors,
            "status": (
                ExtractionStatus.BLOCKED.value
                if accepted_occurrences and not validated_bindings
                else "partial"
                if preflight_blocked
                else ExtractionStatus.COMPLETE.value
            ),
            "blocked_occurrences": sorted(preflight_blocked),
            "workspace_created": workspace is not None,
        })

        job.metadata["extraction"] = {
            "total_archives": total,
            "extracted_count": extracted_count,
            "errors": errors,
            "occurrence_ids": [occurrence.occurrence_id for occurrence in accepted_occurrences],
            "materialization_results": materialization_results,
            "derivation_ids": derivation_ids,
            "extraction_record_ids": extraction_record_ids,
            "config_digest": config_digest,
            "policy_digest": policy_digest,
            "status": (
                ExtractionStatus.BLOCKED.value
                if accepted_occurrences and not validated_bindings
                else "partial"
                if preflight_blocked
                else ExtractionStatus.COMPLETE.value
            ),
            "blocked_occurrence_ids": sorted(preflight_blocked),
            "workspace_created": workspace is not None,
        }

        await self.report_progress(percent=100.0, message="Extraction complete")

        if accepted_occurrences and not validated_bindings:
            await self.emit_event(job, "extraction_blocked", {
                "error_code": "extraction.binding_blocked",
                "error": "all accepted archive occurrences were blocked during exact binding preflight",
                "blocked_occurrences": sorted(preflight_blocked),
                "workspace_created": False,
            })
            raise PhaseBlocked(
                "extraction.binding_blocked",
                "all accepted archive occurrences were blocked during exact binding preflight",
            )

    @staticmethod
    def _bounded_error(prefix: str, detail: str) -> str:
        """Keep durable errors useful without retaining unbounded parser text."""

        return f"{prefix}: {detail}"[:512]

    @staticmethod
    def _extraction_id(*, job: JobRecord, occurrence, archive_label: str, archive_index: int) -> str:
        return document_digest(
            {
                "schema_version": "atlas-extraction/v1",
                "job_id": job.job_id,
                "occurrence_id": occurrence.occurrence_id,
                "archive_label": archive_label,
                "archive_index": archive_index,
            }
        )

    @staticmethod
    def _report_member_count(report_entry: dict[str, object] | None, plan: MaterializationPlan | None) -> int:
        if plan is not None:
            return plan.report.member_count
        if report_entry is not None and isinstance(report_entry.get("member_count"), int):
            return int(report_entry["member_count"])
        return 0

    @staticmethod
    def _budget_start(plan: MaterializationPlan) -> dict[str, int]:
        return {
            "max_output_bytes": plan.max_output_bytes,
            "max_output_files": plan.max_output_files,
            "planned_members": plan.report.member_count,
        }

    @staticmethod
    def _budget_end(result) -> dict[str, int]:
        return {
            "members_seen": result.members_seen,
            "files_written": result.files_written,
            "bytes_written": result.bytes_written,
        }

    @staticmethod
    def _manifest_output_id(extraction_id: str, ordinal: int, derivation_id: str) -> str:
        return document_digest(
            {
                "schema_version": "atlas-extraction-output/v1",
                "extraction_id": extraction_id,
                "ordinal": ordinal,
                "derivation_id": derivation_id,
            }
        )

    async def _build_extraction_outputs(
        self,
        *,
        extraction_id: str,
        result,
        derivation_ids: list[str],
    ) -> tuple[ExtractionOutput, ...]:
        """Bind actual writes and retained failed-member edges into one manifest."""

        if self._intake_store is None:
            raise ExtractionIntegrityError("extraction output persistence requires the bound StateStore")
        if len(derivation_ids) < len(result.outputs):
            raise ExtractionIntegrityError("verified materialization outputs have incomplete derivation evidence")
        outputs: list[ExtractionOutput] = []
        for ordinal, materialized in enumerate(result.outputs):
            derivation_id = derivation_ids[ordinal]
            outputs.append(
                ExtractionOutput(
                    output_id=self._manifest_output_id(extraction_id, ordinal, derivation_id),
                    extraction_id=extraction_id,
                    ordinal=ordinal,
                    output_relative_path=materialized.relative_path,
                    size_bytes=materialized.size_bytes,
                    sha256=materialized.sha256,
                    member_decision_id=materialized.member_decision_id,
                    member_path=materialized.member_path,
                    child_content_id=f"sha256:{materialized.sha256}",
                    derivation_id=derivation_id,
                    status="verified",
                )
            )
        status_by_disposition = {
            "partial": "partial",
            "cancelled": "cancelled",
            "failed": "failed",
            "rejected": "blocked",
            "cleanup_pending": "failed",
        }
        for ordinal, derivation_id in enumerate(derivation_ids[len(result.outputs):], start=len(outputs)):
            derivation = await self._intake_store.derivations.get(derivation_id)
            if derivation is None or derivation.disposition == "verified":
                raise ExtractionIntegrityError("non-verified extraction outcome lacks retained failure derivation")
            output_status = status_by_disposition.get(derivation.disposition)
            if output_status is None or derivation.output_relative_path is None or derivation.error_reason is None:
                raise ExtractionIntegrityError("non-verified extraction outcome is malformed")
            outputs.append(
                ExtractionOutput(
                    output_id=self._manifest_output_id(extraction_id, ordinal, derivation_id),
                    extraction_id=extraction_id,
                    ordinal=ordinal,
                    output_relative_path=derivation.output_relative_path,
                    size_bytes=derivation.size_bytes,
                    sha256=None,
                    member_decision_id=derivation.member_decision_id,
                    member_path=derivation.member_path,
                    child_content_id=None,
                    derivation_id=derivation_id,
                    status=output_status,
                    error_reason=derivation.error_reason,
                )
            )
        return tuple(outputs)

    def _extraction_spec(
        self,
        *,
        extraction_id: str,
        created_at: datetime,
        report_entry: dict[str, object],
        plan: MaterializationPlan,
        result,
        occurrence,
        workspace,
        outputs: tuple[ExtractionOutput, ...],
    ) -> tuple[dict[str, object], tuple[ExtractionOutput, ...]]:
        if workspace is None or self._context is None or self._context.attempt_id is None:
            raise ExtractionIntegrityError("successful extraction evidence lacks attempt-owned workspace")
        error = result.error or (None if result.status == "complete" else f"materialization ended with status {result.status}")
        return (
            {
                "extraction_id": extraction_id,
                "structural_report_id": result.report_id,
                "plan_digest": plan.plan_digest,
                "parent_content_id": plan.expected_content_id,
                "occurrence_id": occurrence.occurrence_id,
                "attempt_id": self._context.attempt_id,
                "phase_run_id": self._context.phase_run_id,
                "job_id": self._context.job_id,
                "workspace_id": workspace.record.workspace_id,
                "status": result.status,
                "planned_members": plan.report.member_count,
                "members_seen": result.members_seen,
                "files_written": result.files_written,
                "bytes_written": result.bytes_written,
                "output_count": len(outputs),
                "output_manifest_digest": extraction_output_manifest_digest(outputs),
                "budget_start": self._budget_start(plan),
                "budget_end": self._budget_end(result),
                "error_code": result.error_code,
                "error": error,
                "created_at": created_at,
            },
            outputs,
        )

    async def _blocked_extraction_spec(
        self,
        *,
        extraction_id: str,
        created_at: datetime,
        report_entry: dict[str, object] | None,
        occurrence,
        workspace,
        error_code: str,
        error: str,
    ) -> tuple[dict[str, object], tuple[ExtractionOutput, ...]]:
        if self._context is None or self._context.attempt_id is None:
            raise ExtractionIntegrityError("blocked extraction evidence lacks bound attempt")
        report_id = report_entry.get("report_id") if report_entry else None
        parent_content_id = report_entry.get("content_id") if report_entry else None
        if isinstance(report_id, str) and self._intake_store is not None:
            try:
                durable_report = await self._intake_store.structures.get(report_id)
            except (TypeError, ValueError):
                durable_report = None
            if durable_report is None or (
                isinstance(parent_content_id, str)
                and durable_report.parent_content_id != parent_content_id
            ):
                report_id = None
        if isinstance(parent_content_id, str) and self._intake_store is not None:
            try:
                identity = await self._intake_store.content.get_identity(parent_content_id)
            except (TypeError, ValueError):
                identity = None
            if identity is None or getattr(identity.integrity_status, "value", identity.integrity_status) != "verified":
                parent_content_id = None
        plan_digest = document_digest(
            {
                "schema_version": "atlas-extraction-plan/v1",
                "extraction_id": extraction_id,
                "report_id": report_id,
                "parent_content_id": parent_content_id,
                "config_digest": report_entry.get("config_digest") if report_entry else None,
                "policy_digest": report_entry.get("policy_digest") if report_entry else None,
            }
        )
        empty_digest = extraction_output_manifest_digest(())
        return (
            {
                "extraction_id": extraction_id,
                "structural_report_id": report_id if isinstance(report_id, str) else None,
                "plan_digest": plan_digest,
                "parent_content_id": parent_content_id if isinstance(parent_content_id, str) else None,
                "occurrence_id": occurrence.occurrence_id,
                "attempt_id": self._context.attempt_id,
                "phase_run_id": self._context.phase_run_id,
                "job_id": self._context.job_id,
                "workspace_id": workspace.record.workspace_id if workspace is not None else None,
                "status": ExtractionStatus.BLOCKED.value,
                "planned_members": self._report_member_count(report_entry, None),
                "members_seen": 0,
                "files_written": 0,
                "bytes_written": 0,
                "output_count": 0,
                "output_manifest_digest": empty_digest,
                "budget_start": {"planned_members": self._report_member_count(report_entry, None)},
                "budget_end": {"members_seen": 0, "files_written": 0, "bytes_written": 0},
                "error_code": error_code,
                "error": self._bounded_error("materialization blocked", error),
                "created_at": created_at,
            },
            (),
        )

    def _failed_extraction_spec(
        self,
        *,
        extraction_id: str,
        created_at: datetime,
        report_entry: dict[str, object] | None,
        plan: MaterializationPlan | None,
        result,
        occurrence,
        workspace,
        error_code: str,
        error: str,
    ) -> tuple[dict[str, object], tuple[ExtractionOutput, ...]]:
        if self._context is None or self._context.attempt_id is None or workspace is None:
            raise ExtractionIntegrityError("failed extraction evidence lacks attempt-owned workspace")
        parent_content_id = report_entry.get("content_id") if report_entry else None
        if plan is not None:
            parent_content_id = plan.expected_content_id
        plan_digest = plan.plan_digest if plan is not None else document_digest(
            {"schema_version": "atlas-extraction-plan/v1", "extraction_id": extraction_id}
        )
        members_seen = result.members_seen if result is not None else 0
        files_written = result.files_written if result is not None else 0
        bytes_written = result.bytes_written if result is not None else 0
        return (
            {
                "extraction_id": extraction_id,
                "structural_report_id": (plan.report.report_id if plan is not None else report_entry.get("report_id") if report_entry else None),
                "plan_digest": plan_digest,
                "parent_content_id": parent_content_id if isinstance(parent_content_id, str) else None,
                "occurrence_id": occurrence.occurrence_id,
                "attempt_id": self._context.attempt_id,
                "phase_run_id": self._context.phase_run_id,
                "job_id": self._context.job_id,
                "workspace_id": workspace.record.workspace_id,
                "status": ExtractionStatus.FAILED.value,
                "planned_members": self._report_member_count(report_entry, plan),
                "members_seen": members_seen,
                "files_written": files_written,
                "bytes_written": bytes_written,
                "output_count": 0,
                "output_manifest_digest": extraction_output_manifest_digest(()),
                "budget_start": self._budget_start(plan) if plan is not None else {"planned_members": self._report_member_count(report_entry, None)},
                "budget_end": {"members_seen": members_seen, "files_written": files_written, "bytes_written": bytes_written},
                "error_code": error_code,
                "error": self._bounded_error("extraction failed", error),
                "created_at": created_at,
            },
            (),
        )

    async def _persist_extraction_records(
        self,
        pending: list[tuple[dict[str, object], tuple[ExtractionOutput, ...]]],
        *,
        workspace,
        cleanup_error: str | None,
    ) -> list[str]:
        if not pending:
            return []
        if self._intake_store is None:
            raise ExtractionIntegrityError("extraction evidence requires the bound StateStore")
        cleanup_status = ExtractionCleanupStatus.UNKNOWN.value
        if workspace is not None:
            cleanup_status = (
                ExtractionCleanupStatus.COMPLETE.value
                if workspace.record.status == "SEALED" and cleanup_error is None
                else ExtractionCleanupStatus.FAILED.value
                if cleanup_error is not None
                else ExtractionCleanupStatus.PENDING.value
            )
        now = datetime.now(UTC)
        record_ids: list[str] = []
        try:
            async with self._intake_store.transaction() as transaction:
                for spec, outputs in pending:
                    status = str(spec["status"])
                    error_code = spec.get("error_code")
                    error = spec.get("error")
                    record_cleanup_status = (
                        ExtractionCleanupStatus.NOT_REQUIRED.value
                        if spec.get("workspace_id") is None
                        else cleanup_status
                    )
                    if cleanup_error is not None and spec.get("workspace_id") is not None:
                        status = ExtractionStatus.PARTIAL.value if status == ExtractionStatus.COMPLETE.value else status
                        error_code = "extraction.cleanup"
                        error = cleanup_error
                    elif status == ExtractionStatus.COMPLETE.value and record_cleanup_status not in {
                        ExtractionCleanupStatus.COMPLETE.value,
                        ExtractionCleanupStatus.NOT_REQUIRED.value,
                    }:
                        status = ExtractionStatus.PARTIAL.value
                        error_code = "extraction.cleanup"
                        error = "workspace cleanup state was not conclusively sealed"
                    if status in {
                        ExtractionStatus.PARTIAL.value,
                        ExtractionStatus.CANCELLED.value,
                        ExtractionStatus.BLOCKED.value,
                        ExtractionStatus.FAILED.value,
                    } and not error:
                        error = "extraction did not complete"
                    record = ExtractionRecord(
                        extraction_id=str(spec["extraction_id"]),
                        structural_report_id=spec.get("structural_report_id"),
                        plan_digest=str(spec["plan_digest"]),
                        parent_content_id=spec.get("parent_content_id"),
                        occurrence_id=spec.get("occurrence_id"),
                        attempt_id=str(spec["attempt_id"]),
                        phase_run_id=str(spec["phase_run_id"]),
                        job_id=str(spec["job_id"]),
                        workspace_id=spec.get("workspace_id"),
                        status=status,
                        cleanup_status=record_cleanup_status,
                        planned_members=int(spec["planned_members"]),
                        members_seen=int(spec["members_seen"]),
                        files_written=int(spec["files_written"]),
                        bytes_written=int(spec["bytes_written"]),
                        output_count=int(spec["output_count"]),
                        output_manifest_digest=str(spec["output_manifest_digest"]),
                        budget_start=spec["budget_start"],
                        budget_end=spec["budget_end"],
                        error_code=error_code,
                        error=error,
                        created_at=spec["created_at"],
                        completed_at=now,
                    )
                    await self._intake_store.extractions.append(record, outputs, transaction=transaction)
                    record_ids.append(record.extraction_id)
        except ExtractionIntegrityError:
            raise
        except Exception as exc:
            raise ExtractionIntegrityError("extraction evidence transaction could not be committed") from exc
        return record_ids

    async def _persist_derivation_evidence(
        self,
        *,
        job: JobRecord,
        occurrence,
        plan: MaterializationPlan,
        result,
        workspace,
    ) -> list[str]:
        """Persist verified child identities and the retained lineage edges."""

        if self._intake_store is None or self._context is None or self._context.attempt_id is None:
            raise DerivationIntegrityError("durable derivation persistence requires the bound StateStore and attempt")
        if workspace is None:
            raise DerivationIntegrityError("derivation evidence requires an attempt-owned workspace")
        if plan.expected_content_id is None:
            raise DerivationIntegrityError("derivation evidence requires the parent content identity")
        now = datetime.now(UTC)
        output_by_decision = {
            output.member_decision_id: output
            for output in result.outputs
            if output.member_decision_id is not None
        }
        records: list[DerivationRecord] = []
        identities: list[ContentIdentity] = []
        for output in result.outputs:
            if output.member_decision_id is None or output.member_path is None:
                raise DerivationIntegrityError("materialization output is missing its approved member identity")
            child_content_id = f"sha256:{output.sha256}"
            identities.append(
                ContentIdentity(
                    content_id=child_content_id,
                    algorithm="sha256",
                    digest=output.sha256,
                    size_bytes=output.size_bytes,
                    first_verified_at=now,
                    last_verified_at=now,
                )
            )
            records.append(
                DerivationRecord(
                    derivation_id=uuid4().hex,
                    parent_content_id=plan.expected_content_id,
                    structural_report_id=result.report_id,
                    occurrence_id=occurrence.occurrence_id,
                    attempt_id=self._context.attempt_id,
                    phase_run_id=self._context.phase_run_id,
                    job_id=job.job_id,
                    workspace_id=workspace.record.workspace_id,
                    size_bytes=output.size_bytes,
                    disposition=DerivationDisposition.VERIFIED,
                    member_decision_id=output.member_decision_id,
                    member_path=output.member_path,
                    output_relative_path=output.relative_path,
                    child_content_id=child_content_id,
                )
            )

        if result.status != "complete":
            disposition = (
                DerivationDisposition.CANCELLED
                if result.status == "cancelled"
                else DerivationDisposition.PARTIAL
            )
            reason = (result.error or f"materialization ended with status {result.status}")[:256]
            for decision in plan.report.decisions:
                if decision.parent_decision_id is not None or decision.content_type == "directory" or decision.decision != "accepted":
                    continue
                if decision.decision_id in output_by_decision:
                    continue
                records.append(
                    DerivationRecord(
                        derivation_id=uuid4().hex,
                        parent_content_id=plan.expected_content_id,
                        structural_report_id=result.report_id,
                        occurrence_id=occurrence.occurrence_id,
                        attempt_id=self._context.attempt_id,
                        phase_run_id=self._context.phase_run_id,
                        job_id=job.job_id,
                        workspace_id=workspace.record.workspace_id,
                        size_bytes=0,
                        disposition=disposition,
                        member_decision_id=decision.decision_id,
                        member_path=decision.canonical_name,
                        output_relative_path=f"{plan.output_prefix}/{decision.canonical_name}",
                        error_reason=reason,
                    )
                )

        if not records:
            return []
        try:
            async with self._intake_store.transaction() as transaction:
                for identity in identities:
                    await self._intake_store.content.create_or_get_identity(identity, transaction=transaction)
                for record in records:
                    await self._intake_store.derivations.append(record, transaction=transaction)
        except DerivationIntegrityError:
            raise
        except Exception as exc:
            raise DerivationIntegrityError("derivation evidence transaction could not be committed") from exc
        return [record.derivation_id for record in records]

    async def _safe_extract(
        self,
        archive_path: str,
        dest_dir: Path,
        members,
        *,
        allow_overwrite: bool = True,
        max_workspace_bytes: int | None = None,
    ) -> int:
        """Compatibility adapter for legacy direct phase callers."""

        return ArchiveMaterializer().extract_archive(
            archive_path,
            dest_dir,
            allow_overwrite=allow_overwrite,
            max_workspace_bytes=max_workspace_bytes,
        )


def create_handler(
    archive_safety: ArchiveSafetyService | None = None,
    intake_store: StateStore | None = None,
    workspace_manager: WorkspaceManager | None = None,
    materialization_service: MaterializationService | None = None,
) -> ExtractionPhase:
    """Create a phase handler factory."""
    return ExtractionPhase(
        archive_safety=archive_safety,
        intake_store=intake_store,
        workspace_manager=workspace_manager,
        materialization_service=materialization_service,
    )
