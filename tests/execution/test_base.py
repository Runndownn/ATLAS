"""Contract, determinism, authority, and hostile-input tests for execution."""

from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given, strategies as st

from atlas.execution import (
    BackendCapabilities,
    BackendHealth,
    BackendHealthStatus,
    CancelRequest,
    CancellationResult,
    CancellationStatus,
    ExecutionResourceBudget,
    WorkInputRef,
    WorkOutputRef,
    WorkResult,
    WorkResultStatus,
    WorkSpec,
    WorkUsage,
)


CREATED_AT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
BUDGET = ExecutionResourceBudget(
    max_cpu_seconds=10,
    max_wall_seconds=120,
    max_memory_bytes=1024,
    max_output_bytes=2048,
    max_temp_bytes=1024,
    max_processes=1,
    max_findings=10,
    max_diagnostics=5,
)


def _spec(**overrides: object) -> WorkSpec:
    values: dict[str, object] = {
        "operation_id": "analyze",
        "operation_version": "1.0",
        "handler_id": "bundled.analyzer",
        "handler_version": "1.2.0",
        "input_refs": (
            WorkInputRef(
                reference_id="occurrence-1",
                identity_kind="content",
                identity_digest="a" * 64,
                size_bytes=12,
                content_type="text/plain",
            ),
        ),
        "config_digest": "b" * 64,
        "policy_digest": "c" * 64,
        "registry_digest": "d" * 64,
        "resource_budget": BUDGET,
        "deadline": CREATED_AT + timedelta(seconds=60),
        "idempotency_key": "attempt-1-analyze",
        "attempt_id": "attempt-1",
        "work_id": "work-1",
        "fencing_token": "fence-1",
        "created_at": CREATED_AT,
    }
    values.update(overrides)
    return WorkSpec(**values)


def _result(spec: WorkSpec, **overrides: object) -> WorkResult:
    values: dict[str, object] = {
        "work_id": spec.work_id,
        "spec_digest": spec.spec_digest,
        "operation_id": spec.operation_id,
        "operation_version": spec.operation_version,
        "handler_id": spec.handler_id,
        "handler_version": spec.handler_version,
        "attempt_id": spec.attempt_id,
        "fencing_token": spec.fencing_token,
        "config_digest": spec.config_digest,
        "policy_digest": spec.policy_digest,
        "registry_digest": spec.registry_digest,
        "status": WorkResultStatus.SUCCEEDED,
        "backend_id": "inprocess",
        "backend_version": "1.0",
        "findings": ({"category": "example", "observation": "bounded"},),
        "usage": WorkUsage(
            cpu_seconds=1,
            wall_seconds=2,
            memory_bytes=512,
            output_bytes=128,
            temp_bytes=64,
            processes=0,
            findings=1,
            diagnostics=0,
        ),
        "started_at": CREATED_AT + timedelta(seconds=1),
        "ended_at": CREATED_AT + timedelta(seconds=2),
    }
    values.update(overrides)
    return WorkResult(**values)


def test_work_spec_is_immutable_round_trippable_and_digest_stable() -> None:
    spec = _spec()
    wire = spec.to_dict()
    restored = WorkSpec.from_dict(wire)

    assert restored == spec
    assert restored.spec_digest == spec.spec_digest
    assert WorkSpec.from_dict(dict(reversed(wire.items()))).spec_digest == spec.spec_digest
    with pytest.raises(FrozenInstanceError):
        spec.work_id = "other"  # type: ignore[misc]


def test_work_spec_rejects_unscoped_path_like_references() -> None:
    with pytest.raises(ValueError, match="opaque scoped reference"):
        _spec(work_id="/tmp/secret")
    with pytest.raises(ValueError, match="opaque scoped reference"):
        WorkInputRef(
            reference_id="../secret",
            identity_kind="content",
            identity_digest="a" * 64,
            size_bytes=1,
        )


def test_work_result_round_trip_binds_output_manifest_and_digest() -> None:
    spec = _spec()
    output = WorkOutputRef(
        reference_id="derived-1",
        identity_digest="e" * 64,
        size_bytes=7,
        content_type="application/json",
        logical_name="finding.json",
    )
    result = _result(spec, output_refs=(output,))

    restored = WorkResult.from_dict(result.to_dict())
    assert restored == result
    assert restored.output_manifest_digest == result.output_manifest_digest
    assert restored.result_digest == result.result_digest
    assert restored.findings[0]["category"] == "example"


def test_work_result_validation_reports_foreign_stale_and_budget_violations() -> None:
    spec = _spec()
    result = _result(
        spec,
        work_id="other-work",
        fencing_token="fence-old",
        usage=WorkUsage(memory_bytes=2048, findings=11),
    )

    validation = result.validate_against(spec, expected_backend_id="inprocess")

    assert validation.accepted is False
    assert validation.foreign is True
    assert validation.stale is True
    assert validation.budget_exceeded is True
    assert {issue.code for issue in validation.issues} >= {
        "work_id_mismatch",
        "fencing_token_mismatch",
        "resource_budget_exceeded",
    }


def test_late_success_is_stale_but_explicit_timeout_is_valid_outcome() -> None:
    spec = _spec()
    late = _result(spec, ended_at=spec.deadline + timedelta(seconds=1))
    late_validation = late.validate_against(spec)
    assert late_validation.accepted is False
    assert late_validation.stale is True
    assert late_validation.code == "deadline_exceeded"

    timeout = _result(
        spec,
        status=WorkResultStatus.TIMED_OUT,
        error_code="deadline_exceeded",
        ended_at=spec.deadline + timedelta(seconds=1),
    )
    assert timeout.validate_against(spec).accepted is True


def test_malformed_wire_result_is_a_structured_validation_failure() -> None:
    spec = _spec()
    wire = _result(spec).to_dict()
    wire["output_manifest_digest"] = "f" * 64

    parsed = WorkResult.parse(wire)

    assert parsed.result is None
    assert parsed.validation.accepted is False
    assert parsed.validation.code == "output_manifest_mismatch"
    assert parsed.validation.issues[0].category == "malformed"


def test_result_parser_never_promotes_arbitrary_json_to_authority() -> None:
    parsed = WorkResult.parse({"status": "succeeded", "findings": [{"secret": "token=hidden"}]})
    assert parsed.result is None
    assert parsed.validation.accepted is False
    assert parsed.validation.code == "malformed_result"


@given(st.dictionaries(st.text(max_size=12), st.recursive(st.none() | st.booleans() | st.integers() | st.text(max_size=32), lambda children: st.lists(children, max_size=4) | st.dictionaries(st.text(max_size=8), children, max_size=4), max_leaves=12), max_size=12))
def test_malformed_result_fuzz_is_bounded(payload: dict[str, object]) -> None:
    parsed = WorkResult.parse(payload)
    assert parsed.result is None
    assert parsed.validation.accepted is False
    assert parsed.validation.issues


def test_backend_capability_negotiation_is_explicit_and_versioned() -> None:
    spec = _spec()
    capabilities = BackendCapabilities(
        backend_id="inprocess",
        backend_version="1.0",
        max_resource_budget=BUDGET,
    )
    accepted = capabilities.negotiate(spec)
    assert accepted.accepted is True
    assert accepted.spec_schema_version == "1.0"
    assert accepted.result_schema_version == "1.0"
    assert BackendCapabilities.from_dict(capabilities.to_dict()) == capabilities

    unsupported = capabilities.negotiate(_spec(operation_version="2.0"))
    assert unsupported.accepted is False
    assert unsupported.reason_code == "operation_version_unsupported"


def test_cancellation_and_health_records_are_bounded_wire_contracts() -> None:
    spec = _spec()
    request = CancelRequest(
        work_id=spec.work_id,
        spec_digest=spec.spec_digest,
        fencing_token=spec.fencing_token,
        reason="operator_requested",
        idempotency_key="cancel-1",
        requested_at=CREATED_AT,
    )
    cancellation = CancellationResult(
        work_id=spec.work_id,
        spec_digest=spec.spec_digest,
        fencing_token=spec.fencing_token,
        backend_id="inprocess",
        backend_version="1.0",
        status=CancellationStatus.ACCEPTED,
        observed_at=CREATED_AT,
    )
    health = BackendHealth(
        backend_id="inprocess",
        backend_version="1.0",
        status=BackendHealthStatus.READY,
        observed_at=CREATED_AT,
        details={"queue_depth": 0, "token": "secret=redacted"},
    )

    assert request.to_dict()["fencing_token"] == spec.fencing_token
    assert cancellation.to_dict()["status"] == "accepted"
    assert health.to_dict()["details"]["token"] == "secret=<REDACTED>"


def test_execution_contract_has_no_state_store_or_transition_authority() -> None:
    from atlas.execution import base

    tree = ast.parse(open(base.__file__, encoding="utf-8").read())  # noqa: PTH123
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    imported_modules = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert not names & {
        "StateStore",
        "JobStore",
        "LifecycleCoordinator",
        "TransitionCommand",
    }
    assert not any(module.startswith(("atlas.persistence", "atlas.core")) for module in imported_modules)
