"""Bounded cross-run content lookup and reuse-candidate tests."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from atlas.artifacts import (
    ContentCaptureStatus,
    ContentIdentity,
    ContentMutationResult,
    SourceAccessPolicy,
    SourceProvider,
    SourceRoot,
    OccurrenceContentLink,
)
from atlas.artifacts.identity import ContentIdentityService, ContentReuseDecision
from atlas.intake import accept_generation, build_intake_generation
from atlas.persistence.sqlite import SQLiteStateStore


STAMP = datetime(2026, 11, 10, tzinfo=UTC)
PAYLOAD = b"shared content for durable lookup"
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()
CONTENT_ID = f"sha256:{DIGEST}"


def _identity(*, integrity_status: str = "verified") -> ContentIdentity:
    return ContentIdentity(
        content_id=CONTENT_ID,
        algorithm="sha256",
        digest=DIGEST,
        size_bytes=len(PAYLOAD),
        first_verified_at=STAMP,
        last_verified_at=STAMP,
        integrity_status=integrity_status,
    )


def _link(occurrence_id: str, index: int, *, config_digest: str = "capture-config-v1") -> OccurrenceContentLink:
    observed_at = STAMP + timedelta(microseconds=index)
    return OccurrenceContentLink(
        link_id=f"lookup-link-{index}",
        occurrence_id=occurrence_id,
        attempt_id=f"lookup-attempt-{index}",
        content_id=CONTENT_ID,
        read_started_at=observed_at,
        read_completed_at=observed_at + timedelta(seconds=1),
        start_size_bytes=len(PAYLOAD),
        end_size_bytes=len(PAYLOAD),
        start_modified_time_ns=index,
        end_modified_time_ns=index,
        start_device_id=1,
        start_inode=index + 1,
        end_device_id=1,
        end_inode=index + 1,
        mutation_result=ContentMutationResult.UNCHANGED,
        capture_status=ContentCaptureStatus.VERIFIED,
        algorithm_version="sha256-stream-v1",
        config_digest=config_digest,
        created_at=observed_at,
    )


async def _store_with_links(
    tmp_path: Path,
    count: int = 205,
    *,
    db_path: str | Path = ":memory:",
) -> tuple[SQLiteStateStore, list[str]]:
    for index in range(count):
        (tmp_path / f"file-{index:03d}.bin").write_bytes(PAYLOAD)
    store = SQLiteStateStore(db_path)
    await store.connect()
    root = SourceRoot(
        source_root_id="root-content-lookup",
        provider_type=SourceProvider.LOCAL_FILESYSTEM,
        normalized_locator=str(tmp_path),
        allowed_root_policy=SourceAccessPolicy(max_entries=count + 10),
    )
    built = await build_intake_generation(store, root, generation_id="generation-content-lookup")
    accepted = await accept_generation(store, built.generation.generation_id)
    occurrences = await store.intake.list_occurrences(accepted.generation_id)
    async with store.transaction() as transaction:
        await store.content.create_or_get_identity(_identity(), transaction=transaction)
        for index, occurrence in enumerate(occurrences):
            await store.content.append_occurrence_link(
                _link(occurrence.occurrence_id, index),
                transaction=transaction,
            )
    return store, [occurrence.occurrence_id for occurrence in occurrences]


@pytest.mark.asyncio
async def test_lookup_is_cross_run_bounded_and_exact_key_aware(tmp_path: Path) -> None:
    store, occurrence_ids = await _store_with_links(tmp_path)
    try:
        service = ContentIdentityService(store)
        first = await service.lookup_content(digest=DIGEST, limit=25)
        second = await service.lookup_content(content_id=CONTENT_ID, limit=25, offset=25)
        assert first.identity == _identity()
        assert first.total_occurrences == len(occurrence_ids) == 205
        assert len(first.occurrence_page.links) == 25
        assert first.next_offset == 25
        assert len(second.occurrence_page.links) == 25
        assert second.next_offset == 50
        assert {link.occurrence_id for link in first.occurrence_page.links}.isdisjoint(
            link.occurrence_id for link in second.occurrence_page.links
        )
        assert first.reuse_eligible is False
        assert first.reuse_reason == ContentReuseDecision.EXACT_KEY_REQUIRED
        mismatched_size = await service.lookup_content(content_id=CONTENT_ID, size_bytes=len(PAYLOAD) + 1)
        assert mismatched_size.total_occurrences == 0
        assert mismatched_size.reuse_reason == ContentReuseDecision.SIZE_MISMATCH

        eligible = await service.lookup_content(
            content_id=CONTENT_ID,
            limit=10,
            algorithm_version="sha256-stream-v1",
            config_digest="capture-config-v1",
        )
        assert eligible.reuse_eligible is True
        assert eligible.reuse_reason == ContentReuseDecision.ELIGIBLE
        assert eligible.compatible_occurrence_count == len(occurrence_ids)
        assert len(eligible.compatible_link_ids) == 10

        incompatible = await service.lookup_content(
            content_id=CONTENT_ID,
            algorithm_version="sha256-stream-v2",
            config_digest="capture-config-v1",
        )
        assert incompatible.reuse_eligible is False
        assert incompatible.reuse_reason == ContentReuseDecision.NO_COMPATIBLE_CAPTURE

        no_replay = await service.lookup_content(
            content_id=CONTENT_ID,
            algorithm_version="sha256-stream-v1",
            config_digest="capture-config-v1",
            require_replayable=True,
        )
        assert no_replay.reuse_eligible is False
        assert no_replay.reuse_reason == ContentReuseDecision.REPLAY_NOT_AVAILABLE
    finally:
        await store.close()
@pytest.mark.asyncio
async def test_lookup_rejects_unverified_identity_and_uses_content_index(tmp_path: Path) -> None:
    store, occurrence_ids = await _store_with_links(tmp_path, count=2)
    try:
        connection = store._read_connection()
        plan = connection.execute(
            """
            EXPLAIN QUERY PLAN
            SELECT * FROM atlas_occurrence_content_links
            WHERE content_id = ? AND capture_status = 'verified'
            ORDER BY created_at, link_id LIMIT ? OFFSET ?
            """,
            (CONTENT_ID, 1, 0),
        ).fetchall()
        assert any("idx_atlas_occurrence_content_links_content" in str(row[3]) for row in plan)

        connection.execute(
            "UPDATE atlas_content_identities SET integrity_status = 'invalidated' WHERE content_id = ?",
            (CONTENT_ID,),
        )
        connection.commit()
        result = await ContentIdentityService(store).lookup_content(
            content_id=CONTENT_ID,
            algorithm_version="sha256-stream-v1",
            config_digest="capture-config-v1",
        )
        assert result.total_occurrences == len(occurrence_ids)
        assert result.reuse_eligible is False
        assert result.reuse_reason == ContentReuseDecision.INTEGRITY_NOT_VERIFIED
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_lookup_survives_store_restart_without_recomputing_identity(tmp_path: Path) -> None:
    database_path = tmp_path.parent / f"{tmp_path.name}-lookup.sqlite3"
    store, occurrence_ids = await _store_with_links(tmp_path, count=2, db_path=database_path)
    await store.close()
    reopened = SQLiteStateStore(database_path)
    await reopened.connect()
    try:
        result = await ContentIdentityService(reopened).lookup_content(
            digest=DIGEST,
            limit=10,
            algorithm_version="sha256-stream-v1",
            config_digest="capture-config-v1",
        )
        assert result.identity is not None
        assert result.total_occurrences == len(occurrence_ids)
        assert result.reuse_eligible is True
    finally:
        await reopened.close()


@pytest.mark.asyncio
async def test_lookup_requires_one_canonical_identity_and_bounded_page(tmp_path: Path) -> None:
    store, _ = await _store_with_links(tmp_path, count=1)
    try:
        service = ContentIdentityService(store)
        with pytest.raises(ValueError, match="exactly one"):
            await service.lookup_content(content_id=CONTENT_ID, digest=DIGEST)
        with pytest.raises(ValueError, match="between 1 and 1000"):
            await service.lookup_content(content_id=CONTENT_ID, limit=1001)
        with pytest.raises(ValueError, match="supplied together"):
            await service.lookup_content(content_id=CONTENT_ID, algorithm_version="sha256-stream-v1")
    finally:
        await store.close()
