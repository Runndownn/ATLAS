"""Review phase — compatibility summaries and decision-bound candidates.

Maps to the review and promotion phase.
The phase emits bounded compatibility summaries.  Durable evidence belongs to
``EvidenceService`` and promotion authority belongs to ``ReviewService``;
this phase never approves or publishes an artifact directly.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

from atlas.intake import accepted_generation_context_for_job
from atlas.core.event_bus import EventBus
from atlas.core.job_store import JobRecord, PhaseRecord
from atlas.core.orchestrator import PipelineConfig, PipelinePhase
from atlas.models.checkpoints import PhaseCheckpointPolicy
from atlas.review.policy import ReviewPolicy
from atlas.phases.base import Phase
from atlas.persistence.base import StateStore

logger = logging.getLogger("atlas.phases.review")


@dataclass
class CompatibilityEvidenceRecord:
    """Legacy in-memory summary retained as a derived compatibility view."""

    evidence_id: str
    job_id: str
    observation: str
    evidence_type: str  # "observed_fact" | "parsed_fact" | "inferred_relationship" | "classification_hypothesis"
    confidence: float = 1.0
    source: str = ""
    related_evidence: list[str] = field(default_factory=list)
    promoted: bool = False
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass
class PromotionRecord:
    """Compatibility candidate awaiting a durable review decision."""

    promotion_id: str
    job_id: str
    content_hash: str
    source_path: str
    artifact_type: str
    risk_level: str = "general"
    evidence: list[str] = field(default_factory=list)
    occurrence_ids: list[str] = field(default_factory=list)
    decision_required: bool = True
    publication_eligible: bool = False
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


# Preserve the import name used by older callers without presenting this
# compatibility projection as the authoritative evidence record.
EvidenceRecord = CompatibilityEvidenceRecord


class ReviewPhase(Phase):
    """Phase F — Review & Promotion.

    Records evidence from prior phases, generates a summary report,
    and identifies artifacts suitable for promotion to knowledge stores.
    """

    name = "review_promotion"
    retryable = False  # Non-retryable: evidence recording should be idempotent
    checkpoint_policy = PhaseCheckpointPolicy(operation="review-promotion-boundary")

    def __init__(self, event_bus: EventBus | None = None, intake_store: StateStore | None = None):
        super().__init__(event_bus=event_bus)
        self._intake_store = intake_store

    async def execute(
        self,
        job: JobRecord,
        config: PipelineConfig,
        phase_record: PhaseRecord,
    ) -> None:
        """Execute review phase."""
        discovery = job.metadata.get("discovery", {})
        fingerprinting = job.metadata.get("fingerprinting", {})
        analysis = job.metadata.get("analysis", {})
        extraction = job.metadata.get("extraction", {})
        settings = config.phase_config(PipelinePhase.REVIEW_PROMOTION)
        review_policy = ReviewPolicy()
        intake_metadata = job.metadata.get("intake_generation", {})
        if self._intake_store is not None:
            await accepted_generation_context_for_job(self._intake_store, job.job_id, intake_metadata)

        # Generate evidence summary
        evidence = self._compile_evidence(job, discovery, fingerprinting, analysis, extraction)

        # Generate promotion candidates
        promotions = self._compile_promotion_candidates(job, discovery, fingerprinting, analysis)
        if config.definition is not None and not settings.publication_enabled:
            promotions = []
        publication_enabled = settings.publication_enabled and review_policy.publication_enabled

        await self.emit_event(job, "review_complete", {
            "evidence_count": len(evidence),
            "promotion_candidates": len(promotions),
            "decision_authority": "ReviewService",
            "publication_gate": "current_approve_exact_evidence_set",
            "publication_enabled": publication_enabled,
            "summary": {
                "files_discovered": discovery.get("total_files", 0),
                "bytes_discovered": discovery.get("total_bytes", 0),
                "archives_found": discovery.get("archive_count", 0),
                "duplicates": fingerprinting.get("duplicates", 0),
                "unique_hashes": len(fingerprinting.get("content_ids", [])),
                "risky_files": len(discovery.get("risky_files", [])),
                "extraction_errors": len(extraction.get("errors", [])),
                "analysis_findings": analysis.get("total_files", 0),
            },
        })

        job.metadata["review"] = {
            "evidence_count": len(evidence),
            "promotion_candidates": len(promotions),
            "publication_enabled": publication_enabled,
            "publication_configured": settings.publication_enabled,
            "decision_authority": "ReviewService",
            "review_policy": review_policy.to_dict(),
            "automatic_publication": False,
            "require_human_review": settings.require_human_review,
            "timestamp": datetime.now(UTC).isoformat(),
            "evidence_sample": [
                {
                    "evidence_id": e.evidence_id,
                    "observation": e.observation,
                    "evidence_type": e.evidence_type,
                    "confidence": e.confidence,
                    "source": e.source,
                }
                for e in evidence[:settings.max_evidence_items]
            ],
            "promotion_sample": [
                {
                    "promotion_id": p.promotion_id,
                    "content_hash": p.content_hash,
                    "source_path": p.source_path,
                    "artifact_type": p.artifact_type,
                    "risk_level": p.risk_level,
                    "occurrence_ids": p.occurrence_ids,
                }
                for p in promotions[:settings.max_promotion_candidates]
            ],
        }

        await self.emit_event(job, "pipeline_ready_for_promotion", {
            "job_id": job.job_id,
            "promotion_count": len(promotions),
            "decision_required": bool(promotions),
            "publication_enabled": publication_enabled,
            "publication_authority": "ReviewService",
        })

        await self.report_progress(
            percent=100.0,
            message=f"Reviewed {len(evidence)} evidence items, {len(promotions)} promotion candidates",
        )

    def _compile_evidence(
        self,
        job: JobRecord,
        discovery: dict,
        fingerprinting: dict,
        analysis: dict,
        extraction: dict,
    ) -> list[CompatibilityEvidenceRecord]:
        """Compile a bounded legacy projection from phase metadata."""
        evidence: list[CompatibilityEvidenceRecord] = []

        # Evidence: files discovered
        if discovery.get("total_files", 0) > 0:
            evidence.append(CompatibilityEvidenceRecord(
                evidence_id=f"disc-{job.job_id}-001",
                job_id=job.job_id,
                observation=f"Discovered {discovery['total_files']} files ({discovery['total_bytes']} bytes)",
                evidence_type="observed_fact",
                confidence=1.0,
                source="reconnaissance",
            ))

        # Evidence: archives found
        if discovery.get("archive_count", 0) > 0:
            evidence.append(CompatibilityEvidenceRecord(
                evidence_id=f"arch-{job.job_id}-001",
                job_id=job.job_id,
                observation=f"Found {discovery['archive_count']} archive(s)",
                evidence_type="observed_fact",
                confidence=1.0,
                source="reconnaissance",
            ))

        # Evidence: duplicates detected
        if fingerprinting.get("duplicates", 0) > 0:
            evidence.append(CompatibilityEvidenceRecord(
                evidence_id=f"dup-{job.job_id}-001",
                job_id=job.job_id,
                observation=f"Detected {fingerprinting['duplicates']} duplicate file(s)",
                evidence_type="inferred_relationship",
                confidence=0.95,
                source="fingerprinting",
            ))

        # Evidence: risky files
        risky = discovery.get("risky_files", [])
        if risky:
            evidence.append(CompatibilityEvidenceRecord(
                evidence_id=f"risk-{job.job_id}-001",
                job_id=job.job_id,
                observation=f"Found {len(risky)} file(s) with risk flags",
                evidence_type="classification_hypothesis",
                confidence=0.8,
                source="reconnaissance",
            ))

        # Evidence: extraction errors
        errors = extraction.get("errors", [])
        if errors:
            evidence.append(CompatibilityEvidenceRecord(
                evidence_id=f"err-{job.job_id}-001",
                job_id=job.job_id,
                observation=f"Encountered {len(errors)} extraction error(s)",
                evidence_type="observed_fact",
                confidence=1.0,
                source="extraction",
                related_evidence=[f"arch-{job.job_id}-001"],
            ))

        return evidence

    def _compile_promotion_candidates(
        self,
        job: JobRecord,
        discovery: dict,
        fingerprinting: dict,
        analysis: dict,
    ) -> list[PromotionRecord]:
        """Identify artifacts suitable for promotion."""
        import uuid

        candidates = []
        content_ids = fingerprinting.get("content_ids", [])
        for i, content_id in enumerate(content_ids):
            candidate = PromotionRecord(
                promotion_id=str(uuid.uuid4()),
                job_id=job.job_id,
                content_hash=content_id,
                source_path="",
                artifact_type="file",
                risk_level="reviewed",
                evidence=[f"disc-{job.job_id}-001"],
                occurrence_ids=list(fingerprinting.get("occurrence_ids", {}).get(content_id, [])),
            )
            candidates.append(candidate)

        return candidates


def create_handler(intake_store: StateStore | None = None) -> ReviewPhase:
    """Create a review phase handler."""
    return ReviewPhase(intake_store=intake_store)
