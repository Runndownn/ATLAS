"""Bounded deterministic intake traversal integration tests."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from atlas.artifacts import (
    IntakeGenerationState,
    LinkStatus,
    ObservationDecision,
    SourceAccessPolicy,
    SourceProvider,
    SourceRoot,
)
from atlas.intake import IntakeTraversalPolicy, build_intake_generation
from atlas.persistence.sqlite import SQLiteStateStore


def _root(path: Path, **kwargs: object) -> SourceRoot:
    return SourceRoot(
        source_root_id="root-service-1",
        provider_type=SourceProvider.LOCAL_FILESYSTEM,
        normalized_locator=str(path),
        allowed_root_policy=SourceAccessPolicy(**kwargs),
    )


@pytest.mark.asyncio
async def test_traversal_persists_deterministic_relative_occurrences(tmp_path: Path) -> None:
    (tmp_path / "dir").mkdir()
    (tmp_path / "b.txt").write_text("b", encoding="utf-8")
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    (tmp_path / "dir" / "c.txt").write_text("c", encoding="utf-8")

    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        first = await build_intake_generation(store, _root(tmp_path), generation_id="generation-1")
        second = await build_intake_generation(store, _root(tmp_path), generation_id="generation-2")
        first_occurrences = await store.intake.list_occurrences(first.generation.generation_id)
        second_occurrences = await store.intake.list_occurrences(second.generation.generation_id)

        assert first.complete is True
        assert first.generation.state == IntakeGenerationState.BUILDING.value
        assert [item.relative_path for item in first_occurrences] == [
            "a.txt",
            "b.txt",
            "dir",
            "dir/c.txt",
        ]
        assert [
            (item.relative_path, item.entry_type, item.decision, item.size_bytes)
            for item in first_occurrences
        ] == [
            (item.relative_path, item.entry_type, item.decision, item.size_bytes)
            for item in second_occurrences
        ]
        assert first.generation.observed_entry_count == 4
        assert first.generation.included_entry_count == 4
        assert first.generation.total_bytes == 3
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_traversal_records_symlink_policy_and_case_collisions(tmp_path: Path) -> None:
    (tmp_path / "target.txt").write_text("target", encoding="utf-8")
    (tmp_path / "dangling").symlink_to(tmp_path / "missing")
    (tmp_path / "link").symlink_to(tmp_path / "target.txt")

    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        result = await build_intake_generation(store, _root(tmp_path), generation_id="generation-links")
        occurrences = await store.intake.list_occurrences(result.generation.generation_id)
        by_path = {item.relative_path: item for item in occurrences}
        assert by_path["link"].link_status == LinkStatus.NOT_FOLLOWED.value
        assert by_path["dangling"].decision == ObservationDecision.INCLUDED.value

        collision_dir = tmp_path / "collision"
        collision_dir.mkdir()
        (collision_dir / "A.txt").write_text("A", encoding="utf-8")
        (collision_dir / "a.txt").write_text("a", encoding="utf-8")
        collision_root = _root(
            collision_dir,
            case_sensitive=False,
            max_entries=16,
        )
        collision_root = SourceRoot(
            source_root_id="root-service-collision",
            provider_type=collision_root.provider_type,
            normalized_locator=collision_root.normalized_locator,
            allowed_root_policy=collision_root.allowed_root_policy,
        )
        collision = await build_intake_generation(store, collision_root, generation_id="generation-collision")
        collision_occurrences = await store.intake.list_occurrences(collision.generation.generation_id)
        assert collision.complete is True
        assert collision.generation.error_count == 1
        assert any(item.error_reason == "path_key_collision" for item in collision_occurrences)
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_budget_exhaustion_is_blocked_and_durable(tmp_path: Path) -> None:
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "file.txt").write_text("data", encoding="utf-8")
    (tmp_path / "one.txt").write_text("1", encoding="utf-8")
    (tmp_path / "two.txt").write_text("2", encoding="utf-8")
    depth_root_path = tmp_path / "depth-root"
    (depth_root_path / "nested").mkdir(parents=True)
    (depth_root_path / "nested" / "file.txt").write_text("data", encoding="utf-8")

    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        entry_limited = await build_intake_generation(
            store,
            _root(tmp_path, max_entries=2),
            policy=IntakeTraversalPolicy(max_children=16),
            generation_id="generation-entry-budget",
        )
        assert entry_limited.complete is False
        assert entry_limited.generation.state == IntakeGenerationState.BLOCKED.value
        assert entry_limited.generation.failure_reason == "entry_budget_exceeded"

        depth_limited = await build_intake_generation(
            store,
            SourceRoot(
                source_root_id="root-service-depth",
                provider_type=SourceProvider.LOCAL_FILESYSTEM,
                normalized_locator=str(depth_root_path),
                allowed_root_policy=SourceAccessPolicy(max_depth=1),
            ),
            generation_id="generation-depth-budget",
        )
        assert depth_limited.generation.state == IntakeGenerationState.BLOCKED.value
        assert depth_limited.generation.failure_reason == "depth_budget_exceeded"
        assert any(
            item.error_reason == "depth_budget_exceeded"
            for item in await store.intake.list_occurrences(depth_limited.generation.generation_id)
        )
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_followed_dangling_symlink_is_explicit_error(tmp_path: Path) -> None:
    (tmp_path / "dangling").symlink_to(tmp_path / "missing")
    root = _root(tmp_path, follow_symlinks=True)
    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        result = await build_intake_generation(store, root, generation_id="generation-dangling")
        occurrence = (await store.intake.list_occurrences(result.generation.generation_id))[0]
        assert occurrence.link_status == LinkStatus.DANGLING.value
        assert occurrence.decision == ObservationDecision.ERROR.value
        assert occurrence.error_reason == "dangling_symlink"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_empty_tree_and_special_file_are_explicitly_handled(tmp_path: Path) -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        empty = await build_intake_generation(store, _root(tmp_path), generation_id="generation-empty")
        assert empty.complete is True
        assert empty.generation.observed_entry_count == 0

        if hasattr(os, "mkfifo"):
            fifo = tmp_path / "named-pipe"
            os.mkfifo(fifo)
            special = await build_intake_generation(store, _root(tmp_path), generation_id="generation-special")
            special_occurrences = await store.intake.list_occurrences(special.generation.generation_id)
            fifo_occurrence = next(item for item in special_occurrences if item.relative_path == "named-pipe")
            assert fifo_occurrence.decision == ObservationDecision.EXCLUDED.value
            assert fifo_occurrence.exclusion_reason == "special_file_not_allowed"
    finally:
        await store.close()


def test_symlink_fixture_is_supported_by_the_platform(tmp_path: Path) -> None:
    """Keep the symlink tests explicit when a reduced platform lacks symlinks."""

    if not hasattr(os, "symlink"):
        pytest.skip("platform does not expose symlink support")
