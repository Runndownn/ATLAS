"""Trusted, policy-gated in-process execution for typed ATLAS analyzers.

This backend is a trusted adapter, not a sandbox.  Its safety property is
that only a frozen registry entry with an enabled bundled trust decision is
resolved, and the handler receives only the mediated :class:`AnalysisContext`
provided by the composition root.  It never receives a StateStore, lifecycle
record, source root, or raw path and it never commits authoritative state.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from atlas.models.contracts import aware_utc
from atlas.plugins.contracts import (
    MAX_PLUGIN_READ_BYTES,
    AnalysisContext,
    AnalysisFinding,
    AnalysisInputRef,
    PluginDescriptor,
)
from atlas.plugins.policy import PolicyState, TrustTier
from atlas.plugins.registry import PluginLookupError, PluginRegistry, PluginState
from atlas.recovery.registry import OperationSemanticsRegistry

from .base import (
    BackendCapabilities,
    BackendHealth,
    BackendHealthStatus,
    BackendNegotiation,
    CancelRequest,
    CancellationResult,
    CancellationStatus,
    DiagnosticLevel,
    ExecutionResourceBudget,
    WorkDiagnostic,
    WorkResult,
    WorkResultStatus,
    WorkSpec,
    WorkUsage,
)


IN_PROCESS_BACKEND_ID = "in_process"
IN_PROCESS_BACKEND_VERSION = "1.0"
MAX_COMPLETED_RESULTS = 1024

ContextFactory = Callable[[WorkSpec, PluginDescriptor], AnalysisContext]


class InProcessBackendError(RuntimeError):
    """Base error for composition-time backend failures."""


class InProcessAdmissionError(InProcessBackendError):
    """Raised when the composition root cannot provide a frozen trusted registry."""


class _HandlerFailure(Exception):
    """Internal bounded handler failure carrying a stable result code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class _RunningWork:
    spec: WorkSpec
    task: asyncio.Task[WorkResult]


def _utc_now() -> datetime:
    return datetime.now(UTC)


class InProcessBackend:
    """Execute explicitly trusted bundled handlers through one frozen view."""

    backend_id = IN_PROCESS_BACKEND_ID
    backend_version = IN_PROCESS_BACKEND_VERSION

    def __init__(
        self,
        registry: PluginRegistry,
        *,
        context_factory: ContextFactory | None = None,
        max_resource_budget: ExecutionResourceBudget | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if not isinstance(registry, PluginRegistry):
            raise TypeError("registry must be a PluginRegistry")
        if not registry.frozen:
            raise InProcessAdmissionError("in-process execution requires a frozen plugin registry")
        if registry.trust_policy is None:
            raise InProcessAdmissionError("in-process execution requires an explicit trust policy")
        if context_factory is not None and not callable(context_factory):
            raise TypeError("context_factory must be callable")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self._registry = registry
        self._snapshot = registry.snapshot
        self._policy = registry.trust_policy
        self._context_factory = context_factory
        self._clock = clock
        self._lock = asyncio.Lock()
        self._running: dict[str, _RunningWork] = {}
        self._completed: dict[str, WorkResult] = {}
        self._cancel_reasons: dict[str, str] = {}
        self._capabilities = BackendCapabilities(
            backend_id=self.backend_id,
            backend_version=self.backend_version,
            max_resource_budget=max_resource_budget or self._budget_from_policy(),
        )

    def _budget_from_policy(self) -> ExecutionResourceBudget:
        ceiling = self._policy.resource_ceiling
        return ExecutionResourceBudget(
            max_cpu_seconds=ceiling.max_cpu_seconds,
            max_wall_seconds=ceiling.timeout_seconds,
            max_memory_bytes=ceiling.max_memory_bytes,
            max_output_bytes=64 * 1024 * 1024,
            max_temp_bytes=ceiling.max_temp_bytes,
            max_processes=ceiling.max_processes,
            max_findings=4096,
            max_diagnostics=256,
        )

    def capabilities(self) -> BackendCapabilities:
        return self._capabilities

    def _identity_negotiation_failure(self, spec: WorkSpec, code: str, message: str) -> BackendNegotiation:
        return BackendNegotiation(
            accepted=False,
            backend_id=self.backend_id,
            backend_version=self.backend_version,
            spec_schema_version=spec.schema_version,
            result_schema_version="1.0",
            operation_version=spec.operation_version,
            reason_code=code,
            message=message,
        )

    def negotiate(self, spec: WorkSpec) -> BackendNegotiation:
        if not isinstance(spec, WorkSpec):
            raise TypeError("spec must be a WorkSpec")
        result = self._capabilities.negotiate(spec)
        if not result.accepted:
            return result
        if spec.registry_digest != self._snapshot.registry_digest:
            return self._identity_negotiation_failure(spec, "registry_digest_mismatch", "WorkSpec targets a different frozen registry")
        if spec.registry_version != self._snapshot.schema_version:
            return self._identity_negotiation_failure(spec, "registry_version_mismatch", "WorkSpec targets an unsupported registry version")
        if spec.policy_version != self._policy.policy_version:
            return self._identity_negotiation_failure(spec, "policy_version_mismatch", "WorkSpec targets a different trust-policy version")
        if spec.policy_digest != self._policy.policy_digest:
            return self._identity_negotiation_failure(spec, "policy_digest_mismatch", "WorkSpec targets a different trust-policy digest")
        return result

    def _admit(self, spec: WorkSpec) -> tuple[PluginDescriptor, object] | tuple[None, str, str]:
        """Check frozen policy identity before instantiating any handler."""

        negotiation = self.negotiate(spec)
        if not negotiation.accepted:
            return None, negotiation.reason_code, negotiation.message
        try:
            state = self._registry.state(spec.handler_id)
        except PluginLookupError as exc:
            return None, "handler_unavailable", str(exc)
        if state.state != PluginState.AVAILABLE.value or state.descriptor is None:
            return None, "handler_unavailable", f"handler {spec.handler_id} is not available"
        decision = state.policy_decision
        if decision is None:
            return None, "trust_policy_missing", "handler has no retained trust decision"
        if decision.state != PolicyState.ENABLED.value:
            return None, "trust_policy_denied", "handler is not enabled by the frozen trust policy"
        if decision.trust_tier != TrustTier.BUNDLED_TRUSTED.value:
            return None, "in_process_trust_required", "only bundled trusted handlers may run in process"
        if decision.required_backend != self.backend_id:
            return None, "backend_policy_mismatch", "trust policy selected a different execution backend"
        descriptor = state.descriptor
        current_semantics = OperationSemanticsRegistry.builtins().current(spec.operation_id)
        if current_semantics is not None:
            if (
                spec.operation_semantics_id != current_semantics.semantics_id
                or spec.operation_semantics_version != current_semantics.semantics_version
                or spec.operation_semantics_digest != current_semantics.semantics_digest
            ):
                return None, "operation_semantics_stale", "WorkSpec does not carry the current operation semantics reference"
            if (
                descriptor.operation_semantics_id != current_semantics.semantics_id
                or descriptor.operation_semantics_version != current_semantics.semantics_version
                or descriptor.operation_semantics_digest != current_semantics.semantics_digest
            ):
                return None, "plugin_semantics_overclaim", "plugin semantics do not match the current operation contract"
        if descriptor.plugin_version != spec.handler_version:
            return None, "handler_version_mismatch", "WorkSpec handler version differs from the frozen descriptor"
        limits = decision.resource_limits
        budget = spec.resource_budget
        if (
            budget.max_cpu_seconds > limits.max_cpu_seconds
            or budget.max_wall_seconds > limits.timeout_seconds
            or budget.max_memory_bytes > limits.max_memory_bytes
            or budget.max_temp_bytes > limits.max_temp_bytes
            or budget.max_processes > limits.max_processes
        ):
            return None, "resource_budget_exceeds_policy", "WorkSpec resource budget exceeds the handler policy limit"
        try:
            plugin = self._registry.resolve_for_backend(spec.handler_id, backend_id=self.backend_id)
        except Exception as exc:
            return None, "handler_resolution_failed", self._safe_exception_message(exc)
        if getattr(plugin, "descriptor", None) != descriptor:
            return None, "handler_descriptor_changed", "handler descriptor changed after registry freeze"
        return descriptor, plugin

    async def submit(self, spec: WorkSpec) -> WorkResult:
        """Run one admitted handler; duplicate identical work is idempotent."""

        if not isinstance(spec, WorkSpec):
            raise TypeError("spec must be a WorkSpec")
        negotiation = self.negotiate(spec)
        if not negotiation.accepted:
            return self._rejected(spec, negotiation.reason_code, negotiation.message)
        admission = self._admit(spec)
        if admission[0] is None:
            _, code, message = admission
            return self._rejected(spec, code, message)
        descriptor, plugin = admission
        async with self._lock:
            completed = self._completed.get(spec.work_id)
            if completed is not None:
                if completed.spec_digest == spec.spec_digest:
                    return completed
                return self._rejected(spec, "work_id_conflict", "work ID is already bound to a different WorkSpec")
            running = self._running.get(spec.work_id)
            if running is not None:
                if running.spec.spec_digest != spec.spec_digest:
                    return self._rejected(spec, "work_id_conflict", "work ID is already running a different WorkSpec")
                task = running.task
            else:
                task = asyncio.create_task(self._execute(spec, descriptor, plugin), name=f"atlas:{spec.work_id}")
                self._running[spec.work_id] = _RunningWork(spec=spec, task=task)
        # A caller cancelling its await must not cancel the backend-owned work;
        # cancellation is an explicit fenced backend operation.
        return await asyncio.shield(task)

    async def cancel(self, request: CancelRequest) -> CancellationResult:
        """Cancel one fenced work item without changing lifecycle state."""

        if not isinstance(request, CancelRequest):
            raise TypeError("request must be a CancelRequest")
        async with self._lock:
            running = self._running.get(request.work_id)
            completed = self._completed.get(request.work_id)
            if running is None:
                if completed is None:
                    return self._cancellation_result(request, CancellationStatus.NOT_FOUND, "work_not_found", "work is not known to this backend")
                if completed.spec_digest != request.spec_digest or completed.fencing_token != request.fencing_token:
                    return self._cancellation_result(request, CancellationStatus.REJECTED, "fencing_mismatch", "cancellation identity does not match completed work")
                return self._cancellation_result(request, CancellationStatus.ALREADY_TERMINAL, "already_terminal", "work already has a terminal result")
            if running.spec.spec_digest != request.spec_digest or running.spec.fencing_token != request.fencing_token:
                return self._cancellation_result(request, CancellationStatus.REJECTED, "fencing_mismatch", "cancellation identity does not match running work")
            self._cancel_reasons[request.work_id] = request.reason
            running.task.cancel()
            return self._cancellation_result(request, CancellationStatus.ACCEPTED, None, "cancellation accepted")

    async def health(self) -> BackendHealth:
        """Report the frozen-registry view and active work count."""

        async with self._lock:
            active = len(self._running)
            completed = len(self._completed)
        unchanged = self._registry.snapshot.registry_digest == self._snapshot.registry_digest
        status = BackendHealthStatus.READY if unchanged else BackendHealthStatus.UNAVAILABLE
        return BackendHealth(
            backend_id=self.backend_id,
            backend_version=self.backend_version,
            status=status,
            observed_at=self._timestamp("observed_at"),
            details={
                "registry_digest": self._snapshot.registry_digest,
                "policy_version": self._policy.policy_version,
                "policy_digest": self._policy.policy_digest,
                "active_work": active,
                "completed_cache": completed,
                "registry_frozen": self._registry.frozen,
            },
        )

    async def _execute(self, spec: WorkSpec, descriptor: PluginDescriptor, plugin: object) -> WorkResult:
        started_at = self._timestamp("started_at")
        started_monotonic = time.monotonic()
        started_cpu = time.process_time()
        diagnostics: list[WorkDiagnostic] = []
        result: WorkResult
        try:
            remaining = (spec.deadline - self._timestamp("deadline_check")).total_seconds()
            if remaining <= 0:
                result = self._timed_out(spec, started_at, diagnostics, code="deadline_expired_before_start")
            else:
                context = self._context_for(spec, descriptor, diagnostics)
                async with asyncio.timeout(remaining):
                    raw = getattr(plugin, "analyze")(context)
                    if inspect.isawaitable(raw):
                        raw = await raw
                    findings = await self._normalize_findings(raw, spec, descriptor)
                ended_at = self._timestamp("ended_at")
                if ended_at > spec.deadline:
                    result = self._timed_out(spec, started_at, diagnostics, code="late_completion_discarded")
                else:
                    result = self._success(spec, started_at, ended_at, findings, diagnostics, started_monotonic, started_cpu)
        except asyncio.TimeoutError:
            result = self._timed_out(spec, started_at, diagnostics, code="deadline_exceeded")
        except asyncio.CancelledError:
            reason = self._cancel_reasons.get(spec.work_id, "cancelled")
            result = self._cancelled(spec, started_at, diagnostics, reason)
        except _HandlerFailure as exc:
            self._append_diagnostic(diagnostics, exc.code, str(exc), level=DiagnosticLevel.ERROR)
            result = self._failed(spec, started_at, diagnostics, exc.code, str(exc), started_monotonic, started_cpu)
        except BaseException as exc:
            code = "handler_base_exception" if not isinstance(exc, Exception) else "handler_exception"
            message = self._safe_exception_message(exc)
            self._append_diagnostic(diagnostics, code, message, level=DiagnosticLevel.ERROR, fields={"exception_type": type(exc).__name__})
            result = self._failed(spec, started_at, diagnostics, code, message, started_monotonic, started_cpu)
        finally:
            await self._finish(spec, result)
        return result

    async def _normalize_findings(
        self,
        raw: object,
        spec: WorkSpec,
        descriptor: PluginDescriptor,
    ) -> tuple[AnalysisFinding, ...]:
        items: list[object] = []
        if hasattr(raw, "__aiter__"):
            async for item in raw:  # type: ignore[union-attr]
                items.append(item)
        elif isinstance(raw, Iterable) and not isinstance(raw, (str, bytes, Mapping)):
            items.extend(raw)
        else:
            raise _HandlerFailure("handler_output_invalid", "handler must return an iterable of normalized findings")
        if len(items) > spec.resource_budget.max_findings:
            raise _HandlerFailure("finding_budget_exceeded", "handler returned more findings than the WorkSpec budget")
        normalized: list[AnalysisFinding] = []
        for item in items:
            if isinstance(item, AnalysisFinding):
                finding = item
            elif isinstance(item, Mapping):
                finding = self._finding_from_mapping(item, spec, descriptor)
            else:
                raise _HandlerFailure("handler_output_invalid", "handler returned a non-finding result")
            if finding.plugin_id != descriptor.plugin_id or finding.plugin_version != descriptor.plugin_version:
                raise _HandlerFailure("finding_attribution_mismatch", "handler returned a finding attributed to another plugin")
            normalized.append(finding)
        return tuple(normalized)

    @staticmethod
    def _finding_from_mapping(
        item: Mapping[str, Any],
        spec: WorkSpec,
        descriptor: PluginDescriptor,
    ) -> AnalysisFinding:
        allowed = {
            "plugin_id", "plugin_version", "output_schema_version", "category", "observation", "source_ref",
            "severity", "confidence", "evidence_type", "content_ref", "relationships", "tool_version",
            "model_provider", "model_version", "prompt_digest", "observed_at", "recorded_at", "structured_data",
            "finding_id", "schema_version",
        }
        payload = dict(item)
        unknown = {key: value for key, value in payload.items() if key not in allowed}
        payload = {key: value for key, value in payload.items() if key in allowed}
        payload.update({
            "plugin_id": descriptor.plugin_id,
            "plugin_version": descriptor.plugin_version,
            "output_schema_version": payload.get("output_schema_version", descriptor.output_schema_versions[0]),
            "source_ref": payload.get("source_ref", spec.input_refs[0].reference_id),
            "category": payload.get("category", "execution.result"),
        })
        if unknown:
            structured = dict(payload.get("structured_data") or {})
            structured["backend_payload"] = unknown
            payload["structured_data"] = structured
        if "observation" not in payload:
            payload["observation"] = json.dumps(unknown or payload, ensure_ascii=False, sort_keys=True, default=str)
        return AnalysisFinding.from_mapping(payload)

    def _context_for(
        self,
        spec: WorkSpec,
        descriptor: PluginDescriptor,
        diagnostics: list[WorkDiagnostic],
    ) -> AnalysisContext:
        async def collect(code: str, fields: Mapping[str, Any]) -> None:
            self._append_diagnostic(diagnostics, code, "plugin diagnostic", fields=fields)

        if self._context_factory is None:
            ref = spec.input_refs[0]
            context = AnalysisContext(
                input=AnalysisInputRef(
                    source_ref=ref.reference_id,
                    relative_path=ref.reference_id,
                    artifact_type=ref.identity_kind,
                    size_bytes=ref.size_bytes,
                    content_ref=f"sha256:{ref.identity_digest}",
                    content_type=ref.content_type,
                ),
                execution_id=spec.work_id,
                plugin_id=descriptor.plugin_id,
                plugin_version=descriptor.plugin_version,
                max_read_bytes=MAX_PLUGIN_READ_BYTES,
                _emit_diagnostic=collect,
            )
        else:
            context = self._context_factory(spec, descriptor)
            if not isinstance(context, AnalysisContext):
                raise _HandlerFailure("context_invalid", "context factory did not return an AnalysisContext")
        if context.plugin_id != descriptor.plugin_id or context.plugin_version != descriptor.plugin_version:
            raise _HandlerFailure("context_identity_mismatch", "mediated context identity differs from the frozen descriptor")
        if context.input.source_ref != spec.input_refs[0].reference_id:
            raise _HandlerFailure("context_input_mismatch", "mediated context input differs from the WorkSpec")
        existing = context._emit_diagnostic

        async def collect_and_forward(code: str, fields: Mapping[str, Any]) -> None:
            await collect(code, fields)
            if existing is not None:
                await existing(code, fields)

        return replace(context, _emit_diagnostic=collect_and_forward)

    async def _finish(self, spec: WorkSpec, result: WorkResult) -> None:
        async with self._lock:
            self._running.pop(spec.work_id, None)
            self._cancel_reasons.pop(spec.work_id, None)
            self._completed[spec.work_id] = result
            while len(self._completed) > MAX_COMPLETED_RESULTS:
                self._completed.pop(next(iter(self._completed)))

    def _success(
        self,
        spec: WorkSpec,
        started_at: datetime,
        ended_at: datetime,
        findings: tuple[AnalysisFinding, ...],
        diagnostics: list[WorkDiagnostic],
        started_monotonic: float,
        started_cpu: float,
    ) -> WorkResult:
        finding_dicts = tuple(finding.to_dict() for finding in findings)
        output_bytes = len(json.dumps(finding_dicts, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        usage = WorkUsage(
            cpu_seconds=max(0.0, time.process_time() - started_cpu),
            wall_seconds=max(0.0, time.monotonic() - started_monotonic),
            output_bytes=output_bytes,
            findings=len(findings),
            diagnostics=len(diagnostics),
        )
        return self._result(spec, WorkResultStatus.SUCCEEDED, started_at, ended_at, findings=finding_dicts, diagnostics=diagnostics, usage=usage)

    def _failed(
        self,
        spec: WorkSpec,
        started_at: datetime,
        diagnostics: list[WorkDiagnostic],
        code: str,
        message: str,
        started_monotonic: float,
        started_cpu: float,
    ) -> WorkResult:
        ended_at = self._timestamp("ended_at")
        usage = WorkUsage(
            cpu_seconds=max(0.0, time.process_time() - started_cpu),
            wall_seconds=max(0.0, time.monotonic() - started_monotonic),
            diagnostics=len(diagnostics),
        )
        return self._result(spec, WorkResultStatus.FAILED, started_at, ended_at, diagnostics=diagnostics, usage=usage, error_code=code, error_message=message)

    def _timed_out(
        self,
        spec: WorkSpec,
        started_at: datetime,
        diagnostics: list[WorkDiagnostic],
        *,
        code: str,
    ) -> WorkResult:
        self._append_diagnostic(diagnostics, code, "handler output was not accepted after the authorized deadline", level=DiagnosticLevel.WARNING)
        ended_at = self._timestamp("ended_at")
        return self._result(
            spec,
            WorkResultStatus.TIMED_OUT,
            started_at,
            ended_at,
            diagnostics=diagnostics,
            usage=WorkUsage(diagnostics=len(diagnostics)),
            error_code=code,
            error_message="execution exceeded the authorized deadline",
        )

    def _cancelled(
        self,
        spec: WorkSpec,
        started_at: datetime,
        diagnostics: list[WorkDiagnostic],
        reason: str,
    ) -> WorkResult:
        code = "execution_cancelled"
        self._append_diagnostic(diagnostics, code, "backend cancellation was observed", level=DiagnosticLevel.WARNING, fields={"reason": reason})
        return self._result(
            spec,
            WorkResultStatus.CANCELLED,
            started_at,
            self._timestamp("ended_at"),
            diagnostics=diagnostics,
            usage=WorkUsage(diagnostics=len(diagnostics)),
            error_code=code,
            error_message="execution was cancelled",
        )

    def _rejected(self, spec: WorkSpec, code: str, message: str) -> WorkResult:
        return self._result(
            spec,
            WorkResultStatus.REJECTED,
            None,
            None,
            diagnostics=(WorkDiagnostic(code=code, message=message, level=DiagnosticLevel.ERROR),),
            usage=WorkUsage(),
            error_code=code,
            error_message=message,
        )

    def _result(
        self,
        spec: WorkSpec,
        status: WorkResultStatus,
        started_at: datetime | None,
        ended_at: datetime | None,
        *,
        findings: tuple[Mapping[str, Any], ...] = (),
        diagnostics: Iterable[WorkDiagnostic] = (),
        usage: WorkUsage,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> WorkResult:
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
            status=status,
            backend_id=self.backend_id,
            backend_version=self.backend_version,
            findings=findings,
            diagnostics=tuple(diagnostics),
            usage=usage,
            started_at=started_at,
            ended_at=ended_at,
            error_code=error_code,
            error_message=error_message,
            registry_version=spec.registry_version,
            policy_version=spec.policy_version,
            operation_semantics_id=spec.operation_semantics_id,
            operation_semantics_version=spec.operation_semantics_version,
            operation_semantics_digest=spec.operation_semantics_digest,
        )

    def _cancellation_result(
        self,
        request: CancelRequest,
        status: CancellationStatus,
        error_code: str | None,
        message: str,
    ) -> CancellationResult:
        return CancellationResult(
            work_id=request.work_id,
            spec_digest=request.spec_digest,
            fencing_token=request.fencing_token,
            backend_id=self.backend_id,
            backend_version=self.backend_version,
            status=status,
            observed_at=self._timestamp("observed_at"),
            error_code=error_code,
            message=message,
        )

    @staticmethod
    def _safe_exception_message(exc: BaseException) -> str:
        message = f"{type(exc).__name__}: {exc}"[:2048]
        return message or "handler exception"

    @staticmethod
    def _append_diagnostic(
        diagnostics: list[WorkDiagnostic],
        code: str,
        message: str,
        *,
        level: DiagnosticLevel = DiagnosticLevel.INFO,
        fields: Mapping[str, Any] | None = None,
    ) -> None:
        if len(diagnostics) >= MAX_COMPLETED_RESULTS:
            return
        diagnostics.append(WorkDiagnostic(code=code, message=message, level=level, fields=fields or {}))

    def _timestamp(self, field_name: str) -> datetime:
        return aware_utc(self._clock(), field_name=field_name)


__all__ = [
    "IN_PROCESS_BACKEND_ID",
    "IN_PROCESS_BACKEND_VERSION",
    "InProcessAdmissionError",
    "InProcessBackend",
    "InProcessBackendError",
]
