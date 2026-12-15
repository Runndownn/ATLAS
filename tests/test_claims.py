"""Durable claim, lease, and claim-fenced lifecycle tests."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from atlas.core.job_store import JobRecord
from atlas.core.lifecycle import LifecycleCoordinator
from atlas.execution import ExecutionResourceBudget, WorkInputRef, WorkResult, WorkResultStatus, WorkSpec, WorkUsage
from atlas.models import (
    AttemptRecord,
    AttemptState,
    PhaseRunRecord,
    PhaseState,
    StateEntity,
    TransitionCommand,
    TransitionError,
    TransitionReason,
)
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.service.claims import (
    ClaimConflictError,
    ClaimLostError,
    ClaimRecoveryRequired,
    ClaimService,
)

NOW = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)


async def _seed(
    store: SQLiteStateStore,
    *,
    job_id: str = "claim-job",
    phase_run_id: str = "claim-phase",
    attempt_id: str = "claim-attempt",
) -> AttemptRecord:
    job = JobRecord(
        job_id=job_id,
        root_id=f"root-{job_id}",
        source_path="./source",
        status="running",
        lifecycle_state="running",
    )
    phase = PhaseRunRecord(
        phase_run_id=phase_run_id,
        job_id=job_id,
        phase="reconnaissance",
        ordinal=0,
        input_digest="i" * 64,
        config_digest="c" * 64,
        policy_digest="f" * 64,
        state=PhaseState.RUNNING,
    )
    attempt = AttemptRecord(
        attempt_id=attempt_id,
        phase_run_id=phase_run_id,
        job_id=job_id,
        ordinal=1,
        backend_id="in_process",
        fencing_token=f"attempt-fence-{attempt_id}",
        input_digest="i" * 64,
        config_digest="c" * 64,
        policy_digest="f" * 64,
    )
    async with store.transaction() as transaction:
        await store.jobs.create(job, transaction=transaction)
        await store.phase_runs.create(phase, transaction=transaction)
        await store.attempts.create(attempt, transaction=transaction)
    return attempt


def _terminal_command(attempt: AttemptRecord, *, correlation_id: str) -> TransitionCommand:
    return TransitionCommand(
        entity=StateEntity.ATTEMPT,
        entity_id=attempt.attempt_id,
        current=AttemptState.RUNNING,
        requested=AttemptState.SUCCEEDED,
        reason=TransitionReason.SUCCESS,
        evidence_refs=("result:evidence",),
        correlation_id=correlation_id,
        expected_version=attempt.state_version,
        fencing_token=attempt.fencing_token,
        expected_fencing_epoch=attempt.fencing_epoch,
    )


def _work_spec(attempt: AttemptRecord, *, work_id: str) -> WorkSpec:
    return WorkSpec(
        operation_id="analyze",
        operation_version="1.0",
        handler_id="bundled.analyzer",
        handler_version="1.0.0",
        input_refs=(
            WorkInputRef(
                reference_id="input:claim",
                identity_kind="content",
                identity_digest="d" * 64,
                size_bytes=1,
                content_type="text/plain",
            ),
        ),
        config_digest=attempt.config_digest,
        policy_digest=attempt.policy_digest,
        registry_digest="e" * 64,
        resource_budget=ExecutionResourceBudget(
            max_cpu_seconds=10,
            max_wall_seconds=60,
            max_memory_bytes=1024 * 1024,
            max_output_bytes=1024,
            max_temp_bytes=1024,
            max_processes=0,
            max_findings=10,
            max_diagnostics=10,
        ),
        deadline=NOW + timedelta(seconds=30),
        idempotency_key=f"idempotency:{work_id}",
        attempt_id=attempt.attempt_id,
        work_id=work_id,
        fencing_token=attempt.fencing_token,
        created_at=NOW,
    )


def _work_result(spec: WorkSpec) -> WorkResult:
    return WorkResult(
        work_id=spec.work_id,
        spec_digest=spec.spec_digest,
        operation_id=spec.operation_id,
        operation_version=spec.operation_version,
        handler_id=spec.handler_id,
        handler_version=spec.handler_version,
        attempt_id=spec.attempt_id,
        fencing_token=spec.fencing_token,
        config_digest=spec.config_digest,
        policy_digest=spec.policy_digest,
        registry_digest=spec.registry_digest,
        status=WorkResultStatus.SUCCEEDED,
        backend_id="in_process",
        backend_version="1.0",
        findings=({"result": "accepted"},),
        usage=WorkUsage(cpu_seconds=1, wall_seconds=1, findings=1),
        started_at=NOW + timedelta(seconds=1),
        ended_at=NOW + timedelta(seconds=2),
    )


@pytest.mark.asyncio
async def test_claim_acquisition_is_durable_fenced_and_redacted() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    attempt = await _seed(store)
    try:
        claim = await ClaimService(store).acquire(
            attempt.attempt_id,
            owner_id="worker-1",
            lease_seconds=30,
            now=NOW,
        )
        running = await store.attempts.get(attempt.attempt_id)
        assert running is not None
        assert running.state == AttemptState.RUNNING.value
        assert running.state_version == 1
        assert claim.fencing_generation == 1
        assert claim.state_version == running.state_version
        assert claim.attempt_fencing_epoch == running.fencing_epoch == 1
        assert "fencing_token" not in claim.to_dict()
        assert "fencing_token" not in claim.authority().to_dict()
        assert claim.claim_id in claim.to_dict()["claim_id"]
        assert [item.outcome for item in await store.claims.list_heartbeats(claim.claim_id)] == ["acquired"]
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_two_state_store_workers_have_one_claim_winner(tmp_path: Path) -> None:
    database = tmp_path / "claim-race.sqlite3"
    setup = SQLiteStateStore(database)
    await setup.connect()
    attempt = await _seed(setup)
    await setup.close()

    first = SQLiteStateStore(database, busy_timeout_ms=500)
    second = SQLiteStateStore(database, busy_timeout_ms=500)
    await first.connect()
    await second.connect()

    async def run(store: SQLiteStateStore, owner: str) -> str:
        try:
            claim = await ClaimService(store).acquire(
                attempt.attempt_id,
                owner_id=owner,
                lease_seconds=30,
                now=NOW,
            )
            return claim.owner_id
        except (ClaimConflictError, ClaimRecoveryRequired):
            return "loser"

    try:
        results = await asyncio.gather(run(first, "worker-a"), run(second, "worker-b"))
        assert sorted(results) in (["loser", "worker-a"], ["loser", "worker-b"])
        claims = await ClaimService(first).get((await first.claims.list_for_attempt(attempt.attempt_id))[0].claim_id)
        assert claims is not None
        assert claims.state == "active"
        assert len(await first.claims.list_for_attempt(attempt.attempt_id)) == 1
    finally:
        await second.close()
        await first.close()


@pytest.mark.asyncio
async def test_renewal_rejects_forged_authority_and_commits_expiry_audit() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    attempt = await _seed(store)
    service = ClaimService(store)
    try:
        claim = await service.acquire(attempt.attempt_id, owner_id="worker-1", lease_seconds=10, now=NOW)
        forged = replace(claim.authority(), fencing_token="forged-token")
        authorization = await service.authorize(forged, now=NOW + timedelta(seconds=1))
        assert authorization.accepted is False
        assert authorization.code == "claim.token_mismatch"
        with pytest.raises(ClaimLostError, match="claim.token_mismatch"):
            await service.renew(forged, lease_seconds=10, now=NOW + timedelta(seconds=1))
        assert (await store.claims.get(claim.claim_id)).state == "active"
        assert [item.outcome for item in await service.list_heartbeats(claim.claim_id)] == ["acquired", "renewal_rejected"]

        with pytest.raises(ClaimLostError, match="claim.lease_expired"):
            await service.renew(claim.authority(), lease_seconds=10, now=NOW + timedelta(seconds=11))
        assert (await store.claims.get(claim.claim_id)).state == "expired"
        assert (await store.attempts.get(attempt.attempt_id)).state == AttemptState.RUNNING.value
        assert [item.outcome for item in await service.list_heartbeats(claim.claim_id)] == ["acquired", "renewal_rejected", "expired"]
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_claim_fences_late_terminal_transition_and_settles_valid_result() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    attempt = await _seed(store)
    service = ClaimService(store)
    try:
        claim = await service.acquire(attempt.attempt_id, owner_id="worker-1", lease_seconds=30, now=NOW)
        forged = replace(claim.authority(), fencing_generation=claim.fencing_generation + 1)
        with pytest.raises(TransitionError):
            await LifecycleCoordinator(store).transition_attempt(
                _terminal_command(await store.attempts.get(attempt.attempt_id), correlation_id="late-result"),
                outcome_class="late_result",
                claim=forged,
                now=NOW + timedelta(seconds=1),
            )
        assert (await store.attempts.get(attempt.attempt_id)).state == AttemptState.RUNNING.value

        current = await store.attempts.get(attempt.attempt_id)
        assert current is not None
        accepted = await LifecycleCoordinator(store).transition_attempt(
            _terminal_command(current, correlation_id="valid-result"),
            outcome_class="execution_succeeded",
            claim=claim.authority(),
            now=NOW + timedelta(seconds=2),
        )
        assert accepted.terminal is True
        assert (await store.claims.get(claim.claim_id)).state == "completed"
        assert (await store.attempts.get(attempt.attempt_id)).state == AttemptState.SUCCEEDED.value
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_stale_claim_result_is_retained_without_mutating_attempt() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    attempt = await _seed(store)
    service = ClaimService(store)
    try:
        claim = await service.acquire(attempt.attempt_id, owner_id="worker-1", lease_seconds=30, now=NOW)
        spec = _work_spec(attempt, work_id="claim-result")
        forged = replace(claim.authority(), fencing_token="forged-token")
        rejected = await LifecycleCoordinator(store).accept_work_result(
            spec,
            _work_result(spec),
            claim=forged,
            now=NOW + timedelta(seconds=1),
        )
        assert rejected.accepted is False
        assert rejected.code == "claim.token_mismatch"
        assert (await store.attempts.get(attempt.attempt_id)).state == AttemptState.RUNNING.value
        assert len(await store.work_results.list_by_work(spec.work_id)) == 1
        assert [item.outcome for item in await service.list_heartbeats(claim.claim_id)] == ["acquired", "stale_result"]
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_expiry_requires_operation_specific_reconciliation_before_abandonment() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    attempt = await _seed(store)
    service = ClaimService(store)
    try:
        claim = await service.acquire(attempt.attempt_id, owner_id="worker-1", lease_seconds=1, now=NOW)
        pending = await service.expire(claim.claim_id, now=NOW + timedelta(seconds=2))
        assert pending.recovery_required is True
        assert pending.reconciled is False
        assert pending.attempt_state == AttemptState.RUNNING.value
        assert (await store.claims.get(claim.claim_id)).state == "expired"

        second_store = SQLiteStateStore(":memory:")
        await second_store.connect()
        second_attempt = await _seed(second_store, job_id="safe-job", phase_run_id="safe-phase", attempt_id="safe-attempt")
        second_service = ClaimService(second_store)
        second_claim = await second_service.acquire(second_attempt.attempt_id, owner_id="worker-1", lease_seconds=1, now=NOW)
        reconciled = await second_service.expire(
            second_claim.claim_id,
            now=NOW + timedelta(seconds=2),
            safe_to_abandon=True,
            reconciliation_evidence=("effect:verified-absent",),
        )
        assert reconciled.reconciled is True
        assert reconciled.recovery_required is False
        assert reconciled.attempt_state == AttemptState.ABANDONED.value
        assert (await second_store.claims.get(second_claim.claim_id)).state == "fenced"
        await second_store.close()
    finally:
        await store.close()
