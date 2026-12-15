"""Coordinator-side validation for untrusted execution results.

The execution backend can only report observations.  This module is the
pure validation layer used by the lifecycle coordinator before it asks the
state store to mutate an attempt.  It deliberately depends on models and
execution contracts, not on persistence or lifecycle services, so the same
rules can be used by a future subprocess or remote backend adapter.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from atlas.models.attempts import AttemptRecord
from atlas.models.states import AttemptState

from .base import (
    WorkResult,
    WorkResultStatus,
    WorkResultValidation,
    WorkSpec,
    WorkValidationIssue,
)


RESULT_VALIDATION_SCHEMA_VERSION = "1.0"

ContentIdentityLookup = Callable[[str], Awaitable[object | None]]
WorkspaceLookup = Callable[[str], Awaitable[object | None]]


@dataclass(frozen=True)
class ResultValidationPolicy:
    """Fail-closed coordinator checks for output publication.

    Output records are content-addressed, but a digest alone is not proof
    that the content identity exists or that the output was produced under
    the current attempt's workspace.  Production acceptance therefore
    requires both authorities when a result carries outputs.
    """

    require_verified_outputs: bool = True
    require_workspace_binding: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.require_verified_outputs, bool):
            raise TypeError("require_verified_outputs must be a boolean")
        if not isinstance(self.require_workspace_binding, bool):
            raise TypeError("require_workspace_binding must be a boolean")


@dataclass(frozen=True)
class CoordinatorResultValidation:
    """Non-mutating validation projection used by the commit boundary."""

    result: WorkResult | None
    validation: WorkResultValidation
    target_state: AttemptState | None = None

    @property
    def accepted(self) -> bool:
        return self.validation.accepted

    @property
    def code(self) -> str:
        return self.validation.code


def _issue(
    code: str,
    field_name: str,
    message: str,
    category: str = "malformed",
) -> WorkValidationIssue:
    return WorkValidationIssue(code, field_name, message, category)


def _value(value: object) -> object:
    return getattr(value, "value", value)


def _target_state(status: str) -> AttemptState | None:
    return {
        WorkResultStatus.SUCCEEDED.value: AttemptState.SUCCEEDED,
        WorkResultStatus.FAILED.value: AttemptState.FAILED,
        WorkResultStatus.TIMED_OUT.value: AttemptState.TIMED_OUT,
        WorkResultStatus.CANCELLED.value: AttemptState.CANCELLED,
    }.get(status)


async def validate_work_result(
    result_or_payload: WorkResult | Mapping[str, Any] | object,
    spec: WorkSpec,
    attempt: AttemptRecord | None,
    *,
    expected_backend_id: str | None = None,
    content_lookup: ContentIdentityLookup | None = None,
    workspace_lookup: WorkspaceLookup | None = None,
    policy: ResultValidationPolicy | None = None,
    now: datetime | None = None,
) -> CoordinatorResultValidation:
    """Validate one result against immutable work and durable attempt facts.

    The function never changes state and never treats a backend status as a
    lifecycle decision.  A mapping is parsed through the strict wire parser;
    malformed payloads return bounded rejection evidence rather than raising.
    """

    if not isinstance(spec, WorkSpec):
        raise TypeError("spec must be a WorkSpec")
    if policy is None:
        policy = ResultValidationPolicy()
    if now is not None and (now.tzinfo is None or now.utcoffset() is None):
        raise ValueError("now must be timezone-aware")

    if isinstance(result_or_payload, WorkResult):
        result = result_or_payload
        parsed_validation = WorkResultValidation.ok()
    else:
        parsed = WorkResult.parse(result_or_payload)
        result = parsed.result
        parsed_validation = parsed.validation
    if result is None:
        return CoordinatorResultValidation(result=None, validation=parsed_validation)

    issues = list(parsed_validation.issues)
    backend_id = expected_backend_id
    if backend_id is None and attempt is not None:
        backend_id = attempt.backend_id
    base_validation = result.validate_against(spec, expected_backend_id=backend_id, now=now)
    issues.extend(base_validation.issues)

    if attempt is None:
        issues.append(_issue("attempt_not_found", "attempt_id", "the referenced attempt does not exist", "stale"))
        return CoordinatorResultValidation(
            result=result,
            validation=WorkResultValidation.rejected(*issues),
        )

    # WorkSpec is the coordinator's exact expected identity.  These checks
    # prevent a caller from supplying a different spec that merely happens to
    # use the same attempt ID.
    comparisons = (
        ("spec.attempt_id", spec.attempt_id, attempt.attempt_id, "attempt_spec_mismatch"),
        ("spec.config_digest", spec.config_digest, attempt.config_digest, "attempt_config_mismatch"),
        ("spec.policy_digest", spec.policy_digest, attempt.policy_digest, "attempt_policy_mismatch"),
        ("spec.fencing_token", spec.fencing_token, attempt.fencing_token, "attempt_fence_mismatch"),
    )
    for field_name, actual, expected, code in comparisons:
        if actual != expected:
            issues.append(_issue(code, field_name, "WorkSpec does not match the durable attempt identity", "stale"))
    if attempt.plugin_id is not None and spec.handler_id != attempt.plugin_id:
        issues.append(_issue("attempt_handler_mismatch", "handler_id", "WorkSpec handler differs from the durable attempt", "foreign"))
    if attempt.plugin_version is not None and spec.handler_version != attempt.plugin_version:
        issues.append(_issue("attempt_handler_version_mismatch", "handler_version", "WorkSpec handler version differs from the durable attempt", "foreign"))

    if attempt.state != AttemptState.RUNNING.value:
        issues.append(_issue("attempt_not_running", "attempt.state", "only a currently running attempt may accept a terminal result", "stale"))

    target_state = _target_state(result.status)
    if target_state is None:
        issues.append(_issue("backend_rejected", "status", "a rejected backend result cannot publish outputs or change lifecycle state", "execution"))

    output_bytes = sum(item.size_bytes for item in result.output_refs)
    if output_bytes > spec.resource_budget.max_output_bytes:
        issues.append(_issue("output_budget_exceeded", "output_refs", "output references exceed the authorized output-byte budget", "budget"))
    if result.usage.output_bytes < output_bytes:
        issues.append(_issue("output_usage_underreported", "usage.output_bytes", "reported output usage is smaller than the output manifest", "budget"))
    if result.usage.findings < len(result.findings):
        issues.append(_issue("finding_usage_underreported", "usage.findings", "reported finding usage is smaller than the returned findings", "budget"))
    if result.usage.diagnostics < len(result.diagnostics):
        issues.append(_issue("diagnostic_usage_underreported", "usage.diagnostics", "reported diagnostic usage is smaller than the returned diagnostics", "budget"))

    if result.output_refs and policy.require_verified_outputs:
        if content_lookup is None:
            issues.append(_issue("content_authority_unavailable", "output_refs", "verified content identity authority is required for output acceptance", "foreign"))
        else:
            for index, output in enumerate(result.output_refs):
                content_id = f"sha256:{output.identity_digest}"
                identity = await content_lookup(content_id)
                prefix = f"output_refs.{index}"
                if identity is None:
                    issues.append(_issue("output_content_unknown", f"{prefix}.identity_digest", "output content identity is not durably registered", "foreign"))
                    continue
                if getattr(identity, "content_id", None) != content_id or getattr(identity, "digest", None) != output.identity_digest:
                    issues.append(_issue("output_content_identity_mismatch", f"{prefix}.identity_digest", "output content identity does not match the manifest digest", "foreign"))
                if getattr(identity, "size_bytes", None) != output.size_bytes:
                    issues.append(_issue("output_content_size_mismatch", f"{prefix}.size_bytes", "output size does not match the durable content identity", "foreign"))
                if _value(getattr(identity, "integrity_status", None)) != "verified":
                    issues.append(_issue("output_content_unverified", f"{prefix}.identity_digest", "output content identity is not verified", "foreign"))

    if result.output_refs and policy.require_workspace_binding:
        if workspace_lookup is None:
            issues.append(_issue("workspace_authority_unavailable", "output_refs", "attempt workspace authority is required for output acceptance", "foreign"))
        else:
            workspace = await workspace_lookup(attempt.attempt_id)
            if workspace is None:
                issues.append(_issue("attempt_workspace_missing", "output_refs", "the attempt has no durable workspace ownership record", "foreign"))
            else:
                workspace_id = getattr(workspace, "workspace_id", None)
                workspace_status = _value(getattr(workspace, "status", None))
                if workspace_status not in {"CREATED", "ACTIVE", "SEALED"}:
                    issues.append(_issue("attempt_workspace_unavailable", "output_refs", "the attempt workspace is not available for result publication", "stale"))
                for index, output in enumerate(result.output_refs):
                    if output.workspace_id is None:
                        issues.append(_issue("output_workspace_unbound", f"output_refs.{index}.workspace_id", "every output must identify its attempt-owned workspace", "foreign"))
                    elif output.workspace_id != workspace_id:
                        issues.append(_issue("output_workspace_mismatch", f"output_refs.{index}.workspace_id", "output is bound to a different workspace", "foreign"))

    validation = WorkResultValidation.ok() if not issues else WorkResultValidation.rejected(*issues)
    return CoordinatorResultValidation(result=result, validation=validation, target_state=target_state)


__all__ = [
    "ContentIdentityLookup",
    "CoordinatorResultValidation",
    "RESULT_VALIDATION_SCHEMA_VERSION",
    "ResultValidationPolicy",
    "WorkspaceLookup",
    "validate_work_result",
]
