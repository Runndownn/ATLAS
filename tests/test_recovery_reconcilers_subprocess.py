"""Startup classification for orphaned and unknown isolated children."""

from __future__ import annotations

from types import SimpleNamespace

from atlas.recovery.models import RecoveryDisposition
from atlas.recovery.reconcilers import (
    CheckpointEvidence,
    StartupReconciler,
    SubprocessRecoveryEvidence,
)


def _decision(child: dict[str, object]):
    return StartupReconciler().decide(
        job=SimpleNamespace(job_id="job:one", lifecycle_state="running"),
        phase_run=SimpleNamespace(phase_run_id="phase_run:one", state="running"),
        attempt=SimpleNamespace(attempt_id="attempt:one"),
        semantics=None,
        semantics_error="semantics.unregistered",
        checkpoint=CheckpointEvidence(),
        child_processes=(child,),
    )


def test_explicit_orphan_is_a_reconciliation_boundary() -> None:
    decision = _decision({"pid": 1234, "state": "orphaned", "ownership_proven": False})
    assert decision.disposition == RecoveryDisposition.RECONCILIATION_REQUIRED
    assert decision.reason_code == "process.orphaned"
    assert "process:1234" in decision.evidence_refs


def test_unknown_process_identity_is_not_inferred_from_a_pid() -> None:
    decision = _decision({"pid": 1235, "state": "unknown", "ownership_proven": False})
    assert decision.disposition == RecoveryDisposition.RECONCILIATION_REQUIRED
    assert decision.reason_code == "process.identity_unknown"


def test_existing_running_without_ownership_keeps_the_legacy_uncertain_code() -> None:
    decision = _decision({"pid": 1236, "state": "running", "ownership_proven": False})
    assert decision.reason_code == "process.ownership_uncertain"


def test_process_observation_round_trips_as_bounded_evidence() -> None:
    evidence = SubprocessRecoveryEvidence.from_mapping({
        "pid": 1237,
        "state": "running",
        "ownership_proven": True,
        "work_id": "work:one",
        "attempt_id": "attempt:one",
        "fencing_token": "fence:one",
    })
    assert evidence.classification == "running"
    assert evidence.to_mapping()["kind"] == "isolated_process"
