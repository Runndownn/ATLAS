"""Durable blob provenance, quota, replayability, and split-brain tests."""

from __future__ import annotations

import asyncio
import hashlib
import io
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from atlas.artifacts import (
    BlobIntegrity,
    BlobObservationKind,
    BlobPutRequest,
    BlobStatus,
    ContentCaptureService,
    ContentIdentity,
    LocalContentStore,
    QuotaLimit,
    QuotaScope,
    RetentionMode,
    SourceAccessPolicy,
    SourceProvider,
    SourceRoot,
)
from atlas.artifacts.identity import ContentIdentityService
from atlas.config.phases import ContentRetentionPolicy
from atlas.intake import accept_generation, build_intake_generation
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.status import project_content_status


def _identity(data: bytes) -> ContentIdentity:
    digest = hashlib.sha256(data).hexdigest()
    observed_at = datetime.now(UTC)
    return ContentIdentity(
        content_id=f"sha256:{digest}",
        algorithm="sha256",
        digest=digest,
        size_bytes=len(data),
        first_verified_at=observed_at,
        last_verified_at=observed_at,
    )


async def _persist_identity(state: SQLiteStateStore, identity: ContentIdentity) -> None:
    async with state.transaction() as transaction:
        await state.content.create_or_get_identity(identity, transaction=transaction)


async def _put(provider: LocalContentStore, data: bytes, *, attempt_id: str):
    identity = _identity(data)
    stage = await provider.stage_put(
        BlobPutRequest(
            content_id=identity.content_id,
            expected_size=len(data),
            retention_mode=RetentionMode.PREFERRED,
            source_occurrence_id=f"occurrence-{attempt_id}",
            capture_attempt_id=attempt_id,
        )
    )
    receipt = await provider.write_stage(stage, io.BytesIO(data))
    return await provider.commit_stage(receipt), identity


@pytest.mark.asyncio
async def test_blob_provenance_references_leases_and_restart(tmp_path: Path) -> None:
    database = tmp_path / "state.sqlite3"
    provider = LocalContentStore(tmp_path / "cas")
    data = b"durable provenance" * 64
    record, identity = await _put(provider, data, attempt_id="attempt-provenance")

    state = SQLiteStateStore(database)
    await state.connect()
    await _persist_identity(state, identity)
    async with state.transaction() as transaction:
        persisted = await state.blobs.upsert(record, transaction=transaction)
    assert persisted.content_id == identity.content_id
    assert persisted.provider == "local"
    assert persisted.provider_key == provider.paths.blob_relative_path(identity.content_id)
    assert persisted.source_occurrence_id == "occurrence-attempt-provenance"
    assert persisted.capture_attempt_id == "attempt-provenance"
    assert persisted.retention_mode == RetentionMode.PREFERRED.value
    assert persisted.integrity == BlobIntegrity.VERIFIED.value

    async with state.transaction() as transaction:
        with_reference = await state.blobs.add_reference(
            identity.content_id,
            "local",
            reference_id="reference-1",
            owner_id="checkpoint-1",
            reference_kind="checkpoint",
            transaction=transaction,
        )
        with_lease = await state.blobs.acquire_lease(
            identity.content_id,
            "local",
            owner_id="reader-1",
            ttl_seconds=300,
            transaction=transaction,
        )
    assert with_reference.reference_count == 1
    assert with_lease.content_id == identity.content_id
    after_lease = await state.blobs.get(identity.content_id, provider="local")
    assert after_lease is not None
    assert after_lease.reference_count == 1
    assert after_lease.lease_count == 1
    await state.close()

    reopened = SQLiteStateStore(database)
    await reopened.connect()
    loaded = await reopened.blobs.get(identity.content_id, provider="local")
    assert loaded is not None
    assert loaded.record_digest != record.record_digest
    assert len(loaded.record_digest) == 64
    assert loaded.reference_count == 1
    assert loaded.lease_count == 1
    assert (await provider.verify(identity.content_id)).availability == BlobObservationKind.VERIFIED.value

    async with reopened.transaction() as transaction:
        released = await reopened.blobs.release_reference("reference-1", transaction=transaction)
        released = await reopened.blobs.release_lease(with_lease.lease_id, transaction=transaction)
    assert released is not None
    assert released.reference_count == 0
    assert released.lease_count == 0

    status = project_content_status(identity, loaded, retention_mode=RetentionMode.PREFERRED)
    serialized = status.to_dict()
    assert status.replayable_from_managed_bytes is True
    assert serialized["provider"] == "local"
    assert "provider_key" not in serialized
    assert str(provider.paths.root) not in str(serialized)
    await reopened.close()


@pytest.mark.asyncio
async def test_capture_service_persists_flags_and_detects_missing_and_corrupt_bytes(tmp_path: Path) -> None:
    database = tmp_path / "capture.sqlite3"
    cas_root = tmp_path / "cas"
    data = b"capture and replay" * 32
    identity = _identity(data)
    state = SQLiteStateStore(database)
    await state.connect()
    await _persist_identity(state, identity)
    provider = LocalContentStore(cas_root)
    service = ContentCaptureService(state, provider)
    policy = ContentRetentionPolicy(mode=RetentionMode.PREFERRED)

    result = await service.capture_verified(
        identity,
        io.BytesIO(data),
        retention_policy=policy,
        source_occurrence_id="occurrence-capture",
        capture_attempt_id="attempt-capture",
        job_id="job-capture",
        job_quota_bytes=10_000,
        global_quota_bytes=20_000,
    )
    assert result.successful is True
    assert result.blob is not None
    persisted_identity = await state.content.get_identity(identity.content_id)
    assert persisted_identity is not None
    assert persisted_identity.blob_retained is True
    assert persisted_identity.replayable is True
    assert result.replayability.replayable_from_managed_bytes is True

    await state.close()
    reopened = SQLiteStateStore(database)
    await reopened.connect()
    refreshed = await ContentCaptureService(reopened, LocalContentStore(cas_root)).refresh_replayability(
        identity.content_id,
        retention_mode=RetentionMode.PREFERRED,
    )
    assert refreshed.replayable_from_managed_bytes is True
    assert refreshed.reason == "managed_bytes_verified"

    target = LocalContentStore(cas_root).paths.blob_path(identity.content_id)
    target.unlink()
    missing = await ContentCaptureService(reopened, LocalContentStore(cas_root)).refresh_replayability(
        identity.content_id,
        retention_mode=RetentionMode.PREFERRED,
    )
    assert missing.replayable_from_managed_bytes is False
    assert missing.blob_retained is False
    assert missing.reason == "managed_bytes_missing"
    missing_identity = await reopened.content.get_identity(identity.content_id)
    assert missing_identity is not None
    assert missing_identity.blob_retained is False
    assert missing_identity.replayable is False

    # Recreate the capture, then tamper with the content-addressed object.
    recreated = await ContentCaptureService(reopened, LocalContentStore(cas_root)).capture_verified(
        identity,
        io.BytesIO(data),
        retention_policy=policy,
        source_occurrence_id="occurrence-capture-2",
        capture_attempt_id="attempt-capture-2",
    )
    assert recreated.successful is True
    target.write_bytes(b"tampered bytes")
    corrupt = await ContentCaptureService(reopened, LocalContentStore(cas_root)).refresh_replayability(
        identity.content_id,
        retention_mode=RetentionMode.PREFERRED,
    )
    assert corrupt.replayable_from_managed_bytes is False
    assert corrupt.reason == "managed_bytes_corrupt"
    stored = await reopened.blobs.get(identity.content_id, provider="local")
    assert stored is not None
    assert stored.status == BlobStatus.CORRUPT.value
    assert stored.integrity == BlobIntegrity.CORRUPT.value
    await reopened.close()


@pytest.mark.asyncio
async def test_provider_commit_survives_database_rollback_as_reconciliation_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = SQLiteStateStore(tmp_path / "split-brain.sqlite3")
    await state.connect()
    data = b"provider first, database second" * 16
    identity = _identity(data)
    await _persist_identity(state, identity)
    provider = LocalContentStore(tmp_path / "cas")
    service = ContentCaptureService(state, provider)

    async def fail_upsert(*_args, **_kwargs):
        raise RuntimeError("injected database failure")

    monkeypatch.setattr(state.blobs, "upsert", fail_upsert)
    result = await service.capture_verified(
        identity,
        io.BytesIO(data),
        retention_policy=ContentRetentionPolicy(mode=RetentionMode.PREFERRED),
        source_occurrence_id="occurrence-split-brain",
        capture_attempt_id="attempt-split-brain",
    )
    assert result.successful is False
    assert result.error is not None and "injected database failure" in result.error
    assert result.replayability.reason == "capture_failed"
    assert (await provider.verify(identity.content_id)).availability == BlobObservationKind.VERIFIED.value
    assert await state.blobs.get(identity.content_id, provider="local") is None
    persisted_identity = await state.content.get_identity(identity.content_id)
    assert persisted_identity is not None
    assert persisted_identity.blob_retained is False
    assert persisted_identity.replayable is False
    await state.close()


@pytest.mark.asyncio
async def test_quota_reservations_cover_provider_job_global_and_expire(tmp_path: Path) -> None:
    state = SQLiteStateStore(tmp_path / "quota.sqlite3")
    await state.connect()
    content_id = "sha256:" + "a" * 64
    limits = (
        QuotaLimit(QuotaScope.PROVIDER, "local", 20),
        QuotaLimit(QuotaScope.JOB, "job-1", 20),
        QuotaLimit(QuotaScope.GLOBAL, "atlas", 20),
    )
    async with state.transaction() as transaction:
        reserved = await state.blobs.reserve(
            content_id,
            "local",
            12,
            limits=limits,
            ttl_seconds=60,
            transaction=transaction,
        )
    assert reserved.allowed is True
    assert reserved.reservation_id is not None
    assert {scope for scope, _scope_id, _available in reserved.available_by_scope} == {"provider", "job", "global"}

    async with state.transaction() as transaction:
        denied = await state.blobs.reserve(
            "sha256:" + "b" * 64,
            "local",
            9,
            limits=limits,
            transaction=transaction,
        )
    assert denied.allowed is False
    assert denied.reason == "quota_exceeded"

    async with state.transaction() as transaction:
        await state.blobs.finalize_reservation(
            reserved.reservation_id,
            committed=False,
            transaction=transaction,
        )
        expiring = await state.blobs.reserve(
            "sha256:" + "c" * 64,
            "local",
            15,
            limits=(QuotaLimit(QuotaScope.PROVIDER, "local", 20),),
            ttl_seconds=1,
            transaction=transaction,
        )
    assert expiring.allowed is True
    assert expiring.expires_at is not None
    async with state.transaction() as transaction:
        reconciled = await state.blobs.reconcile_reservations(
            now=expiring.expires_at + timedelta(seconds=1),
            transaction=transaction,
        )
    assert reconciled == 1
    async with state.transaction() as transaction:
        reusable = await state.blobs.reserve(
            "sha256:" + "d" * 64,
            "local",
            20,
            limits=(QuotaLimit(QuotaScope.PROVIDER, "local", 20),),
            transaction=transaction,
        )
    assert reusable.allowed is True
    await state.close()


@pytest.mark.asyncio
async def test_quota_reservation_race_is_serialized(tmp_path: Path) -> None:
    database = tmp_path / "quota-race.sqlite3"
    first = SQLiteStateStore(database)
    second = SQLiteStateStore(database)
    await first.connect()
    await second.connect()
    limits = (QuotaLimit(QuotaScope.PROVIDER, "local", 10),)

    async def attempt(state: SQLiteStateStore, suffix: str):
        async with state.transaction() as transaction:
            return await state.blobs.reserve(
                "sha256:" + suffix * 64,
                "local",
                7,
                limits=limits,
                transaction=transaction,
            )

    decisions = await asyncio.gather(attempt(first, "e"), attempt(second, "f"))
    assert sorted(decision.allowed for decision in decisions) == [False, True]
    await first.close()
    await second.close()


@pytest.mark.asyncio
async def test_identity_only_capture_is_distinct_from_managed_capture(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    data = b"identity-only versus captured" * 8
    (source / "input.bin").write_bytes(data)
    state = SQLiteStateStore(":memory:")
    await state.connect()
    try:
        source_root = SourceRoot(
            source_root_id="root-retention-status",
            provider_type=SourceProvider.LOCAL_FILESYSTEM,
            normalized_locator=str(source),
            allowed_root_policy=SourceAccessPolicy(max_entries=16),
        )
        built = await build_intake_generation(state, source_root, generation_id="generation-retention-status")
        accepted = await accept_generation(state, built.generation.generation_id)
        occurrence = next(
            item for item in await state.intake.list_occurrences(accepted.generation_id) if item.relative_path == "input.bin"
        )
        identity_only = await ContentIdentityService(state).hash_occurrence(
            source_root,
            occurrence,
            attempt_id="attempt-identity-only",
            config_digest="retention-status-v1",
        )
        assert identity_only.identity is not None
        assert identity_only.blob is None
        assert identity_only.capture_result is None

        captured = await ContentIdentityService(
            state,
            content_store=LocalContentStore(tmp_path / "captured-cas"),
            retention_policy=ContentRetentionPolicy(mode=RetentionMode.PREFERRED),
        ).hash_occurrence(
            source_root,
            occurrence,
            attempt_id="attempt-captured",
            config_digest="retention-status-v1",
        )
        assert captured.identity is not None
        assert captured.blob is not None
        assert captured.capture_result is not None
        assert captured.capture_result.replayability.replayable_from_managed_bytes is True
    finally:
        await state.close()
