"""Analysis phase — deep understanding and pattern detection.

Maps to the deep-understanding phase.
Extensible analysis phase — provides built-in pattern detection and
a plugin interface for custom analyzers.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from atlas.artifacts import ArtifactEntryType
from atlas.artifacts.models import ArtifactOccurrence, SourceRoot
from atlas.core.event_bus import EventBus
from atlas.core.job_store import JobRecord, PhaseRecord
from atlas.core.orchestrator import PipelineConfig, PipelinePhase
from atlas.models.contracts import document_digest
from atlas.models.findings import AnalysisFinding as DurableAnalysisFinding, FindingIntegrityError
from atlas.models.checkpoints import PhaseCheckpointPolicy
from atlas.phases.base import Phase
from atlas.storage.hash_store import HashStore
from atlas.intake import accepted_generation_context_for_job, iter_accepted_occurrences
from atlas.persistence.base import StateStore
from atlas.phases.legacy_compat import LegacyFilesystemDiscoveryAdapter
from atlas.plugins.contracts import AnalysisContext, AnalysisFinding, AnalysisInputRef, MAX_PLUGIN_READ_BYTES
from atlas.plugins.legacy import LegacyAnalyzerAdapter, LegacyMigrationError, LegacyOutputError
from atlas.safety.source_access import SourceAccessHandle, SourceAccessService

logger = logging.getLogger("atlas.phases.analysis")


@dataclass(frozen=True)
class AnalysisInput:
    """Mediated accepted-occurrence input exposed to analyzer plugins."""

    source_root: SourceRoot
    occurrence: ArtifactOccurrence
    source_access: SourceAccessService

    @property
    def occurrence_id(self) -> str:
        return self.occurrence.occurrence_id

    @property
    def source_root_id(self) -> str:
        return self.source_root.source_root_id

    @property
    def relative_path(self) -> str:
        return self.occurrence.relative_path

    @property
    def name(self) -> str:
        return self.relative_path.rsplit("/", 1)[-1]

    @property
    def extension(self) -> str:
        return "." + self.name.rsplit(".", 1)[-1].lower() if "." in self.name else ""

    @property
    def size(self) -> int:
        return self.occurrence.size_bytes or 0

    def open(self) -> SourceAccessHandle:
        """Open the accepted occurrence through the canonical source service."""

        return self.source_access.open_occurrence(self.source_root, self.occurrence)


class AnalyzerPlugin(Protocol):
    """Deprecated v0.1 protocol retained only behind LegacyAnalyzerAdapter."""

    name: str

    async def analyze(
        self,
        file_input: object,
        job: object,
    ) -> object:
        """Analyze one input and return an arbitrary legacy result."""
        ...


class AnalysisPhase(Phase):
    """Phase E — Deep Understanding.

    Runs analysis plugins against discovered artifacts. Built-in
    plugins include file type detection, hash lookup, and pattern matching.
    """

    name = "deep_understanding"
    retryable = True
    checkpoint_policy = PhaseCheckpointPolicy(operation="deep-understanding-boundary")

    def __init__(
        self,
        hash_store: HashStore | None = None,
        plugins: list[AnalyzerPlugin] | None = None,
        event_bus: EventBus | None = None,
        intake_store: StateStore | None = None,
        source_access: SourceAccessService | None = None,
    ):
        super().__init__(event_bus=event_bus)
        self._hash_store = hash_store or HashStore()
        self._plugins = plugins or []
        self._legacy_adapters = {
            id(plugin): plugin if isinstance(plugin, LegacyAnalyzerAdapter) else LegacyAnalyzerAdapter(plugin)
            for plugin in self._plugins
        }
        self._intake_store = intake_store
        self._source_access = source_access or SourceAccessService()

    def _plugin_context(
        self,
        *,
        file_input: AnalysisInput,
        adapter: LegacyAnalyzerAdapter,
        job: JobRecord,
        processed: int,
        total: int,
        max_file_bytes: int,
        content_ref: str | None = None,
    ) -> AnalysisContext:
        """Build a mediated context without exposing source or lifecycle objects."""

        input_ref = AnalysisInputRef(
            source_ref=file_input.source_root_id,
            relative_path=file_input.relative_path,
            artifact_type="file",
            size_bytes=file_input.size,
            content_ref=content_ref,
        )

        async def read_input(max_bytes: int) -> bytes:
            # Keep the phase's authority surface explicit: the phase delegates
            # to the canonical source-access service rather than invoking a
            # generic ``open``-shaped method from the phase module.
            with self._source_access.open_occurrence(
                file_input.source_root,
                file_input.occurrence,
            ) as handle:
                data = handle.read(max_bytes + 1)
                handle.verify_after_read()
            if len(data) > max_bytes:
                raise ValueError("mediated plugin read exceeded the requested bound")
            return data

        async def report_progress(plugin_processed: int, plugin_total: int | None) -> None:
            denominator = plugin_total or total
            percent = (plugin_processed / denominator) * 100 if denominator else 100.0
            await self.report_progress(
                percent=percent,
                processed=plugin_processed,
                total=plugin_total,
            )

        async def emit_diagnostic(code: str, fields: dict) -> None:
            await self.emit_event(
                job,
                "analysis_plugin_diagnostic",
                {
                    "plugin_id": adapter.descriptor.plugin_id,
                    "code": code,
                    "fields": dict(fields),
                },
            )

        execution_id = f"{job.job_id}:{document_digest(input_ref.to_dict())}"
        return AnalysisContext(
            input=input_ref,
            execution_id=execution_id,
            plugin_id=adapter.descriptor.plugin_id,
            plugin_version=adapter.descriptor.plugin_version,
            max_read_bytes=min(max_file_bytes, MAX_PLUGIN_READ_BYTES),
            _read_input=read_input,
            _report_progress=report_progress,
            _emit_diagnostic=emit_diagnostic,
        )

    async def _content_ref_for_occurrence(self, occurrence_id: str | None) -> str | None:
        """Resolve one verified content identity without guessing across conflicts."""

        if self._intake_store is None or occurrence_id is None:
            return None
        links = await self._intake_store.content.list_occurrence_links(occurrence_id)
        candidates: list[tuple[datetime, str, str]] = []
        for link in links:
            if link.capture_status != "verified" or link.content_id is None:
                continue
            identity = await self._intake_store.content.get_identity(link.content_id)
            if identity is None or identity.integrity_status != "verified":
                continue
            candidates.append((link.created_at, link.link_id, link.content_id))
        if not candidates:
            return None
        # A source occurrence can be read by several attempts.  The newest
        # verified read is the deterministic current binding; its link remains
        # durable evidence of which bytes were observed.
        return max(candidates, key=lambda item: (item[0], item[1]))[2]

    def _execution_finding_binding(self, job: JobRecord) -> tuple[str, str, str, str] | None:
        """Return job/phase/attempt/config/policy identity only when runtime-wired."""

        context = self._context
        if context is None or context.attempt_id is None or context.config_digest is None or context.policy_digest is None:
            return None
        return (
            context.phase_run_id,
            context.attempt_id,
            context.config_digest,
            context.policy_digest,
        )

    async def _persist_findings(
        self,
        job: JobRecord,
        findings: list[DurableAnalysisFinding],
    ) -> tuple[str, ...]:
        """Append findings and their durable event in one StateStore transaction."""

        if not findings or self._intake_store is None:
            return ()
        finding_ids = tuple(item.finding_id for item in findings)
        finding_digest = document_digest({"finding_ids": list(finding_ids)})
        async with self._intake_store.transaction() as transaction:
            persisted = await self._intake_store.findings.append_many(findings, transaction=transaction)
            await self._intake_store.events.store(
                job.job_id,
                "analysis.findings.persisted",
                {
                    "finding_ids": list(finding_ids),
                    "finding_count": len(persisted),
                    "finding_digest": finding_digest,
                    "authority": "analysis_finding_repository",
                    "publication_authority": "none",
                },
                transaction=transaction,
            )
            job.metadata["analysis_finding_ids"] = list(finding_ids)
            job.metadata["analysis_finding_digest"] = finding_digest
            job.metadata["analysis_finding_persistence"] = {
                "authority": "analysis_finding_repository",
                "count": len(persisted),
                "legacy_unverified_count": sum(1 for item in persisted if item.legacy),
                "publication_authority": "none",
            }
            await self._intake_store.jobs.update(job, transaction=transaction)
        return finding_ids

    async def execute(
        self,
        job: JobRecord,
        config: PipelineConfig,
        phase_record: PhaseRecord,
    ) -> None:
        """Execute analysis phase."""
        # Get discovery + fingerprinting results from job metadata
        discovery = job.metadata.get("discovery", {})
        risky_files = discovery.get("risky_files", [])
        settings = config.phase_config(PipelinePhase.DEEP_UNDERSTANDING)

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
            total = generation.included_entry_count

            async def analysis_inputs():
                async for occurrence in iter_accepted_occurrences(self._intake_store, intake_generation_id):
                    if occurrence.entry_type == ArtifactEntryType.FILE.value:
                        yield occurrence.occurrence_id, AnalysisInput(
                            source_root=source_root,
                            occurrence=occurrence,
                            source_access=self._source_access,
                        )
        else:
            if not risky_files:
                await self.emit_event(job, "no_files_to_analyze")
                await self.report_progress(percent=100.0, message="No files to analyze")
                return
            total = len(risky_files)

            async def analysis_inputs():
                for file_path in risky_files:
                    yield None, LegacyFilesystemDiscoveryAdapter().reference_for(file_path)

        if total == 0:
            await self.emit_event(job, "no_files_to_analyze")
            await self.report_progress(percent=100.0, message="No files to analyze")
            return
        processed = 0
        findings: list[dict] = []
        authoritative_findings: list[AnalysisFinding] = []
        durable_findings: list[DurableAnalysisFinding] = []
        deferred_durable_findings = 0
        emitted_legacy_events: set[str] = set()
        finding_limit_error: LegacyOutputError | None = None

        await self.emit_event(job, "analysis_started", {"total_files": total})

        async for occurrence_id, file_input in analysis_inputs():
            if finding_limit_error is not None:
                # Drain the bounded input iterator so an async-generator
                # owner can close its repository cursor before the phase
                # raises the authoritative limit failure below.
                processed += 1
                continue
            is_mediated = isinstance(file_input, AnalysisInput)
            input_content_ref = await self._content_ref_for_occurrence(occurrence_id) if is_mediated else None
            file_path = file_input.relative_path if is_mediated else file_input.path
            file_name = file_input.name
            file_extension = file_input.extension
            file_size = file_input.size

            if config.definition is not None and file_size > settings.max_file_bytes:
                findings.append({
                    "occurrence_id": occurrence_id,
                    "path": file_path,
                    "name": file_name,
                    "extension": file_extension,
                    "size": file_size,
                    "analyzers": [],
                    "skipped_reason": "max_file_bytes_exceeded",
                })
                processed += 1
                continue

            # Built-in analysis
            file_findings = {
                "occurrence_id": occurrence_id,
                "path": file_path,
                "name": file_name,
                "extension": file_extension,
                "size": file_size,
                "analyzers": [],
            }

            # Run each plugin
            for plugin in self._plugins:
                adapter = self._legacy_adapters[id(plugin)]
                try:
                    if adapter.descriptor.plugin_id not in emitted_legacy_events:
                        await self.emit_event(job, "legacy_analyzer_used", adapter.deprecation_event())
                        emitted_legacy_events.add(adapter.descriptor.plugin_id)
                    if is_mediated:
                        context = self._plugin_context(
                            file_input=file_input,
                            adapter=adapter,
                            job=job,
                            processed=processed,
                            total=total,
                            max_file_bytes=settings.max_file_bytes,
                            content_ref=input_content_ref,
                        )
                        invocation = await adapter.analyze_with_context(
                            context,
                            job=job,
                            timeout_seconds=settings.timeout_seconds,
                        )
                    else:
                        invocation = await adapter.invoke_legacy(
                            file_input,
                            job,
                            strict=False,
                            timeout_seconds=settings.timeout_seconds,
                        )
                    if len(authoritative_findings) + len(invocation.findings) > settings.max_findings:
                        finding_limit_error = LegacyOutputError(
                            "legacy.finding_limit_exceeded",
                            "legacy analyzer produced more findings than the configured bound",
                            guidance="raise deep_understanding.max_findings explicitly or migrate to a bounded analyzer",
                        )
                        break
                    authoritative_findings.extend(invocation.findings)
                    execution_binding = self._execution_finding_binding(job)
                    if execution_binding is not None and input_content_ref is not None:
                        phase_run_id, attempt_id, config_digest, policy_digest = execution_binding
                        registry_digest = job.metadata.get("plugin_registry_digest")
                        if (
                            not isinstance(registry_digest, str)
                            or len(registry_digest) != 64
                            or any(character not in "0123456789abcdef" for character in registry_digest)
                        ):
                            registry_digest = adapter.descriptor.descriptor_digest
                        for plugin_finding in invocation.findings:
                            try:
                                durable_findings.append(
                                    DurableAnalysisFinding.from_plugin_finding(
                                        plugin_finding,
                                        job_id=job.job_id,
                                        phase_run_id=phase_run_id,
                                        attempt_id=attempt_id,
                                        input_content_ref=input_content_ref,
                                        config_digest=config_digest,
                                        policy_digest=policy_digest,
                                        registry_digest=registry_digest,
                                        source_occurrence_id=occurrence_id,
                                    )
                                )
                            except (FindingIntegrityError, TypeError, ValueError) as exc:
                                await self.emit_event(
                                    job,
                                    "analysis_finding_persistence_deferred",
                                    {
                                        "plugin_id": adapter.descriptor.plugin_id,
                                        "reason": "finding_contract_binding_failed",
                                        "error_type": type(exc).__name__,
                                    },
                                )
                                deferred_durable_findings += len(invocation.findings)
                    elif invocation.findings:
                        deferred_durable_findings += len(invocation.findings)
                    result = invocation.result
                    analyzer_record = {
                        "plugin": getattr(plugin, "name", adapter.descriptor.plugin_id),
                        "plugin_id": adapter.descriptor.plugin_id,
                        "result": result,
                    }
                    if invocation.normalization_diagnostic is not None:
                        analyzer_record["normalization_diagnostic"] = dict(invocation.normalization_diagnostic)
                        await self.emit_event(
                            job,
                            "legacy_analyzer_output_rejected",
                            {
                                "plugin_id": adapter.descriptor.plugin_id,
                                **dict(invocation.normalization_diagnostic),
                            },
                        )
                    file_findings["analyzers"].append(analyzer_record)
                except LegacyMigrationError as exc:
                    await self.emit_event(
                        job,
                        "legacy_analyzer_rejected",
                        {
                            "plugin_id": adapter.descriptor.plugin_id,
                            "code": exc.code,
                            "guidance": exc.guidance,
                        },
                    )
                    raise
                except Exception as exc:
                    logger.warning("Plugin %s failed on %s: %s", adapter.descriptor.plugin_id, file_path, exc)

            findings.append(file_findings)
            processed += 1

            if processed % 100 == 0:
                await self.report_progress(
                    percent=(processed / total) * 100 if total > 0 else 100,
                    processed=processed,
                    total=total,
                )

        if finding_limit_error is not None:
            raise finding_limit_error

        await self.emit_event(job, "analysis_complete", {
            "total_files": total,
            "findings_count": len(findings),
        })

        serialized_findings = [finding.to_dict() for finding in authoritative_findings]
        job.metadata["analysis_findings"] = serialized_findings
        planned_finding_ids = tuple(item.finding_id for item in durable_findings)
        job.metadata["analysis"] = {
            "total_files": total,
            "findings": findings[:settings.max_findings],
            "summary_is_authoritative": False,
            "summary_truncated": len(findings) > settings.max_findings,
            "authoritative_findings_count": len(serialized_findings),
            "authoritative_findings_digest": document_digest({"findings": serialized_findings}),
            "authoritative_findings_key": "analysis_finding_ids" if planned_finding_ids else "analysis_findings",
            "compatibility_projection_key": "analysis_findings",
            "durable_finding_ids": list(planned_finding_ids),
            "durable_findings_count": len(planned_finding_ids),
            "deferred_durable_findings": deferred_durable_findings,
            "max_findings": settings.max_findings,
            "timeout_seconds": settings.timeout_seconds,
        }
        # The findings, their durable event, and this compatibility/result
        # projection are committed together when the canonical runtime is
        # wired to a StateStore.
        persisted_finding_ids = await self._persist_findings(job, durable_findings)
        if persisted_finding_ids != planned_finding_ids:
            raise RuntimeError("finding persistence returned a non-deterministic identity set")

        await self.report_progress(
            percent=100.0,
            processed=processed,
            total=total,
            message=f"Analyzed {processed} files",
        )


def create_handler(
    hash_store: HashStore | None = None,
    plugins: list[AnalyzerPlugin] | None = None,
    intake_store: StateStore | None = None,
    source_access: SourceAccessService | None = None,
) -> AnalysisPhase:
    """Create a phase handler factory."""
    return AnalysisPhase(
        hash_store=hash_store,
        plugins=plugins,
        intake_store=intake_store,
        source_access=source_access,
    )


__all__ = ["AnalysisInput", "AnalysisPhase", "AnalyzerPlugin", "create_handler"]
