"""Model-level invariants for immutable extraction records and manifests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from atlas.artifacts import (
    ExtractionCleanupStatus,
    ExtractionIntegrityError,
    ExtractionOutput,
    ExtractionRecord,
    ExtractionStatus,
    extraction_output_manifest_digest,
)


def test_zero_output_failure_is_round_trippable_and_explicit() -> None:
    created = datetime(2026, 11, 10, tzinfo=UTC)
    record = ExtractionRecord(
        extraction_id="extraction-zero",
        structural_report_id=None,
        plan_digest="a" * 64,
        parent_content_id=None,
        occurrence_id="occurrence-zero",
        attempt_id="attempt-zero",
        phase_run_id="phase-zero",
        job_id="job-zero",
        workspace_id="workspace-zero",
        status=ExtractionStatus.BLOCKED,
        cleanup_status=ExtractionCleanupStatus.COMPLETE,
        planned_members=0,
        members_seen=0,
        files_written=0,
        bytes_written=0,
        output_count=0,
        output_manifest_digest=extraction_output_manifest_digest(()),
        budget_start={"planned_members": 0},
        budget_end={"members_seen": 0, "files_written": 0, "bytes_written": 0},
        error_code="materialization.report_mismatch",
        error="no accepted structural report was available",
        created_at=created,
        completed_at=created + timedelta(seconds=1),
    )

    assert ExtractionRecord.from_dict(record.to_dict()) == record
    assert record.record_digest


def test_complete_record_cannot_publish_failure_state() -> None:
    created = datetime(2026, 11, 10, tzinfo=UTC)
    with pytest.raises(ExtractionIntegrityError, match="complete extraction records"):
        ExtractionRecord(
            extraction_id="extraction-invalid",
            structural_report_id="report-invalid",
            plan_digest="b" * 64,
            parent_content_id="sha256:" + "c" * 64,
            occurrence_id="occurrence-invalid",
            attempt_id="attempt-invalid",
            phase_run_id="phase-invalid",
            job_id="job-invalid",
            workspace_id="workspace-invalid",
            status=ExtractionStatus.COMPLETE,
            cleanup_status=ExtractionCleanupStatus.COMPLETE,
            planned_members=1,
            members_seen=1,
            files_written=0,
            bytes_written=0,
            output_count=0,
            output_manifest_digest=extraction_output_manifest_digest(()),
            budget_start={"planned_members": 1},
            budget_end={"members_seen": 1, "files_written": 0, "bytes_written": 0},
            error_code="extraction.error",
            error="retained failure",
            created_at=created,
            completed_at=created + timedelta(seconds=1),
        )


def test_large_failure_manifest_digest_is_deterministic_without_raw_content() -> None:
    outputs = tuple(
        ExtractionOutput(
            output_id=f"output-{index}",
            extraction_id="extraction-large",
            ordinal=index,
            output_relative_path=f"archives/000000/member-{index}.bin",
            size_bytes=0,
            sha256=None,
            derivation_id=f"derivation-{index}",
            status="partial",
            error_reason="member was not written",
        )
        for index in range(2048)
    )

    first = extraction_output_manifest_digest(outputs)
    second = extraction_output_manifest_digest(tuple(outputs))
    changed = extraction_output_manifest_digest((*outputs[:-1], ExtractionOutput(
        output_id="output-2047",
        extraction_id="extraction-large",
        ordinal=2047,
        output_relative_path="archives/000000/member-2047.bin",
        size_bytes=0,
        sha256=None,
        derivation_id="derivation-2047",
        status="failed",
        error_reason="member was not written",
    )))
    assert first == second
    assert first != changed
