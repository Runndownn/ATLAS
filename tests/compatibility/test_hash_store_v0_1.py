"""Compatibility tests for the legacy HashStore facade."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from atlas.artifacts import SourceAccessPolicy, SourceProvider, SourceRoot
from atlas.artifacts.identity import ContentIdentityResolution
from atlas.intake import accept_generation, build_intake_generation
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.storage import HashResult as PublicHashResult
from atlas.storage import HashStore as PublicHashStore
from atlas.storage.hash_store import HashStore


async def _accepted_source(store: SQLiteStateStore, source: Path):
    root = SourceRoot(
        source_root_id="root-hash-store-compat",
        provider_type=SourceProvider.LOCAL_FILESYSTEM,
        normalized_locator=str(source),
        allowed_root_policy=SourceAccessPolicy(max_entries=16),
    )
    built = await build_intake_generation(store, root, generation_id="generation-hash-store-compat")
    accepted = await accept_generation(store, built.generation.generation_id)
    occurrence = (await store.intake.list_occurrences(accepted.generation_id))[0]
    return root, occurrence


@pytest.mark.asyncio
async def test_persistent_facade_delegates_and_survives_restart(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    payload = b"persistent facade bytes"
    (source / "input.bin").write_bytes(payload)
    database_path = tmp_path.parent / f"{tmp_path.name}-hash-store.sqlite3"

    first_store = SQLiteStateStore(database_path)
    await first_store.connect()
    root, occurrence = await _accepted_source(first_store, source)
    first = HashStore(state_store=first_store)
    try:
        outcome = await first.hash_occurrence(
            root,
            occurrence,
            attempt_id="compat-attempt-1",
            config_digest="compat-config-v1",
        )
        assert outcome.successful is True
        assert outcome.identity_status == ContentIdentityResolution.NEW
        digest = hashlib.sha256(payload).hexdigest()
        assert await first.async_has_content(digest) is True
        projected = await first.async_get_content(f"sha256:{digest}")
        assert projected is not None
        assert projected.sha256 == digest
        with pytest.raises(RuntimeError, match="async_has_content"):
            first.has_content(digest)
        with pytest.raises(RuntimeError, match="unbound path"):
            first.hash_file(source / "input.bin")
    finally:
        await first_store.close()

    second_store = SQLiteStateStore(database_path)
    await second_store.connect()
    try:
        second = HashStore(state_store=second_store)
        assert await second.async_has_content(digest) is True
        projected = await second.async_get_content(digest)
        assert projected is not None
        assert projected.size_bytes == len(payload)
    finally:
        await second_store.close()


def test_unconfigured_sync_facade_is_explicitly_legacy(tmp_path: Path) -> None:
    assert PublicHashStore is HashStore
    assert PublicHashResult.__name__ == "HashResult"
    path = tmp_path / "legacy.txt"
    path.write_text("legacy", encoding="utf-8")
    store = HashStore()
    with pytest.warns(DeprecationWarning, match="non-authoritative"):
        result = store.hash_file(path)
    with pytest.warns(DeprecationWarning, match="process-local"):
        assert store.has_content(result.sha256) is True
    with pytest.warns(DeprecationWarning, match="process-local"):
        assert store.get_content(result.sha256) == result
