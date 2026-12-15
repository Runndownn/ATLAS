"""Evidence-bound review policy and guarded decision-head tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from atlas.models.review import (
    PromotionDecisionKind,
    ReviewActorType,
    ReviewIntegrityError,
    ReviewStaleError,
)
from atlas.review.policy import ReviewPolicy, ReviewPolicyError
from atlas.review.service import ReviewService
from tests.test_analysis_findings import _seed_store
from tests.test_evidence_records import _evidence


NOW = datetime(2026, 11, 10, tzinfo=UTC)


async def _seed_review_store():
    store = await _seed_store()
    evidence = _evidence()
    async with store.transaction() as transaction:
        await store.evidence.append(evidence, transaction=transaction)
    return store, evidence


def test_default_review_policy_resolves_actor_matrix_before_publication() -> None:
    policy = ReviewPolicy()
    assert policy.required_actor_type("local_index") == ReviewActorType.LOCAL_POLICY.value
    assert policy.required_actor_type("knowledge_publication") == ReviewActorType.HUMAN.value
    assert policy.required_actor_type("external_publication") == ReviewActorType.EXTERNAL_AUTHORITY.value
    policy.authorize(
        policy_scope="local_index",
        decision=PromotionDecisionKind.APPROVE,
        actor_type=ReviewActorType.LOCAL_POLICY,
    )
    with pytest.raises(ReviewPolicyError, match="requires actor_type=human"):
        policy.authorize(
            policy_scope="knowledge_publication",
            decision=PromotionDecisionKind.APPROVE,
            actor_type=ReviewActorType.LOCAL_POLICY,
        )
    with pytest.raises(ReviewPolicyError, match="publication is disabled"):
        policy.assert_publication_enabled()


@pytest.mark.asyncio
async def test_review_decisions_are_fenced_replayable_and_publication_blocking() -> None:
    store, evidence = await _seed_review_store()
    try:
        service = ReviewService(store)
        subject = ("content", evidence.subject_ref)
        held = await service.submit_decision(
            job_id="job-findings",
            subject_kind=subject[0],
            subject_ref=subject[1],
            policy_scope="knowledge_publication",
            evidence_ids=(evidence.evidence_id,),
            decision=PromotionDecisionKind.HOLD,
            actor_type=ReviewActorType.LOCAL_POLICY,
            actor_id="atlas.policy",
            reason_code="risk_requires_review",
            reason="risk requires attributed review",
            expected_lifecycle_version=0,
            command_id="review-command-1",
            decided_at=NOW,
        )
        assert held.created is True
        with pytest.raises(ReviewIntegrityError, match="blocked by current decision hold"):
            await service.assert_publication_allowed(
                subject_kind=subject[0],
                subject_ref=subject[1],
                policy_scope="knowledge_publication",
                evidence_ids=(evidence.evidence_id,),
            )

        replay = await service.submit_decision(
            job_id="job-findings",
            subject_kind=subject[0],
            subject_ref=subject[1],
            policy_scope="knowledge_publication",
            evidence_ids=(evidence.evidence_id,),
            decision=PromotionDecisionKind.HOLD,
            actor_type=ReviewActorType.LOCAL_POLICY,
            actor_id="atlas.policy",
            reason_code="risk_requires_review",
            reason="risk requires attributed review",
            expected_lifecycle_version=999,
            expected_current_decision_id="not-the-head",
            command_id="review-command-1",
            decided_at=NOW + timedelta(seconds=1),
        )
        assert replay.replayed is True
        assert replay.decision.decision_id == held.decision.decision_id

        with pytest.raises(ReviewStaleError, match="current decision"):
            await service.submit_decision(
                job_id="job-findings",
                subject_kind=subject[0],
                subject_ref=subject[1],
                policy_scope="knowledge_publication",
                evidence_ids=(evidence.evidence_id,),
                decision=PromotionDecisionKind.REJECT,
                actor_type=ReviewActorType.LOCAL_POLICY,
                actor_id="atlas.policy",
                reason_code="stale_command",
                reason="stale command",
                expected_lifecycle_version=0,
                command_id="review-command-stale",
            )

        approved = await service.submit_decision(
            job_id="job-findings",
            subject_kind=subject[0],
            subject_ref=subject[1],
            policy_scope="knowledge_publication",
            evidence_ids=(evidence.evidence_id,),
            decision=PromotionDecisionKind.APPROVE,
            actor_type=ReviewActorType.HUMAN,
            actor_id="human.reviewer",
            reason_code="reviewed",
            reason="attributed human review completed",
            expected_lifecycle_version=0,
            expected_current_decision_id=held.decision.decision_id,
            command_id="review-command-2",
            decided_at=NOW + timedelta(seconds=1),
        )
        assert (await service.current_decision(
            subject_kind=subject[0], subject_ref=subject[1], policy_scope="knowledge_publication"
        )).decision == PromotionDecisionKind.APPROVE.value
        assert await service.assert_publication_allowed(
            subject_kind=subject[0],
            subject_ref=subject[1],
            policy_scope="knowledge_publication",
            evidence_ids=(evidence.evidence_id,),
        ) == approved.decision

        rejected = await service.submit_decision(
            job_id="job-findings",
            subject_kind=subject[0],
            subject_ref=subject[1],
            policy_scope="knowledge_publication",
            evidence_ids=(evidence.evidence_id,),
            decision=PromotionDecisionKind.REJECT,
            actor_type=ReviewActorType.HUMAN,
            actor_id="human.reviewer",
            reason_code="rejected_by_review",
            reason="source quality is insufficient",
            expected_lifecycle_version=0,
            expected_current_decision_id=approved.decision.decision_id,
            command_id="review-command-3",
            decided_at=NOW + timedelta(seconds=2),
        )
        assert rejected.decision.publication_allowed is False
        with pytest.raises(ReviewIntegrityError, match="blocked by current decision reject"):
            await service.assert_publication_allowed(
                subject_kind=subject[0],
                subject_ref=subject[1],
                policy_scope="knowledge_publication",
                evidence_ids=(evidence.evidence_id,),
            )
        history = await service.history(
            subject_kind=subject[0], subject_ref=subject[1], policy_scope="knowledge_publication"
        )
        assert [item.decision for item in history] == ["hold", "approve", "reject"]
    finally:
        await store.close()
