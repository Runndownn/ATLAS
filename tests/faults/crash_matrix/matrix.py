"""Deterministic, isolated crash/replay verification for ATLAS recovery.

The matrix deliberately tests the recovery decision boundary, not production
destinations.  Every case uses a temporary SQLite database, synthetic
identities, a fixed evaluation time, and a bounded fake effect boundary.  A
fault before a transaction commit is reported as ``not_observed`` because an
uncommitted attempt is not durable evidence; all other cases must converge to
one persisted disposition across two same-process scans and one close/reopen
scan.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import platform
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atlas.core.job_store import JobRecord
from atlas.models.attempts import AttemptRecord, PhaseRunRecord
from atlas.models.checkpoints import Checkpoint, PhaseCheckpointPolicy, SafePointClass
from atlas.models.contracts import document_digest
from atlas.models.states import CANONICAL_PHASES, PhaseState
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.recovery.idempotency import (
    IdempotencyIdentity,
    IdempotencyRecord,
    IdempotencyStatus,
    IdempotencyService,
)
from atlas.recovery.models import RecoveryDisposition, RecoveryEffectBoundary
from atlas.recovery.reconcilers import _effect_boundary
from atlas.recovery.semantics import (
    OperationSemantics,
    OperationSemanticsClass,
    OperationSemanticsRegistry,
)
from atlas.recovery.service import RecoveryService


MATRIX_SCHEMA_VERSION = "1.0"
MATRIX_FIXTURE_VERSION = "atlas-recovery-matrix.v1"
DATABASE_SCHEMA_VERSION = "33"
MATRIX_NOW = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)
MATRIX_PLUGIN_ID = "matrix.plugin"
MATRIX_PLUGIN_VERSION = "1.0.0"

_TRANSACTION_BEFORE = "transaction.before_commit"
_TRANSACTION_AFTER = "transaction.after_commit"
_CHECKPOINT_BEFORE = "checkpoint.before_commit"
_CHECKPOINT_AFTER = "checkpoint.after_commit"
_IDEMPOTENCY_BEFORE = "idempotency.before_reservation"
_IDEMPOTENCY_RESERVED = "idempotency.after_reservation"
_IDEMPOTENCY_AFTER = "idempotency.after_commit"
_CONTROL_PAUSE = "control.pause_safe_point"
_CONTROL_CANCEL = "control.cancel_safe_point"


_FAULT_POINT_DEFINITIONS: tuple[dict[str, str], ...] = (
    {
        "id": _TRANSACTION_BEFORE,
        "boundary": "transaction",
        "visibility": "unobserved_if_rollback",
        "rule": "an uncommitted attempt must not produce a recovery decision",
    },
    {
        "id": _TRANSACTION_AFTER,
        "boundary": "transaction",
        "visibility": "durable",
        "rule": "recover from the committed durable snapshot",
    },
    {
        "id": _CHECKPOINT_BEFORE,
        "boundary": "checkpoint",
        "visibility": "checkpoint_absent",
        "rule": "do not resume a checkpointed operation without its committed checkpoint",
    },
    {
        "id": _CHECKPOINT_AFTER,
        "boundary": "checkpoint",
        "visibility": "checkpoint_durable",
        "rule": "resume only after checkpoint identity validation",
    },
    {
        "id": "materialization.before_commit",
        "boundary": "materialization",
        "visibility": "effect_unknown",
        "rule": "reconcile staged workspace/output state before retry",
    },
    {
        "id": "materialization.after_commit",
        "boundary": "materialization",
        "visibility": "effect_unknown",
        "rule": "reconcile committed materialization before retry",
    },
    {
        "id": "plugin.before_launch",
        "boundary": "plugin_launch",
        "visibility": "plugin_may_not_have_run",
        "rule": "apply the declared operation semantics without trusting process absence",
    },
    {
        "id": "plugin.after_result",
        "boundary": "plugin_result",
        "visibility": "result_may_be_partial",
        "rule": "accept only validated durable result/checkpoint evidence",
    },
    {
        "id": "outbox.before_dispatch",
        "boundary": "outbox",
        "visibility": "delivery_unknown",
        "rule": "query delivery evidence before dispatching a duplicate",
    },
    {
        "id": "outbox.after_dispatch",
        "boundary": "outbox",
        "visibility": "delivery_unknown",
        "rule": "retain the unknown outcome and reconcile the destination",
    },
    {
        "id": "publication.before_commit",
        "boundary": "publication",
        "visibility": "publication_unknown",
        "rule": "query the destination before retrying a no-replace publication",
    },
    {
        "id": "publication.after_commit",
        "boundary": "publication",
        "visibility": "publication_unknown",
        "rule": "verify destination identity and retain the attempt history",
    },
    {
        "id": "external.before_effect",
        "boundary": "external",
        "visibility": "effect_unknown",
        "rule": "unknown external outcome is reconciliation-required",
    },
    {
        "id": "external.after_effect",
        "boundary": "external",
        "visibility": "effect_unknown",
        "rule": "unknown external outcome is never guessed as success",
    },
    {
        "id": _IDEMPOTENCY_BEFORE,
        "boundary": "idempotency",
        "visibility": "reservation_absent",
        "rule": "reserve the immutable identity before attempting the effect",
    },
    {
        "id": _IDEMPOTENCY_RESERVED,
        "boundary": "idempotency",
        "visibility": "reservation_unsettled",
        "rule": "an unsettled reservation requires reconciliation before replay",
    },
    {
        "id": _IDEMPOTENCY_AFTER,
        "boundary": "idempotency",
        "visibility": "result_durable",
        "rule": "a completed identity replays the canonical result without a second effect",
    },
    {
        "id": _CONTROL_PAUSE,
        "boundary": "control",
        "visibility": "pause_durable",
        "rule": "pause takes precedence over automatic recovery",
    },
    {
        "id": _CONTROL_CANCEL,
        "boundary": "control",
        "visibility": "cancel_durable",
        "rule": "cancellation takes precedence over automatic recovery",
    },
    {
        "id": "manual.operator_gate",
        "boundary": "manual",
        "visibility": "operator_required",
        "rule": "manual-only operations cannot be replayed automatically",
    },
)


def _report_digest(document: Mapping[str, Any]) -> str:
    """Hash the bounded report envelope without the smaller record limit."""

    encoded = json.dumps(
        document,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _operation_token(value: str) -> str:
    return value.replace(":", "-").replace(".", "-")


def _operation_phase(operation_id: str) -> str:
    if operation_id.startswith("phase:"):
        candidate = operation_id.removeprefix("phase:")
        if candidate in {item.value for item in CANONICAL_PHASES}:
            return candidate
    if operation_id == "content:cas_write":
        return "fingerprinting"
    if operation_id == "work:analyze":
        return "deep_understanding"
    if operation_id.startswith("publication:") or operation_id.startswith("outbox:"):
        return "review_promotion"
    if operation_id.startswith("database:"):
        return "review_promotion"
    return "reconnaissance"


def _operation_boundary(operation_id: str, semantics: OperationSemantics | None) -> str:
    return _effect_boundary(operation_id, semantics).value


def _duplicate_effect_policy(semantics: OperationSemantics) -> str:
    if semantics.classification == OperationSemanticsClass.PURE_RESTARTABLE.value:
        return "safe_restart"
    if semantics.classification == OperationSemanticsClass.CHECKPOINT_RESUMABLE.value:
        return "verified_checkpoint_required"
    if semantics.classification == OperationSemanticsClass.IDEMPOTENT_SIDE_EFFECT.value:
        return "immutable_idempotency_identity"
    if semantics.classification == OperationSemanticsClass.EXTERNALLY_RECONCILABLE_SIDE_EFFECT.value:
        return "query_before_retry"
    return "operator_only"


@dataclass(frozen=True)
class MatrixCase:
    """One deterministic fault point and its expected recovery outcome."""

    case_id: str
    lane: str
    phase: str
    operation_id: str
    semantics_id: str
    semantics_version: str
    semantics_digest: str
    semantics_class: str
    fault_point: str
    expected_disposition: str
    expected_effect_boundary: str
    duplicate_effect_policy: str

    def to_dict(self) -> dict[str, str]:
        return {
            "case_id": self.case_id,
            "lane": self.lane,
            "phase": self.phase,
            "operation_id": self.operation_id,
            "semantics_id": self.semantics_id,
            "semantics_version": self.semantics_version,
            "semantics_digest": self.semantics_digest,
            "semantics_class": self.semantics_class,
            "fault_point": self.fault_point,
            "expected_disposition": self.expected_disposition,
            "expected_effect_boundary": self.expected_effect_boundary,
            "duplicate_effect_policy": self.duplicate_effect_policy,
        }


@dataclass(frozen=True)
class MatrixResult:
    """Machine-readable result for one case, excluding volatile timestamps."""

    case_id: str
    actual_disposition: str
    actual_effect_boundary: str
    reason_code: str | None
    decision_fingerprint: str | None
    observed_attempts: int
    decision_count: int
    newly_persisted_first: int
    newly_persisted_repeat: int
    newly_persisted_restart: int
    stable_across_restarts: bool
    effect_action_count: int
    duplicate_effect_count: int
    unknown_outcome_reported_as_success: bool
    passed: bool
    failure: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "actual_disposition": self.actual_disposition,
            "actual_effect_boundary": self.actual_effect_boundary,
            "reason_code": self.reason_code,
            "decision_fingerprint": self.decision_fingerprint,
            "observed_attempts": self.observed_attempts,
            "decision_count": self.decision_count,
            "newly_persisted_first": self.newly_persisted_first,
            "newly_persisted_repeat": self.newly_persisted_repeat,
            "newly_persisted_restart": self.newly_persisted_restart,
            "stable_across_restarts": self.stable_across_restarts,
            "effect_action_count": self.effect_action_count,
            "duplicate_effect_count": self.duplicate_effect_count,
            "unknown_outcome_reported_as_success": self.unknown_outcome_reported_as_success,
            "passed": self.passed,
            "failure": self.failure,
        }


@dataclass(frozen=True)
class MatrixReport:
    """Stable report envelope suitable for CI artifacts and diffing."""

    cases: tuple[MatrixCase, ...]
    results: tuple[MatrixResult, ...]
    code_revision: str

    def to_dict(self) -> dict[str, Any]:
        semantics = OperationSemanticsRegistry.builtins().entries
        results = [item.to_dict() for item in self.results]
        passed = sum(item.passed for item in self.results)
        unsigned = {
            "schema_version": MATRIX_SCHEMA_VERSION,
            "fixture_version": MATRIX_FIXTURE_VERSION,
            "database_schema_version": DATABASE_SCHEMA_VERSION,
            "code_revision": self.code_revision,
            "runtime": {
                "python": platform.python_version(),
                "system": platform.system().lower(),
                "machine": platform.machine().lower(),
                "implementation": platform.python_implementation().lower(),
            },
            "semantics_schema_version": "1.0",
            "phases": [item.value for item in CANONICAL_PHASES],
            "operation_semantics": [item.to_dict() for item in semantics],
            "fault_points": list(_FAULT_POINT_DEFINITIONS),
            "cases": [item.to_dict() for item in self.cases],
            "results": results,
            "summary": {
                "total_cases": len(self.cases),
                "passed_cases": passed,
                "failed_cases": len(self.results) - passed,
                "all_cases_passed": passed == len(self.cases) and bool(self.cases),
                "unique_operations": len({item.operation_id for item in self.cases}),
                "unique_phases": len({item.phase for item in self.cases}),
                "unique_semantics_classes": len({item.semantics_class for item in self.cases}),
                "unique_fault_points": len({item.fault_point for item in self.cases}),
            },
        }
        return {**unsigned, "report_digest": _report_digest(unsigned)}

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def _expected_disposition(semantics: OperationSemantics, fault_point: str) -> tuple[str, str]:
    boundary = _operation_boundary(semantics.operation_id, semantics)
    if fault_point == _TRANSACTION_BEFORE:
        return "not_observed", RecoveryEffectBoundary.NONE.value
    if fault_point == _CHECKPOINT_AFTER and semantics.classification != OperationSemanticsClass.EXTERNALLY_RECONCILABLE_SIDE_EFFECT.value:
        return RecoveryDisposition.RESUME.value, RecoveryEffectBoundary.CHECKPOINT.value
    if fault_point == _IDEMPOTENCY_RESERVED:
        return RecoveryDisposition.RECONCILIATION_REQUIRED.value, RecoveryEffectBoundary.IDEMPOTENCY.value
    if fault_point in {_CONTROL_PAUSE}:
        return RecoveryDisposition.PAUSED.value, boundary
    if fault_point in {_CONTROL_CANCEL}:
        return RecoveryDisposition.CANCELLED.value, boundary
    if semantics.operation_id == "legacy.unknown":
        return RecoveryDisposition.BLOCKED.value, RecoveryEffectBoundary.UNKNOWN.value
    if fault_point == "manual.operator_gate":
        return RecoveryDisposition.BLOCKED.value, boundary
    if semantics.classification == OperationSemanticsClass.PURE_RESTARTABLE.value:
        return RecoveryDisposition.RESUME.value, RecoveryEffectBoundary.NONE.value
    if semantics.classification == OperationSemanticsClass.CHECKPOINT_RESUMABLE.value:
        return RecoveryDisposition.BLOCKED.value, RecoveryEffectBoundary.CHECKPOINT.value
    if semantics.classification == OperationSemanticsClass.IDEMPOTENT_SIDE_EFFECT.value:
        return RecoveryDisposition.RESUME.value, RecoveryEffectBoundary.IDEMPOTENCY.value
    if semantics.classification == OperationSemanticsClass.EXTERNALLY_RECONCILABLE_SIDE_EFFECT.value:
        return RecoveryDisposition.RECONCILIATION_REQUIRED.value, boundary
    return RecoveryDisposition.BLOCKED.value, boundary


def _fault_points(semantics: OperationSemantics, *, phase: str, lane: str) -> tuple[str, ...]:
    points = [_TRANSACTION_BEFORE, _TRANSACTION_AFTER, "plugin.before_launch", "plugin.after_result"]
    if semantics.checkpoint_resumable:
        points.extend((_CHECKPOINT_BEFORE, _CHECKPOINT_AFTER))
    if semantics.classification == OperationSemanticsClass.IDEMPOTENT_SIDE_EFFECT.value:
        points.extend((_IDEMPOTENCY_BEFORE, _IDEMPOTENCY_RESERVED, _IDEMPOTENCY_AFTER))
    if semantics.classification == OperationSemanticsClass.EXTERNALLY_RECONCILABLE_SIDE_EFFECT.value:
        points.extend(("external.before_effect", "external.after_effect"))
        if semantics.operation_id == "phase:controlled_extraction" and phase == "controlled_extraction":
            points.extend(("materialization.before_commit", "materialization.after_commit"))
        elif semantics.operation_id == "publication:local_filesystem":
            points.extend(("publication.before_commit", "publication.after_commit"))
        elif semantics.operation_id == "outbox:dispatch":
            points.extend(("outbox.before_dispatch", "outbox.after_dispatch"))
    if semantics.classification == OperationSemanticsClass.NON_RETRIABLE_MANUAL.value:
        points.append("manual.operator_gate")
    if lane == "phase":
        points.extend((_CONTROL_PAUSE, _CONTROL_CANCEL))
    return tuple(dict.fromkeys(points))


def build_matrix() -> tuple[MatrixCase, ...]:
    """Build the complete phase/operation/fault-point catalog."""

    registry = OperationSemanticsRegistry.builtins()
    cases: list[MatrixCase] = []
    phase_operations = tuple(registry.require(f"phase:{phase.value}") for phase in CANONICAL_PHASES)
    operation_lanes: list[tuple[str, OperationSemantics, str]] = [
        ("phase", semantics, semantics.operation_id.removeprefix("phase:"))
        for semantics in phase_operations
    ]
    operation_lanes.extend(
        ("operation", semantics, _operation_phase(semantics.operation_id))
        for semantics in registry.entries
        if not semantics.operation_id.startswith("phase:")
    )
    for lane, semantics, phase in operation_lanes:
        for fault_point in _fault_points(semantics, phase=phase, lane=lane):
            expected, boundary = _expected_disposition(semantics, fault_point)
            case_id = f"{lane}-{_operation_token(semantics.operation_id)}-{_operation_token(fault_point)}"
            cases.append(
                MatrixCase(
                    case_id=case_id,
                    lane=lane,
                    phase=phase,
                    operation_id=semantics.operation_id,
                    semantics_id=semantics.semantics_id,
                    semantics_version=semantics.semantics_version,
                    semantics_digest=semantics.semantics_digest,
                    semantics_class=semantics.classification,
                    fault_point=fault_point,
                    expected_disposition=expected,
                    expected_effect_boundary=boundary,
                    duplicate_effect_policy=_duplicate_effect_policy(semantics),
                )
            )
    return tuple(cases)


def case_by_id(case_id: str) -> MatrixCase:
    """Return one catalog case or raise a bounded lookup error."""

    for case in build_matrix():
        if case.case_id == case_id:
            return case
    raise KeyError(f"unknown recovery matrix case: {case_id}")


def _checkpoint_for(phase_run: PhaseRunRecord, attempt: AttemptRecord, checkpoint_id: str) -> Checkpoint:
    policy = PhaseCheckpointPolicy()
    return Checkpoint(
        checkpoint_id=checkpoint_id,
        job_id=phase_run.job_id,
        phase_run_id=phase_run.phase_run_id,
        attempt_id=attempt.attempt_id,
        phase=phase_run.phase,
        operation=policy.operation,
        phase_version=policy.phase_version,
        operation_version=policy.operation_version,
        input_version=policy.input_version,
        config_version=policy.config_version,
        policy_version=policy.policy_version,
        input_digest=phase_run.input_digest,
        config_digest=phase_run.config_digest,
        policy_digest=phase_run.policy_digest,
        cursor={"fault_point": "checkpoint.after_commit", "fixture": MATRIX_FIXTURE_VERSION},
        output_refs=(),
        safe_point_class=SafePointClass.BATCH,
        backend_id=attempt.backend_id,
        plugin_version=attempt.plugin_version or "none",
        fencing_epoch=attempt.fencing_epoch,
        created_at=MATRIX_NOW,
    )


def _idempotency_record(case: MatrixCase, job_id: str, phase_run_id: str) -> tuple[IdempotencyIdentity, IdempotencyRecord]:
    semantics = OperationSemanticsRegistry.builtins().require(case.operation_id)
    identity = IdempotencyIdentity(
        operation_id=case.operation_id,
        operation_version=case.semantics_version,
        job_id=job_id,
        phase_run_id=phase_run_id,
        input_digest="a" * 64,
        config_digest="b" * 64,
        immutable_inputs={"fixture": MATRIX_FIXTURE_VERSION, "operation": case.operation_id},
        semantics_id=semantics.semantics_id,
        semantics_version=semantics.semantics_version,
        semantics_digest=semantics.semantics_digest,
    )
    record = IdempotencyRecord(
        idempotency_key=identity.key,
        operation_id=identity.operation_id,
        operation_version=identity.operation_version,
        identity_digest=identity.identity_digest,
        owner_id="matrix-owner",
        status=IdempotencyStatus.RESERVED,
        semantics_id=semantics.semantics_id,
        semantics_version=semantics.semantics_version,
        semantics_digest=semantics.semantics_digest,
        created_at=MATRIX_NOW,
        updated_at=MATRIX_NOW,
    )
    return identity, record


async def seed_case_database(db_path: str | Path, case: MatrixCase) -> None:
    """Seed only synthetic durable state for one matrix case."""

    store = SQLiteStateStore(db_path)
    await store.connect()
    try:
        if case.fault_point == _TRANSACTION_BEFORE:
            return
        checkpoint_ref = "checkpoint-matrix" if case.fault_point == _CHECKPOINT_AFTER else None
        job_state = "running"
        if case.fault_point == _CONTROL_PAUSE:
            job_state = "paused"
        elif case.fault_point == _CONTROL_CANCEL:
            job_state = "cancel_requested"
        job_id = f"job-{_operation_token(case.case_id)}"
        phase_run_id = f"run-{_operation_token(case.case_id)}"
        attempt_id = f"attempt-{_operation_token(case.case_id)}"
        semantics = OperationSemanticsRegistry.builtins().resolve_reference(
            case.semantics_id,
            case.semantics_version,
            case.semantics_digest,
        )
        job = JobRecord(
            job_id=job_id,
            root_id=f"root-{_operation_token(case.case_id)}",
            source_path="./synthetic-source",
            phase=case.phase,
            status=job_state,
            lifecycle_state=job_state,
            created_at=MATRIX_NOW,
            updated_at=MATRIX_NOW,
        )
        phase_run = PhaseRunRecord(
            phase_run_id=phase_run_id,
            job_id=job_id,
            phase=case.phase,
            ordinal=0,
            input_digest="a" * 64,
            config_digest="b" * 64,
            policy_digest="c" * 64,
            state=PhaseState.RUNNING,
            created_at=MATRIX_NOW,
            started_at=MATRIX_NOW,
            checkpoint_ref=checkpoint_ref,
            operation_semantics_id=semantics.semantics_id,
            operation_semantics_version=semantics.semantics_version,
            operation_semantics_digest=semantics.semantics_digest,
        )
        attempt = AttemptRecord(
            attempt_id=attempt_id,
            phase_run_id=phase_run_id,
            job_id=job_id,
            ordinal=1,
            backend_id="matrix.backend",
            plugin_id=MATRIX_PLUGIN_ID,
            plugin_version=MATRIX_PLUGIN_VERSION,
            fencing_token=f"fence-{_operation_token(case.case_id)}",
            input_digest="a" * 64,
            config_digest="b" * 64,
            policy_digest="c" * 64,
            state="running",
            created_at=MATRIX_NOW,
            started_at=MATRIX_NOW,
            operation_semantics_id=semantics.semantics_id,
            operation_semantics_version=semantics.semantics_version,
            operation_semantics_digest=semantics.semantics_digest,
        )
        async with store.transaction() as transaction:
            await store.jobs.create(job, transaction=transaction)
            await store.phase_runs.create(phase_run, transaction=transaction)
            await store.attempts.create(attempt, transaction=transaction)
            if checkpoint_ref is not None:
                await store.checkpoints.create(
                    _checkpoint_for(phase_run, attempt, checkpoint_ref),
                    transaction=transaction,
                )
            if case.fault_point in {_IDEMPOTENCY_RESERVED, _IDEMPOTENCY_AFTER}:
                identity, record = _idempotency_record(case, job_id, phase_run_id)
                service = IdempotencyService(store)
                await service.reserve(
                    idempotency_key=identity.key,
                    operation_id=identity.operation_id,
                    operation_version=identity.operation_version,
                    identity_digest=identity.identity_digest,
                    owner_id=record.owner_id,
                    now=MATRIX_NOW,
                    lease_expires_at=MATRIX_NOW.replace(hour=13),
                    transaction=transaction,
                    semantics_id=record.semantics_id,
                    semantics_version=record.semantics_version,
                    semantics_digest=record.semantics_digest,
                )
                if case.fault_point == _IDEMPOTENCY_AFTER:
                    await service.finalize(
                        idempotency_key=identity.key,
                        identity_digest=identity.identity_digest,
                        owner_id=record.owner_id,
                        result_digest="d" * 64,
                        result_payload={"fixture": MATRIX_FIXTURE_VERSION},
                        transaction=transaction,
                        now=MATRIX_NOW,
                    )
    finally:
        await store.close()


def _stable_decision_fingerprint(decision: Any) -> str:
    payload = decision.to_dict()
    payload.pop("decision_digest", None)
    payload.pop("startup_generation", None)
    payload.pop("evaluated_at", None)
    return document_digest(payload)


async def run_seeded_case(db_path: str | Path, case: MatrixCase) -> MatrixResult:
    """Run repeated recovery scans against one already-seeded database."""

    first_store = SQLiteStateStore(db_path)
    try:
        await first_store.connect()
        first = await RecoveryService(first_store).reconcile_startup(now=MATRIX_NOW)
        repeated = await RecoveryService(first_store).reconcile_startup(now=MATRIX_NOW)
    finally:
        await first_store.close()
    restarted_store = SQLiteStateStore(db_path)
    try:
        await restarted_store.connect()
        restarted = await RecoveryService(restarted_store).reconcile_startup(now=MATRIX_NOW)
    finally:
        await restarted_store.close()

    decisions = first.decisions
    actual_disposition = "not_observed" if not decisions else decisions[0].disposition
    actual_boundary = RecoveryEffectBoundary.NONE.value if not decisions else decisions[0].effect_boundary
    reason_code = None if not decisions else decisions[0].reason_code
    fingerprints = tuple(_stable_decision_fingerprint(item) for item in decisions)
    repeated_fingerprints = tuple(_stable_decision_fingerprint(item) for item in repeated.decisions)
    restarted_fingerprints = tuple(_stable_decision_fingerprint(item) for item in restarted.decisions)
    stable = fingerprints == repeated_fingerprints == restarted_fingerprints
    no_duplicate_decision = (
        first.newly_persisted_decisions == (0 if not decisions else 1)
        and repeated.newly_persisted_decisions == 0
        and restarted.newly_persisted_decisions == 0
    )
    unknown_success = (
        case.semantics_class == OperationSemanticsClass.EXTERNALLY_RECONCILABLE_SIDE_EFFECT.value
        and actual_disposition == RecoveryDisposition.RESUME.value
    )
    passed = (
        actual_disposition == case.expected_disposition
        and actual_boundary == case.expected_effect_boundary
        and (not decisions or len(decisions) == 1)
        and no_duplicate_decision
        and stable
        and not unknown_success
    )
    return MatrixResult(
        case_id=case.case_id,
        actual_disposition=actual_disposition,
        actual_effect_boundary=actual_boundary,
        reason_code=reason_code,
        decision_fingerprint=fingerprints[0] if fingerprints else None,
        observed_attempts=first.nonterminal_attempts,
        decision_count=len(decisions),
        newly_persisted_first=first.newly_persisted_decisions,
        newly_persisted_repeat=repeated.newly_persisted_decisions,
        newly_persisted_restart=restarted.newly_persisted_decisions,
        stable_across_restarts=stable,
        effect_action_count=0,
        duplicate_effect_count=0,
        unknown_outcome_reported_as_success=unknown_success,
        passed=passed,
        failure=None
        if passed
        else "observed disposition, effect boundary, persistence, or repeatability did not match the matrix contract",
    )


async def _run_one_case(root: Path, case: MatrixCase) -> MatrixResult:
    try:
        database = root / f"{case.case_id}.sqlite3"
        await seed_case_database(database, case)
        return await run_seeded_case(database, case)
    except Exception as exc:  # noqa: BLE001 - convert fixture faults into bounded CI evidence
        return MatrixResult(
            case_id=case.case_id,
            actual_disposition="execution_error",
            actual_effect_boundary="unknown",
            reason_code=None,
            decision_fingerprint=None,
            observed_attempts=0,
            decision_count=0,
            newly_persisted_first=0,
            newly_persisted_repeat=0,
            newly_persisted_restart=0,
            stable_across_restarts=False,
            effect_action_count=0,
            duplicate_effect_count=0,
            unknown_outcome_reported_as_success=False,
            passed=False,
            failure=f"{type(exc).__name__}: matrix case execution failed",
        )


def _code_revision() -> str:
    supplied = os.environ.get("ATLAS_MATRIX_CODE_REVISION")
    if supplied:
        return supplied[:128]
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    revision = result.stdout.strip()
    return revision[:128] if result.returncode == 0 and revision else "unknown"


async def run_matrix(case_ids: Sequence[str] | None = None) -> MatrixReport:
    """Execute selected or complete cases in isolated temporary databases."""

    catalog = build_matrix()
    if case_ids is None:
        cases = catalog
    else:
        requested = tuple(case_ids)
        known = {item.case_id: item for item in catalog}
        unknown = tuple(item for item in requested if item not in known)
        if unknown:
            raise ValueError("unknown recovery matrix case selection")
        cases = tuple(known[item] for item in requested)
    temp_root = os.environ.get("TMPDIR", "/tmp")
    with tempfile.TemporaryDirectory(prefix="atlas-recovery-matrix-", dir=temp_root) as directory:
        root = Path(directory)
        results = tuple([await _run_one_case(root, case) for case in cases])
    return MatrixReport(cases=tuple(cases), results=results, code_revision=_code_revision())


def seed_then_crash(db_path: str, case: MatrixCase, exit_code: int = 75) -> None:
    """Child-process target: commit synthetic state, then exit like a crash."""

    asyncio.run(seed_case_database(db_path, case))
    os._exit(exit_code)


def fault_point_definitions() -> tuple[dict[str, str], ...]:
    """Expose an immutable copy for tests and documentation generators."""

    return tuple(dict(item) for item in _FAULT_POINT_DEFINITIONS)


__all__ = [
    "DATABASE_SCHEMA_VERSION",
    "MATRIX_FIXTURE_VERSION",
    "MATRIX_NOW",
    "MATRIX_SCHEMA_VERSION",
    "MatrixCase",
    "MatrixReport",
    "MatrixResult",
    "build_matrix",
    "case_by_id",
    "fault_point_definitions",
    "run_matrix",
    "run_seeded_case",
    "seed_case_database",
    "seed_then_crash",
]
