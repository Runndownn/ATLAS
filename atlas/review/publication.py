"""Canonical staged publication coordinator and lineage queries."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from collections.abc import Iterable, Mapping
from typing import Any
from uuid import uuid4

from atlas.artifacts.store import ContentStore, ContentStoreError
from atlas.models.publication import (
    DestinationPublication,
    PublicationAttempt,
    PublicationAttemptStatus,
    PublicationIntegrityError,
    PublicationRequest,
)
from atlas.persistence.base import StateStore
from atlas.review.adapters import (
    PublicationAdapter,
    PublicationAdapterError,
    VerifiedDestination,
)
from atlas.review.evidence import EvidenceService
from atlas.review.policy import ReviewPolicy
from atlas.review.service import ReviewService


class PublicationCoordinatorError(PublicationIntegrityError):
    """A publication request cannot safely proceed or be reconciled."""


@dataclass(frozen=True)
class PublicationResult:
    """Stable projection returned by submit, status, and reconciliation calls."""

    request: PublicationRequest
    attempt: PublicationAttempt
    publication: DestinationPublication | None = None
    replayed: bool = False
    reconciled: bool = False

    @property
    def status(self) -> str:
        return self.attempt.status


class PublicationCoordinator:
    """Own publication intent, side-effect sequencing, and recovery decisions."""

    def __init__(
        self,
        store: StateStore,
        *,
        review: ReviewService,
        content_store: ContentStore,
        adapters: Mapping[str, PublicationAdapter],
        policy: ReviewPolicy | None = None,
    ) -> None:
        self._store = store
        self._review = review
        self._content_store = content_store
        self._policy = policy or review.policy
        if self._policy.policy_id != review.policy.policy_id or self._policy.policy_digest != review.policy.policy_digest:
            raise PublicationCoordinatorError("publication policy must match the review decision policy")
        self._evidence = EvidenceService(store)
        self._adapters = dict(adapters)
        if not self._adapters:
            raise PublicationCoordinatorError("at least one typed publication adapter is required")
        for key, adapter in self._adapters.items():
            if key != adapter.adapter_id:
                raise PublicationCoordinatorError("publication adapter registry key does not match adapter identity")

    def _adapter(self, adapter_id: str) -> PublicationAdapter:
        adapter = self._adapters.get(adapter_id)
        if adapter is None:
            raise PublicationCoordinatorError(f"unknown publication adapter {adapter_id!r}")
        if adapter.capabilities.adapter_id != adapter.adapter_id:
            raise PublicationCoordinatorError("publication adapter capability identity is inconsistent")
        return adapter

    @staticmethod
    def _now(value: datetime | None) -> datetime:
        if value is None:
            return datetime.now(UTC)
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("publication time must be timezone-aware")
        return value.astimezone(UTC)

    async def _request_status(self, request: PublicationRequest, *, replayed: bool = False, reconciled: bool = False) -> PublicationResult:
        publication = await self._store.publications.get_publication_by_idempotency(request.idempotency_key)
        attempts = await self._store.publications.list_attempts(request.request_id)
        if not attempts:
            raise PublicationCoordinatorError("publication request has no durable attempt")
        attempt = attempts[-1]
        if publication is not None:
            if attempt.status != PublicationAttemptStatus.SUCCEEDED.value:
                # A crash may have committed the verified effect immediately
                # before its attempt settlement. The caller still receives the
                # durable effect, and reconciliation will settle the attempt.
                return PublicationResult(request, attempt, publication, replayed=replayed, reconciled=reconciled)
            return PublicationResult(request, attempt, publication, replayed=replayed, reconciled=reconciled)
        return PublicationResult(request, attempt, None, replayed=replayed, reconciled=reconciled)

    async def _assert_current_approval(
        self,
        request: PublicationRequest,
    ) -> None:
        current = await self._store.reviews.get_current(
            subject_kind=request.subject_kind,
            subject_ref=request.subject_ref,
            policy_id=self._policy.policy_id,
            policy_scope=request.policy_scope,
        )
        if current is None or current.decision_id != request.decision_id:
            raise PublicationCoordinatorError("publication review decision is no longer current")
        if not current.publication_allowed:
            raise PublicationCoordinatorError("publication requires a current APPROVE decision")
        if not current.is_valid():
            raise PublicationCoordinatorError("publication review decision is expired")
        if current.evidence_set_digest != request.evidence_set_digest:
            raise PublicationCoordinatorError("publication evidence set no longer matches the current decision")
        evidence_set = await self._evidence.assemble(request.evidence_ids)
        if evidence_set.digest != request.evidence_set_digest:
            raise PublicationCoordinatorError("publication request evidence identities no longer resolve to its exact evidence set")
        if evidence_set.subject != (request.subject_kind, request.subject_ref):
            raise PublicationCoordinatorError("publication request evidence subject does not match the request subject")

    async def _validate_content(self, content_id: str, expected_size: int) -> None:
        identity = await self._store.content.get_identity(content_id)
        if identity is None:
            raise PublicationCoordinatorError("publication content identity does not exist")
        if identity.integrity_status != "verified":
            raise PublicationCoordinatorError("publication content identity is not verified")
        if identity.size_bytes != expected_size:
            raise PublicationCoordinatorError("publication content size does not match the request")

    async def submit(
        self,
        *,
        job_id: str,
        subject_kind: str,
        subject_ref: str,
        policy_scope: str,
        evidence_ids: Iterable[str],
        content_id: str,
        adapter_id: str,
        destination_id: str,
        target_relative_path: str,
        request_id: str | None = None,
        now: datetime | None = None,
    ) -> PublicationResult:
        """Persist intent, stage verified bytes, commit once, and verify independently."""

        request_id = request_id or str(uuid4())
        existing_by_id = await self._store.publications.get_request(request_id)
        if existing_by_id is not None:
            return await self._request_status(existing_by_id, replayed=True)

        self._policy.assert_publication_enabled()
        adapter = self._adapter(adapter_id)
        if destination_id != getattr(adapter, "destination_id", destination_id):
            raise PublicationCoordinatorError("publication destination identity does not match the adapter")
        if not adapter.capabilities.same_filesystem_staging:
            raise PublicationCoordinatorError("publication staging and destination are not on one filesystem")
        if not adapter.capabilities.queryable or not adapter.capabilities.independent_verification:
            raise PublicationCoordinatorError("publication adapter lacks queryable independent verification")

        evidence_ids = tuple(evidence_ids)
        decision = await self._review.assert_publication_allowed(
            subject_kind=subject_kind,
            subject_ref=subject_ref,
            policy_scope=policy_scope,
            evidence_ids=evidence_ids,
        )
        evidence_set = await self._evidence.assemble(evidence_ids)
        identity = await self._store.content.get_identity(content_id)
        if identity is None:
            raise PublicationCoordinatorError("publication content identity does not exist")
        await self._validate_content(content_id, identity.size_bytes)
        request = PublicationRequest(
            request_id=request_id,
            job_id=job_id,
            subject_kind=subject_kind,
            subject_ref=subject_ref,
            policy_scope=policy_scope,
            decision_id=decision.decision_id,
            evidence_set_digest=evidence_set.digest,
            evidence_ids=evidence_set.evidence_ids,
            content_id=content_id,
            content_size_bytes=identity.size_bytes,
            adapter_id=adapter.adapter_id,
            destination_id=destination_id,
            target_relative_path=target_relative_path,
            created_at=self._now(now),
        )

        async with self._store.transaction() as transaction:
            await self._assert_current_approval(request)
            stored_request, created = await self._store.publications.create_or_get_request(request, transaction=transaction)
            if not created:
                return await self._request_status(stored_request, replayed=True)
            attempt = PublicationAttempt(
                attempt_id=str(uuid4()),
                request_id=stored_request.request_id,
                request_digest=stored_request.request_digest,
                idempotency_key=stored_request.idempotency_key,
                adapter_id=stored_request.adapter_id,
                destination_id=stored_request.destination_id,
                target_relative_path=stored_request.target_relative_path,
                attempt_number=1,
                created_at=stored_request.created_at,
                updated_at=stored_request.created_at,
            )
            await self._store.publications.create_attempt(attempt, transaction=transaction)
        return await self._execute_attempt(stored_request, attempt, adapter=adapter)

    async def _settle(
        self,
        current: PublicationAttempt,
        next_attempt: PublicationAttempt,
        *,
        reason_code: str,
        publication: DestinationPublication | None = None,
    ) -> PublicationAttempt:
        async with self._store.transaction() as transaction:
            if publication is not None:
                await self._store.publications.create_publication(publication, transaction=transaction)
            return await self._store.publications.transition_attempt(
                next_attempt,
                expected_state_version=current.state_version,
                transaction=transaction,
                reason_code=reason_code,
            )

    async def _failed(
        self,
        request: PublicationRequest,
        current: PublicationAttempt,
        *,
        code: str,
        reason: str,
        status: PublicationAttemptStatus = PublicationAttemptStatus.FAILED,
        now: datetime | None = None,
        reconciled: bool = False,
    ) -> PublicationResult:
        timestamp = self._now(now)
        next_attempt = replace(
            current,
            status=status,
            error_code=code,
            error_reason=reason,
            updated_at=timestamp,
            ended_at=timestamp,
            state_version=current.state_version + 1,
        )
        stored = await self._settle(current, next_attempt, reason_code=code)
        return PublicationResult(request, stored, None, reconciled=reconciled)

    async def _succeeded(
        self,
        request: PublicationRequest,
        current: PublicationAttempt,
        verified: VerifiedDestination,
        *,
        now: datetime | None = None,
        reconciled: bool = False,
    ) -> PublicationResult:
        timestamp = self._now(now)
        candidate = DestinationPublication(
            request_id=request.request_id,
            attempt_id=current.attempt_id,
            request_digest=request.request_digest,
            decision_id=request.decision_id,
            evidence_set_digest=request.evidence_set_digest,
            idempotency_key=request.idempotency_key,
            adapter_id=request.adapter_id,
            destination_id=request.destination_id,
            target_relative_path=request.target_relative_path,
            content_id=request.content_id,
            content_size_bytes=request.content_size_bytes,
            commit_mode=verified.mode,
            destination_identity_digest=verified.identity_digest,
            destination_device=verified.identity.device,
            destination_inode=verified.identity.inode,
            destination_size_bytes=verified.identity.size,
            destination_mtime_ns=verified.identity.mtime_ns,
            destination_mode=verified.identity.mode,
            verified_at=verified.verified_at,
        )
        async with self._store.transaction() as transaction:
            # Retain one canonical verified effect even when a crash left the
            # effect durable before the attempt settlement.  The repository
            # returns the retained effect for an equivalent idempotency key.
            publication = await self._store.publications.create_publication(candidate, transaction=transaction)
            next_attempt = replace(
                current,
                status=PublicationAttemptStatus.SUCCEEDED,
                stage_ref=None,
                stage_digest=None,
                commit_mode=publication.commit_mode,
                publication_id=publication.publication_id,
                destination_identity_digest=publication.destination_identity_digest,
                verified_content_id=publication.content_id,
                verified_size_bytes=publication.content_size_bytes,
                error_code=None,
                error_reason=None,
                updated_at=timestamp,
                ended_at=timestamp,
                state_version=current.state_version + 1,
            )
            stored = await self._store.publications.transition_attempt(
                next_attempt,
                expected_state_version=current.state_version,
                transaction=transaction,
                reason_code="publication_verified",
            )
        return PublicationResult(request, stored, publication, reconciled=reconciled)

    async def _execute_attempt(
        self,
        request: PublicationRequest,
        attempt: PublicationAttempt,
        *,
        adapter: PublicationAdapter,
        reconciled: bool = False,
    ) -> PublicationResult:
        current = attempt
        if current.status == PublicationAttemptStatus.PLANNED.value:
            try:
                source = await self._content_store.open_verified(request.content_id)
                try:
                    staged = adapter.stage(request, source, attempt_id=current.attempt_id)
                finally:
                    source.close()
            except (ContentStoreError, OSError, PublicationAdapterError, ValueError):
                return await self._failed(request, current, code="stage_failed", reason="verified content could not be staged", reconciled=reconciled)
            staged_attempt = replace(
                current,
                status=PublicationAttemptStatus.STAGED,
                stage_ref=staged.stage_ref,
                stage_digest=staged.stage_digest,
                updated_at=self._now(None),
                state_version=current.state_version + 1,
            )
            try:
                async with self._store.transaction() as transaction:
                    current = await self._store.publications.transition_attempt(
                        staged_attempt,
                        expected_state_version=current.state_version,
                        transaction=transaction,
                        reason_code="publication_staged",
                    )
            except PublicationIntegrityError:
                # The attempt remains durably fenced. The deterministic stage
                # reference can be recovered by an operator/reconciler.
                return await self._request_status(request, reconciled=reconciled)
        if current.status not in {PublicationAttemptStatus.STAGED.value, PublicationAttemptStatus.UNKNOWN.value, PublicationAttemptStatus.RECONCILIATION_REQUIRED.value}:
            return await self._request_status(request, reconciled=reconciled)

        try:
            staged = adapter.recover(request, attempt_id=current.attempt_id, stage_ref=current.stage_ref or "")
            commit_result = adapter.commit(request, staged)
            verified = adapter.verify(request, commit_result)
            return await self._succeeded(request, current, verified, reconciled=reconciled)
        except PublicationAdapterError as exc:
            if exc.code in {"destination.target_exists", "destination_conflict"} and not exc.unknown:
                try:
                    existing = adapter.inspect(request)
                except PublicationAdapterError as inspect_exc:
                    return await self._failed(request, current, code=inspect_exc.code, reason=inspect_exc.reason, status=PublicationAttemptStatus.UNKNOWN if inspect_exc.unknown else PublicationAttemptStatus.FAILED, reconciled=reconciled)
                if existing is not None:
                    return await self._succeeded(request, current, existing, reconciled=True)
                return await self._failed(request, current, code="destination_disappeared", reason="destination collision could not be reconciled", reconciled=reconciled)
            return await self._failed(
                request,
                current,
                code=exc.code,
                reason=exc.reason,
                status=PublicationAttemptStatus.UNKNOWN if exc.unknown else PublicationAttemptStatus.FAILED,
                reconciled=reconciled,
            )
        except (OSError, ValueError):
            return await self._failed(request, current, code="publication_failed", reason="publication failed during adapter execution", reconciled=reconciled)

    async def status(self, request_id: str) -> PublicationResult:
        request = await self._store.publications.get_request(request_id)
        if request is None:
            raise PublicationCoordinatorError("publication request does not exist")
        return await self._request_status(request)

    async def reconcile(self, request_id: str, *, now: datetime | None = None) -> PublicationResult:
        """Query the destination first, then retry only when absence is proven."""

        request = await self._store.publications.get_request(request_id)
        if request is None:
            raise PublicationCoordinatorError("publication request does not exist")
        existing_publication = await self._store.publications.get_publication_by_idempotency(request.idempotency_key)
        if existing_publication is not None:
            result = await self._request_status(request, reconciled=True)
            if result.attempt.status == PublicationAttemptStatus.SUCCEEDED.value:
                return result
            adapter = self._adapter(request.adapter_id)
            verified = adapter.inspect(request)
            if verified is None:
                raise PublicationCoordinatorError("durable publication effect exists but destination verification is absent")
            return await self._succeeded(request, result.attempt, verified, now=now, reconciled=True)

        attempts = await self._store.publications.list_attempts(request.request_id)
        if not attempts:
            raise PublicationCoordinatorError("publication request has no durable attempt")
        current = attempts[-1]
        if current.status in {
            PublicationAttemptStatus.SUCCEEDED.value,
            PublicationAttemptStatus.FAILED.value,
        }:
            return await self._request_status(request, reconciled=True)
        adapter = self._adapter(request.adapter_id)
        try:
            observed = adapter.inspect(request)
        except PublicationAdapterError as exc:
            return await self._failed(
                request,
                current,
                code=exc.code,
                reason=exc.reason,
                status=PublicationAttemptStatus.UNKNOWN if exc.unknown else PublicationAttemptStatus.FAILED,
                now=now,
                reconciled=True,
            )
        if observed is not None:
            return await self._succeeded(request, current, observed, now=now, reconciled=True)
        if not self._policy.publication_enabled:
            return await self._failed(
                request,
                current,
                code="publication_disabled",
                reason="destination is absent and policy does not permit a new side effect",
                status=PublicationAttemptStatus.RECONCILIATION_REQUIRED,
                now=now,
                reconciled=True,
            )
        if current.stage_ref is None:
            return await self._failed(
                request,
                current,
                code="stage_missing",
                reason="destination is absent and no staged artifact can be recovered",
                status=PublicationAttemptStatus.RECONCILIATION_REQUIRED,
                now=now,
                reconciled=True,
            )
        # A missing destination is the only branch that may issue a new
        # external side effect during reconciliation. Re-prove the exact
        # current decision and evidence set immediately before retrying.
        await self._assert_current_approval(request)
        return await self._execute_attempt(request, current, adapter=adapter, reconciled=True)

    async def forward_lineage(self, content_id: str, *, limit: int = 100) -> tuple[dict[str, Any], ...]:
        return await self._store.publications.forward_lineage(content_id, limit=limit)

    async def reverse_lineage(self, publication_id: str) -> dict[str, Any] | None:
        return await self._store.publications.reverse_lineage(publication_id)


__all__ = ["PublicationCoordinator", "PublicationCoordinatorError", "PublicationResult"]
