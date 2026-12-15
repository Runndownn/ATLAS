"""Race-aware accepted-occurrence hashing tests."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

import atlas.artifacts.identity as identity_module
from atlas.artifacts import (
    ContentCaptureStatus,
    ContentMutationResult,
    SourceAccessPolicy,
    SourceProvider,
    SourceRoot,
)
from atlas.artifacts.identity import ContentIdentityService, StreamingHashPolicy
from atlas.intake import accept_generation, build_intake_generation
from atlas.persistence.sqlite import SQLiteStateStore


def _root(path: Path) -> SourceRoot:
    return SourceRoot(
        source_root_id="root-identity-service",
        provider_type=SourceProvider.LOCAL_FILESYSTEM,
        normalized_locator=str(path),
        allowed_root_policy=SourceAccessPolicy(max_entries=32),
    )


async def _accepted_file(store: SQLiteStateStore, path: Path):
    built = await build_intake_generation(store, _root(path), generation_id="generation-identity-service")
    accepted = await accept_generation(store, built.generation.generation_id)
    occurrence = next(
        item for item in await store.intake.list_occurrences(accepted.generation_id) if item.relative_path == "input.bin"
    )
    return occurrence


@pytest.mark.asyncio
async def test_stable_occurrence_hash_persists_identity_and_link(tmp_path: Path) -> None:
    payload = b"stable accepted bytes"
    (tmp_path / "input.bin").write_bytes(payload)
    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        occurrence = await _accepted_file(store, tmp_path)
        progress: list[tuple[int, int | None]] = []

        async def record_progress(bytes_read: int, total: int | None) -> None:
            progress.append((bytes_read, total))

        outcome = await ContentIdentityService(store).hash_occurrence(
            _root(tmp_path),
            occurrence,
            attempt_id="read-attempt-1",
            config_digest="fingerprint-config-v1",
            policy=StreamingHashPolicy(chunk_size=4),
            progress=record_progress,
        )
        expected = hashlib.sha256(payload).hexdigest()
        assert outcome.successful is True
        assert outcome.bytes_read == len(payload)
        assert outcome.identity is not None
        assert outcome.identity.content_id == f"sha256:{expected}"
        assert outcome.link.capture_status == ContentCaptureStatus.VERIFIED.value
        assert progress[-1] == (len(payload), len(payload))
        assert await store.content.get_identity(outcome.identity.content_id) == outcome.identity
        assert await store.content.get_occurrence_link(occurrence.occurrence_id, "read-attempt-1") == outcome.link
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_replaced_or_mutated_occurrence_cannot_claim_new_identity(tmp_path: Path) -> None:
    target = tmp_path / "input.bin"
    target.write_bytes(b"before")
    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        occurrence = await _accepted_file(store, tmp_path)
        replacement = tmp_path / "replacement.bin"
        replacement.write_bytes(b"after!")
        target.unlink()
        replacement.replace(target)
        outcome = await ContentIdentityService(store).hash_occurrence(
            _root(tmp_path),
            occurrence,
            attempt_id="read-attempt-replaced",
            config_digest="fingerprint-config-v1",
        )
        assert outcome.successful is False
        assert outcome.identity is None
        assert outcome.link.capture_status == ContentCaptureStatus.CONFLICT.value
        assert outcome.link.content_id is None
        assert await store.content.get_identity_by_digest("sha256", hashlib.sha256(b"after!").hexdigest()) is None
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_replacement_during_open_handle_read_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "input.bin"
    target.write_bytes(b"before")
    replacement = tmp_path / "replacement.bin"
    replacement.write_bytes(b"after!")
    store = SQLiteStateStore(":memory:")
    await store.connect()
    real_fdopen = identity_module.os.fdopen

    class ReplacingReader:
        def __init__(self, wrapped):
            self._wrapped = wrapped
            self._replaced = False

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return self._wrapped.__exit__(exc_type, exc_value, traceback)

        def fileno(self):
            return self._wrapped.fileno()

        def read(self, size: int = -1):
            data = self._wrapped.read(size)
            if data and not self._replaced:
                replacement.replace(target)
                self._replaced = True
            return data

    def fdopen_with_replacement(fd, mode, closefd=True):
        return ReplacingReader(real_fdopen(fd, mode, closefd=closefd))

    monkeypatch.setattr(identity_module.os, "fdopen", fdopen_with_replacement)
    try:
        occurrence = await _accepted_file(store, tmp_path)
        outcome = await ContentIdentityService(store).hash_occurrence(
            _root(tmp_path),
            occurrence,
            attempt_id="read-attempt-inflight-replacement",
            config_digest="fingerprint-config-v1",
            policy=StreamingHashPolicy(chunk_size=2),
        )
        assert outcome.successful is False
        assert outcome.identity is None
        assert outcome.link.capture_status == ContentCaptureStatus.CONFLICT.value
        assert outcome.link.mutation_result == ContentMutationResult.CHANGED.value
        assert outcome.link.error_reason == "source_changed:source_path_changed_during_read"
        assert await store.content.get_identity_by_digest("sha256", hashlib.sha256(b"before").hexdigest()) is None
        assert await store.content.get_identity_by_digest("sha256", hashlib.sha256(b"after!").hexdigest()) is None
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_unlink_during_open_handle_read_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "input.bin"
    target.write_bytes(b"before")
    store = SQLiteStateStore(":memory:")
    await store.connect()
    real_fdopen = identity_module.os.fdopen

    class UnlinkingReader:
        def __init__(self, wrapped):
            self._wrapped = wrapped
            self._unlinked = False

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return self._wrapped.__exit__(exc_type, exc_value, traceback)

        def fileno(self):
            return self._wrapped.fileno()

        def read(self, size: int = -1):
            data = self._wrapped.read(size)
            if data and not self._unlinked:
                target.unlink()
                self._unlinked = True
            return data

    def fdopen_with_unlink(fd, mode, closefd=True):
        return UnlinkingReader(real_fdopen(fd, mode, closefd=closefd))

    monkeypatch.setattr(identity_module.os, "fdopen", fdopen_with_unlink)
    try:
        occurrence = await _accepted_file(store, tmp_path)
        outcome = await ContentIdentityService(store).hash_occurrence(
            _root(tmp_path),
            occurrence,
            attempt_id="read-attempt-inflight-unlink",
            config_digest="fingerprint-config-v1",
            policy=StreamingHashPolicy(chunk_size=2),
        )
        assert outcome.successful is False
        assert outcome.identity is None
        assert outcome.link.capture_status == ContentCaptureStatus.FAILED.value
        assert outcome.link.mutation_result == ContentMutationResult.MISSING.value
        assert outcome.link.error_reason == "source_missing:source_disappeared_after_read"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_short_reads_are_drained_without_truncating_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = b"short reads must still hash every byte"
    target = tmp_path / "input.bin"
    target.write_bytes(payload)
    store = SQLiteStateStore(":memory:")
    await store.connect()
    real_fdopen = identity_module.os.fdopen

    class ShortReader:
        def __init__(self, wrapped):
            self._wrapped = wrapped

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return self._wrapped.__exit__(exc_type, exc_value, traceback)

        def fileno(self):
            return self._wrapped.fileno()

        def read(self, size: int = -1):
            return self._wrapped.read(min(size, 3) if size >= 0 else 3)

    def fdopen_short_reads(fd, mode, closefd=True):
        return ShortReader(real_fdopen(fd, mode, closefd=closefd))

    monkeypatch.setattr(identity_module.os, "fdopen", fdopen_short_reads)
    try:
        occurrence = await _accepted_file(store, tmp_path)
        outcome = await ContentIdentityService(store).hash_occurrence(
            _root(tmp_path),
            occurrence,
            attempt_id="read-attempt-short-read",
            config_digest="fingerprint-config-v1",
            policy=StreamingHashPolicy(chunk_size=8),
        )
        assert outcome.successful is True
        assert outcome.bytes_read == len(payload)
        assert outcome.identity is not None
        assert outcome.identity.digest == hashlib.sha256(payload).hexdigest()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_io_fault_after_partial_read_never_persists_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "input.bin"
    target.write_bytes(b"partial read then fault")
    store = SQLiteStateStore(":memory:")
    await store.connect()
    real_fdopen = identity_module.os.fdopen

    class FaultingReader:
        def __init__(self, wrapped):
            self._wrapped = wrapped
            self._reads = 0

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return self._wrapped.__exit__(exc_type, exc_value, traceback)

        def fileno(self):
            return self._wrapped.fileno()

        def read(self, size: int = -1):
            if self._reads:
                raise OSError("injected read fault")
            self._reads += 1
            return self._wrapped.read(size)

    def fdopen_with_fault(fd, mode, closefd=True):
        return FaultingReader(real_fdopen(fd, mode, closefd=closefd))

    monkeypatch.setattr(identity_module.os, "fdopen", fdopen_with_fault)
    try:
        occurrence = await _accepted_file(store, tmp_path)
        outcome = await ContentIdentityService(store).hash_occurrence(
            _root(tmp_path),
            occurrence,
            attempt_id="read-attempt-io-fault",
            config_digest="fingerprint-config-v1",
            policy=StreamingHashPolicy(chunk_size=4),
        )
        assert outcome.successful is False
        assert outcome.identity is None
        assert outcome.bytes_read > 0
        assert outcome.link.capture_status == ContentCaptureStatus.FAILED.value
        assert outcome.link.error_reason == "source_unreadable:oserror"
        assert await store.content.list_occurrence_links(occurrence.occurrence_id) == [outcome.link]
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_sparse_large_input_is_hashed_in_bounded_chunks(tmp_path: Path) -> None:
    target = tmp_path / "input.bin"
    with target.open("wb") as handle:
        handle.seek(4 * 1024 * 1024)
        handle.write(b"end")
    expected = hashlib.sha256(target.read_bytes()).hexdigest()
    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        occurrence = await _accepted_file(store, tmp_path)
        outcome = await ContentIdentityService(store).hash_occurrence(
            _root(tmp_path),
            occurrence,
            attempt_id="read-attempt-sparse",
            config_digest="fingerprint-config-v1",
            policy=StreamingHashPolicy(chunk_size=4096),
        )
        assert outcome.successful is True
        assert outcome.bytes_read == 4 * 1024 * 1024 + 3
        assert outcome.identity is not None
        assert outcome.identity.digest == expected
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_missing_no_follow_capability_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "input.bin").write_bytes(b"capability fallback")
    store = SQLiteStateStore(":memory:")
    await store.connect()
    monkeypatch.delattr(identity_module.os, "O_NOFOLLOW", raising=False)
    try:
        occurrence = await _accepted_file(store, tmp_path)
        outcome = await ContentIdentityService(store).hash_occurrence(
            _root(tmp_path),
            occurrence,
            attempt_id="read-attempt-capability",
            config_digest="fingerprint-config-v1",
        )
        assert outcome.successful is False
        assert outcome.identity is None
        assert outcome.link.capture_status == ContentCaptureStatus.FAILED.value
        assert outcome.link.error_reason == "read_indeterminate:platform_lacks_no_follow_open"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_partial_or_budget_limited_read_is_not_successful(tmp_path: Path) -> None:
    (tmp_path / "input.bin").write_bytes(b"0123456789")
    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        occurrence = await _accepted_file(store, tmp_path)
        outcome = await ContentIdentityService(store).hash_occurrence(
            _root(tmp_path),
            occurrence,
            attempt_id="read-attempt-budget",
            config_digest="fingerprint-config-v1",
            policy=StreamingHashPolicy(chunk_size=2, max_bytes=5),
        )
        assert outcome.successful is False
        assert outcome.identity is None
        assert outcome.bytes_read == 0
        assert outcome.link.capture_status == ContentCaptureStatus.FAILED.value
        assert await store.content.list_occurrence_links(occurrence.occurrence_id) == [outcome.link]
    finally:
        await store.close()
