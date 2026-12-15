"""T18.1.1 stable errors, operation semantics, and persisted references."""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from atlas.core.job_store import JobRecord
from atlas.errors import AtlasError, AtlasErrorCategory
from atlas.execution.base import ExecutionResourceBudget, WorkInputRef, WorkSpec
from atlas.models.attempts import AttemptRecord, PhaseRunRecord
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.plugins.contracts import PluginDescriptor, PluginProvenance, PluginResourceLimits
from atlas.recovery.registry import OperationSemanticsRegistry, SemanticsRegistryError
from atlas.recovery.semantics import (
    BUILTIN_OPERATION_IDS,
    OperationSemanticsClass,
    RecoveryDisposition,
)


def test_atlas_error_is_bounded_redacted_round_trip_and_tamper_evident() -> None:
    error = AtlasError(
        code="protocol.invalid_response",
        category=AtlasErrorCategory.PROTOCOL,
        message="backend token=secret-value returned an invalid response",
        operation_id="phase:review_promotion",
    )

    payload = error.to_dict()
    assert "secret-value" not in str(payload)
    assert payload["operation_semantics_digest"]
    assert AtlasError.from_dict(payload) == error

    tampered = {**payload, "message": "backend response changed"}
    with pytest.raises(ValueError, match="record_digest"):
        AtlasError.from_dict(tampered)


@pytest.mark.parametrize(
    ("exception", "category", "code", "unknown"),
    [
        (ValueError("token=secret-value"), AtlasErrorCategory.VALIDATION.value, "validation.legacy_exception", False),
        (TimeoutError("/private/timeout"), AtlasErrorCategory.TIMEOUT.value, "operation.timeout", False),
        (MemoryError("allocation details"), AtlasErrorCategory.RESOURCE_LIMIT.value, "resource.memory_exhausted", False),
        (PermissionError("/private/denied"), AtlasErrorCategory.POLICY.value, "policy.permission_denied", False),
        (sqlite3.OperationalError("database details"), AtlasErrorCategory.PERSISTENCE.value, "persistence.backend_failure", False),
        (OSError("dependency details"), AtlasErrorCategory.DEPENDENCY.value, "dependency.io_failure", False),
        (RuntimeError("remote token=secret-value may have committed"), AtlasErrorCategory.UNKNOWN_EXTERNAL_OUTCOME.value, "external.unclassified_failure", True),
    ],
)
def test_legacy_exception_mapping_is_conservative(
    exception: BaseException,
    category: str,
    code: str,
    unknown: bool,
) -> None:
    observed = AtlasError.from_exception(exception)
    assert observed.category == category
    assert observed.code == code
    assert observed.unknown_outcome is unknown
    assert "secret-value" not in str(observed.to_dict())
    assert "private" not in str(observed.to_dict())


def test_cancelled_exception_is_terminal_cancellation_evidence() -> None:
    observed = AtlasError.from_exception(asyncio.CancelledError())
    assert observed.category == AtlasErrorCategory.CANCELLATION.value
    assert observed.code == "operation.cancelled"
    assert observed.unknown_outcome is False


def test_built_in_registry_has_one_current_versioned_entry_per_operation() -> None:
    registry = OperationSemanticsRegistry.builtins()
    assert tuple(sorted(BUILTIN_OPERATION_IDS)) == tuple(item.operation_id for item in registry.entries)
    assert len(registry.entries) == len(set(item.operation_id for item in registry.entries))
    for entry in registry.entries:
        assert entry.semantics_version == "1.0.0"
        assert len(entry.semantics_digest) == 64
        assert type(entry).from_dict(entry.to_dict()) == entry
        assert registry.resolve(
            entry.operation_id,
            entry.semantics_id,
            entry.semantics_version,
            entry.semantics_digest,
        ) == entry


def test_unregistered_operation_is_blocked_even_for_transient_error() -> None:
    decision = OperationSemanticsRegistry.builtins().classify(
        "unregistered.operation",
        TimeoutError("transient"),
    )
    assert decision.disposition == RecoveryDisposition.BLOCKED.value
    assert decision.reason_code == "semantics.unregistered"
    assert decision.automatic_retry is False
    assert decision.semantics_id is None


def test_registry_explains_retry_terminal_and_reconciliation_dispositions() -> None:
    registry = OperationSemanticsRegistry.builtins()

    retryable = registry.classify("phase:review_promotion", TimeoutError("bounded timeout"))
    assert retryable.disposition == RecoveryDisposition.RETRYABLE.value
    assert retryable.reason_code == "semantics.retryable_transient"
    assert retryable.automatic_retry is True
    assert retryable.semantics_id == "atlas.phase.review_promotion"

    terminal = registry.classify("phase:review_promotion", ValueError("invalid input"))
    assert terminal.disposition == RecoveryDisposition.TERMINAL.value
    assert terminal.reason_code == "semantics.terminal_error"

    reconciled = registry.classify("publication:local_filesystem", RuntimeError("commit response lost"))
    assert reconciled.disposition == RecoveryDisposition.RECONCILIATION_REQUIRED.value
    assert reconciled.reason_code == "semantics.unknown_requires_reconciliation"
    assert reconciled.automatic_retry is False
    assert reconciled.unknown_outcome is True

    blocked = registry.classify("phase:review_promotion", RuntimeError("unknown outcome"))
    assert blocked.disposition == RecoveryDisposition.BLOCKED.value
    assert blocked.automatic_retry is False

    manual = registry.classify("database:restore", OSError("restore failed"))
    assert manual.disposition == RecoveryDisposition.BLOCKED.value
    assert manual.reason_code == "semantics.manual_recovery"


def test_semantics_replacement_requires_new_version_and_invalidates_old_reference() -> None:
    registry = OperationSemanticsRegistry.builtins()
    current = registry.require("work:analyze")

    with pytest.raises(SemanticsRegistryError, match="requires a new version"):
        registry.register(replace(current, description="same version"), replace_current=True)

    replacement = replace(
        current,
        semantics_version="2.0.0",
        description="Analysis now requires a checkpoint-aware evaluator.",
        classification=OperationSemanticsClass.CHECKPOINT_RESUMABLE,
        checkpoint_resumable=True,
    )
    updated = registry.register(replacement, replace_current=True)
    assert updated.require("work:analyze") == replacement
    with pytest.raises(SemanticsRegistryError, match="not the current"):
        updated.resolve(
            current.operation_id,
            current.semantics_id,
            current.semantics_version,
            current.semantics_digest,
        )


def test_plugin_and_work_spec_retain_exact_semantics_reference() -> None:
    semantics = OperationSemanticsRegistry.builtins().require("work:analyze")
    descriptor = PluginDescriptor(
        plugin_id="test.analyzer",
        plugin_version="1.0.0",
        api_min_version="1.0",
        api_max_version="1.0",
        input_content_types=("text/plain",),
        input_artifact_types=("file",),
        output_schema_versions=("1.0",),
        resources=PluginResourceLimits(5, 1024 * 1024, 1024, 0, 30),
        provenance=PluginProvenance("test", "builtin://test", "a" * 64),
        supported_backends=("in_process",),
        deterministic=True,
        cacheable=True,
        operation_semantics_id=semantics.semantics_id,
        operation_semantics_version=semantics.semantics_version,
        operation_semantics_digest=semantics.semantics_digest,
    )
    assert PluginDescriptor.from_dict(descriptor.to_dict()) == descriptor

    created_at = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    spec = WorkSpec(
        operation_id="work:analyze",
        operation_version="1.0.0",
        handler_id="test.analyzer",
        handler_version="1.0.0",
        input_refs=(WorkInputRef("content-1", "content", "b" * 64, 4, "text/plain"),),
        config_digest="c" * 64,
        policy_digest="d" * 64,
        registry_digest="e" * 64,
        resource_budget=ExecutionResourceBudget(max_wall_seconds=10, max_memory_bytes=1024 * 1024),
        deadline=created_at + timedelta(seconds=5),
        idempotency_key="idem-1",
        attempt_id="attempt-1",
        work_id="work-1",
        fencing_token="fence-1",
        created_at=created_at,
        operation_semantics_id=semantics.semantics_id,
        operation_semantics_version=semantics.semantics_version,
        operation_semantics_digest=semantics.semantics_digest,
    )
    assert WorkSpec.from_dict(spec.to_dict()) == spec


@pytest.mark.asyncio
async def test_persisted_phase_and_attempt_rows_retain_semantics_reference() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    semantics = OperationSemanticsRegistry.builtins().require("phase:review_promotion")
    job = JobRecord(job_id="semantics-job", root_id="semantics-root", source_path="./source")
    phase_run = PhaseRunRecord(
        phase_run_id="semantics-run",
        job_id=job.job_id,
        phase="review_promotion",
        ordinal=0,
        input_digest="a" * 64,
        config_digest="b" * 64,
        policy_digest="c" * 64,
        operation_semantics_id=semantics.semantics_id,
        operation_semantics_version=semantics.semantics_version,
        operation_semantics_digest=semantics.semantics_digest,
    )
    attempt = AttemptRecord(
        attempt_id="semantics-attempt",
        phase_run_id=phase_run.phase_run_id,
        job_id=job.job_id,
        ordinal=1,
        backend_id="inprocess",
        fencing_token="fence-1",
        input_digest="a" * 64,
        config_digest="b" * 64,
        policy_digest="c" * 64,
        operation_semantics_id=semantics.semantics_id,
        operation_semantics_version=semantics.semantics_version,
        operation_semantics_digest=semantics.semantics_digest,
    )
    async with store.transaction() as transaction:
        await store.jobs.create(job, transaction=transaction)
        await store.phase_runs.create(phase_run, transaction=transaction)
        await store.attempts.create(attempt, transaction=transaction)

    assert await store.phase_runs.get(phase_run.phase_run_id) == phase_run
    assert await store.attempts.get(attempt.attempt_id) == attempt
    await store.close()
