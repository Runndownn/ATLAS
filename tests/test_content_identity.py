"""Content identity and occurrence-read provenance contracts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from dataclasses import replace
from pathlib import Path

import pytest
import subprocess
import sys

from atlas.artifacts import (
    ContentCaptureStatus,
    ContentIntegrityError,
    ContentIdentity,
    ContentMutationResult,
    OccurrenceContentLink,
    SourceAccessPolicy,
    SourceProvider,
    SourceRoot,
    canonical_content_id,
)
from atlas.intake import accept_generation, build_intake_generation
from atlas.persistence.sqlite import SQLiteStateStore


STAMP = datetime(2026, 11, 10, tzinfo=UTC)
DIGEST = "a" * 64
CONTENT_ID = f"sha256:{DIGEST}"


def _identity(*, size_bytes: int = 5, first_verified_at: datetime = STAMP) -> ContentIdentity:
    return ContentIdentity(
        content_id=CONTENT_ID,
        algorithm="sha256",
        digest=DIGEST,
        size_bytes=size_bytes,
        first_verified_at=first_verified_at,
        last_verified_at=first_verified_at,
    )


def _link(occurrence_id: str, attempt_id: str, *, content_id: str | None = CONTENT_ID) -> OccurrenceContentLink:
    return OccurrenceContentLink(
        link_id=f"link-{occurrence_id}-{attempt_id}",
        occurrence_id=occurrence_id,
        attempt_id=attempt_id,
        content_id=content_id,
        error_reason=None if content_id else "missing_during_read",
        read_started_at=STAMP,
        read_completed_at=STAMP + timedelta(seconds=1) if content_id else None,
        start_size_bytes=5,
        end_size_bytes=5,
        start_modified_time_ns=10,
        end_modified_time_ns=10,
        start_device_id=1,
        start_inode=2,
        end_device_id=1,
        end_inode=2,
        mutation_result=ContentMutationResult.UNCHANGED if content_id else ContentMutationResult.MISSING,
        capture_status=ContentCaptureStatus.VERIFIED if content_id else ContentCaptureStatus.FAILED,
        algorithm_version="sha256-stream-v1",
        config_digest="config-digest-1",
        created_at=STAMP,
    )


def test_content_contracts_reject_ambiguous_identity_and_false_replayability() -> None:
    with pytest.raises(ValueError, match="sha256:<64 lowercase hex"):
        canonical_content_id(f"sha256:{'A' * 64}")
    with pytest.raises(ValueError, match="replayable"):
        ContentIdentity(
            content_id=CONTENT_ID,
            algorithm="sha256",
            digest=DIGEST,
            size_bytes=5,
            first_verified_at=STAMP,
            last_verified_at=STAMP,
            replayable=True,
        )
    with pytest.raises(ValueError, match="stable content"):
        replace(
            _link("occurrence-1", "attempt-1", content_id=None),
            capture_status=ContentCaptureStatus.VERIFIED,
        )


@pytest.mark.asyncio
async def test_identity_converges_across_reopen_and_links_many_occurrences(tmp_path: Path) -> None:
    (tmp_path / "one.txt").write_text("bytes", encoding="utf-8")
    (tmp_path / "two.txt").write_text("bytes", encoding="utf-8")
    db_path = tmp_path / "state.sqlite3"
    root = SourceRoot(
        source_root_id="root-content-1",
        provider_type=SourceProvider.LOCAL_FILESYSTEM,
        normalized_locator=str(tmp_path),
        allowed_root_policy=SourceAccessPolicy(max_entries=16),
    )

    store = SQLiteStateStore(db_path)
    await store.connect()
    built = await build_intake_generation(store, root, generation_id="generation-content-1")
    accepted = await accept_generation(store, built.generation.generation_id)
    occurrences = [item for item in await store.intake.list_occurrences(accepted.generation_id) if item.relative_path.endswith(".txt")]
    identity = _identity()
    async with store.transaction() as transaction:
        persisted = await store.content.create_or_get_identity(identity, transaction=transaction)
        for index, occurrence in enumerate(occurrences, start=1):
            await store.content.append_occurrence_link(
                _link(occurrence.occurrence_id, f"attempt-{index}"),
                transaction=transaction,
            )
    await store.close()

    reopened = SQLiteStateStore(db_path)
    await reopened.connect()
    try:
        assert await reopened.content.get_identity(CONTENT_ID) == persisted
        assert await reopened.content.get_identity_by_digest("sha256", DIGEST) == persisted
        links = await reopened.content.list_occurrence_links(occurrences[0].occurrence_id)
        assert len(links) == 1
        assert links[0].content_id == CONTENT_ID
        assert len(await reopened.content.list_occurrence_links(occurrences[1].occurrence_id)) == 1
    finally:
        await reopened.close()


def test_identity_lookup_converges_across_processes(tmp_path: Path) -> None:
    db_path = tmp_path / "cross-process.sqlite3"
    script = """
import asyncio
import sys
from datetime import UTC, datetime
from atlas.artifacts import ContentIdentity
from atlas.persistence.sqlite import SQLiteStateStore

IDENTITY = ContentIdentity(
    content_id='sha256:' + 'b' * 64,
    algorithm='sha256',
    digest='b' * 64,
    size_bytes=9,
    first_verified_at=datetime(2026, 11, 10, tzinfo=UTC),
    last_verified_at=datetime(2026, 11, 10, tzinfo=UTC),
)

async def main() -> None:
    store = SQLiteStateStore(sys.argv[1])
    await store.connect()
    if sys.argv[2] == 'write':
        async with store.transaction() as transaction:
            await store.content.create_or_get_identity(IDENTITY, transaction=transaction)
    else:
        assert (await store.content.get_identity(IDENTITY.content_id)).content_id == IDENTITY.content_id
    await store.close()

asyncio.run(main())
"""
    for operation in ("write", "read"):
        subprocess.run(
            [sys.executable, "-c", script, str(db_path), operation],
            cwd=Path(__file__).resolve().parents[1],
            check=True,
            capture_output=True,
            text=True,
        )


@pytest.mark.asyncio
async def test_conflicting_identity_and_duplicate_attempt_link_fail_closed(tmp_path: Path) -> None:
    db_path = tmp_path / "state.sqlite3"
    root_path = tmp_path / "source"
    root_path.mkdir()
    (root_path / "file.txt").write_text("bytes", encoding="utf-8")
    store = SQLiteStateStore(db_path)
    await store.connect()
    try:
        root = SourceRoot(
            source_root_id="root-content-2",
            provider_type=SourceProvider.LOCAL_FILESYSTEM,
            normalized_locator=str(root_path),
        )
        built = await build_intake_generation(store, root, generation_id="generation-content-2")
        accepted = await accept_generation(store, built.generation.generation_id)
        occurrence = (await store.intake.list_occurrences(accepted.generation_id))[0]
        async with store.transaction() as transaction:
            await store.content.create_or_get_identity(_identity(), transaction=transaction)
            await store.content.append_occurrence_link(_link(occurrence.occurrence_id, "attempt-1"), transaction=transaction)
        with pytest.raises(ContentIntegrityError, match="conflicts"):
            async with store.transaction() as transaction:
                await store.content.create_or_get_identity(_identity(size_bytes=6), transaction=transaction)
        with pytest.raises(ContentIntegrityError, match="conflicting"):
            async with store.transaction() as transaction:
                await store.content.append_occurrence_link(
                    replace(_link(occurrence.occurrence_id, "attempt-1"), link_id="different-link"),
                    transaction=transaction,
                )
    finally:
        await store.close()
