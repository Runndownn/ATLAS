"""Acceptance, manifest, and supersession contracts for intake generations."""

from __future__ import annotations

from pathlib import Path

import pytest

from atlas.artifacts import ArtifactEntryType, IntakeGenerationState, SourceAccessPolicy, SourceProvider, SourceRoot
from atlas.intake import (
    IntakeError,
    accept_generation,
    accepted_generation_context,
    accepted_generation_context_for_job,
    build_intake_generation,
    manifest_digest_for_generation,
    path_for_accepted_occurrence,
)
from atlas.persistence.sqlite import SQLiteStateStore


def _root(path: Path, *, source_root_id: str = "root-acceptance-1", **policy: object) -> SourceRoot:
    return SourceRoot(
        source_root_id=source_root_id,
        provider_type=SourceProvider.LOCAL_FILESYSTEM,
        normalized_locator=str(path),
        allowed_root_policy=SourceAccessPolicy(**policy),
    )


@pytest.mark.asyncio
async def test_acceptance_is_idempotent_and_manifest_is_stable(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("stable", encoding="utf-8")
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "b.txt").write_text("bytes", encoding="utf-8")
    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        first = await build_intake_generation(store, _root(tmp_path), generation_id="generation-accept-1")
        accepted = await accept_generation(
            store,
            first.generation.generation_id,
            required_entry_types=(ArtifactEntryType.FILE, ArtifactEntryType.DIRECTORY),
        )
        repeated = await accept_generation(store, accepted.generation_id)
        assert accepted.state == IntakeGenerationState.ACCEPTED.value
        assert repeated == accepted
        assert accepted.manifest_digest == await manifest_digest_for_generation(store, accepted.generation_id)

        second = await build_intake_generation(store, _root(tmp_path), generation_id="generation-accept-2")
        second_accepted = await accept_generation(store, second.generation.generation_id)
        assert second_accepted.manifest_digest == accepted.manifest_digest
        events = await store.events.list("root-acceptance-1", limit=20)
        assert [event["routing_key"] for event in events].count("atlas.intake.accepted") == 2
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_acceptance_fails_closed_for_errors_and_required_classes(tmp_path: Path) -> None:
    (tmp_path / "dangling").symlink_to(tmp_path / "missing")
    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        errored_root = _root(tmp_path, follow_symlinks=True, source_root_id="root-acceptance-errors")
        built = await build_intake_generation(store, errored_root, generation_id="generation-errors")
        failed = await accept_generation(store, built.generation.generation_id)
        assert failed.state == IntakeGenerationState.FAILED.value
        assert failed.failure_reason == "unresolved_occurrence_errors"

        clean_root_path = tmp_path / "clean"
        clean_root_path.mkdir()
        (clean_root_path / "file.txt").write_text("ok", encoding="utf-8")
        clean = await build_intake_generation(
            store,
            _root(clean_root_path, source_root_id="root-acceptance-required"),
            generation_id="generation-required",
        )
        required_failed = await accept_generation(
            store,
            clean.generation.generation_id,
            required_entry_types=(ArtifactEntryType.SYMLINK,),
        )
        assert required_failed.state == IntakeGenerationState.FAILED.value
        assert required_failed.failure_reason == "required_entry_type_missing:symlink"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_supersession_preserves_lineage_and_budget_block_cannot_be_accepted(tmp_path: Path) -> None:
    (tmp_path / "file.txt").write_text("content", encoding="utf-8")
    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        root = _root(tmp_path, max_entries=8)
        first = await build_intake_generation(store, root, generation_id="generation-lineage-1")
        accepted = await accept_generation(store, first.generation.generation_id)
        superseding = await build_intake_generation(
            store,
            root,
            generation_id="generation-lineage-2",
            supersedes_generation_id=accepted.generation_id,
        )
        superseding_accepted = await accept_generation(store, superseding.generation.generation_id)
        assert superseding_accepted.supersedes_generation_id == accepted.generation_id
        assert (await store.intake.get_generation(accepted.generation_id)).state == IntakeGenerationState.ACCEPTED.value
        with pytest.raises(IntakeError, match="superseded"):
            await accepted_generation_context(store, accepted.generation_id)

        limited_path = tmp_path / "limited"
        limited_path.mkdir()
        (limited_path / "file.txt").write_text("content", encoding="utf-8")
        (limited_path / "second.txt").write_text("content", encoding="utf-8")
        limited_root = _root(
            limited_path,
            source_root_id="root-acceptance-budget",
            max_entries=1,
        )
        blocked = await build_intake_generation(store, limited_root, generation_id="generation-blocked")
        assert blocked.generation.state == IntakeGenerationState.BLOCKED.value
        assert (await accept_generation(store, blocked.generation.generation_id)).state == IntakeGenerationState.BLOCKED.value
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_downstream_binding_rejects_foreign_job_and_mutated_occurrence(tmp_path: Path) -> None:
    target = tmp_path / "file.txt"
    target.write_text("before", encoding="utf-8")
    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        root = _root(tmp_path, source_root_id="root-acceptance-binding")
        built = await build_intake_generation(store, root, generation_id="generation-binding")
        accepted = await accept_generation(store, built.generation.generation_id)
        metadata = {
            "job_id": "job-owner",
            "generation_id": accepted.generation_id,
            "source_root_id": root.source_root_id,
        }
        with pytest.raises(IntakeError, match="different job"):
            await accepted_generation_context_for_job(store, "job-foreign", metadata)
        occurrence = (await store.intake.list_occurrences(accepted.generation_id))[0]
        replacement = tmp_path / "replacement.txt"
        target.replace(replacement)
        with pytest.raises(IntakeError, match="no longer available|changed"):
            path_for_accepted_occurrence(root, occurrence)
    finally:
        await store.close()
