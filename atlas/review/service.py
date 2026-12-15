"""Canonical review decision service."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Iterable
from uuid import uuid4

from atlas.models.review import (
    PromotionDecision,
    PromotionDecisionKind,
    ReviewActorType,
    ReviewIntegrityError,
    ReviewStaleError,
)
from atlas.persistence.base import StateStore
from atlas.review.evidence import EvidenceService
from atlas.review.policy import ReviewPolicy


class ReviewServiceError(ReviewIntegrityError):
    """A review request cannot be evaluated or safely persisted."""


@dataclass(frozen=True)
class ReviewDecisionResult:
    """Result of one guarded decision command."""

    decision: PromotionDecision
    created: bool

    @property
    def replayed(self) -> bool:
        return not self.created


class ReviewService:
    """Own evidence-bound decision commands and their current-head fencing."""

    def __init__(self, store: StateStore, *, policy: ReviewPolicy | None = None) -> None:
        self._store = store
        self._policy = policy or ReviewPolicy()
        self._evidence = EvidenceService(store)

    @property
    def policy(self) -> ReviewPolicy:
        return self._policy

    async def submit_decision(
        self,
        *,
        job_id: str,
        subject_kind: str,
        subject_ref: str,
        policy_scope: str,
        evidence_ids: Iterable[str],
        decision: PromotionDecisionKind | str,
        actor_type: ReviewActorType | str,
        actor_id: str,
        reason_code: str,
        reason: str,
        expected_lifecycle_version: int,
        expected_current_decision_id: str | None = None,
        command_id: str | None = None,
        phase_run_id: str | None = None,
        attempt_id: str | None = None,
        decided_at: datetime | None = None,
        valid_until: datetime | None = None,
    ) -> ReviewDecisionResult:
        """Validate and append one decision under a fenced current head.

        The evidence set is assembled while the StateStore transaction is
        active, then the job lifecycle version and current decision head are
        compared before the immutable decision and durable event are written.
        """

        command_id = command_id or str(uuid4())
        evidence_ids = tuple(evidence_ids)
        normalized_decision = getattr(decision, "value", decision)
        normalized_actor = getattr(actor_type, "value", actor_type)
        self._policy.authorize(
            policy_scope=policy_scope,
            decision=normalized_decision,
            actor_type=normalized_actor,
        )
        async with self._store.transaction() as transaction:
            existing = await self._store.reviews.get_by_command(command_id)
            if existing is not None:
                replay_set = await self._evidence.assemble(tuple(evidence_ids), allow_superseded=True)
                if (
                    existing.subject_kind != subject_kind
                    or existing.subject_ref != subject_ref
                    or existing.policy_scope != policy_scope
                    or existing.evidence_set_digest != replay_set.digest
                    or existing.actor_type != normalized_actor
                    or existing.actor_id != actor_id
                    or existing.decision != normalized_decision
                    or existing.reason_code != reason_code
                    or existing.reason != reason
                    or existing.phase_run_id != phase_run_id
                    or existing.attempt_id != attempt_id
                    or existing.valid_until != valid_until
                ):
                    raise ReviewIntegrityError("command_id already has a conflicting review request")
                return ReviewDecisionResult(existing, False)
            job = await self._store.jobs.get(job_id)
            if job is None:
                raise ReviewServiceError("review decision target job does not exist")
            if job.state_version != expected_lifecycle_version:
                raise ReviewStaleError(
                    "review command lifecycle version is stale relative to the durable job"
                )
            if phase_run_id is not None:
                phase_run = await self._store.phase_runs.get(phase_run_id)
                if phase_run is None or phase_run.job_id != job_id:
                    raise ReviewServiceError("review phase_run_id is absent or owned by another job")
            if attempt_id is not None:
                attempt = await self._store.attempts.get(attempt_id)
                if (
                    attempt is None
                    or attempt.job_id != job_id
                    or (phase_run_id is not None and attempt.phase_run_id != phase_run_id)
                ):
                    raise ReviewServiceError("review attempt_id is absent or owned by another job")

            evidence_set = await self._evidence.assemble(tuple(evidence_ids))
            if evidence_set.subject != (subject_kind, subject_ref):
                raise ReviewIntegrityError("decision subject does not match the exact evidence-set subject")
            candidate = PromotionDecision(
                job_id=job_id,
                subject_kind=subject_kind,
                subject_ref=subject_ref,
                policy_scope=policy_scope,
                evidence_set_digest=evidence_set.digest,
                policy_id=self._policy.policy_id,
                policy_version=self._policy.policy_version,
                policy_digest=self._policy.policy_digest,
                actor_type=normalized_actor,
                actor_id=actor_id,
                decision=normalized_decision,
                reason_code=reason_code,
                reason=reason,
                lifecycle_version=job.state_version,
                command_id=command_id,
                phase_run_id=phase_run_id,
                attempt_id=attempt_id,
                decided_at=decided_at or datetime.now(UTC),
                valid_until=valid_until,
                supersedes_decision_id=expected_current_decision_id,
            )
            stored, created = await self._store.reviews.append_guarded(
                candidate,
                expected_current_decision_id=expected_current_decision_id,
                expected_lifecycle_version=expected_lifecycle_version,
                transaction=transaction,
            )
            if created:
                await self._store.events.store(
                    job_id,
                    "review.decision.recorded",
                    {
                        "decision_id": stored.decision_id,
                        "subject_kind": stored.subject_kind,
                        "subject_ref": stored.subject_ref,
                        "policy_id": stored.policy_id,
                        "policy_scope": stored.policy_scope,
                        "policy_version": stored.policy_version,
                        "policy_digest": stored.policy_digest,
                        "evidence_set_digest": stored.evidence_set_digest,
                        "decision": stored.decision,
                        "actor_type": stored.actor_type,
                        "actor_id": stored.actor_id,
                        "command_id": stored.command_id,
                        "publication_allowed": stored.publication_allowed,
                        "publication_authority": "ReviewService",
                    },
                    transaction=transaction,
                )
            return ReviewDecisionResult(stored, created)

    async def current_decision(
        self,
        *,
        subject_kind: str,
        subject_ref: str,
        policy_scope: str,
    ) -> PromotionDecision | None:
        return await self._store.reviews.get_current(
            subject_kind=subject_kind,
            subject_ref=subject_ref,
            policy_id=self._policy.policy_id,
            policy_scope=policy_scope,
        )

    async def history(
        self,
        *,
        subject_kind: str,
        subject_ref: str,
        policy_scope: str,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[PromotionDecision, ...]:
        return await self._store.reviews.list_history(
            subject_kind=subject_kind,
            subject_ref=subject_ref,
            policy_id=self._policy.policy_id,
            policy_scope=policy_scope,
            limit=limit,
            offset=offset,
        )

    async def assert_publication_allowed(
        self,
        *,
        subject_kind: str,
        subject_ref: str,
        policy_scope: str,
        evidence_ids: Iterable[str],
    ) -> PromotionDecision:
        """Return only a current APPROVE bound to the exact current evidence."""

        decision = await self.current_decision(
            subject_kind=subject_kind,
            subject_ref=subject_ref,
            policy_scope=policy_scope,
        )
        if decision is None:
            raise ReviewIntegrityError("no current promotion decision exists")
        if not decision.publication_allowed:
            raise ReviewIntegrityError(
                f"publication is blocked by current decision {decision.decision}"
            )
        if not decision.is_valid():
            raise ReviewIntegrityError("current promotion decision is expired")
        evidence_set = await self._evidence.assemble(tuple(evidence_ids))
        if evidence_set.digest != decision.evidence_set_digest:
            raise ReviewStaleError("publication evidence set does not match the current decision")
        if evidence_set.subject != (subject_kind, subject_ref):
            raise ReviewIntegrityError("publication subject does not match the decision subject")
        return decision


__all__ = ["ReviewDecisionResult", "ReviewService", "ReviewServiceError"]
