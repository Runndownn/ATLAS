"""Durable progress, projection, coalescing, and independent-reader tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from atlas.core.job_store import JobRecord
from atlas.models.attempts import AttemptRecord, PhaseRunRecord
from atlas.models.progress import ProgressAggregation, ProgressUpdate
from atlas.models.states import CANONICAL_PHASES, AttemptState, PhaseState
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.persistence.repositories.progress import ProgressWritePolicy
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.status.projection import PhaseProgressInput, project_job_progress


NOW = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)


async def _seed_execution(store: SQLiteStateStore, *, job_id: str = "job-progress") -> tuple[JobRecord, PhaseRunRecord, AttemptRecord]:
    job = JobRecord(job_id=job_id, root_id=f"root-{job_id}", source_path="/tmp/source")
    phase_run = PhaseRunRecord(
        phase_run_id=f"phase-run-{job_id}",
        job_id=job_id,
        phase="reconnaissance",
        ordinal=0,
        input_digest="input-digest",
        config_digest="config-digest",
        policy_digest="policy-digest",
        state=PhaseState.RUNNING,
    )
    attempt = AttemptRecord(
        attempt_id=f"attempt-{job_id}",
        phase_run_id=phase_run.phase_run_id,
        job_id=job_id,
        ordinal=1,
        backend_id="test",
        fencing_token=f"fence-{job_id}",
        input_digest=phase_run.input_digest,
        config_digest=phase_run.config_digest,
        policy_digest=phase_run.policy_digest,
        state=AttemptState.RUNNING,
    )
    async with store.transaction() as transaction:
        await store.jobs.create(job, transaction=transaction)
        await store.phase_runs.create(phase_run, transaction=transaction)
        await store.attempts.create(attempt, transaction=transaction)
    return job, phase_run, attempt


def test_job_projection_is_deterministic_and_terminal_success_is_exact() -> None:
    phases = [
        PhaseProgressInput("p-e", "deep_understanding", "running", percent=50),
        PhaseProgressInput("p-a", "reconnaissance", "succeeded", percent=20),
        PhaseProgressInput("p-b", "fingerprinting", "running", percent=25),
    ]
    first = project_job_progress("job-1", phases, projected_at=NOW)
    second = project_job_progress("job-1", list(reversed(phases)), projected_at=NOW)
    assert first == second
    assert first.percent == round((100 + 25 + 50) / 3, 6)
    assert project_job_progress(
        "job-1",
        [
            PhaseProgressInput(f"p-{phase.value}", phase.value, "succeeded", percent=0)
            for phase in CANONICAL_PHASES
        ],
        projected_at=NOW,
    ).percent == 100.0


@pytest.mark.asyncio
async def test_progress_is_durable_and_second_store_observes_it(tmp_path: Path) -> None:
    database = tmp_path / "progress.sqlite3"
    writer = SQLiteStateStore(database)
    reader = SQLiteStateStore(database)
    await writer.connect()
    await reader.connect()
    _, phase_run, attempt = await _seed_execution(writer)

    async with writer.transaction() as transaction:
        snapshot = await writer.progress.record(
            job_id="job-progress",
            phase_run_id=phase_run.phase_run_id,
            attempt_id=attempt.attempt_id,
            update=ProgressUpdate(percent=10, processed=10, total=100, reported_at=NOW),
            transaction=transaction,
        )
    observed = await reader.progress.get(phase_run.phase_run_id)
    projected_job = await reader.jobs.get("job-progress")
    assert observed == snapshot
    assert observed is not None
    assert observed.sequence == 1
    assert projected_job is not None
    assert projected_job.progress_percent == 10.0
    assert projected_job.progress_sequence == 1
    assert projected_job.progress_updated_at is not None

    await reader.close()
    await writer.close()


@pytest.mark.asyncio
async def test_progress_round_trip_preserves_aggregation_semantics() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    _, phase_run, attempt = await _seed_execution(store, job_id="job-aggregation")
    async with store.transaction() as transaction:
        written = await store.progress.record(
            job_id="job-aggregation",
            phase_run_id=phase_run.phase_run_id,
            attempt_id=attempt.attempt_id,
            update=ProgressUpdate(
                percent=20,
                processed=20,
                total=100,
                aggregation=ProgressAggregation.WEIGHTED_PHASE,
                reported_at=NOW,
            ),
            transaction=transaction,
        )
    observed = await store.progress.get(phase_run.phase_run_id)
    assert observed == written
    assert observed is not None
    assert observed.aggregation == ProgressAggregation.WEIGHTED_PHASE.value
    await store.close()


@pytest.mark.asyncio
async def test_progress_coalescing_bounds_high_frequency_writes_and_flushes_terminal(tmp_path: Path) -> None:
    database = tmp_path / "coalesced-progress.sqlite3"
    store = SQLiteStateStore(database)
    await store.connect()
    _, phase_run, attempt = await _seed_execution(store, job_id="job-coalesce")
    store._progress._write_policy = ProgressWritePolicy(
        min_interval_seconds=1.0,
        max_staleness_seconds=2.0,
        min_work_delta=100,
    )

    async with store.transaction() as transaction:
        for processed in range(1, 1001):
            await store.progress.record(
                job_id="job-coalesce",
                phase_run_id=phase_run.phase_run_id,
                attempt_id=attempt.attempt_id,
                update=ProgressUpdate(
                    percent=processed / 10,
                    processed=processed,
                    total=1000,
                    reported_at=NOW + timedelta(milliseconds=processed),
                ),
                transaction=transaction,
            )
        current = await store.progress.get(phase_run.phase_run_id)
        assert current is not None
        assert current.sequence < 1000

        terminal = await store.progress.record(
            job_id="job-coalesce",
            phase_run_id=phase_run.phase_run_id,
            attempt_id=attempt.attempt_id,
            update=ProgressUpdate(percent=100, processed=1000, total=1000, reported_at=NOW + timedelta(seconds=3)),
            transaction=transaction,
        )
        assert terminal.percent == 100
        assert terminal.processed == 1000
    await store.close()


@pytest.mark.asyncio
async def test_retry_generation_allows_explicit_reset_without_stale_generation_reuse() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    _, phase_run, attempt = await _seed_execution(store, job_id="job-retry")
    async with store.transaction() as transaction:
        await store.progress.record(
            job_id="job-retry",
            phase_run_id=phase_run.phase_run_id,
            attempt_id=attempt.attempt_id,
            update=ProgressUpdate(percent=80, processed=80, total=100, reported_at=NOW),
            transaction=transaction,
        )
        with pytest.raises(ValueError, match="higher retry generation"):
            await store.progress.record(
                job_id="job-retry",
                phase_run_id=phase_run.phase_run_id,
                attempt_id="new-attempt",
                retry_generation=0,
                update=ProgressUpdate(percent=1, processed=1, total=100, reported_at=NOW + timedelta(seconds=1)),
                transaction=transaction,
            )
    await store.close()


@pytest.mark.asyncio
async def test_progress_binding_failure_is_classified_and_does_not_create_partial_row() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    async with store.transaction() as transaction:
        with pytest.raises(PersistenceError) as error:
            await store.progress.record(
                job_id="missing-job",
                phase_run_id="missing-phase",
                attempt_id="missing-attempt",
                update=ProgressUpdate(percent=10, reported_at=NOW),
                transaction=transaction,
            )
        assert error.value.code is PersistenceErrorCode.CONSTRAINT
    assert await store.progress.get("missing-phase") is None
    await store.close()
