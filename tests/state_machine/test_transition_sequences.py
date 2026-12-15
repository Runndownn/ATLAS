"""Generated and retained model-based lifecycle transition verification."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings, strategies as st

from atlas.core.job_store import JobRecord
from atlas.core.lifecycle import LifecycleCoordinator, TransitionPolicy
from atlas.models import AttemptRecord, PhaseRunRecord, PhaseState, StateEntity, TransitionCommand, TransitionError, TransitionErrorCode, TransitionReason
from atlas.persistence.sqlite import SQLiteStateStore

from .model import (
    MAX_SEQUENCE_STEPS,
    SEQUENCE_SCHEMA,
    EntitySnapshot,
    ReferenceLifecycleModel,
    SequenceAction,
    action_from_dict,
)

ROOT = Path(__file__).resolve().parents[2]
FIXTURE_ROOT = ROOT / "tests" / "fixtures" / "state_sequences"
MANIFEST_PATH = FIXTURE_ROOT / "manifest.json"
ACTION_MODES = (
    "legal",
    "invalid_edge",
    "unknown_state",
    "stale_version",
    "stale_fence",
    "missing_fence",
    "missing_evidence",
    "wrong_reason",
    "unauthorized",
)


async def _seed_store(store: SQLiteStateStore) -> None:
    job = JobRecord(job_id="job-1", root_id="root-1", source_path="./source")
    phase_run = PhaseRunRecord(
        phase_run_id="run-1",
        job_id=job.job_id,
        phase="reconnaissance",
        ordinal=0,
        input_digest="input",
        config_digest="config",
        policy_digest="policy",
        state=PhaseState.PENDING,
    )
    attempt = AttemptRecord(
        attempt_id="attempt-1",
        phase_run_id=phase_run.phase_run_id,
        job_id=job.job_id,
        ordinal=1,
        backend_id="state-machine",
        fencing_token="token-1",
        input_digest="input",
        config_digest="config",
        policy_digest="policy",
    )
    async with store.transaction() as transaction:
        await store.jobs.create(job, transaction=transaction)
        await store.phase_runs.create(phase_run, transaction=transaction)
        await store.attempts.create(attempt, transaction=transaction)


async def _durable_snapshot(store: SQLiteStateStore) -> dict[str, EntitySnapshot]:
    job = await store.jobs.get("job-1")
    phase = await store.phase_runs.get("run-1")
    attempt = await store.attempts.get("attempt-1")
    assert job is not None and phase is not None and attempt is not None
    return {
        "job": EntitySnapshot("job", job.job_id, job.lifecycle_state, job.state_version, job.fencing_epoch),
        "phase": EntitySnapshot("phase", phase.phase_run_id, phase.state, phase.state_version, phase.fencing_epoch),
        "attempt": EntitySnapshot("attempt", attempt.attempt_id, attempt.state, attempt.state_version, attempt.fencing_epoch),
    }


def _bootstrap_actions() -> tuple[SequenceAction, ...]:
    return (
        SequenceAction("job", "legal", 0),
        SequenceAction("phase", "legal", 0),
    )


def _action_strategy() -> st.SearchStrategy[SequenceAction]:
    return st.builds(
        SequenceAction,
        entity=st.sampled_from(("job", "phase", "attempt")),
        mode=st.sampled_from(ACTION_MODES),
        target_index=st.integers(min_value=0, max_value=32),
    )


async def _run_sequence(actions: tuple[SequenceAction, ...] | list[SequenceAction]) -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    await _seed_store(store)
    coordinator = LifecycleCoordinator(store)
    model = ReferenceLifecycleModel()
    try:
        complete_sequence = (*_bootstrap_actions(), *actions)
        assert len(complete_sequence) <= MAX_SEQUENCE_STEPS + len(_bootstrap_actions())
        for step, action in enumerate(complete_sequence):
            command = model.build_command(action, step=step)
            expected = model.apply(command)
            before = await _durable_snapshot(store)
            try:
                if action.entity == StateEntity.ATTEMPT.value:
                    actual_result = await coordinator.transition_attempt(command, outcome_class="generated")
                elif action.entity == StateEntity.JOB.value:
                    actual_result = await coordinator.transition_job(command)
                else:
                    actual_result = await coordinator.transition(command)
            except TransitionError as error:
                assert not expected.accepted, (action, command.to_dict(), expected, error.to_dict())
                assert error.code.value == expected.error_code, (action, command.to_dict(), expected, error.to_dict())
                diagnostic = error.to_dict()
                assert diagnostic["current"] is not None
                if expected.error_code in {
                    TransitionErrorCode.STALE_VERSION.value,
                    TransitionErrorCode.STALE_FENCE.value,
                    TransitionErrorCode.UNKNOWN_RECORD.value,
                }:
                    assert diagnostic["transition_id"] is not None
                    assert diagnostic["expected_version"] == command.expected_version
            else:
                assert expected.accepted, (action, command.to_dict(), expected, actual_result.to_dict())
                assert actual_result.changed is (expected.outcome == "applied")
                assert actual_result.resulting_version == expected.resulting_version
                assert actual_result.fencing_epoch == expected.fencing_epoch
            after = await _durable_snapshot(store)
            assert after == model.snapshot(), (action, command.to_dict(), expected, before, after, model.snapshot())
    finally:
        await store.close()
@settings(max_examples=32, derandomize=True, database=None, deadline=None)
@given(st.lists(_action_strategy(), min_size=0, max_size=MAX_SEQUENCE_STEPS))
def test_generated_sequences_match_reference_model(actions: list[SequenceAction]) -> None:
    """Bounded generated sequences agree with the durable implementation."""

    asyncio.run(_run_sequence(actions))


def _load_manifest() -> dict[str, Any]:
    payload = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert payload["schema"] == "atlas-state-sequence-manifest/v1"
    assert payload["max_steps"] == MAX_SEQUENCE_STEPS
    assert payload["provenance"] == {"origin": "synthetic-regression", "sensitivity": "public", "license": "MIT"}
    return payload


def _load_fixture(entry: dict[str, Any], manifest: dict[str, Any]) -> list[SequenceAction]:
    relative = Path(entry["path"])
    assert not relative.is_absolute()
    fixture_path = (FIXTURE_ROOT / relative).resolve()
    assert fixture_path.parent == FIXTURE_ROOT
    raw = fixture_path.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == entry["sha256"]
    payload = json.loads(raw)
    assert payload["schema"] == SEQUENCE_SCHEMA
    actions = [action_from_dict(item) for item in payload["actions"]]
    assert 0 < len(actions) <= manifest["max_steps"]
    assert payload["sequence_id"] == entry["fixture_id"]
    return actions


def test_retained_counterexamples_are_bounded_hashed_and_reproducible() -> None:
    manifest = _load_manifest()
    fixtures = manifest["fixtures"]
    assert fixtures
    for entry in fixtures:
        actions = _load_fixture(entry, manifest)
        asyncio.run(_run_sequence(actions))


def test_state_table_exhaustively_assigns_stable_policy_outcomes() -> None:
    from atlas.models.states import STATE_TABLES

    for entity, table in STATE_TABLES.items():
        for current in table.states:
            for requested in table.states:
                rule = next(
                    (item for item in table.transitions if item.source == current and item.target == requested),
                    None,
                )
                reason = rule.reason if rule is not None else TransitionReason.RECONCILIATION
                evidence = ("fixture:policy",) if rule is not None and rule.requires_evidence else ()
                kwargs: dict[str, Any] = {}
                if entity == StateEntity.ATTEMPT.value and current != requested:
                    kwargs = {"fencing_token": "token-1", "expected_fencing_epoch": 0}
                command = TransitionCommand(
                    entity=entity,
                    entity_id=f"{entity}-policy",
                    current=current,
                    requested=requested,
                    reason=reason,
                    correlation_id=f"policy:{entity}:{current}:{requested}",
                    evidence_refs=evidence,
                    **kwargs,
                )
                policy = TransitionPolicy()
                if current == requested:
                    assert policy.validate(command).changed is False
                elif current in table.terminal_states:
                    with pytest.raises(TransitionError) as error:
                        policy.validate(command)
                    assert error.value.code is TransitionErrorCode.TERMINAL_IMMUTABLE
                elif rule is None:
                    with pytest.raises(TransitionError) as error:
                        policy.validate(command)
                    assert error.value.code is TransitionErrorCode.INVALID_TRANSITION
                else:
                    result = policy.validate(command)
                    assert result.changed is True


@pytest.mark.asyncio
async def test_storage_fault_rolls_back_and_restart_preserves_authoritative_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    database = tmp_path / "state-machine-fault.sqlite3"
    store = SQLiteStateStore(database)
    await store.connect()
    await _seed_store(store)
    command = TransitionCommand(
        entity=StateEntity.PHASE,
        entity_id="run-1",
        current=PhaseState.PENDING,
        requested=PhaseState.RUNNING,
        reason=TransitionReason.WORKER_CLAIMED,
        correlation_id="fault:phase-start",
    )

    def fail_audit(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("injected audit storage fault")

    repository_type = type(store.transitions)
    monkeypatch.setattr(repository_type, "_insert_audit", staticmethod(fail_audit))
    with pytest.raises(RuntimeError, match="injected audit storage fault"):
        await LifecycleCoordinator(store).transition(command)
    assert await _durable_snapshot(store) == {
        "job": EntitySnapshot("job", "job-1", "pending", 0, 0),
        "phase": EntitySnapshot("phase", "run-1", "pending", 0, 0),
        "attempt": EntitySnapshot("attempt", "attempt-1", "ready", 0, 0),
    }
    await store.close()

    reopened = SQLiteStateStore(database)
    await reopened.connect()
    try:
        assert await _durable_snapshot(reopened) == {
            "job": EntitySnapshot("job", "job-1", "pending", 0, 0),
            "phase": EntitySnapshot("phase", "run-1", "pending", 0, 0),
            "attempt": EntitySnapshot("attempt", "attempt-1", "ready", 0, 0),
        }
    finally:
        await reopened.close()


@pytest.mark.asyncio
async def test_stale_rejection_diagnostic_retains_bounded_context() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    await _seed_store(store)
    try:
        coordinator = LifecycleCoordinator(store)
        start = TransitionCommand(
            entity=StateEntity.PHASE,
            entity_id="run-1",
            current=PhaseState.PENDING,
            requested=PhaseState.RUNNING,
            reason=TransitionReason.WORKER_CLAIMED,
            correlation_id="diagnostic:start",
        )
        await coordinator.transition(start)
        stale = TransitionCommand(
            entity=StateEntity.PHASE,
            entity_id="run-1",
            current=PhaseState.PENDING,
            requested=PhaseState.RUNNING,
            reason=TransitionReason.WORKER_CLAIMED,
            correlation_id="diagnostic:stale",
            expected_version=0,
        )
        with pytest.raises(TransitionError) as captured:
            await coordinator.transition(stale)
        assert captured.value.code is TransitionErrorCode.STALE_VERSION
        assert captured.value.to_dict() == {
            "code": TransitionErrorCode.STALE_VERSION.value,
            "current": PhaseState.RUNNING.value,
            "requested": PhaseState.RUNNING.value,
            "message": "compare-and-set transition was rejected",
            "expected_version": 0,
            "observed_version": 1,
            "fencing_epoch": 0,
            "transition_id": captured.value.transition_id,
        }
        assert captured.value.transition_id is not None
    finally:
        await store.close()
