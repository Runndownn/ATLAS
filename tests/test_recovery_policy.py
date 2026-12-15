"""Adversarial tests for deterministic retry and operation idempotency."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from atlas.core.coordinator import RetryCoordinator
from atlas.core.job_store import JobRecord
from atlas.core.lifecycle import LifecycleCoordinator
from atlas.errors import AtlasError, AtlasErrorCategory
from atlas.models.attempts import AttemptRecord, AttemptState, PhaseRunRecord
from atlas.models.states import PhaseState, StateEntity, TransitionCommand, TransitionReason
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.recovery.idempotency import (
    IdempotencyIdentity,
    IdempotencyService,
    ReservationDisposition,
)
from atlas.recovery.policy import RetryDisposition, RetryPolicy, RetryPolicyResolver


UTC_START = datetime(2026, 1, 1, tzinfo=UTC)


def _policy(**overrides: object) -> RetryPolicy:
    values: dict[str, object] = {
        "max_attempts": 4,
        "retry_budget": 3,
        "total_deadline_seconds": 120.0,
        "attempt_timeout_seconds": 30.0,
        "backoff_initial_seconds": 2.0,
        "backoff_multiplier": 2.0,
        "backoff_max_seconds": 20.0,
        "jitter_ratio": 0.25,
    }
    values.update(overrides)
    return RetryPolicy(**values)


def _key() -> str:
    return "atlas-idem-v1-" + ("a" * 64)


def test_retry_truth_table_is_conservative_and_versioned() -> None:
    resolver = RetryPolicyResolver()
    policy = _policy()

    retry = resolver.decide(
        operation_id="phase:reconnaissance",
        error=OSError("dependency unavailable"),
        attempt_number=1,
        started_at=UTC_START,
        now=UTC_START,
        policy=policy,
        idempotency_key=_key(),
    )
    assert retry.disposition == RetryDisposition.RETRY.value
    assert retry.semantics_id == "atlas.phase.reconnaissance"
    assert retry.next_eligible_at is not None

    terminal = resolver.decide(
        operation_id="phase:reconnaissance",
        error=ValueError("invalid input"),
        attempt_number=1,
        started_at=UTC_START,
        now=UTC_START,
        policy=policy,
        idempotency_key=_key(),
    )
    assert terminal.disposition == RetryDisposition.TERMINAL.value

    unknown = AtlasError(
        code="external.unknown",
        category=AtlasErrorCategory.UNKNOWN_EXTERNAL_OUTCOME,
        message="external outcome is not verified",
        operation_id="phase:reconnaissance",
    )
    blocked = resolver.decide(
        operation_id="phase:reconnaissance",
        error=unknown,
        attempt_number=1,
        started_at=UTC_START,
        now=UTC_START,
        policy=policy,
        idempotency_key=_key(),
    )
    assert blocked.disposition == RetryDisposition.BLOCKED.value

    reconciled = resolver.decide(
        operation_id="phase:controlled_extraction",
        error=unknown,
        attempt_number=1,
        started_at=UTC_START,
        now=UTC_START,
        policy=policy,
        idempotency_key=_key(),
    )
    assert reconciled.disposition == RetryDisposition.RECONCILIATION_REQUIRED.value

    assert resolver.decide(
        operation_id="phase:reconnaissance",
        error=OSError("unavailable"),
        attempt_number=4,
        started_at=UTC_START,
        now=UTC_START,
        policy=policy,
        idempotency_key=_key(),
    ).disposition == RetryDisposition.EXHAUSTED.value
    assert resolver.decide(
        operation_id="phase:reconnaissance",
        error=OSError("unavailable"),
        attempt_number=1,
        started_at=UTC_START,
        now=UTC_START + timedelta(seconds=120),
        policy=policy,
        idempotency_key=_key(),
    ).disposition == RetryDisposition.EXHAUSTED.value


def test_backoff_jitter_is_deterministic_and_bounded() -> None:
    resolver = RetryPolicyResolver()
    policy = _policy(backoff_max_seconds=7.0, jitter_ratio=1.0)
    values = [
        resolver.backoff_seconds(policy=policy, operation_id="phase:reconnaissance", attempt_number=number, idempotency_key=_key())
        for number in range(1, 100)
    ]
    assert values == [
        resolver.backoff_seconds(policy=policy, operation_id="phase:reconnaissance", attempt_number=number, idempotency_key=_key())
        for number in range(1, 100)
    ]
    assert all(0.0 <= value <= policy.backoff_max_seconds for value in values)

    first = resolver.decide(
        operation_id="phase:reconnaissance",
        error=TimeoutError(),
        attempt_number=1,
        started_at=UTC_START,
        now=UTC_START,
        policy=policy,
        idempotency_key=_key(),
    )
    second = resolver.decide(
        operation_id="phase:reconnaissance",
        error=TimeoutError("different process text"),
        attempt_number=1,
        started_at=UTC_START,
        now=UTC_START,
        policy=policy,
        idempotency_key=_key(),
    )
    assert first.delay_seconds == second.delay_seconds
    assert first.decision_digest == second.decision_digest


def test_controls_and_clock_regression_precede_sleep() -> None:
    resolver = RetryPolicyResolver()
    policy = _policy()
    paused = resolver.decide(
        operation_id="phase:reconnaissance",
        error=OSError(),
        attempt_number=1,
        started_at=UTC_START,
        now=UTC_START,
        policy=policy,
        pause_requested=True,
        idempotency_key=_key(),
    )
    cancelled = resolver.decide(
        operation_id="phase:reconnaissance",
        error=OSError(),
        attempt_number=1,
        started_at=UTC_START,
        now=UTC_START,
        policy=policy,
        pause_requested=True,
        cancellation_requested=True,
        idempotency_key=_key(),
    )
    regressed = resolver.decide(
        operation_id="phase:reconnaissance",
        error=OSError(),
        attempt_number=1,
        started_at=UTC_START,
        now=UTC_START - timedelta(seconds=1),
        policy=policy,
        idempotency_key=_key(),
    )
    assert paused.disposition == RetryDisposition.PAUSED.value
    assert cancelled.disposition == RetryDisposition.CANCELLED.value
    assert regressed.reason_code == "clock.regression"
    assert regressed.disposition == RetryDisposition.BLOCKED.value


def _identity() -> IdempotencyIdentity:
    return IdempotencyIdentity(
        operation_id="content:cas_write",
        operation_version="1.0.0",
        job_id="job-idempotency",
        phase_run_id="phase-idempotency",
        input_digest="input-digest",
        config_digest="config-digest",
        immutable_inputs={"content_digest": "c" * 64},
        semantics_id="atlas.content.cas_write",
        semantics_version="1.0.0",
        semantics_digest="b" * 64,
    )


@pytest.mark.asyncio
async def test_concurrent_idempotency_reservation_and_canonical_replay(tmp_path: Path) -> None:
    database = tmp_path / "idempotency.sqlite3"
    first = SQLiteStateStore(database, busy_timeout_ms=1000)
    second = SQLiteStateStore(database, busy_timeout_ms=1000)
    await first.connect()
    await second.connect()
    identity = _identity()
    service_first = IdempotencyService(first)
    service_second = IdempotencyService(second)
    now = UTC_START

    async def reserve(service: IdempotencyService, store: SQLiteStateStore, owner: str):
        async with store.transaction() as transaction:
            return await service.reserve(
                idempotency_key=identity.key,
                operation_id=identity.operation_id,
                operation_version=identity.operation_version,
                identity_digest=identity.identity_digest,
                owner_id=owner,
                now=now,
                lease_expires_at=now + timedelta(minutes=5),
                transaction=transaction,
            )

    reservations = await asyncio.gather(
        reserve(service_first, first, "owner-a"),
        reserve(service_second, second, "owner-b"),
    )
    assert sorted(item.disposition for item in reservations) == [
        ReservationDisposition.IN_PROGRESS.value,
        ReservationDisposition.RESERVED.value,
    ]
    winner = next(item for item in reservations if item.reserved)
    winner_service = service_first if winner.record.owner_id == "owner-a" else service_second
    winner_store = first if winner.record.owner_id == "owner-a" else second
    async with winner_store.transaction() as transaction:
        finalized = await winner_service.finalize(
            idempotency_key=identity.key,
            identity_digest=identity.identity_digest,
            owner_id=winner.record.owner_id,
            result_digest="d" * 64,
            result_payload={"content_digest": "c" * 64},
            now=now + timedelta(seconds=1),
            transaction=transaction,
        )
    assert finalized.result_digest == "d" * 64

    async with first.transaction() as transaction:
        replay = await service_first.reserve(
            idempotency_key=identity.key,
            operation_id=identity.operation_id,
            operation_version=identity.operation_version,
            identity_digest=identity.identity_digest,
            owner_id="new-owner",
            now=now + timedelta(seconds=2),
            transaction=transaction,
        )
    assert replay.replayed
    assert replay.record.result_payload == {"content_digest": "c" * 64}
    await first.close()
    await second.close()


@pytest.mark.asyncio
async def test_timeout_commit_race_requires_reconciliation_before_replay(tmp_path: Path) -> None:
    store = SQLiteStateStore(tmp_path / "timeout-race.sqlite3")
    await store.connect()
    identity = _identity()
    service = IdempotencyService(store)
    async with store.transaction() as transaction:
        reservation = await service.reserve(
            idempotency_key=identity.key,
            operation_id=identity.operation_id,
            operation_version=identity.operation_version,
            identity_digest=identity.identity_digest,
            owner_id="original-owner",
            now=UTC_START,
            lease_expires_at=UTC_START + timedelta(seconds=1),
            transaction=transaction,
        )
    assert reservation.reserved

    # A timeout/lease expiry is not proof that the external operation did not
    # commit.  A new worker is denied a second effect rather than reclaiming.
    async with store.transaction() as transaction:
        conflict = await service.reserve(
            idempotency_key=identity.key,
            operation_id=identity.operation_id,
            operation_version=identity.operation_version,
            identity_digest=identity.identity_digest,
            owner_id="replacement-owner",
            now=UTC_START + timedelta(seconds=2),
            transaction=transaction,
        )
    assert conflict.conflict

    # The original owner can still record the canonical result observed after
    # the timeout; the next duplicate receives that result as a replay.
    async with store.transaction() as transaction:
        await service.finalize(
            idempotency_key=identity.key,
            identity_digest=identity.identity_digest,
            owner_id="original-owner",
            result_digest="e" * 64,
            result_payload={"committed": True},
            now=UTC_START + timedelta(seconds=3),
            transaction=transaction,
        )
    async with store.transaction() as transaction:
        replay = await service.reserve(
            idempotency_key=identity.key,
            operation_id=identity.operation_id,
            operation_version=identity.operation_version,
            identity_digest=identity.identity_digest,
            owner_id="third-owner",
            now=UTC_START + timedelta(seconds=4),
            transaction=transaction,
        )
    assert replay.replayed
    assert replay.record.result_digest == "e" * 64
    await store.close()


async def _seed_retry_store(store: SQLiteStateStore) -> None:
    job = JobRecord(
        job_id="retry-job",
        root_id="retry-root",
        source_path="./source",
        status="running",
        lifecycle_state="running",
    )
    phase = PhaseRunRecord(
        phase_run_id="retry-phase",
        job_id=job.job_id,
        phase="reconnaissance",
        ordinal=0,
        input_digest="input",
        config_digest="config",
        policy_digest="policy",
        state=PhaseState.RUNNING,
    )
    attempt = AttemptRecord(
        attempt_id="retry-attempt-1",
        phase_run_id=phase.phase_run_id,
        job_id=job.job_id,
        ordinal=1,
        backend_id="test",
        fencing_token="retry-fence-1",
        input_digest="input",
        config_digest="config",
        policy_digest="policy",
        state=AttemptState.FAILED,
    )
    async with store.transaction() as transaction:
        await store.jobs.create(job, transaction=transaction)
        await store.phase_runs.create(phase, transaction=transaction)
        await store.attempts.create(attempt, transaction=transaction)


@pytest.mark.asyncio
async def test_retry_schedule_creates_one_successor_and_survives_restart(tmp_path: Path) -> None:
    database = tmp_path / "retry.sqlite3"
    store = SQLiteStateStore(database)
    await store.connect()
    await _seed_retry_store(store)
    policy = _policy(backoff_initial_seconds=1.0, backoff_max_seconds=1.0, jitter_ratio=0.0)
    coordinator = RetryCoordinator(store)
    result = await coordinator.schedule_retry(
        job_id="retry-job",
        phase_run_id="retry-phase",
        predecessor_attempt_id="retry-attempt-1",
        operation_id="phase:reconnaissance",
        error=OSError("temporary"),
        started_at=UTC_START,
        now=UTC_START,
        policy=policy,
    )
    assert result.created
    assert result.schedule is not None
    assert result.successor_attempt is not None
    assert result.successor_attempt.predecessor_attempt_id == "retry-attempt-1"
    assert (await store.attempts.get("retry-attempt-1")).successor_attempt_id == result.successor_attempt.attempt_id
    await store.close()

    reopened = SQLiteStateStore(database)
    await reopened.connect()
    persisted = await reopened.retry_schedules.get(result.schedule.schedule_id)
    assert persisted is not None
    assert persisted.decision_digest == result.schedule.decision_digest
    assert await reopened.retry_schedules.list_due(now=UTC_START + timedelta(seconds=2)) == [persisted]
    claimed_attempt = await RetryCoordinator(reopened).claim_due_retry(
        persisted.schedule_id,
        owner_id="worker-1",
        now=UTC_START + timedelta(seconds=2),
    )
    assert claimed_attempt is not None
    assert claimed_attempt.state == AttemptState.RUNNING.value
    assert (await reopened.retry_schedules.get(persisted.schedule_id)).state == "claimed"
    await reopened.close()


@pytest.mark.asyncio
async def test_retry_can_opt_into_durable_attempt_claims() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    await _seed_retry_store(store)
    scheduled = await RetryCoordinator(store).schedule_retry(
        job_id="retry-job",
        phase_run_id="retry-phase",
        predecessor_attempt_id="retry-attempt-1",
        operation_id="phase:reconnaissance",
        error=OSError("temporary"),
        started_at=UTC_START,
        now=UTC_START,
        policy=_policy(backoff_initial_seconds=1.0, backoff_max_seconds=1.0, jitter_ratio=0.0),
    )
    assert scheduled.schedule is not None
    claimed = await RetryCoordinator(store).claim_due_retry_with_claim(
        scheduled.schedule.schedule_id,
        owner_id="worker-durable",
        now=UTC_START + timedelta(seconds=2),
        lease_seconds=30,
    )
    assert claimed is not None
    assert claimed.attempt.state == AttemptState.RUNNING.value
    assert claimed.claim.owner_id == "worker-durable"
    assert (await store.claims.get_active_for_attempt(claimed.attempt.attempt_id)).claim_id == claimed.claim.claim_id
    await store.close()


@pytest.mark.asyncio
async def test_pause_and_cancellation_are_not_lost_while_retry_waits() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    await _seed_retry_store(store)
    result = await RetryCoordinator(store).schedule_retry(
        job_id="retry-job",
        phase_run_id="retry-phase",
        predecessor_attempt_id="retry-attempt-1",
        operation_id="phase:reconnaissance",
        error=OSError("temporary"),
        started_at=UTC_START,
        now=UTC_START,
        policy=_policy(backoff_initial_seconds=1.0, backoff_max_seconds=1.0, jitter_ratio=0.0),
    )
    assert result.schedule is not None
    lifecycle = LifecycleCoordinator(store)
    await lifecycle.transition(
        TransitionCommand(
            entity=StateEntity.JOB,
            entity_id="retry-job",
            current="running",
            requested="pause_requested",
            reason=TransitionReason.PAUSE_REQUESTED,
            evidence_refs=("pause-request",),
            correlation_id="pause-request",
        )
    )
    await lifecycle.transition(
        TransitionCommand(
            entity=StateEntity.JOB,
            entity_id="retry-job",
            current="pause_requested",
            requested="paused",
            reason=TransitionReason.CHECKPOINT_REACHED,
            evidence_refs=("pause-checkpoint",),
            correlation_id="pause-checkpoint",
            expected_version=1,
        )
    )
    assert await RetryCoordinator(store).claim_due_retry(
        result.schedule.schedule_id,
        owner_id="worker",
        now=UTC_START + timedelta(seconds=2),
    ) is None
    assert (await store.retry_schedules.get(result.schedule.schedule_id)).state == "scheduled"

    await lifecycle.transition(
        TransitionCommand(
            entity=StateEntity.JOB,
            entity_id="retry-job",
            current="paused",
            requested="cancel_requested",
            reason=TransitionReason.CANCEL_REQUESTED,
            evidence_refs=("cancel-request",),
            correlation_id="cancel-request",
            expected_version=2,
        )
    )
    await lifecycle.transition(
        TransitionCommand(
            entity=StateEntity.JOB,
            entity_id="retry-job",
            current="cancel_requested",
            requested="cancelled",
            reason=TransitionReason.CANCEL_REQUESTED,
            evidence_refs=("cancelled",),
            correlation_id="cancelled",
            expected_version=3,
        )
    )
    assert await RetryCoordinator(store).claim_due_retry(
        result.schedule.schedule_id,
        owner_id="worker",
        now=UTC_START + timedelta(seconds=2),
    ) is None
    assert (await store.retry_schedules.get(result.schedule.schedule_id)).state == "cancelled"
    await store.close()
