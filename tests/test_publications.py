"""Staged publication, duplicate, unknown-outcome, and lineage proofs."""

from __future__ import annotations

import hashlib
import io
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from atlas.artifacts import (
    ContentCaptureStatus,
    ContentIdentity,
    ContentMutationResult,
    LocalContentStore,
    OccurrenceContentLink,
    RetentionMode,
)
from atlas.artifacts.store import BlobPutRequest
from atlas.models.attempts import AttemptRecord
from atlas.models.publication import PublicationAttemptStatus
from atlas.review.adapters import (
    LocalFilePublicationAdapter,
    PublicationAdapterError,
)
from atlas.review.policy import ReviewPolicy, ReviewPolicyError
from atlas.review.publication import PublicationCoordinator, PublicationCoordinatorError
from atlas.review.service import ReviewService
from atlas.safety.destination_access import DestinationAccessPolicy, DestinationAccessService
from tests.test_analysis_findings import _seed_store
from tests.test_evidence_records import _evidence


NOW = datetime(2026, 11, 10, tzinfo=UTC)


async def _put(content_store: LocalContentStore, data: bytes, attempt_id: str) -> None:
    content_id = f"sha256:{hashlib.sha256(data).hexdigest()}"
    stage = await content_store.stage_put(
        BlobPutRequest(
            content_id=content_id,
            expected_size=len(data),
            retention_mode=RetentionMode.PREFERRED,
            capture_attempt_id=attempt_id,
        )
    )
    receipt = await content_store.write_stage(stage, io.BytesIO(data))
    assert receipt.verified is True
    await content_store.commit_stage(receipt)


async def _fixture(tmp_path: Path, *, publication_enabled: bool = True):
    store = await _seed_store()
    data = b"ATLAS publication payload\n"
    content_id = f"sha256:{hashlib.sha256(data).hexdigest()}"
    attempt = AttemptRecord(
        attempt_id="attempt-publication",
        phase_run_id="phase-findings",
        job_id="job-findings",
        ordinal=2,
        backend_id="orchestrator",
        fencing_token="fence-publication",
        input_digest="e" * 64,
        config_digest="b" * 64,
        policy_digest="c" * 64,
    )
    identity = ContentIdentity(
        content_id=content_id,
        algorithm="sha256",
        digest=content_id.removeprefix("sha256:"),
        size_bytes=len(data),
        first_verified_at=NOW,
        last_verified_at=NOW,
        blob_retained=True,
        replayable=True,
    )
    link = OccurrenceContentLink(
        link_id="link-publication",
        occurrence_id="occurrence-findings",
        attempt_id=attempt.attempt_id,
        content_id=content_id,
        read_started_at=NOW,
        read_completed_at=NOW,
        start_size_bytes=len(data),
        end_size_bytes=len(data),
        start_modified_time_ns=10,
        end_modified_time_ns=10,
        start_device_id=1,
        start_inode=3,
        end_device_id=1,
        end_inode=3,
        mutation_result=ContentMutationResult.UNCHANGED,
        capture_status=ContentCaptureStatus.VERIFIED,
        algorithm_version="sha256-stream-v1",
        config_digest="b" * 64,
        created_at=NOW,
    )
    evidence = replace(_evidence(), subject_ref=content_id, evidence_id=None)
    async with store.transaction() as transaction:
        await store.attempts.create(attempt, transaction=transaction)
        await store.content.create_or_get_identity(identity, transaction=transaction)
        await store.content.append_occurrence_link(link, transaction=transaction)
        await store.evidence.append(evidence, transaction=transaction)

    content_store = LocalContentStore(tmp_path / "cas")
    await _put(content_store, data, attempt.attempt_id)
    destination_root = tmp_path / "destination"
    (destination_root / "published").mkdir(parents=True)
    destination = DestinationAccessService(DestinationAccessPolicy(destination_root))
    adapter = LocalFilePublicationAdapter(destination, tmp_path / "staging")
    policy = ReviewPolicy(publication_enabled=publication_enabled)
    review = ReviewService(store, policy=policy)
    decision = await review.submit_decision(
        job_id="job-findings",
        subject_kind="content",
        subject_ref=content_id,
        policy_scope="knowledge_publication",
        evidence_ids=(evidence.evidence_id,),
        decision="approve",
        actor_type="human",
        actor_id="human.publisher",
        reason_code="reviewed",
        reason="publication proof",
        expected_lifecycle_version=0,
        phase_run_id="phase-findings",
        attempt_id=attempt.attempt_id,
        command_id="review-publication-approval",
        decided_at=NOW,
    )
    assert decision.created is True
    coordinator = PublicationCoordinator(
        store,
        review=review,
        content_store=content_store,
        adapters={adapter.adapter_id: adapter},
        policy=policy,
    )
    return store, coordinator, adapter, content_id, evidence.evidence_id, data


@pytest.mark.asyncio
async def test_publication_is_staged_verified_idempotent_and_lineage_bound(tmp_path: Path) -> None:
    store, coordinator, adapter, content_id, evidence_id, data = await _fixture(tmp_path)
    try:
        result = await coordinator.submit(
            job_id="job-findings",
            subject_kind="content",
            subject_ref=content_id,
            policy_scope="knowledge_publication",
            evidence_ids=(evidence_id,),
            content_id=content_id,
            adapter_id=adapter.adapter_id,
            destination_id=adapter.destination_id,
            target_relative_path="published/result.bin",
            request_id="publication-request-1",
            now=NOW,
        )
        assert result.status == PublicationAttemptStatus.SUCCEEDED.value
        assert result.publication is not None
        assert (tmp_path / "destination/published/result.bin").read_bytes() == data
        events = await store.publications.list_events(result.attempt.attempt_id)
        assert [item["to_status"] for item in events] == ["planned", "staged", "succeeded"]

        replay = await coordinator.submit(
            job_id="job-findings",
            subject_kind="content",
            subject_ref=content_id,
            policy_scope="knowledge_publication",
            evidence_ids=(evidence_id,),
            content_id=content_id,
            adapter_id=adapter.adapter_id,
            destination_id=adapter.destination_id,
            target_relative_path="published/result.bin",
            request_id="publication-request-1",
            now=NOW,
        )
        assert replay.replayed is True
        assert replay.publication == result.publication
        assert replay.request.evidence_ids == (evidence_id,)
        assert len(await store.publications.list_attempts("publication-request-1")) == 1

        reverse = await coordinator.reverse_lineage(result.publication.publication_id)
        assert reverse is not None
        assert reverse["request"]["content_id"] == content_id
        assert reverse["request"]["evidence_ids"] == [evidence_id]
        assert reverse["decision_history"][0]["decision"] == "approve"
        assert reverse["source_lineage"][0]["relative_path"] == "input.txt"
        assert reverse["evidence_records"][0]["subject_ref"] == content_id
        forward = await coordinator.forward_lineage(content_id)
        assert len(forward) == 1
        assert forward[0]["publication"]["publication_id"] == result.publication.publication_id
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_preexisting_conflicting_destination_is_not_overwritten(tmp_path: Path) -> None:
    store, coordinator, adapter, content_id, evidence_id, _ = await _fixture(tmp_path)
    try:
        target = tmp_path / "destination/published/conflict.bin"
        target.write_bytes(b"different bytes")
        result = await coordinator.submit(
            job_id="job-findings",
            subject_kind="content",
            subject_ref=content_id,
            policy_scope="knowledge_publication",
            evidence_ids=(evidence_id,),
            content_id=content_id,
            adapter_id=adapter.adapter_id,
            destination_id=adapter.destination_id,
            target_relative_path="published/conflict.bin",
            request_id="publication-request-conflict",
            now=NOW,
        )
        assert result.status == PublicationAttemptStatus.FAILED.value
        assert result.publication is None
        assert target.read_bytes() == b"different bytes"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_unknown_commit_is_reconciled_by_query_before_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, coordinator, adapter, content_id, evidence_id, data = await _fixture(tmp_path)
    try:
        original_commit = adapter.commit

        def commit_then_timeout(request, staged):
            original_commit(request, staged)
            raise PublicationAdapterError("transport_timeout", "response lost after destination commit", unknown=True)

        monkeypatch.setattr(adapter, "commit", commit_then_timeout)
        result = await coordinator.submit(
            job_id="job-findings",
            subject_kind="content",
            subject_ref=content_id,
            policy_scope="knowledge_publication",
            evidence_ids=(evidence_id,),
            content_id=content_id,
            adapter_id=adapter.adapter_id,
            destination_id=adapter.destination_id,
            target_relative_path="published/unknown.bin",
            request_id="publication-request-unknown",
            now=NOW,
        )
        assert result.status == PublicationAttemptStatus.UNKNOWN.value
        assert (tmp_path / "destination/published/unknown.bin").read_bytes() == data
        reconciled = await coordinator.reconcile("publication-request-unknown", now=NOW)
        assert reconciled.reconciled is True
        assert reconciled.status == PublicationAttemptStatus.SUCCEEDED.value
        assert reconciled.publication is not None
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_publication_policy_disabled_before_intent_creation(tmp_path: Path) -> None:
    store, coordinator, adapter, content_id, evidence_id, _ = await _fixture(tmp_path, publication_enabled=False)
    try:
        with pytest.raises(ReviewPolicyError, match="publication is disabled"):
            await coordinator.submit(
                job_id="job-findings",
                subject_kind="content",
                subject_ref=content_id,
                policy_scope="knowledge_publication",
                evidence_ids=(evidence_id,),
                content_id=content_id,
                adapter_id=adapter.adapter_id,
                destination_id=adapter.destination_id,
                target_relative_path="published/disabled.bin",
                request_id="publication-request-disabled",
                now=NOW,
            )
        assert await store.publications.get_request("publication-request-disabled") is None
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_reconcile_rechecks_current_approval_before_retrying_absent_destination(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, coordinator, adapter, content_id, evidence_id, _ = await _fixture(tmp_path)
    try:
        def timeout_before_commit(request, staged):
            raise PublicationAdapterError("transport_timeout", "destination response was unavailable", unknown=True)

        monkeypatch.setattr(adapter, "commit", timeout_before_commit)
        result = await coordinator.submit(
            job_id="job-findings",
            subject_kind="content",
            subject_ref=content_id,
            policy_scope="knowledge_publication",
            evidence_ids=(evidence_id,),
            content_id=content_id,
            adapter_id=adapter.adapter_id,
            destination_id=adapter.destination_id,
            target_relative_path="published/review-changed.bin",
            request_id="publication-request-review-changed",
            now=NOW,
        )
        assert result.status == PublicationAttemptStatus.UNKNOWN.value

        review = ReviewService(store, policy=ReviewPolicy(publication_enabled=True))
        current = await review.current_decision(
            subject_kind="content",
            subject_ref=content_id,
            policy_scope="knowledge_publication",
        )
        assert current is not None
        rejected = await review.submit_decision(
            job_id="job-findings",
            subject_kind="content",
            subject_ref=content_id,
            policy_scope="knowledge_publication",
            evidence_ids=(evidence_id,),
            decision="reject",
            actor_type="human",
            actor_id="human.publisher",
            reason_code="changed_review",
            reason="publication review changed before recovery",
            expected_lifecycle_version=0,
            expected_current_decision_id=current.decision_id,
            phase_run_id="phase-findings",
            attempt_id="attempt-publication",
            command_id="review-publication-reject",
            decided_at=NOW,
        )
        assert rejected.created is True

        with pytest.raises(PublicationCoordinatorError, match="no longer current"):
            await coordinator.reconcile("publication-request-review-changed", now=NOW)
        assert not (tmp_path / "destination/published/review-changed.bin").exists()
        status = await coordinator.status("publication-request-review-changed")
        assert status.status == PublicationAttemptStatus.UNKNOWN.value
    finally:
        await store.close()
