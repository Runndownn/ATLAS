"""Local CAS provider invariants and crash-visible failure tests."""

from __future__ import annotations

import asyncio
import hashlib
import io
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from atlas.artifacts import (
    BlobObservationKind,
    BlobPutRequest,
    BlobStatus,
    LocalContentStore,
    LocalStoreDurabilityError,
    LocalStoreIntegrityIncident,
    RetentionMode,
    SourceAccessPolicy,
    SourceProvider,
    SourceRoot,
)
from atlas.artifacts.identity import ContentIdentityService
from atlas.artifacts.store import BlobCommitError
from atlas.artifacts.store_paths import ContentStorePaths, StorePathError
from atlas.intake import accept_generation, build_intake_generation
from atlas.persistence.sqlite import SQLiteStateStore


def _request(data: bytes, *, attempt: str = "capture-1") -> BlobPutRequest:
    return BlobPutRequest(
        content_id=f"sha256:{hashlib.sha256(data).hexdigest()}",
        expected_size=len(data),
        retention_mode=RetentionMode.PREFERRED,
        capture_attempt_id=attempt,
    )


def test_store_paths_accept_only_canonical_digest_and_provider_stage_tokens(tmp_path: Path) -> None:
    paths = ContentStorePaths(tmp_path / "cas")
    content_id = "sha256:" + "a" * 64
    assert paths.blob_relative_path(content_id) == "sha256/aa/aa/" + "a" * 64
    assert paths.content_id_from_blob_path(paths.blob_path(content_id)) == content_id
    with pytest.raises(ValueError):
        paths.blob_path("../../outside")
    with pytest.raises(StorePathError):
        paths.staging_path("not-a-provider-token")


async def _put(store: LocalContentStore, data: bytes, *, attempt: str) -> object:
    stage = await store.stage_put(_request(data, attempt=attempt))
    receipt = await store.write_stage(stage, io.BytesIO(data))
    assert receipt.verified is True
    return await store.commit_stage(receipt)


@pytest.mark.asyncio
async def test_known_hash_put_open_verify_and_private_layout(tmp_path: Path) -> None:
    data = b"local immutable content\n" * 32
    store = LocalContentStore(tmp_path / "cas")

    record = await _put(store, data, attempt="attempt-known")
    assert record.size_bytes == len(data)
    assert record.provider_key == store.paths.blob_relative_path(record.content_id)

    verified = await store.verify(record.content_id)
    assert verified.availability == BlobObservationKind.VERIFIED.value
    assert verified.status == BlobStatus.COMMITTED.value
    assert verified.record == record

    observed = await store.stat(record.content_id)
    assert observed.availability == BlobObservationKind.UNKNOWN.value
    assert observed.record == record

    handle = await store.open_verified(record.content_id)
    try:
        assert handle.read() == data
    finally:
        handle.close()

    assert not tuple(store.paths.staging_root.iterdir())
    assert store.paths.root.stat().st_mode & 0o777 == 0o700


@pytest.mark.asyncio
async def test_repeated_identical_bytes_reuse_one_payload(tmp_path: Path) -> None:
    data = b"deduplicate me"
    store = LocalContentStore(tmp_path / "cas")

    first = await _put(store, data, attempt="attempt-first")
    second = await _put(store, data, attempt="attempt-second")

    assert second == first
    target = store.paths.blob_path(first.content_id)
    assert target.is_file()
    assert len(tuple(target.parent.glob(target.name))) == 1
    assert not tuple(store.paths.staging_root.iterdir())


def test_concurrent_identical_writes_publish_one_verified_object(tmp_path: Path) -> None:
    data = b"concurrent immutable bytes" * 1024
    root = tmp_path / "cas"

    def worker(index: int):
        async def run():
            return await _put(LocalContentStore(root), data, attempt=f"attempt-{index}")

        return asyncio.run(run())

    with ThreadPoolExecutor(max_workers=8) as executor:
        records = list(executor.map(worker, range(8)))

    assert len({record.record_digest for record in records}) == 1
    store = LocalContentStore(root)
    target = store.paths.blob_path(records[0].content_id)
    assert target.read_bytes() == data
    assert len(tuple(store.paths.blobs_root.rglob("*"))) == 5  # fan-out dirs, payload, and metadata


@pytest.mark.asyncio
async def test_existing_wrong_target_is_integrity_incident_and_preserved(tmp_path: Path) -> None:
    data = b"expected bytes"
    wrong = b"wrong bytes!!"
    store = LocalContentStore(tmp_path / "cas")
    request = _request(data, attempt="attempt-collision")
    target = store.paths.blob_path(request.content_id)
    target.parent.mkdir(parents=True, mode=0o700)
    target.write_bytes(wrong)
    target.chmod(0o600)

    stage = await store.stage_put(request)
    receipt = await store.write_stage(stage, io.BytesIO(data))
    with pytest.raises(LocalStoreIntegrityIncident, match="do not match"):
        await store.commit_stage(receipt)

    assert target.read_bytes() == wrong
    observation = await store.verify(request.content_id)
    assert observation.availability == BlobObservationKind.CORRUPT.value
    assert store.paths.staging_path(stage.stage_id).exists()


@pytest.mark.asyncio
async def test_wrong_stage_bytes_never_create_target_and_remain_detectable(tmp_path: Path) -> None:
    expected = b"expected content"
    wrong = b"wrong content!!"
    store = LocalContentStore(tmp_path / "cas")
    stage = await store.stage_put(_request(expected, attempt="attempt-wrong"))
    receipt = await store.write_stage(stage, io.BytesIO(wrong))
    assert receipt.verified is False

    with pytest.raises(BlobCommitError, match="not verified"):
        await store.commit_stage(receipt)
    assert not store.paths.blob_path(stage.content_id).exists()
    observations = await store.reconcile(limit=10)
    assert any(item.status == BlobStatus.STAGING.value for item in observations)


@pytest.mark.asyncio
async def test_failure_after_payload_publication_is_valid_blob_not_false_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = b"publication then metadata failure"
    store = LocalContentStore(tmp_path / "cas")
    stage = await store.stage_put(_request(data, attempt="attempt-fault"))
    receipt = await store.write_stage(stage, io.BytesIO(data))

    original = store._publish_record

    def fail_after_payload(record):
        raise RuntimeError("injected metadata fault")

    monkeypatch.setattr(store, "_publish_record", fail_after_payload)
    with pytest.raises(RuntimeError, match="injected metadata fault"):
        await store.commit_stage(receipt)
    target = store.paths.blob_path(stage.content_id)
    assert target.read_bytes() == data
    orphan = await store.verify(stage.content_id)
    assert orphan.availability == BlobObservationKind.UNKNOWN.value
    assert orphan.status == BlobStatus.ORPHANED.value

    monkeypatch.setattr(store, "_publish_record", original)
    retry = await store.commit_stage(receipt)
    assert retry.content_id == stage.content_id
    assert (await store.verify(stage.content_id)).availability == BlobObservationKind.VERIFIED.value


@pytest.mark.asyncio
async def test_missing_no_replace_capability_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("atlas.artifacts.local_store.os.supports_dir_fd", set())
    store = LocalContentStore(tmp_path / "cas", require_durability=False)
    data = b"capability gate"
    stage = await store.stage_put(_request(data, attempt="attempt-capability"))
    receipt = await store.write_stage(stage, io.BytesIO(data))
    with pytest.raises(LocalStoreDurabilityError, match="no-replace"):
        await store.commit_stage(receipt)
    assert store.paths.staging_path(stage.stage_id).exists()


@pytest.mark.asyncio
async def test_verified_identity_read_tees_to_the_local_store(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    data = b"one source read, one managed-byte capture" * 16
    (source / "input.bin").write_bytes(data)
    state = SQLiteStateStore(":memory:")
    await state.connect()
    try:
        source_root = SourceRoot(
            source_root_id="root-local-capture",
            provider_type=SourceProvider.LOCAL_FILESYSTEM,
            normalized_locator=str(source),
            allowed_root_policy=SourceAccessPolicy(max_entries=16),
        )
        built = await build_intake_generation(state, source_root, generation_id="generation-local-capture")
        accepted = await accept_generation(state, built.generation.generation_id)
        occurrence = next(
            item for item in await state.intake.list_occurrences(accepted.generation_id) if item.relative_path == "input.bin"
        )
        content_store = LocalContentStore(tmp_path / "cas")
        outcome = await ContentIdentityService(state, content_store=content_store).hash_occurrence(
            source_root,
            occurrence,
            attempt_id="capture-attempt-1",
            config_digest="capture-config-v1",
            policy=None,
        )
        assert outcome.successful is True
        assert outcome.capture_error is None
        assert outcome.blob is not None
        handle = await content_store.open_verified(outcome.identity.content_id)
        try:
            assert handle.read() == data
        finally:
            handle.close()
    finally:
        await state.close()
