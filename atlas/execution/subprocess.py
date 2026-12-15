"""Protocol-bound isolated execution backend.

This module owns backend admission and the typed handshake/result boundary.
It deliberately does not own OS process-group creation or descendant
termination; that authority belongs to the T22.1.2 process supervisor.  A
supervisor supplies a :class:`SubprocessTransport` whose channel carries one
length-delimited protocol frame at a time.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

from atlas.models.contracts import aware_utc
from atlas.plugins.contracts import AnalysisFinding, PluginDescriptor
from atlas.plugins.policy import PolicyState
from atlas.plugins.registry import PluginLookupError, PluginRegistry, PluginState
from atlas.recovery.registry import OperationSemanticsRegistry

from .artifact_access import ArtifactAccessBroker, ArtifactAccessError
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
from .protocol import (
    ErrorEnvelope,
    ExecutionRequest,
    HostHello,
    PluginHello,
    ProgressEnvelope,
    ProtocolError,
    ProtocolRole,
    ProtocolSession,
    ResultEnvelope,
    SUBPROCESS_PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSION,
    encode_frame,
    negotiate_protocol_version,
)
from .process_supervisor import ProcessSupervisorError, sanitize_environment


SUBPROCESS_BACKEND_ID = "isolated_process"
SUBPROCESS_BACKEND_VERSION = "1.0"
MAX_COMPLETED_SUBPROCESS_RESULTS = 1024
class SubprocessBackendError(RuntimeError):
    """Base error for isolated backend composition failures."""


class SubprocessAdmissionError(SubprocessBackendError):
    """Raised when the frozen registry/policy cannot admit isolation."""


@runtime_checkable
class SubprocessChannel(Protocol):
    """One framed bidirectional channel supplied by the process supervisor."""

    async def send(self, frame: bytes) -> None:
        """Send exactly one already-framed protocol message."""
        ...

    async def receive(self) -> bytes | None:
        """Receive exactly one frame, or ``None`` on clean stream closure."""
        ...

    async def close(self) -> None:
        """Close the transport without changing lifecycle state."""
        ...


@runtime_checkable
class SubprocessTransport(Protocol):
    """Factory implemented by the later process supervisor."""

    async def open(self, spec: WorkSpec) -> SubprocessChannel:
        """Open a channel bound to one immutable WorkSpec attempt."""
        ...


TransportFactory = Callable[[WorkSpec], Awaitable[SubprocessChannel]]
ProgressCallback = Callable[[ProgressEnvelope], Awaitable[None]]
WorkspaceIDFactory = Callable[[WorkSpec], str]


@dataclass
class _RunningSubprocess:
    spec: WorkSpec
    channel: SubprocessChannel
    session: ProtocolSession
    task: asyncio.Task[WorkResult]
    cancel_requested: bool = False


def _utc_now() -> datetime:
    return datetime.now(UTC)


class SubprocessBackend:
    """Admit isolated plugins and exchange only typed mediated frames."""

    backend_id = SUBPROCESS_BACKEND_ID
    backend_version = SUBPROCESS_BACKEND_VERSION

    def __init__(
        self,
        registry: PluginRegistry,
        *,
        transport: SubprocessTransport | TransportFactory | None = None,
        artifact_broker: ArtifactAccessBroker | None = None,
        workspace_id_factory: WorkspaceIDFactory | None = None,
        progress_callback: ProgressCallback | None = None,
        max_resource_budget: ExecutionResourceBudget | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if not isinstance(registry, PluginRegistry):
            raise TypeError("registry must be a PluginRegistry")
        if not registry.frozen:
            raise SubprocessAdmissionError("isolated execution requires a frozen plugin registry")
        if registry.trust_policy is None:
            raise SubprocessAdmissionError("isolated execution requires an explicit trust policy")
        if transport is not None and not callable(getattr(transport, "open", None)) and not callable(transport):
            raise TypeError("transport must implement open(spec) or be an async factory")
        if artifact_broker is not None and not isinstance(artifact_broker, ArtifactAccessBroker):
            raise TypeError("artifact_broker must be an ArtifactAccessBroker")
        if workspace_id_factory is not None and not callable(workspace_id_factory):
            raise TypeError("workspace_id_factory must be callable")
        if progress_callback is not None and not callable(progress_callback):
            raise TypeError("progress_callback must be callable")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self._registry = registry
        self._snapshot = registry.snapshot
        self._policy = registry.trust_policy
        self._transport = transport
        self._artifact_broker = artifact_broker
        self._workspace_id_factory = workspace_id_factory or (lambda spec: f"workspace:{spec.attempt_id}")
        self._progress_callback = progress_callback
        self._clock = clock
        self._lock = asyncio.Lock()
        self._running: dict[str, _RunningSubprocess] = {}
        self._completed: dict[str, WorkResult] = {}
        self._capabilities = BackendCapabilities(
            backend_id=self.backend_id,
            backend_version=self.backend_version,
            supports_cancel=True,
            supports_progress=True,
            reports_resource_usage=True,
            enforces_cpu_budget=False,
            enforces_memory_budget=False,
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
            max_processes=max(1, ceiling.max_processes),
            max_findings=4096,
            max_diagnostics=256,
        )

    def capabilities(self) -> BackendCapabilities:
        return self._capabilities

    def negotiate(self, spec: WorkSpec) -> BackendNegotiation:
        if not isinstance(spec, WorkSpec):
            raise TypeError("spec must be a WorkSpec")
        result = self._capabilities.negotiate(spec)
        if not result.accepted:
            return result
        if spec.registry_digest != self._snapshot.registry_digest:
            return self._negotiation_failure(spec, "registry_digest_mismatch", "WorkSpec targets a different frozen registry")
        if spec.registry_version != self._snapshot.schema_version:
            return self._negotiation_failure(spec, "registry_version_mismatch", "WorkSpec targets an unsupported registry version")
        if spec.policy_version != self._policy.policy_version:
            return self._negotiation_failure(spec, "policy_version_mismatch", "WorkSpec targets a different trust-policy version")
        if spec.policy_digest != self._policy.policy_digest:
            return self._negotiation_failure(spec, "policy_digest_mismatch", "WorkSpec targets a different trust-policy digest")
        return result

    def _negotiation_failure(self, spec: WorkSpec, code: str, message: str) -> BackendNegotiation:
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

    def _admit(self, spec: WorkSpec) -> tuple[PluginDescriptor, frozenset[str]] | tuple[None, str, str]:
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
        if decision.required_backend != self.backend_id:
            return None, "backend_policy_mismatch", "trust policy did not select isolated_process"
        descriptor = state.descriptor
        current_semantics = OperationSemanticsRegistry.builtins().current(spec.operation_id)
        if current_semantics is not None and (
            spec.operation_semantics_id != current_semantics.semantics_id
            or spec.operation_semantics_version != current_semantics.semantics_version
            or spec.operation_semantics_digest != current_semantics.semantics_digest
        ):
            return None, "operation_semantics_stale", "WorkSpec does not carry current operation semantics"
        if current_semantics is not None and (
            descriptor.operation_semantics_id != current_semantics.semantics_id
            or descriptor.operation_semantics_version != current_semantics.semantics_version
            or descriptor.operation_semantics_digest != current_semantics.semantics_digest
        ):
            return None, "plugin_semantics_overclaim", "plugin semantics do not match the operation contract"
        if descriptor.plugin_version != spec.handler_version:
            return None, "handler_version_mismatch", "WorkSpec handler version differs from the frozen descriptor"
        budget = spec.resource_budget
        limits = decision.resource_limits
        if (
            budget.max_cpu_seconds > limits.max_cpu_seconds
            or budget.max_wall_seconds > limits.timeout_seconds
            or budget.max_memory_bytes > limits.max_memory_bytes
            or budget.max_temp_bytes > limits.max_temp_bytes
            or budget.max_processes > limits.max_processes
        ):
            return None, "resource_budget_exceeds_policy", "WorkSpec resource budget exceeds the handler policy limit"
        return descriptor, decision.effective_capabilities

    async def submit(self, spec: WorkSpec) -> WorkResult:
        """Run one protocol-bound attempt with duplicate WorkSpec idempotency."""

        if not isinstance(spec, WorkSpec):
            raise TypeError("spec must be a WorkSpec")
        admission = self._admit(spec)
        if admission[0] is None:
            _, code, message = admission
            return self._rejected(spec, code, message)
        descriptor, capabilities = admission
        assert descriptor is not None
        if self._transport is None:
            return self._rejected(spec, "transport_unavailable", "isolated process transport is not configured")
        if self._artifact_broker is None:
            return self._rejected(spec, "artifact_access_unavailable", "mediated artifact broker is not configured")
        async with self._lock:
            completed = self._completed.get(spec.work_id)
            if completed is not None:
                if completed.spec_digest == spec.spec_digest:
                    return completed
                return self._rejected(spec, "work_id_conflict", "work ID is already bound to another WorkSpec")
            running = self._running.get(spec.work_id)
            if running is not None:
                if running.spec.spec_digest != spec.spec_digest:
                    return self._rejected(spec, "work_id_conflict", "work ID is already running another WorkSpec")
                task = running.task
            else:
                task = asyncio.create_task(self._execute(spec, descriptor, capabilities), name=f"atlas:isolated:{spec.work_id}")
                self._running[spec.work_id] = _RunningSubprocess(
                    spec=spec,
                    channel=_UnboundChannel(),
                    session=ProtocolSession(role=ProtocolRole.HOST),
                    task=task,
                )
        return await asyncio.shield(task)

    async def cancel(self, request: CancelRequest) -> CancellationResult:
        """Send a fenced cancel frame and request bounded supervisor termination."""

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
            if running.channel.__class__ is _UnboundChannel:
                return self._cancellation_result(request, CancellationStatus.REJECTED, "channel_not_ready", "isolated process channel is not ready")
            if running.spec.spec_digest != request.spec_digest or running.spec.fencing_token != request.fencing_token:
                return self._cancellation_result(request, CancellationStatus.REJECTED, "fencing_mismatch", "cancellation identity does not match running work")
            running.cancel_requested = True
            channel = running.channel
            session = running.session
            payload = {
                "work_id": request.work_id,
                "spec_digest": request.spec_digest,
                "attempt_id": running.spec.attempt_id,
                "fencing_token": request.fencing_token,
                "reason": request.reason,
                "idempotency_key": request.idempotency_key,
            }
        try:
            await channel.send(encode_frame(session.outgoing("cancel", payload)))
        except (ProtocolError, OSError, RuntimeError) as exc:
            return self._cancellation_result(request, CancellationStatus.REJECTED, "cancel_send_failed", self._safe_exception_message(exc))
        terminator = getattr(channel, "terminate", None)
        if callable(terminator):
            try:
                termination = terminator(reason="cancel_requested", grace_seconds=0.25)
                if inspect.isawaitable(termination):
                    await termination
            except (OSError, RuntimeError):
                # The fenced cancellation was accepted; the execution task
                # will retain the bounded failure evidence if termination is
                # already in progress.
                pass
        return self._cancellation_result(request, CancellationStatus.ACCEPTED, None, "cancellation request accepted")

    async def health(self) -> BackendHealth:
        async with self._lock:
            active = len(self._running)
            completed = len(self._completed)
        unchanged = self._registry.snapshot.registry_digest == self._snapshot.registry_digest
        configured = self._transport is not None and self._artifact_broker is not None
        status = BackendHealthStatus.READY if unchanged and configured else BackendHealthStatus.UNAVAILABLE
        return BackendHealth(
            backend_id=self.backend_id,
            backend_version=self.backend_version,
            status=status,
            observed_at=self._timestamp("observed_at"),
            details={
                "registry_digest": self._snapshot.registry_digest,
                "policy_version": self._policy.policy_version,
                "policy_digest": self._policy.policy_digest,
                "protocol_version": SUBPROCESS_PROTOCOL_VERSION,
                "active_work": active,
                "completed_cache": completed,
                "registry_frozen": self._registry.frozen,
                "transport_configured": self._transport is not None,
                "artifact_broker_configured": self._artifact_broker is not None,
                "os_process_supervisor": self._transport_assurance(),
            },
        )

    async def _execute(self, spec: WorkSpec, descriptor: PluginDescriptor, capabilities: frozenset[str]) -> WorkResult:
        started_at = self._timestamp("started_at")
        bundle = None
        channel: SubprocessChannel | None = None
        result: WorkResult | None = None
        try:
            remaining = (spec.deadline - self._timestamp("deadline_check")).total_seconds()
            if remaining <= 0:
                result = self._timed_out(spec, started_at, "deadline_expired_before_start")
            else:
                workspace_id = self._workspace_id_factory(spec)
                bundle = self._artifact_broker.issue(
                    spec,
                    descriptor,
                    workspace_id=workspace_id,
                    granted_capabilities=capabilities,
                    now=started_at,
                    ttl_seconds=max(1, int(remaining) + 1),
                )
                request = ExecutionRequest.from_bundle(
                    spec,
                    plugin_id=descriptor.plugin_id,
                    plugin_version=descriptor.plugin_version,
                    descriptor_digest=descriptor.descriptor_digest,
                    bundle=bundle,
                )
                channel = await self._open_transport(spec, descriptor)
                async with self._lock:
                    active = self._running.get(spec.work_id)
                    if active is not None:
                        active.channel = channel
                result = await asyncio.wait_for(self._run_protocol(spec, descriptor, request, channel), timeout=remaining)
            return result
        except asyncio.TimeoutError:
            await self._close_channel(channel)
            result = self._timed_out(spec, started_at, "protocol_deadline_exceeded")
            return result
        except asyncio.CancelledError:
            await self._close_channel(channel)
            result = self._cancelled(spec, started_at, "backend_cancelled")
            return result
        except (ProtocolError, ArtifactAccessError) as exc:
            await self._close_channel(channel)
            result = self._rejected(spec, f"protocol_{exc.code}", exc.reason)
            return result
        except ProcessSupervisorError as exc:
            await self._close_channel(channel)
            if await self._cancel_requested(spec.work_id):
                result = self._cancelled(spec, started_at, "supervisor_terminated_after_cancel")
            elif exc.protocol_error:
                result = self._rejected(spec, f"process_{exc.code}", exc.reason)
            else:
                result = self._failed(spec, started_at, f"process_{exc.code}", exc.reason)
            return result
        except (OSError, RuntimeError) as exc:
            await self._close_channel(channel)
            if await self._cancel_requested(spec.work_id):
                result = self._cancelled(spec, started_at, "supervisor_terminated_after_cancel")
            else:
                result = self._failed(spec, started_at, "transport_failure", self._safe_exception_message(exc))
            return result
        except Exception as exc:  # pragma: no cover - defensive transport boundary
            await self._close_channel(channel)
            result = self._failed(spec, started_at, "backend_exception", self._safe_exception_message(exc))
            return result
        finally:
            await self._close_channel(channel)
            if bundle is not None and self._artifact_broker is not None:
                self._artifact_broker.revoke(bundle.capability_grant)
            async with self._lock:
                active = self._running.pop(spec.work_id, None)
                if active is not None:
                    self._completed[spec.work_id] = result if result is not None else self._rejected(spec, "backend_no_result", "backend ended without a result")
                    while len(self._completed) > MAX_COMPLETED_SUBPROCESS_RESULTS:
                        self._completed.pop(next(iter(self._completed)))

    async def _run_protocol(
        self,
        spec: WorkSpec,
        descriptor: PluginDescriptor,
        request: ExecutionRequest,
        channel: SubprocessChannel,
    ) -> WorkResult:
        session = ProtocolSession(role=ProtocolRole.HOST)
        async with self._lock:
            active = self._running.get(spec.work_id)
            if active is not None:
                active.session = session
        host_hello = HostHello(
            backend_id=self.backend_id,
            backend_version=self.backend_version,
            supported_protocols=(SUPPORTED_PROTOCOL_VERSION,),
        )
        await channel.send(encode_frame(session.outgoing("host_hello", host_hello.to_payload())))
        hello_message = session.incoming(await self._receive(channel))
        hello = PluginHello.from_payload(hello_message.payload)
        selected = negotiate_protocol_version(hello.supported_protocols, host_hello.supported_protocols)
        if hello.plugin_id != descriptor.plugin_id or hello.plugin_version != descriptor.plugin_version:
            raise ProtocolError("plugin_identity_mismatch", "plugin hello does not match the frozen descriptor")
        if hello.descriptor_digest != descriptor.descriptor_digest:
            raise ProtocolError("plugin_digest_mismatch", "plugin hello digest does not match the frozen descriptor")
        if spec.operation_id not in hello.supported_operations:
            raise ProtocolError("operation_unsupported", "plugin did not advertise the requested operation")
        if set(hello.declared_capabilities) != set(descriptor.capabilities):
            raise ProtocolError("capability_declaration_mismatch", "plugin capability declaration differs from its descriptor")
        accept_payload = {
            "selected_protocol": selected.to_dict(),
            "plugin_id": descriptor.plugin_id,
            "plugin_version": descriptor.plugin_version,
            "descriptor_digest": descriptor.descriptor_digest,
            "work_id": spec.work_id,
            "spec_digest": spec.spec_digest,
            "operation_id": spec.operation_id,
            "operation_version": spec.operation_version,
            "accepted_capabilities": sorted(request.capability_grant.capabilities),
        }
        await channel.send(encode_frame(session.outgoing("accept", accept_payload)))
        await channel.send(encode_frame(session.outgoing("request", request.to_payload())))
        while True:
            message = session.incoming(await self._receive(channel))
            if message.message_type == "progress":
                progress = ProgressEnvelope.from_payload(message.payload)
                self._validate_identity(spec, progress.work_id, progress.spec_digest, progress.attempt_id, progress.fencing_token)
                if self._progress_callback is not None:
                    try:
                        await self._progress_callback(progress)
                    except Exception:
                        # Progress is advisory; a monitor cannot mutate the
                        # attempt or turn a valid result into a lifecycle action.
                        pass
                continue
            if message.message_type == "result":
                envelope = ResultEnvelope.from_payload(message.payload)
                normalized_result = self._normalize_result(envelope.result, spec, descriptor)
                self._validate_identity(spec, normalized_result.work_id, normalized_result.spec_digest, normalized_result.attempt_id, normalized_result.fencing_token)
                validation = normalized_result.validate_against(spec, expected_backend_id=self.backend_id, now=self._timestamp("result_validation"))
                if not validation.accepted:
                    codes = ",".join(issue.code for issue in validation.issues[:4])
                    raise ProtocolError("result_rejected", f"typed result failed coordinator-independent validation: {codes}")
                if normalized_result.status == WorkResultStatus.REJECTED.value:
                    raise ProtocolError("result_rejected", "plugin cannot publish a rejected backend result")
                async with self._lock:
                    active = self._running.get(spec.work_id)
                    if active is not None and active.cancel_requested:
                        return self._cancelled(spec, normalized_result.started_at or self._timestamp("cancel_started"), "cancel_requested_before_result")
                return normalized_result
            if message.message_type == "error":
                error = ErrorEnvelope.from_payload(message.payload)
                self._validate_identity(spec, error.work_id, error.spec_digest, error.attempt_id, error.fencing_token)
                return self._failed(spec, self._timestamp("error_started"), error.code, error.message)
            if message.message_type == "cancel_ack":
                self._validate_identity(spec, message.payload["work_id"], message.payload["spec_digest"], message.payload["attempt_id"], message.payload["fencing_token"])
                status = message.payload["status"]
                if status not in {"accepted", "already_terminal"}:
                    raise ProtocolError("cancel_rejected", "plugin rejected the cancellation request")
                return self._cancelled(spec, self._timestamp("cancel_started"), "plugin_cancel_ack")
            raise ProtocolError("unexpected_message", f"unsupported message {message.message_type!r}")

    @staticmethod
    def _normalize_result(result: WorkResult, spec: WorkSpec, descriptor: PluginDescriptor) -> WorkResult:
        """Apply the same bounded AnalysisFinding projection as in-process execution."""

        normalized_findings: list[dict[str, Any]] = []
        for item in result.findings:
            if isinstance(item, AnalysisFinding):
                finding = item
            elif isinstance(item, Mapping):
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
                if payload["output_schema_version"] not in descriptor.output_schema_versions:
                    raise ProtocolError("finding_schema_unsupported", "finding output schema is not declared by the plugin")
                if unknown:
                    structured = dict(payload.get("structured_data") or {})
                    structured["backend_payload"] = unknown
                    payload["structured_data"] = structured
                if "observation" not in payload:
                    payload["observation"] = json.dumps(unknown or payload, ensure_ascii=False, sort_keys=True, default=str)
                try:
                    finding = AnalysisFinding.from_mapping(payload)
                except (TypeError, ValueError) as exc:
                    raise ProtocolError("finding_invalid", "plugin finding did not satisfy the typed analyzer contract") from exc
            else:
                raise ProtocolError("finding_invalid", "plugin returned a non-object finding")
            if finding.plugin_id != descriptor.plugin_id or finding.plugin_version != descriptor.plugin_version:
                raise ProtocolError("finding_attribution_mismatch", "plugin finding is attributed to another plugin")
            normalized_findings.append(finding.to_dict())
        return replace(result, findings=tuple(normalized_findings))

    async def _open_transport(self, spec: WorkSpec, descriptor: PluginDescriptor) -> SubprocessChannel:
        transport = self._transport
        if transport is None:  # pragma: no cover - guarded by submit
            raise RuntimeError("transport is not configured")
        decision = None
        try:
            decision = self._registry.state(spec.handler_id).policy_decision
        except PluginLookupError:
            decision = None
        policy_preparer = getattr(transport, "prepare_with_policy", None)
        preparer = policy_preparer if callable(policy_preparer) else getattr(transport, "prepare", None)
        if callable(preparer):
            if policy_preparer is not None and callable(policy_preparer):
                prepared = preparer(
                    spec,
                    descriptor,
                    trust_tier=getattr(decision, "trust_tier", "approved_isolated"),
                )
            else:
                prepared = preparer(spec, descriptor)
            if inspect.isawaitable(prepared):
                await prepared
        opener = getattr(transport, "open", None)
        channel = await opener(spec) if callable(opener) else await transport(spec)  # type: ignore[misc]
        if not isinstance(channel, SubprocessChannel):
            raise TypeError("transport did not return a SubprocessChannel")
        return channel

    @staticmethod
    async def _receive(channel: SubprocessChannel) -> bytes:
        frame = await channel.receive()
        if frame is None:
            raise ProtocolError("stream_closed", "isolated plugin closed the protocol before a terminal result")
        if not isinstance(frame, bytes):
            raise ProtocolError("frame_type_invalid", "transport returned a non-byte protocol frame")
        return frame

    @staticmethod
    async def _close_channel(channel: SubprocessChannel | None) -> None:
        if channel is None or channel.__class__ is _UnboundChannel:
            return
        try:
            result = channel.close()
            if inspect.isawaitable(result):
                await result
        except Exception:
            pass

    @staticmethod
    def _validate_identity(spec: WorkSpec, work_id: str, spec_digest: str, attempt_id: str, fencing_token: str) -> None:
        if (work_id, spec_digest, attempt_id, fencing_token) != (
            spec.work_id,
            spec.spec_digest,
            spec.attempt_id,
            spec.fencing_token,
        ):
            raise ProtocolError("result_identity_mismatch", "message identity is not bound to the active WorkSpec")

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

    def _failed(self, spec: WorkSpec, started_at: datetime, code: str, message: str) -> WorkResult:
        return self._result(
            spec,
            WorkResultStatus.FAILED,
            started_at,
            self._timestamp("failed_at"),
            diagnostics=(WorkDiagnostic(code=code, message=message, level=DiagnosticLevel.ERROR),),
            usage=WorkUsage(diagnostics=1),
            error_code=code,
            error_message=message,
        )

    def _timed_out(self, spec: WorkSpec, started_at: datetime, code: str) -> WorkResult:
        return self._result(
            spec,
            WorkResultStatus.TIMED_OUT,
            started_at,
            self._timestamp("timed_out_at"),
            diagnostics=(WorkDiagnostic(code=code, message="isolated protocol exceeded the authorized deadline", level=DiagnosticLevel.WARNING),),
            usage=WorkUsage(diagnostics=1),
            error_code=code,
            error_message="execution exceeded the authorized deadline",
        )

    def _cancelled(self, spec: WorkSpec, started_at: datetime, reason: str) -> WorkResult:
        return self._result(
            spec,
            WorkResultStatus.CANCELLED,
            started_at,
            self._timestamp("cancelled_at"),
            diagnostics=(WorkDiagnostic(code="execution_cancelled", message="isolated execution was cancelled", level=DiagnosticLevel.WARNING, fields={"reason": reason}),),
            usage=WorkUsage(diagnostics=1),
            error_code="execution_cancelled",
            error_message="execution was cancelled",
        )

    def _result(
        self,
        spec: WorkSpec,
        status: WorkResultStatus,
        started_at: datetime | None,
        ended_at: datetime | None,
        *,
        diagnostics: tuple[WorkDiagnostic, ...] = (),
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
            diagnostics=diagnostics,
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

    def _cancellation_result(self, request: CancelRequest, status: CancellationStatus, error_code: str | None, message: str) -> CancellationResult:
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
        del exc
        return "isolated transport failure"

    def _timestamp(self, field_name: str) -> datetime:
        return aware_utc(self._clock(), field_name=field_name)

    async def _cancel_requested(self, work_id: str) -> bool:
        async with self._lock:
            active = self._running.get(work_id)
            return bool(active is not None and active.cancel_requested)

    def _transport_assurance(self) -> Any:
        assurance = getattr(self._transport, "assurance", None)
        if not callable(assurance):
            return "transport_contract_only"
        try:
            return assurance()
        except Exception:
            return "unavailable"


class _UnboundChannel:
    """Sentinel used while a task is establishing its supervisor channel."""

    async def send(self, frame: bytes) -> None:  # pragma: no cover - defensive sentinel
        del frame
        raise RuntimeError("channel is not ready")

    async def receive(self) -> bytes | None:  # pragma: no cover - defensive sentinel
        return None

    async def close(self) -> None:
        return None


__all__ = [
    "MAX_COMPLETED_SUBPROCESS_RESULTS",
    "SUBPROCESS_BACKEND_ID",
    "SUBPROCESS_BACKEND_VERSION",
    "SubprocessAdmissionError",
    "SubprocessBackend",
    "SubprocessBackendError",
    "SubprocessChannel",
    "SubprocessTransport",
    "sanitize_environment",
]
