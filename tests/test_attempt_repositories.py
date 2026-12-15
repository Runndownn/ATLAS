"""Durable phase-run, attempt, and append-only outcome repository tests."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from atlas.core.job_store import JobRecord
from atlas.core.lifecycle import LifecycleCoordinator
from atlas.models import AttemptOutcomeRecord, AttemptRecord, AttemptState, PhaseRunRecord, PhaseState, record_dict
from atlas.models import StateEntity, TransitionCommand, TransitionReason
from atlas.persistence.sqlite import SQLiteStateStore


async def _seed_phase_run(store: SQLiteStateStore, *, job_id: str = "job-1", phase_run_id: str = "run-1") -> tuple[JobRecord, PhaseRunRecord]:
    job = JobRecord(job_id=job_id, root_id=f"root-{job_id}", source_path="./source")
    phase_run = PhaseRunRecord(
        phase_run_id=phase_run_id,
        job_id=job.job_id,
        phase="reconnaissance",
        ordinal=0,
        input_digest="input-digest",
        config_digest="config-digest",
        policy_digest="policy-digest",
    )
    async with store.transaction() as transaction:
        await store.jobs.create(job, transaction=transaction)
        await store.phase_runs.create(phase_run, transaction=transaction)
    return job, phase_run


def _attempt(*, job_id: str = "job-1", phase_run_id: str = "run-1", attempt_id: str = "attempt-1", ordinal: int = 1, fencing_token: str = "fence-1") -> AttemptRecord:
    return AttemptRecord(
        attempt_id=attempt_id,
        phase_run_id=phase_run_id,
        job_id=job_id,
        ordinal=ordinal,
        backend_id="inprocess",
        fencing_token=fencing_token,
        input_digest="input-digest",
        config_digest="config-digest",
        policy_digest="policy-digest",
        plugin_id="atlas.test",
        plugin_version="1.0",
    )


@pytest.mark.asyncio
async def test_phase_runs_attempts_and_outcomes_preserve_identity_and_lineage():
    store = SQLiteStateStore(":memory:")
    await store.connect()
    job, phase_run = await _seed_phase_run(store)
    attempt = _attempt()
    outcome = AttemptOutcomeRecord(
        outcome_id="outcome-1",
        attempt_id=attempt.attempt_id,
        phase_run_id=attempt.phase_run_id,
        job_id=job.job_id,
        sequence=1,
        state=AttemptState.SUCCEEDED,
        checkpoint_ref="checkpoint-1",
        result_digest="result-digest",
        evidence_digest="evidence-digest",
    )

    async with store.transaction() as transaction:
        await store.attempts.create(attempt, transaction=transaction)
        await store.attempts.append_outcome(outcome, transaction=transaction)

    assert await store.phase_runs.get(phase_run.phase_run_id) == phase_run
    assert await store.phase_runs.list(job.job_id) == [phase_run]
    assert await store.phase_runs.legacy_status(phase_run.phase_run_id) == "pending"
    assert await store.attempts.get(attempt.attempt_id) == attempt
    assert await store.attempts.list(phase_run.phase_run_id) == [attempt]
    assert await store.attempts.list_outcomes(attempt.attempt_id) == [outcome]

    second_outcome = AttemptOutcomeRecord(
        outcome_id="outcome-2",
        attempt_id=attempt.attempt_id,
        phase_run_id=attempt.phase_run_id,
        job_id=job.job_id,
        sequence=2,
        state=AttemptState.SUCCEEDED,
        result_digest="result-digest-2",
    )
    async with store.transaction() as transaction:
        await store.attempts.append_outcome(second_outcome, transaction=transaction)
    assert (await store.attempts.get(attempt.attempt_id)).fencing_token == "fence-1"
    assert [item.sequence for item in await store.attempts.list_outcomes(attempt.attempt_id)] == [1, 2]

    serialized = record_dict(attempt)
    assert serialized["fencing_token"] == "fence-1"
    assert "payload" not in serialized

    coordinator = LifecycleCoordinator(store)
    await coordinator.transition(
        TransitionCommand(
            entity=StateEntity.PHASE,
            entity_id=phase_run.phase_run_id,
            current=PhaseState.PENDING,
            requested=PhaseState.RUNNING,
            reason=TransitionReason.WORKER_CLAIMED,
            correlation_id="phase-start",
        )
    )
    await coordinator.transition(
        TransitionCommand(
            entity=StateEntity.PHASE,
            entity_id=phase_run.phase_run_id,
            current=PhaseState.RUNNING,
            requested=PhaseState.SUCCEEDED,
            reason=TransitionReason.SUCCESS,
            expected_version=1,
            correlation_id="phase-success",
            evidence_refs=(phase_run.phase_run_id,),
        )
    )
    completed = await store.phase_runs.get(phase_run.phase_run_id)
    assert completed.state == PhaseState.SUCCEEDED.value
    assert completed.state_version == 2
    assert await store.phase_runs.legacy_status(phase_run.phase_run_id) == "completed"
    await store.close()


@pytest.mark.asyncio
async def test_attempt_constraints_enforce_fencing_ordinals_and_composite_ownership():
    store = SQLiteStateStore(":memory:")
    await store.connect()
    job, phase_run = await _seed_phase_run(store)
    first = _attempt()
    async with store.transaction() as transaction:
        await store.attempts.create(first, transaction=transaction)
        await store.attempts.append_outcome(
            AttemptOutcomeRecord(
                outcome_id="outcome-immutable",
                attempt_id=first.attempt_id,
                phase_run_id=phase_run.phase_run_id,
                job_id=job.job_id,
                sequence=1,
                state=AttemptState.RUNNING,
            ),
            transaction=transaction,
        )

    with pytest.raises(sqlite3.IntegrityError):
        async with store.transaction() as transaction:
            await store.attempts.create(_attempt(attempt_id="attempt-duplicate", fencing_token="fence-2"), transaction=transaction)

    with pytest.raises(sqlite3.IntegrityError):
        async with store.transaction() as transaction:
            await store.attempts.create(_attempt(attempt_id="attempt-duplicate-fence", ordinal=2), transaction=transaction)

    with pytest.raises(sqlite3.IntegrityError):
        async with store.transaction() as transaction:
            await store.attempts.create(_attempt(attempt_id="attempt-cross-job", job_id="job-2", ordinal=2, fencing_token="fence-3"), transaction=transaction)

    with pytest.raises(sqlite3.IntegrityError):
        async with store.transaction() as transaction:
            await store.attempts.create(_attempt(attempt_id="attempt-missing-run", phase_run_id="missing-run", ordinal=2, fencing_token="fence-4"), transaction=transaction)

    with pytest.raises(sqlite3.IntegrityError):
        async with store.transaction() as transaction:
            await store.attempts.append_outcome(
                AttemptOutcomeRecord(
                    outcome_id="outcome-missing-attempt",
                    attempt_id="missing-attempt",
                    phase_run_id=phase_run.phase_run_id,
                    job_id=job.job_id,
                    sequence=1,
                    state=AttemptState.FAILED,
                ),
                transaction=transaction,
            )

    with pytest.raises(sqlite3.IntegrityError):
        async with store.transaction():
            store._read_connection().execute(
                "UPDATE atlas_attempts SET backend_id = 'tampered' WHERE attempt_id = ?",
                (first.attempt_id,),
            )
    assert (await store.attempts.get(first.attempt_id)).backend_id == "inprocess"

    with pytest.raises(sqlite3.IntegrityError):
        async with store.transaction():
            store._read_connection().execute(
                "DELETE FROM atlas_attempt_outcomes WHERE attempt_id = ?",
                (first.attempt_id,),
            )
    await store.close()


@pytest.mark.asyncio
async def test_attempt_creation_rolls_back_on_process_loss_before_commit():
    store = SQLiteStateStore(":memory:")
    await store.connect()
    _, phase_run = await _seed_phase_run(store)

    with pytest.raises(RuntimeError, match="simulated process loss"):
        async with store.transaction() as transaction:
            await store.attempts.create(_attempt(), transaction=transaction)
            raise RuntimeError("simulated process loss")

    assert await store.attempts.get("attempt-1") is None
    assert await store.attempts.list(phase_run.phase_run_id) == []
    await store.close()


@pytest.mark.asyncio
async def test_concurrent_attempt_claims_have_one_durable_winner(tmp_path: Path):
    db_path = tmp_path / "claims.sqlite3"
    setup = SQLiteStateStore(db_path)
    await setup.connect()
    _, phase_run = await _seed_phase_run(setup)
    await setup.close()

    first_store = SQLiteStateStore(db_path, busy_timeout_ms=500)
    second_store = SQLiteStateStore(db_path, busy_timeout_ms=500)
    await first_store.connect()
    await second_store.connect()

    async def claim(store: SQLiteStateStore, attempt_id: str, fencing_token: str) -> str:
        try:
            async with store.transaction() as transaction:
                await store.attempts.create(
                    _attempt(attempt_id=attempt_id, fencing_token=fencing_token),
                    transaction=transaction,
                )
            return "committed"
        except sqlite3.IntegrityError:
            return "rejected"

    results = await asyncio.gather(
        claim(first_store, "attempt-a", "fence-a"),
        claim(second_store, "attempt-b", "fence-b"),
    )
    assert sorted(results) == ["committed", "rejected"]
    assert [item.attempt_id for item in await first_store.attempts.list(phase_run.phase_run_id)] in (["attempt-a"], ["attempt-b"])
    await second_store.close()
    await first_store.close()
