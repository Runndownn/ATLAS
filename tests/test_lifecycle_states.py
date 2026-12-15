"""Exhaustive state-table and transition-policy contract tests."""

from __future__ import annotations

import json

import pytest

from atlas.core.lifecycle import TransitionPolicy, state_tables_document
from atlas.models.states import (
    AttemptState,
    ControlRequestState,
    JobState,
    PhaseState,
    StateEntity,
    TransitionCommand,
    TransitionError,
    TransitionErrorCode,
    TransitionReason,
    map_legacy_record,
    map_legacy_state,
)


def test_state_tables_are_complete_machine_readable_and_non_dag():
    document = state_tables_document()
    json.dumps(document, sort_keys=True)
    assert document["schema_version"] == "1.0"
    assert set(document["tables"]) == {"job", "phase", "attempt", "control_request"}
    for table in document["tables"].values():
        assert len(table["states"]) == len(set(table["states"]))
        assert set(table["terminal_states"]).issubset(table["states"])
        edges = {(item["source"], item["target"]) for item in table["transitions"]}
        assert len(edges) == len(table["transitions"])
        for item in table["transitions"]:
            assert item["source"] in table["states"]
            assert item["target"] in table["states"]
            assert item["terminal"] is (item["target"] in table["terminal_states"])
    # The six semantic barriers are ordered by PipelineDefinition; no state
    # table introduces a cross-phase edge or a generic DAG scheduler.
    assert all(
        transition["source"] in {state.value for state in PhaseState}
        and transition["target"] in {state.value for state in PhaseState}
        for transition in document["tables"]["phase"]["transitions"]
    )


def test_job_policy_requires_owner_and_evidence_for_terminal_truth():
    policy = TransitionPolicy()
    started = policy.validate(
        TransitionCommand(
            StateEntity.JOB,
            JobState.PENDING,
            JobState.RUNNING,
            TransitionReason.WORKER_CLAIMED,
        )
    )
    assert started.changed is True
    assert started.event_type == "job.started"

    with pytest.raises(TransitionError) as missing:
        policy.validate(
            TransitionCommand(
                StateEntity.JOB,
                JobState.RUNNING,
                JobState.SUCCEEDED,
                TransitionReason.SUCCESS,
            )
        )
    assert missing.value.code is TransitionErrorCode.MISSING_EVIDENCE

    succeeded = policy.validate(
        TransitionCommand(
            StateEntity.JOB,
            JobState.RUNNING,
            JobState.SUCCEEDED,
            TransitionReason.SUCCESS,
            evidence_refs=("event:phase-f-complete",),
        )
    )
    assert succeeded.terminal is True

    with pytest.raises(TransitionError) as unauthorized:
        policy.validate(
            TransitionCommand(
                StateEntity.JOB,
                JobState.RUNNING,
                JobState.FAILED,
                TransitionReason.FAILURE,
                actor="plugin",
                evidence_refs=("event:failure",),
            )
        )
    assert unauthorized.value.code is TransitionErrorCode.UNAUTHORIZED_ACTOR


def test_phase_attempt_and_control_edges_are_explicit():
    policy = TransitionPolicy()
    assert policy.successors(StateEntity.PHASE, PhaseState.PENDING) == (
        PhaseState.RUNNING.value,
        PhaseState.SKIPPED.value,
        PhaseState.BLOCKED.value,
        PhaseState.CANCELLED.value,
    )
    assert policy.successors(StateEntity.ATTEMPT, AttemptState.RUNNING) == (
        AttemptState.SUCCEEDED.value,
        AttemptState.FAILED.value,
        AttemptState.TIMED_OUT.value,
        AttemptState.CANCELLED.value,
        AttemptState.ABANDONED.value,
    )
    applied = policy.validate(
        TransitionCommand(
            StateEntity.CONTROL_REQUEST,
            ControlRequestState.PENDING,
            ControlRequestState.APPLIED,
            TransitionReason.CONTROL_APPLIED,
            evidence_refs=("event:control",),
        )
    )
    assert applied.terminal is True


def test_terminal_states_are_immutable_but_duplicate_requests_are_idempotent():
    policy = TransitionPolicy()
    noop = policy.validate(
        TransitionCommand(
            StateEntity.JOB,
            JobState.SUCCEEDED,
            JobState.SUCCEEDED,
            TransitionReason.SUCCESS,
        )
    )
    assert noop.changed is False
    with pytest.raises(TransitionError) as error:
        policy.validate(
            TransitionCommand(
                StateEntity.JOB,
                JobState.SUCCEEDED,
                JobState.RUNNING,
                TransitionReason.RECONCILIATION,
                evidence_refs=("reconciliation:1",),
            )
        )
    assert error.value.code is TransitionErrorCode.TERMINAL_IMMUTABLE


def test_legacy_state_mapping_is_explicit_and_unknown_values_block():
    completed = map_legacy_state(StateEntity.JOB, "completed")
    assert completed.state == JobState.SUCCEEDED.value
    assert completed.action == "migrate"

    blocked = map_legacy_state(StateEntity.PHASE, "mysterious_future_state")
    assert blocked.state is None
    assert blocked.action == "blocked"
    assert "not safely representable" in blocked.reason

    contradictory = map_legacy_record(
        StateEntity.JOB,
        "completed",
        related_states={"phase": "running"},
    )
    assert contradictory.action == "blocked"
    assert contradictory.state is None
    assert "active phase" in contradictory.reason
