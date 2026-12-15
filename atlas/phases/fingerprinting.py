"""Fingerprinting phase — content hashing and identity establishment.

Maps to the fingerprinting phase.
Computes SHA-256/BLAKE3 hashes for all discovered files, establishes
content identity, and detects duplicates.
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path

from atlas.artifacts import ArtifactEntryType
from atlas.artifacts.identity import ContentIdentityResolution, ContentIdentityService, StreamingHashPolicy
from atlas.core.event_bus import EventBus
from atlas.core.job_store import JobRecord, PhaseRecord
from atlas.core.orchestrator import PipelineConfig, PipelinePhase
from atlas.models.checkpoints import PhaseCheckpointPolicy
from atlas.phases.base import Phase
from atlas.phases.legacy_compat import LegacyFilesystemDiscoveryAdapter
from atlas.storage.hash_store import HashStore
from atlas.intake import accepted_generation_context_for_job, iter_accepted_occurrences
from atlas.persistence.base import StateStore

logger = logging.getLogger("atlas.phases.fingerprinting")


class FingerprintingPhase(Phase):
    """Phase B — Fingerprinting.

    Computes content hashes for all discovered files. This establishes
    content identity for deduplication and content-addressable storage.
    """

    name = "fingerprinting"
    retryable = True
    checkpoint_policy = PhaseCheckpointPolicy(operation="fingerprinting-boundary")

    def __init__(
        self,
        hash_store: HashStore | None = None,
        event_bus: EventBus | None = None,
        intake_store: StateStore | None = None,
    ):
        super().__init__(event_bus=event_bus)
        self._hash_store = hash_store or HashStore()
        self._intake_store = intake_store
        self._identity_service = ContentIdentityService(intake_store) if intake_store is not None else None

    async def execute(
        self,
        job: JobRecord,
        config: PipelineConfig,
        phase_record: PhaseRecord,
    ) -> None:
        """Execute fingerprinting phase."""
        discovery = job.metadata.get("discovery", {})
        settings = config.phase_config(PipelinePhase.FINGERPRINTING)
        hash_store = self._hash_store
        if config.definition is not None:
            hash_store = HashStore(
                chunk_size=settings.chunk_size,
                prefer_blake3="blake3" in settings.algorithms,
            )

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

            async def accepted_inputs():
                async for occurrence in iter_accepted_occurrences(self._intake_store, intake_generation_id):
                    if occurrence.entry_type != ArtifactEntryType.FILE.value:
                        continue
                    yield occurrence
        else:
            if not discovery.get("total_files", 0):
                await self.emit_event(job, "no_files_to_fingerprint")
                await self.report_progress(percent=100.0, message="No files found")
                return

            # Compatibility path for callers that have not composed a
            # StateStore-backed intake service yet.
            source_path = config.source_path or job.source_path
            if hash_store.persistent:
                # The caller explicitly selected the legacy path. Keep its
                # synchronous facade isolated rather than treating a process
                # local hint as the canonical identity authority.
                hash_store = HashStore(
                    chunk_size=settings.chunk_size,
                    prefer_blake3="blake3" in settings.algorithms,
                )
            legacy_files = LegacyFilesystemDiscoveryAdapter().files_for(source_path)
            total = len(legacy_files)

            async def accepted_inputs():
                for file_info in legacy_files:
                    if file_info.is_dir or file_info.is_symlink:
                        continue
                    yield None, Path(file_info.path)

        if total == 0:
            await self.emit_event(job, "no_files_to_fingerprint")
            await self.report_progress(percent=100.0, message="No files found")
            return
        processed = 0
        duplicates = 0
        hashes: dict[str, str] = {}  # sha256 -> content_id
        occurrence_ids: dict[str, list[str]] = {}
        failed_reads: list[dict[str, object]] = []
        identity_status_counts: dict[str, int] = {}
        known_content_ids: set[str] = set()
        config_digest = hashlib.sha256(
            json.dumps(
                {
                    "phase": self.name,
                    "algorithms": list(settings.algorithms),
                    "chunk_size": settings.chunk_size,
                    "capture_mode": settings.capture_mode,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()

        await self.emit_event(job, "fingerprinting_started", {"total_files": total})

        async for accepted_input in accepted_inputs():
            try:
                if self._identity_service is not None and not isinstance(accepted_input, tuple):
                    occurrence = accepted_input
                    outcome = await self._identity_service.hash_occurrence(
                        source_root,
                        occurrence,
                        attempt_id=f"{phase_record.phase_id}:{occurrence.occurrence_id}",
                        config_digest=config_digest,
                        policy=StreamingHashPolicy(chunk_size=settings.chunk_size),
                        progress=self._progress_callback(processed, total),
                        budget_handle=self.budget,
                    )
                    if not outcome.successful or outcome.identity is None:
                        identity_status = getattr(outcome.identity_status, "value", outcome.identity_status)
                        identity_status_counts[identity_status] = identity_status_counts.get(identity_status, 0) + 1
                        failed_reads.append({
                            "occurrence_id": occurrence.occurrence_id,
                            "identity_status": identity_status,
                            "status": outcome.link.capture_status,
                            "mutation_result": outcome.link.mutation_result,
                            "error_reason": outcome.link.error_reason,
                        })
                        continue
                    result_hash = outcome.identity
                    content_id = result_hash.content_id
                    result_sha256 = result_hash.digest
                    occurrence_id = occurrence.occurrence_id
                    identity_status = getattr(outcome.identity_status, "value", outcome.identity_status)
                    identity_status_counts[identity_status] = identity_status_counts.get(identity_status, 0) + 1
                    if outcome.identity_status == ContentIdentityResolution.KNOWN:
                        known_content_ids.add(content_id)
                else:
                    occurrence_id, file_path = accepted_input
                    result_hash = hash_store.hash_file(file_path)
                    content_id = hash_store.get_content_id(result_hash.sha256)
                    result_sha256 = result_hash.sha256

                if result_sha256 in hashes:
                    duplicates += 1
                else:
                    hashes[result_sha256] = content_id
                    processed += 1
                if occurrence_id is not None:
                    occurrence_ids.setdefault(content_id, []).append(occurrence_id)

                if processed % 100 == 0:
                    await self.report_progress(
                        percent=(processed / total) * 100 if total > 0 else 100,
                        processed=processed,
                        total=total,
                        message=f"Hashed {processed}/{total} files",
                    )
                    await self.emit_event(job, "progress", {
                        "processed": processed,
                        "total": total,
                        "duplicates": duplicates,
                    })
            except (FileNotFoundError, ValueError, PermissionError) as exc:
                logger.warning("Cannot hash accepted input: %s", exc)

        await self.report_progress(
            percent=100.0,
            processed=processed,
            total=total,
            message=f"Fingerprinted {processed} files ({duplicates} duplicates)",
        )

        await self.emit_event(job, "fingerprinting_complete", {
            "total_files": total,
            "duplicates": duplicates,
            "unique_hashes": len(hashes),
        })

        # Store fingerprint results in job metadata
        existing_meta = job.metadata.get("fingerprinting", {})
        existing_meta.update({
            "total_files": total,
            "duplicates": duplicates,
            "content_ids": list(hashes.values()),
            "occurrence_ids": occurrence_ids,
            "algorithms": list(settings.algorithms),
            "capture_mode": settings.capture_mode,
            "failed_reads": failed_reads,
            "identity_status_counts": identity_status_counts,
            "known_content_ids": sorted(known_content_ids),
        })
        job.metadata["fingerprinting"] = existing_meta

    def _progress_callback(self, processed: int, total: int):
        async def report(bytes_read: int, total_bytes: int | None) -> None:
            file_fraction = 0.0
            if total_bytes:
                file_fraction = min(1.0, bytes_read / total_bytes)
            await self.report_progress(
                percent=min(99.0, ((processed + file_fraction) / total) * 100 if total else 99.0),
                processed=processed,
                total=total,
                message=f"Hashing accepted occurrence ({bytes_read} bytes read)",
            )

        return report


def create_handler(
    hash_store: HashStore | None = None,
    intake_store: StateStore | None = None,
) -> FingerprintingPhase:
    """Create a phase handler factory."""
    return FingerprintingPhase(hash_store=hash_store, intake_store=intake_store)
