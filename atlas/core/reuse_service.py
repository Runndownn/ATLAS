"""Exact-key deterministic result reuse without bypassing lifecycle attempts."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from atlas.artifacts import (
    DeterministicReuseDecision,
    DeterministicReuseError,
    DeterministicReuseKey,
    DeterministicReuseResult,
    DeterministicReuseUse,
    DeterministicResultIndex,
    DeterministicResultOutput,
    DeterministicResultRecord,
    ReuseInputIdentity,
)
from atlas.execution.base import (
    DiagnosticLevel,
    WorkDiagnostic,
    WorkOutputRef,
    WorkResult,
    WorkResultStatus,
    WorkSpec,
    WorkUsage,
)
from atlas.models.contracts import sha256_digest


OutputVerifier = Callable[[DeterministicResultOutput], bool | Awaitable[bool]]


@dataclass(frozen=True)
class DeterministicReusePolicy:
    """Fail-closed policy for selecting reusable results."""

    allow_reproducible_models: bool = False
    require_current_policy: bool = True
    require_current_schema: bool = True
    require_current_registry: bool = True

    def evaluate(
        self,
        key: DeterministicReuseKey,
        *,
        current_config_digest: str | None = None,
        current_policy_digest: str | None = None,
        current_registry_digest: str | None = None,
        current_schema_digest: str | None = None,
    ) -> str | None:
        if not key.deterministic:
            return "operation_not_declared_deterministic"
        if not key.cacheable:
            return "reproducibility_contract_missing"
        if key.model_id is not None and not self.allow_reproducible_models:
            return "model_reuse_not_authorized"
        comparisons = (
            ("config", key.config_digest, current_config_digest, False),
            ("policy", key.policy_digest, current_policy_digest, self.require_current_policy),
            ("registry", key.registry_digest, current_registry_digest, self.require_current_registry),
            ("schema", key.schema_digest, current_schema_digest, self.require_current_schema),
        )
        for label, expected, current, required in comparisons:
            if current is None:
                if required and label != "config":
                    return f"current_{label}_identity_missing"
                continue
            try:
                normalized = sha256_digest(current, field_name=f"current_{label}_digest")
            except ValueError:
                return f"current_{label}_identity_malformed"
            if normalized != expected:
                return f"current_{label}_identity_mismatch"
        return None


@dataclass(frozen=True)
class DeterministicReuseMetrics:
    """Bounded service metrics for reuse decisions and avoided work."""

    lookups: int = 0
    hits: int = 0
    misses: int = 0
    ineligible: int = 0
    invalidated: int = 0
    avoided_work: int = 0


class ReuseService:
    """Evaluate exact-key reuse, verify outputs, and retain current-use proof.

    A hit never replaces the current phase attempt.  The caller still creates
    the current attempt and may materialize the returned evidence as a normal
    accepted result through the lifecycle coordinator.
    """

    def __init__(
        self,
        store: Any,
        *,
        output_verifier: OutputVerifier | None = None,
        policy: DeterministicReusePolicy | None = None,
        index: DeterministicResultIndex | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._index = index or DeterministicResultIndex(store)
        self._output_verifier = output_verifier
        self._policy = policy or DeterministicReusePolicy()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._metrics = DeterministicReuseMetrics()

    @property
    def metrics(self) -> DeterministicReuseMetrics:
        return self._metrics

    async def lookup(
        self,
        key: DeterministicReuseKey,
        *,
        current_config_digest: str | None = None,
        current_policy_digest: str | None = None,
        current_registry_digest: str | None = None,
        current_schema_digest: str | None = None,
        limit: int = 100,
    ) -> DeterministicReuseResult:
        if not isinstance(key, DeterministicReuseKey):
            raise TypeError("key must be a DeterministicReuseKey")
        reason = self._policy.evaluate(
            key,
            current_config_digest=current_config_digest,
            current_policy_digest=current_policy_digest,
            current_registry_digest=current_registry_digest,
            current_schema_digest=current_schema_digest,
        )
        self._metrics = DeterministicReuseMetrics(
            lookups=self._metrics.lookups + 1,
            hits=self._metrics.hits,
            misses=self._metrics.misses,
            ineligible=self._metrics.ineligible + int(reason is not None),
            invalidated=self._metrics.invalidated,
            avoided_work=self._metrics.avoided_work,
        )
        if reason is not None:
            return DeterministicReuseResult(DeterministicReuseDecision.INELIGIBLE, key, reason=reason)

        candidates = await self._index.find(key, limit=limit)
        invalidated = 0
        verifier_unavailable = False
        for candidate in candidates:
            if candidate.key != key:
                # A digest collision or damaged row is a hard miss.  The
                # repository revalidates key digests, but the full equality
                # check is retained at this boundary as defense in depth.
                continue
            if candidate.integrity_status != "verified":
                invalidated += 1
                continue
            outputs_verified, verification_reason = await self._outputs_verified(candidate.output_refs)
            if not outputs_verified:
                if verification_reason == "output_verifier_unavailable":
                    verifier_unavailable = True
                    continue
                invalidated += 1
                async with self._store.transaction() as transaction:
                    await self._index.invalidate(
                        candidate.result_id,
                        reason="output_missing_or_corrupt",
                        transaction=transaction,
                    )
                continue
            self._metrics = DeterministicReuseMetrics(
                lookups=self._metrics.lookups,
                hits=self._metrics.hits + 1,
                misses=self._metrics.misses,
                ineligible=self._metrics.ineligible,
                invalidated=self._metrics.invalidated + invalidated,
                avoided_work=self._metrics.avoided_work + 1,
            )
            return DeterministicReuseResult(DeterministicReuseDecision.REUSED, key, record=candidate, reason="exact_key_match")

        self._metrics = DeterministicReuseMetrics(
            lookups=self._metrics.lookups,
            hits=self._metrics.hits,
            misses=self._metrics.misses + 1,
            ineligible=self._metrics.ineligible,
            invalidated=self._metrics.invalidated + invalidated,
            avoided_work=self._metrics.avoided_work,
        )
        if verifier_unavailable:
            reason = "output_verifier_unavailable"
        else:
            reason = "indexed_result_invalidated" if invalidated and not candidates else "no_exact_verified_result"
        return DeterministicReuseResult(DeterministicReuseDecision.MISS, key, reason=reason)

    async def resolve_and_record(
        self,
        key: DeterministicReuseKey,
        *,
        job_id: str,
        phase_run_id: str,
        attempt_id: str,
        work_id: str,
        current_config_digest: str | None = None,
        current_policy_digest: str | None = None,
        current_registry_digest: str | None = None,
        current_schema_digest: str | None = None,
        limit: int = 100,
    ) -> DeterministicReuseResult:
        result = await self.lookup(
            key,
            current_config_digest=current_config_digest,
            current_policy_digest=current_policy_digest,
            current_registry_digest=current_registry_digest,
            current_schema_digest=current_schema_digest,
            limit=limit,
        )
        use = DeterministicReuseUse(
            key=key,
            result_id=result.record.result_id if result.record is not None else None,
            job_id=job_id,
            phase_run_id=phase_run_id,
            attempt_id=attempt_id,
            work_id=work_id,
            decision=result.decision,
            reason=result.reason,
        )
        async with self._store.transaction() as transaction:
            persisted = await self._index.record_decision(use, transaction=transaction)
        return DeterministicReuseResult(result.decision, key, record=result.record, use=persisted, reason=result.reason)

    async def record_result(
        self,
        key: DeterministicReuseKey,
        result: WorkResult,
        *,
        source_attempt_id: str | None = None,
        spec: WorkSpec | None = None,
        report_ids: tuple[str, ...] = (),
    ) -> DeterministicResultRecord:
        """Index one already accepted deterministic result after output proof."""

        if not isinstance(result, WorkResult):
            raise TypeError("result must be a WorkResult")
        if not isinstance(key, DeterministicReuseKey):
            raise TypeError("key must be a DeterministicReuseKey")
        if not key.cacheable:
            raise DeterministicReuseError("only deterministic reproducible results may be indexed")
        if result.status != WorkResultStatus.SUCCEEDED.value:
            raise DeterministicReuseError("only successful results may be indexed")
        if (
            result.operation_id != key.operation_id
            or result.operation_version != key.operation_version
            or result.config_digest != key.config_digest
            or result.policy_digest != key.policy_digest
            or result.registry_digest != key.registry_digest
            or (key.plugin_id is not None and (result.handler_id != key.plugin_id or result.handler_version != key.plugin_version))
        ):
            raise DeterministicReuseError("source result does not match the exact operation key")
        if spec is not None:
            validation = result.validate_against(spec, expected_backend_id=None, now=self._now())
            if not validation.accepted:
                raise DeterministicReuseError(f"source result does not validate against its WorkSpec: {validation.code}")
            expected_inputs = tuple(
                ReuseInputIdentity(item.reference_id, item.identity_kind, item.identity_digest)
                for item in spec.input_refs
            )
            if (
                key.operation_id != spec.operation_id
                or key.operation_version != spec.operation_version
                or key.config_digest != spec.config_digest
                or key.policy_digest != spec.policy_digest
                or key.registry_digest != spec.registry_digest
                or key.input_identities != tuple(sorted(expected_inputs, key=lambda item: (item.reference_id, item.identity_kind, item.identity_digest)))
            ):
                raise DeterministicReuseError("reuse key does not exactly match the source WorkSpec")
        outputs = tuple(
            DeterministicResultOutput(
                reference_id=item.reference_id,
                identity_digest=item.identity_digest,
                size_bytes=item.size_bytes,
                content_type=item.content_type,
                logical_name=item.logical_name,
            )
            for item in result.output_refs
        )
        outputs_verified, verification_reason = await self._outputs_verified(outputs)
        if not outputs_verified:
            raise DeterministicReuseError(f"source result outputs are not currently verified: {verification_reason}")
        record = DeterministicResultRecord(
            key=key,
            result_digest=result.result_digest,
            output_refs=outputs,
            findings=tuple(dict(item) for item in result.findings),
            report_ids=report_ids,
            source_work_id=result.work_id,
            source_attempt_id=source_attempt_id or result.attempt_id,
            created_at=self._now(),
            updated_at=self._now(),
        )
        async with self._store.transaction() as transaction:
            return await self._index.append(record, transaction=transaction)

    async def materialize_result(
        self,
        spec: WorkSpec,
        reuse: DeterministicReuseResult,
        *,
        backend_id: str = "reuse",
        backend_version: str = "1.0",
    ) -> WorkResult:
        """Project a verified prior result into the current attempt contract."""

        if not reuse.reused or reuse.record is None:
            raise DeterministicReuseError("materialization requires a reused result")
        now = self._now()
        # A reused result is still governed by the current deadline.  The
        # current attempt is not fabricated as having completed after its
        # deadline.
        ended_at = min(now, spec.deadline)
        started_at = ended_at - timedelta(microseconds=1)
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
            status=WorkResultStatus.SUCCEEDED,
            backend_id=backend_id,
            backend_version=backend_version,
            output_refs=tuple(
                WorkOutputRef(
                    reference_id=item.reference_id,
                    identity_digest=item.identity_digest,
                    size_bytes=item.size_bytes,
                    content_type=item.content_type,
                    logical_name=item.logical_name,
                )
                for item in reuse.record.output_refs
            ),
            findings=reuse.record.findings,
            diagnostics=(
                WorkDiagnostic(
                    code="deterministic_reuse_hit",
                    message="verified prior result projected into the current attempt",
                    level=DiagnosticLevel.INFO,
                    fields={"source_result_id": reuse.record.result_id, "source_result_digest": reuse.record.result_digest},
                ),
            ),
            usage=WorkUsage(),
            started_at=started_at,
            ended_at=ended_at,
        )

    async def _outputs_verified(self, outputs: tuple[DeterministicResultOutput, ...]) -> tuple[bool, str]:
        if not outputs:
            return True, "no_outputs"
        if self._output_verifier is None:
            return False, "output_verifier_unavailable"
        for output in outputs:
            try:
                verified = self._output_verifier(output)
                if inspect.isawaitable(verified):
                    verified = await verified
            except Exception:
                return False, "output_verification_error"
            if verified is not True:
                return False, "output_missing_or_corrupt"
        return True, "verified"

    def _now(self) -> datetime:
        return self._clock().astimezone(UTC)


__all__ = [
    "DeterministicReuseMetrics",
    "DeterministicReusePolicy",
    "ReuseService",
]
