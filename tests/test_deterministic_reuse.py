"""Exact-key deterministic result reuse and invalidation tests."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from atlas.artifacts import (
    DeterministicReuseDecision,
    DeterministicReuseKey,
    ReuseEnvironmentInput,
    ReuseInputIdentity,
)
from atlas.core.job_store import JobRecord
from atlas.core.reuse_service import ReuseService
from atlas.models.attempts import AttemptRecord, PhaseRunRecord
from atlas.execution.base import ExecutionResourceBudget, WorkInputRef, WorkOutputRef, WorkResult, WorkResultStatus, WorkSpec
from atlas.persistence.sqlite import SQLiteStateStore


def _key(*, model: bool = False, environment: tuple[ReuseEnvironmentInput, ...] = ()) -> DeterministicReuseKey:
    return DeterministicReuseKey(
        operation_id="analysis",
        operation_version="1.0",
        input_identities=(ReuseInputIdentity("input-1", "content", "a" * 64),),
        plugin_id="plugin",
        plugin_version="1.0",
        plugin_digest="b" * 64,
        model_id="model" if model else None,
        model_version="1.0" if model else None,
        model_digest="c" * 64 if model else None,
        prompt_digest="d" * 64 if model else None,
        reproducibility_contract_digest="e" * 64 if model else None,
        config_digest="f" * 64,
        policy_digest="1" * 64,
        registry_digest="2" * 64,
        schema_digest="3" * 64,
        environment_inputs=environment,
    )


def _result() -> WorkResult:
    now = datetime(2026, 11, 10, tzinfo=UTC)
    return WorkResult(
        work_id="work-reuse",
        spec_digest="4" * 64,
        operation_id="analysis",
        operation_version="1.0",
        handler_id="plugin",
        handler_version="1.0",
        attempt_id="attempt-reuse",
        fencing_token="fence-reuse",
        config_digest="f" * 64,
        policy_digest="1" * 64,
        registry_digest="2" * 64,
        status=WorkResultStatus.SUCCEEDED,
        backend_id="in_process",
        backend_version="1.0",
        output_refs=(
            WorkOutputRef(
                reference_id="output-1",
                identity_digest="5" * 64,
                size_bytes=12,
                content_type="application/octet-stream",
                logical_name="result.bin",
            ),
        ),
        findings=({"kind": "stable", "value": "finding"},),
        started_at=now,
        ended_at=now + timedelta(milliseconds=1),
    )


async def _execution(store: SQLiteStateStore) -> tuple[str, str, str]:
    job = JobRecord.create("/private/source")
    async with store.transaction() as transaction:
        await store.jobs.create(job, transaction=transaction)
    phase = PhaseRunRecord(
        phase_run_id="reuse-phase",
        job_id=job.job_id,
        phase="analysis",
        ordinal=1,
        input_digest="6" * 64,
        config_digest="f" * 64,
        policy_digest="1" * 64,
    )
    async with store.transaction() as transaction:
        await store.phase_runs.create(phase, transaction=transaction)
    attempt = AttemptRecord(
        attempt_id="attempt-reuse",
        phase_run_id=phase.phase_run_id,
        job_id=job.job_id,
        ordinal=1,
        backend_id="in_process",
        fencing_token="fence-reuse",
        input_digest=phase.input_digest,
        config_digest=phase.config_digest,
        policy_digest=phase.policy_digest,
    )
    async with store.transaction() as transaction:
        await store.attempts.create(attempt, transaction=transaction)
    return job.job_id, phase.phase_run_id, attempt.attempt_id


@pytest.mark.asyncio
async def test_exact_key_hit_records_current_attempt_and_all_key_components() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        job_id, phase_run_id, attempt_id = await _execution(store)
        verified = {"5" * 64}

        async def verify(output) -> bool:
            return output.identity_digest in verified

        service = ReuseService(store, output_verifier=verify)
        key = _key(environment=(ReuseEnvironmentInput("runtime", "7" * 64),))
        record = await service.record_result(key, _result(), source_attempt_id=attempt_id)
        concurrent_records = await asyncio.gather(
            service.record_result(key, _result(), source_attempt_id=attempt_id),
            service.record_result(key, _result(), source_attempt_id=attempt_id),
        )
        assert all(item.result_id == record.result_id for item in concurrent_records)
        assert all(item.output_refs == record.output_refs for item in concurrent_records)
        outcome = await service.resolve_and_record(
            key,
            job_id=job_id,
            phase_run_id=phase_run_id,
            attempt_id=attempt_id,
            work_id="work-reuse",
            current_config_digest="f" * 64,
            current_policy_digest="1" * 64,
            current_registry_digest="2" * 64,
            current_schema_digest="3" * 64,
        )
        assert outcome.decision == DeterministicReuseDecision.REUSED.value
        assert outcome.record == record
        assert outcome.use is not None and outcome.use.attempt_id == attempt_id
        created = datetime.now(UTC)
        spec = WorkSpec(
            operation_id="analysis",
            operation_version="1.0",
            handler_id="plugin",
            handler_version="1.0",
            input_refs=(WorkInputRef("input-1", "content", "a" * 64, 1),),
            config_digest="f" * 64,
            policy_digest="1" * 64,
            registry_digest="2" * 64,
            resource_budget=ExecutionResourceBudget(max_wall_seconds=60),
            deadline=created + timedelta(seconds=30),
            idempotency_key="reuse-idempotency",
            attempt_id=attempt_id,
            work_id="work-reuse",
            fencing_token="fence-reuse",
            created_at=created,
        )
        projected = await service.materialize_result(spec, outcome)
        assert projected.status == WorkResultStatus.SUCCEEDED.value
        assert projected.work_id == spec.work_id
        assert projected.output_refs[0].identity_digest == "5" * 64
        assert projected.diagnostics[0].code == "deterministic_reuse_hit"
        concurrent_outcomes = await asyncio.gather(
            service.resolve_and_record(
                key,
                job_id=job_id,
                phase_run_id=phase_run_id,
                attempt_id=attempt_id,
                work_id="work-reuse",
                current_config_digest="f" * 64,
                current_policy_digest="1" * 64,
                current_registry_digest="2" * 64,
                current_schema_digest="3" * 64,
            ),
            service.resolve_and_record(
                key,
                job_id=job_id,
                phase_run_id=phase_run_id,
                attempt_id=attempt_id,
                work_id="work-reuse",
                current_config_digest="f" * 64,
                current_policy_digest="1" * 64,
                current_registry_digest="2" * 64,
                current_schema_digest="3" * 64,
            ),
        )
        assert all(item.reused for item in concurrent_outcomes)
        assert service.metrics.hits == 3
        assert service.metrics.avoided_work == 3
        assert len(await store.deterministic_results.list_decisions(attempt_id=attempt_id)) == 1

        for changed in (
            replace(key, config_digest="8" * 64),
            replace(key, policy_digest="9" * 64),
            replace(key, registry_digest="a" * 64),
            replace(key, schema_digest="b" * 64),
            replace(key, plugin_digest="c" * 64),
            replace(key, environment_inputs=(ReuseEnvironmentInput("runtime", "d" * 64),)),
        ):
            miss = await service.lookup(
                changed,
                current_config_digest=changed.config_digest,
                current_policy_digest=changed.policy_digest,
                current_registry_digest=changed.registry_digest,
                current_schema_digest=changed.schema_digest,
            )
            assert miss.decision == DeterministicReuseDecision.MISS.value
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_missing_output_invalidates_result_and_nondeterministic_or_model_defaults_fail_closed() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        job_id, phase_run_id, attempt_id = await _execution(store)
        available = True

        async def verify(_output) -> bool:
            return available

        service = ReuseService(store, output_verifier=verify)
        key = _key()
        record = await service.record_result(key, _result(), source_attempt_id=attempt_id)
        available = False
        invalid = await service.lookup(
            key,
            current_config_digest="f" * 64,
            current_policy_digest="1" * 64,
            current_registry_digest="2" * 64,
            current_schema_digest="3" * 64,
        )
        assert invalid.decision == DeterministicReuseDecision.MISS.value
        retained = await service._index.get(record.result_id)
        assert retained is not None and retained.integrity_status == "invalidated"
        assert retained.invalidation_reason == "output_missing_or_corrupt"

        nondeterministic = replace(key, deterministic=False)
        assert (await service.lookup(nondeterministic)).decision == DeterministicReuseDecision.INELIGIBLE.value
        model_key = _key(model=True)
        assert (await service.lookup(model_key)).decision == DeterministicReuseDecision.INELIGIBLE.value

        # An ineligible decision is still attributable to the current attempt.
        decision = await service.resolve_and_record(
            model_key,
            job_id=job_id,
            phase_run_id=phase_run_id,
            attempt_id=attempt_id,
            work_id="work-reuse",
        )
        assert decision.use is not None and decision.use.decision == "ineligible"
    finally:
        await store.close()


def test_key_requires_package_digests_and_roundtrips() -> None:
    key = _key()
    assert DeterministicReuseKey.from_dict(key.to_dict()) == key
    with pytest.raises(ValueError):
        replace(key, plugin_digest=None)
