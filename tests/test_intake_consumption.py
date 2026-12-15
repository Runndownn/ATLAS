"""Proof that downstream runtime phases consume accepted occurrence IDs."""

from __future__ import annotations

import asyncio
import sqlite3
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from atlas.core.orchestrator import PipelineConfig, PipelinePhase
from atlas.core.runtime import AtlasRuntime
from atlas.core.job_store import JobRecord, PhaseRecord
from atlas.artifacts import ExtractionIntegrityError
from atlas.intake import IntakeError
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.phases.fingerprinting import FingerprintingPhase


@pytest.mark.asyncio
async def test_runtime_builds_once_and_downstream_metadata_is_occurrence_bound(tmp_path: Path) -> None:
    (tmp_path / "document.txt").write_text("durable input", encoding="utf-8")
    (tmp_path / "duplicate-a.txt").write_text("same durable bytes", encoding="utf-8")
    (tmp_path / "duplicate-b.txt").write_text("same durable bytes", encoding="utf-8")
    with zipfile.ZipFile(tmp_path / "bundle.zip", "w") as archive:
        archive.writestr("member.txt", "archived input")
    runtime = AtlasRuntime(db_path=":memory:")
    await runtime.connect()
    discovery_calls = 0
    original_discover = runtime.filesystem_discovery.discover

    def counted_discover(path):
        nonlocal discovery_calls
        discovery_calls += 1
        return original_discover(path)

    runtime.filesystem_discovery.discover = counted_discover
    try:
        job = await runtime.orchestrator.start_pipeline(
            PipelineConfig(
                pipeline_id="occurrence-bound-runtime",
                name="occurrence-bound-runtime",
                phases=list(PipelinePhase),
                source_path=str(tmp_path),
            )
        )
        deadline = asyncio.get_event_loop().time() + 10.0
        while True:
            await asyncio.sleep(0.1)
            job = await runtime.orchestrator.get_job(job.job_id)
            if job.status in {"completed", "error", "cancelled"}:
                break
            if asyncio.get_event_loop().time() > deadline:
                pytest.fail("pipeline timed out")

        assert job.status == "completed"
        assert discovery_calls == 1
        intake = job.metadata["intake_generation"]
        assert intake["state"] == "accepted"
        occurrence_ids = [
            occurrence_id
            for values in job.metadata["fingerprinting"]["occurrence_ids"].values()
            for occurrence_id in values
        ]
        assert occurrence_ids
        identity_status_counts = job.metadata["fingerprinting"]["identity_status_counts"]
        assert identity_status_counts["new"] >= 1
        assert identity_status_counts["known"] >= 1
        for occurrence_id in occurrence_ids:
            links = await runtime.job_store.state_store.content.list_occurrence_links(occurrence_id)
            assert len(links) == 1
            assert links[0].capture_status == "verified"
            assert links[0].content_id
        assert all(item.get("occurrence_id") for item in job.metadata["analysis"]["findings"])
        structural_reports = job.metadata["structural_discovery"]["reports"]
        assert structural_reports
        assert all(report["occurrence_id"] for report in structural_reports)
        assert all(report["durable"] for report in structural_reports)
        for report in structural_reports:
            durable = await runtime.job_store.state_store.structures.get(report["report_id"])
            assert durable is not None
            assert durable.members_loaded is False
            assert durable.member_count == report["member_count"]
        assert job.metadata["extraction"]["occurrence_ids"]
        extraction_record_ids = job.metadata["extraction"]["extraction_record_ids"]
        assert extraction_record_ids
        extraction_store = runtime.job_store.state_store.extractions
        extraction_record = await extraction_store.get(extraction_record_ids[0])
        assert extraction_record is not None
        assert extraction_record.status == "complete"
        assert extraction_record.cleanup_status == "complete"
        assert extraction_record.output_count == extraction_record.files_written == 1
        loaded = await extraction_store.get_with_outputs(extraction_record.extraction_id)
        assert loaded is not None
        _, output_manifest = loaded
        assert len(output_manifest) == 1
        output = output_manifest[0]
        assert await extraction_store.verify(extraction_record.extraction_id) == extraction_record
        assert await extraction_store.list_by_parent(extraction_record.parent_content_id) == [extraction_record]
        assert await extraction_store.list_by_attempt(extraction_record.attempt_id) == [extraction_record]
        assert await extraction_store.list_outputs_by_child(output.child_content_id) == [output]
        assert await extraction_store.list_outputs_by_derivation(output.derivation_id) == [output]
        with pytest.raises(ExtractionIntegrityError, match="conflicting evidence"):
            conflicting = replace(extraction_record, plan_digest="d" * 64, record_digest="")
            async with runtime.job_store.state_store.transaction() as transaction:
                await extraction_store.append(conflicting, output_manifest, transaction=transaction)
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            runtime.job_store.state_store._read_connection().execute(
                "UPDATE atlas_extraction_outputs SET output_relative_path = 'tampered' WHERE output_id = ?",
                (output.output_id,),
            )
        runtime.job_store.state_store._read_connection().rollback()
        assert all(
            occurrence_ids
            for occurrence_ids in (
                candidate["occurrence_ids"]
                for candidate in job.metadata["review"]["promotion_sample"]
            )
        )
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_canonical_phase_store_rejects_missing_intake_metadata(tmp_path: Path) -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        job = JobRecord.create(str(tmp_path))
        phase = FingerprintingPhase(intake_store=store)
        with pytest.raises(IntakeError, match="intake generation ID"):
            await phase.execute(
                job,
                PipelineConfig.default(str(tmp_path)),
                PhaseRecord(phase_id="phase", job_id=job.job_id, phase="fingerprinting"),
            )
    finally:
        await store.close()
