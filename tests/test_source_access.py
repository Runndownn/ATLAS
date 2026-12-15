"""Descriptor-relative source-access service tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from atlas.artifacts import SourceAccessPolicy, SourceProvider, SourceRoot
from atlas.intake import accept_generation, build_intake_generation
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.safety.source_access import (
    SourceAccessCapabilities,
    SourceAccessError,
    SourceAccessMode,
    SourceAccessService,
    SourceAccessStatusCode,
)


def _capabilities(**overrides: bool) -> SourceAccessCapabilities:
    values = {
        "platform": "test",
        "handle_relative_open": True,
        "no_follow_open": True,
        "directory_descriptors": True,
        "stable_file_ids": True,
        "mount_ids": True,
        "no_replace_commit": False,
        "symlink_lstat": True,
        "special_file_classification": True,
        "case_sensitive": True,
    }
    values.update(overrides)
    return SourceAccessCapabilities(**values)


async def _accepted_file(store: SQLiteStateStore, path: Path):
    source_root = SourceRoot(
        source_root_id="source-access-root",
        provider_type=SourceProvider.LOCAL_FILESYSTEM,
        normalized_locator=str(path),
        allowed_root_policy=SourceAccessPolicy(max_entries=32),
    )
    built = await build_intake_generation(store, source_root, generation_id="source-access-generation")
    accepted = await accept_generation(store, built.generation.generation_id)
    occurrence = next(
        item for item in await store.intake.list_occurrences(accepted.generation_id) if item.relative_path == "input.bin"
    )
    return source_root, occurrence


@pytest.mark.asyncio
async def test_descriptor_relative_handle_verifies_and_closes_all_owned_descriptors(tmp_path: Path) -> None:
    (tmp_path / "input.bin").write_bytes(b"descriptor-relative bytes")
    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        source_root, occurrence = await _accepted_file(store, tmp_path)
        handle = SourceAccessService().open_occurrence(source_root, occurrence)
        assert handle.decision.mode is SourceAccessMode.STRONG
        assert handle.read() == b"descriptor-relative bytes"
        handle.verify_after_read()
        handle.close()
        handle.close()
        assert handle.closed is True
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_replacement_after_open_is_detected_without_rebinding_to_new_bytes(tmp_path: Path) -> None:
    target = tmp_path / "input.bin"
    target.write_bytes(b"original")
    replacement = tmp_path / "replacement.bin"
    replacement.write_bytes(b"replacement")
    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        source_root, occurrence = await _accepted_file(store, tmp_path)
        handle = SourceAccessService().open_occurrence(source_root, occurrence)
        try:
            target.unlink()
            replacement.replace(target)
            assert handle.read() == b"original"
            with pytest.raises(SourceAccessError) as failure:
                handle.verify_after_read()
            assert failure.value.code is SourceAccessStatusCode.SOURCE_CHANGED
            assert failure.value.reason == "source_path_changed_during_read"
        finally:
            handle.close()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_symlink_swap_is_rejected_before_outside_bytes_are_opened(tmp_path: Path) -> None:
    if not hasattr(Path, "symlink_to"):
        pytest.skip("platform does not expose symbolic links")
    target = tmp_path / "input.bin"
    target.write_bytes(b"inside")
    outside = tmp_path.parent / "source-access-outside.bin"
    outside.write_bytes(b"outside")
    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        source_root, occurrence = await _accepted_file(store, tmp_path)
        target.unlink()
        target.symlink_to(outside)
        with pytest.raises(SourceAccessError) as failure:
            SourceAccessService().open_occurrence(source_root, occurrence)
        assert failure.value.code is SourceAccessStatusCode.SYMLINK_NOT_ALLOWED
    finally:
        outside.unlink(missing_ok=True)
        await store.close()


def test_service_rejects_unsupported_strong_capabilities_before_backend_use() -> None:
    service = SourceAccessService(capabilities=_capabilities(no_follow_open=False))
    assert service.capabilities.no_follow_open is False
    decision = service.assess_source_root(type("Root", (), {"allowed_root_policy": SourceAccessPolicy()})())
    assert decision.allowed is False
    assert decision.status_code is SourceAccessStatusCode.CAPABILITY_UNSUPPORTED
