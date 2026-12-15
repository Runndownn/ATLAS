"""Exact-key structural reuse and durable use provenance contracts."""

from __future__ import annotations

import asyncio
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from atlas.artifacts import (
    StructuralReuseDecision,
    StructuralReusePolicy,
    StructuralReuseRecord,
    StructuralReport,
    SourceAccessPolicy,
    SourceProvider,
    SourceRoot,
)
from atlas.artifacts.identity import ContentIdentityService
from atlas.core.job_store import JobRecord
from atlas.core.orchestrator import PipelineConfig, PipelinePhase
from atlas.core.runtime import AtlasRuntime
from atlas.intake import accept_generation, build_intake_generation
from atlas.models.attempts import AttemptRecord, PhaseRunRecord
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.safety.archive_safety import ArchiveSafetyService


@pytest.mark.asyncio
async def test_exact_reuse_records_current_attempt_and_rejects_key_drift(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    archive = source / "bundle.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("payload.txt", b"stable payload")

    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        root = SourceRoot(
            source_root_id="reuse-root",
            provider_type=SourceProvider.LOCAL_FILESYSTEM,
            normalized_locator=str(source),
            allowed_root_policy=SourceAccessPolicy(max_entries=32),
        )
        built = await build_intake_generation(store, root, generation_id="reuse-generation")
        generation = await accept_generation(store, built.generation.generation_id)
        occurrence = next(item for item in await store.intake.list_occurrences(generation.generation_id) if item.relative_path == "bundle.zip")
        fingerprint = await ContentIdentityService(store).hash_occurrence(
            root,
            occurrence,
            attempt_id="reuse-fingerprint",
            config_digest="fingerprint-config",
        )
        assert fingerprint.identity is not None

        inspection = ArchiveSafetyService().inspect_occurrence(root, occurrence)
        report = StructuralReport.from_inspection(
            inspection,
            parent_content_id=fingerprint.identity.content_id,
            config_digest="b" * 64,
            policy_digest="c" * 64,
        )
        async with store.transaction() as transaction:
            await store.structures.append(report, transaction=transaction)

        job, phase, attempt = await _execution(store, source, ordinal=1)
        policy = StructuralReusePolicy()
        result = await policy.find_reusable(
            store,
            parent_content_id=fingerprint.identity.content_id,
            occurrence_id=occurrence.occurrence_id,
            generation_id=generation.generation_id,
            source_root_id=root.source_root_id,
            config_digest="b" * 64,
            policy_digest="c" * 64,
        )
        assert result.decision == StructuralReuseDecision.REUSED.value
        assert result.report is not None and result.report.report_id == report.report_id
        record = await policy.record_use(
            store,
            result,
            occurrence_id=occurrence.occurrence_id,
            generation_id=generation.generation_id,
            source_root_id=root.source_root_id,
            job_id=job.job_id,
            phase_run_id=phase.phase_run_id,
            attempt_id=attempt.attempt_id,
        )
        assert record.key.digest == result.key.digest
        assert await policy.record_use(
            store,
            result,
            occurrence_id=occurrence.occurrence_id,
            generation_id=generation.generation_id,
            source_root_id=root.source_root_id,
            job_id=job.job_id,
            phase_run_id=phase.phase_run_id,
            attempt_id=attempt.attempt_id,
        ) == record
        assert await store.reuses.list_by_report(report.report_id) == [record]
        assert StructuralReuseRecord.from_dict(record.to_dict()) == record

        mismatch = await policy.find_reusable(
            store,
            parent_content_id=fingerprint.identity.content_id,
            occurrence_id=occurrence.occurrence_id,
            generation_id=generation.generation_id,
            source_root_id=root.source_root_id,
            config_digest="d" * 64,
            policy_digest="c" * 64,
        )
        assert mismatch.decision == StructuralReuseDecision.MISS.value

        nondeterministic_policy = StructuralReusePolicy(deterministic=False)
        ineligible = await nondeterministic_policy.find_reusable(
            store,
            parent_content_id=fingerprint.identity.content_id,
            occurrence_id=occurrence.occurrence_id,
            generation_id=generation.generation_id,
            source_root_id=root.source_root_id,
            config_digest="b" * 64,
            policy_digest="c" * 64,
        )
        assert ineligible.decision == StructuralReuseDecision.INELIGIBLE.value
        assert await store.reuses.list_by_attempt(attempt.attempt_id) == [record]
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_pipeline_reuses_exact_report_across_distinct_jobs(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    with zipfile.ZipFile(source / "bundle.zip", "w") as bundle:
        bundle.writestr("payload.txt", b"stable integration payload")

    runtime = AtlasRuntime(db_path=":memory:")
    await runtime.connect()
    try:
        jobs = []
        for ordinal in (1, 2):
            config = PipelineConfig(
                pipeline_id=f"reuse-integration-{ordinal}",
                name="reuse-integration",
                phases=list(PipelinePhase),
                source_path=str(source),
            )
            job = await runtime.orchestrator.start_pipeline(config)
            deadline = asyncio.get_running_loop().time() + 15.0
            while job.status not in {"completed", "error", "cancelled"}:
                await asyncio.sleep(0.05)
                job = await runtime.orchestrator.get_job(job.job_id)
                assert job is not None
                if asyncio.get_running_loop().time() > deadline:
                    pytest.fail("pipeline timed out")
            jobs.append(job)

        first_report = jobs[0].metadata["structural_discovery"]["reports"][0]
        second_report = jobs[1].metadata["structural_discovery"]["reports"][0]
        provenance = await runtime.job_store.state_store.reuses.list_by_report(first_report["report_id"])
        assert all(job.status.value == "completed" for job in jobs)
        assert first_report["report_id"] == second_report["report_id"]
        assert second_report["reused"] is True
        assert second_report["reuse_id"]
        assert len(provenance) == 1
        assert provenance[0].job_id == jobs[1].job_id
    finally:
        await runtime.close()


async def _execution(store: SQLiteStateStore, source: Path, *, ordinal: int) -> tuple[JobRecord, PhaseRunRecord, AttemptRecord]:
    job = JobRecord.create(str(source))
    async with store.transaction() as transaction:
        await store.jobs.create(job, transaction=transaction)
    phase = PhaseRunRecord(
        phase_run_id=f"reuse-phase-{ordinal}-{uuid4().hex}",
        job_id=job.job_id,
        phase="structural_discovery",
        ordinal=ordinal,
        input_digest="a" * 64,
        config_digest="b" * 64,
        policy_digest="c" * 64,
        created_at=datetime.now(UTC),
    )
    async with store.transaction() as transaction:
        await store.phase_runs.create(phase, transaction=transaction)
    attempt = AttemptRecord(
        attempt_id=f"reuse-attempt-{ordinal}-{uuid4().hex}",
        phase_run_id=phase.phase_run_id,
        job_id=job.job_id,
        ordinal=1,
        backend_id="builtin",
        fencing_token=f"reuse-fence-{uuid4().hex}",
        input_digest=phase.input_digest,
        config_digest=phase.config_digest,
        policy_digest=phase.policy_digest,
    )
    async with store.transaction() as transaction:
        await store.attempts.create(attempt, transaction=transaction)
    return job, phase, attempt
