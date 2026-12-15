"""Crash/replay matrix coverage and multi-process restart proof."""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import subprocess
import sys
from pathlib import Path

import pytest

from tests.faults.crash_matrix.matrix import (
    MATRIX_SCHEMA_VERSION,
    build_matrix,
    fault_point_definitions,
    run_matrix,
    run_seeded_case,
    seed_then_crash,
)


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


def test_matrix_catalog_covers_all_phases_semantics_classes_and_fault_boundaries() -> None:
    cases = build_matrix()
    assert {item.phase for item in cases} == {
        "reconnaissance",
        "fingerprinting",
        "structural_discovery",
        "controlled_extraction",
        "deep_understanding",
        "review_promotion",
    }
    assert {item.operation_id for item in cases} >= {
        "legacy.unknown",
        "phase:reconnaissance",
        "phase:fingerprinting",
        "phase:structural_discovery",
        "phase:controlled_extraction",
        "phase:deep_understanding",
        "phase:review_promotion",
        "work:analyze",
        "content:cas_write",
        "publication:local_filesystem",
        "outbox:dispatch",
        "database:backup",
        "database:restore",
    }
    assert {item.semantics_class for item in cases} == {
        "pure_restartable",
        "checkpoint_resumable",
        "idempotent_side_effect",
        "externally_reconcilable_side_effect",
        "non_retriable_manual",
    }
    assert {item["id"] for item in fault_point_definitions()} <= {item.fault_point for item in cases}


@pytest.mark.asyncio
async def test_complete_matrix_repeats_every_case_and_emits_no_unknown_success() -> None:
    report = await run_matrix()
    payload = report.to_dict()
    assert payload["schema_version"] == MATRIX_SCHEMA_VERSION
    assert payload["summary"]["all_cases_passed"] is True
    assert payload["summary"]["total_cases"] == len(build_matrix())
    assert payload["summary"]["failed_cases"] == 0
    assert all(item["passed"] for item in payload["results"])
    assert all(not item["unknown_outcome_reported_as_success"] for item in payload["results"])
    assert all(item["duplicate_effect_count"] == 0 for item in payload["results"])
    serialized = report.to_json().lower()
    assert "source_path" not in serialized
    assert "fencing_token" not in serialized
    assert "password" not in serialized


def test_crash_then_restart_in_a_second_process_converges(tmp_path: Path) -> None:
    case = next(
        item
        for item in build_matrix()
        if item.lane == "phase"
        and item.operation_id == "phase:deep_understanding"
        and item.fault_point == "transaction.after_commit"
    )
    database = tmp_path / "crash-restart.sqlite3"
    context = multiprocessing.get_context("spawn")
    child = context.Process(target=seed_then_crash, args=(str(database), case))
    child.start()
    child.join(timeout=30)
    assert child.exitcode == 75
    result = asyncio.run(run_seeded_case(database, case))
    assert result.passed is True
    assert result.actual_disposition == "resume"
    assert result.newly_persisted_first == 1
    assert result.newly_persisted_repeat == 0
    assert result.newly_persisted_restart == 0


def test_matrix_script_emits_machine_readable_subset() -> None:
    case = next(
        item
        for item in build_matrix()
        if item.lane == "operation"
        and item.operation_id == "publication:local_filesystem"
        and item.fault_point == "publication.after_commit"
    )
    completed = subprocess.run(
        [sys.executable, "scripts/run_recovery_matrix.py", "--case-id", case.case_id],
        cwd=REPOSITORY_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["schema_version"] == MATRIX_SCHEMA_VERSION
    assert payload["summary"]["total_cases"] == 1
    assert payload["summary"]["all_cases_passed"] is True
    assert payload["results"][0]["actual_disposition"] == "reconciliation_required"
