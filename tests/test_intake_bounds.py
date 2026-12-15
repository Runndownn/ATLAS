"""Synthetic fan-out bound check for the intake traversal."""

from __future__ import annotations

from pathlib import Path

import pytest

from atlas.artifacts import IntakeGenerationState, SourceAccessPolicy, SourceProvider, SourceRoot
from atlas.intake import IntakeTraversalPolicy, build_intake_generation
from atlas.persistence.sqlite import SQLiteStateStore


class _SyntheticEntry:
    def __init__(self, name: str, path: str) -> None:
        self.name = name
        self.path = path


class _SyntheticScan:
    def __init__(self, path: Path, count: int, real_file: Path) -> None:
        self.path = path
        self.count = count
        self.real_file = real_file
        self.yielded = 0

    def __enter__(self) -> "_SyntheticScan":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def __iter__(self):
        for index in range(self.count):
            self.yielded += 1
            yield _SyntheticEntry(f"entry-{index:07d}.txt", str(self.real_file))


@pytest.mark.asyncio
async def test_million_entry_fanout_is_bounded_before_materialization(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_file = tmp_path / "representative.txt"
    real_file.write_text("x", encoding="utf-8")
    synthetic = _SyntheticScan(tmp_path, 1_000_000, real_file)
    monkeypatch.setattr("atlas.intake.service.os.scandir", lambda _path: synthetic)
    root = SourceRoot(
        source_root_id="root-million-synthetic",
        provider_type=SourceProvider.LOCAL_FILESYSTEM,
        normalized_locator=str(tmp_path),
        allowed_root_policy=SourceAccessPolicy(max_entries=512),
    )
    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        result = await build_intake_generation(
            store,
            root,
            policy=IntakeTraversalPolicy(max_children=64),
            generation_id="generation-million-synthetic",
        )
        occurrences = await store.intake.list_occurrences(result.generation.generation_id)
        assert synthetic.yielded == 65
        assert len(occurrences) == 65
        assert result.generation.state == IntakeGenerationState.BLOCKED.value
        assert result.generation.failure_reason == "directory_fanout_budget_exceeded"
    finally:
        await store.close()
