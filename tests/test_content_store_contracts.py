"""Contracts for optional managed-byte retention and provider observations."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from atlas.artifacts import (
    BlobIntegrity,
    BlobIntegrityError,
    BlobObservation,
    BlobObservationKind,
    BlobRecord,
    BlobStatus,
    BlobStage,
    ContentStore,
    ContentStoreCapabilities,
    ContentStoreError,
    RetentionMode,
)
from atlas.artifacts.store import BlobPutRequest, BlobWriteReceipt
from atlas.config.phases import (
    ContentRetentionPolicy,
    PhaseConfigSet,
    RetentionJobEffect,
)
from atlas.models.contracts import document_digest
from atlas.models.states import PipelinePhase


STAMP = datetime(2026, 11, 10, tzinfo=UTC)
CONTENT_ID = "sha256:" + "a" * 64


def _blob(
    *,
    status: BlobStatus,
    integrity: BlobIntegrity,
    retention: RetentionMode = RetentionMode.PREFERRED,
) -> BlobRecord:
    return BlobRecord(
        blob_id="blob-contract-1",
        content_id=CONTENT_ID,
        provider="local",
        provider_key="sha256/aa/" + "a" * 64,
        status=status,
        integrity=integrity,
        size_bytes=4,
        retention_mode=retention,
        capture_attempt_id="attempt-capture-1" if status == BlobStatus.COMMITTED else None,
        created_at=STAMP,
        updated_at=STAMP,
        verified_at=STAMP if status == BlobStatus.COMMITTED else None,
    )


def test_blob_record_is_digest_bound_and_separate_from_identity_presence() -> None:
    record = _blob(status=BlobStatus.COMMITTED, integrity=BlobIntegrity.VERIFIED, retention=RetentionMode.REQUIRED)
    assert record.to_dict()["authority"] == "content_store"
    assert BlobRecord.from_dict(record.to_dict()) == record
    assert document_digest(record._unsigned_dict()) == record.record_digest

    missing = _blob(status=BlobStatus.MISSING, integrity=BlobIntegrity.ABSENT)
    assert missing.verified_at is None
    observation = BlobObservation(
        content_id=CONTENT_ID,
        provider="local",
        availability=BlobObservationKind.ABSENT,
        status=BlobStatus.MISSING,
        reason="provider object is absent",
    )
    assert observation.record is None
    assert observation.availability == BlobIntegrity.ABSENT.value


@pytest.mark.parametrize(
    ("status", "integrity"),
    [
        (BlobStatus.STAGING, BlobIntegrity.UNKNOWN),
        (BlobStatus.CORRUPT, BlobIntegrity.CORRUPT),
        (BlobStatus.MISSING, BlobIntegrity.ABSENT),
        (BlobStatus.DELETED, BlobIntegrity.ABSENT),
    ],
)
def test_provider_states_are_explicit_and_invalid_combinations_fail(status: BlobStatus, integrity: BlobIntegrity) -> None:
    record = _blob(status=status, integrity=integrity)
    assert record.status == status.value
    assert record.integrity == integrity.value
    with pytest.raises(BlobIntegrityError):
        _blob(status=BlobStatus.COMMITTED, integrity=BlobIntegrity.UNKNOWN)
    with pytest.raises(BlobIntegrityError):
        _blob(status=BlobStatus.COMMITTED, integrity=BlobIntegrity.VERIFIED, retention=RetentionMode.IDENTITY_ONLY)


def test_staging_and_write_receipts_bind_to_exact_content() -> None:
    request = BlobPutRequest(
        content_id=CONTENT_ID,
        expected_size=4,
        retention_mode=RetentionMode.PREFERRED,
        capture_attempt_id="attempt-capture-1",
    )
    stage = BlobStage(
        stage_id="stage-1",
        content_id=request.content_id,
        provider="local",
        provider_key="staging/stage-1",
        expected_size=request.expected_size,
        retention_mode=request.retention_mode,
        capture_attempt_id=request.capture_attempt_id,
        created_at=STAMP,
    )
    assert stage.stage_digest == document_digest(stage._unsigned_dict())
    receipt = BlobWriteReceipt(
        stage_id=stage.stage_id,
        content_id=CONTENT_ID,
        provider="local",
        provider_key=stage.provider_key,
        bytes_written=4,
        observed_digest="a" * 64,
        completed_at=STAMP,
    )
    assert receipt.verified is True
    with pytest.raises(ContentStoreError, match="stage_digest"):
        replace(stage, stage_digest="b" * 64)
    with pytest.raises(Exception, match="does not match"):
        BlobWriteReceipt(
            stage_id=stage.stage_id,
            content_id=CONTENT_ID,
            provider="local",
            provider_key=stage.provider_key,
            bytes_written=4,
            observed_digest="b" * 64,
            completed_at=STAMP,
        )
    with pytest.raises(ValueError, match="identity-only"):
        BlobPutRequest(content_id=CONTENT_ID, expected_size=4, retention_mode=RetentionMode.IDENTITY_ONLY)


def test_content_store_contract_exposes_no_identity_presence_shortcut() -> None:
    assert "has" not in ContentStore.__dict__
    capabilities = ContentStoreCapabilities(provider="local", max_blob_bytes=1024)
    assert capabilities.supports_verified_open is True
    assert capabilities.max_blob_bytes == 1024


@pytest.mark.parametrize("integrity", list(BlobIntegrity))
def test_retention_truth_table_has_one_job_and_replayability_effect(integrity: BlobIntegrity) -> None:
    identity_only = ContentRetentionPolicy()
    identity_result = identity_only.evaluate(integrity)
    assert identity_result.effect == RetentionJobEffect.IDENTITY_ONLY.value
    assert identity_result.job_state_effect == "continue"
    assert identity_result.replayable_from_managed_bytes is False

    preferred = ContentRetentionPolicy(mode=RetentionMode.PREFERRED)
    preferred_result = preferred.evaluate(integrity)
    assert preferred_result.effect == (
        RetentionJobEffect.CAPTURED.value if integrity is BlobIntegrity.VERIFIED else RetentionJobEffect.DEGRADED.value
    )
    assert preferred_result.job_state_effect == "continue"
    assert preferred_result.replayable_from_managed_bytes is (integrity is BlobIntegrity.VERIFIED)

    required = ContentRetentionPolicy(mode=RetentionMode.REQUIRED)
    required_result = required.evaluate(integrity)
    assert required_result.effect == (
        RetentionJobEffect.CAPTURED.value if integrity is BlobIntegrity.VERIFIED else RetentionJobEffect.BLOCKED.value
    )
    assert required_result.job_state_effect == ("continue" if integrity is BlobIntegrity.VERIFIED else "blocked")
    assert required_result.replayable_from_managed_bytes is (integrity is BlobIntegrity.VERIFIED)


def test_retention_policy_is_explicit_but_legacy_default_serialization_stays_stable() -> None:
    settings = PhaseConfigSet.default()
    assert settings.content_retention.mode == RetentionMode.IDENTITY_ONLY.value
    assert "content_retention" not in settings.to_dict()
    custom = PhaseConfigSet.from_dict({
        "content_retention": {
            "mode": "preferred",
            "provider": "local",
            "quota_bytes": 4096,
        },
    })
    assert custom.content_retention.mode == RetentionMode.PREFERRED.value
    assert custom.to_dict()["content_retention"]["quota_bytes"] == 4096
    assert custom.for_phase(PipelinePhase.RECONNAISSANCE) is custom.reconnaissance
