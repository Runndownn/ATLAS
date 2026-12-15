"""Pytest fixtures for the versioned ATLAS characterization manifest."""

from __future__ import annotations

from pathlib import Path

import pytest

from .manifest import (
    cleanup_owned_root,
    load_and_validate_manifest,
    materialize_fixture,
)


@pytest.fixture(scope="session")
def characterization_manifest() -> dict:
    """Return the validated, immutable-in-practice baseline manifest."""

    return load_and_validate_manifest()


@pytest.fixture
def characterization_root(tmp_path: Path) -> Path:
    """Create one disposable root for a test and remove only that root."""

    root = tmp_path / "atlas-characterization"
    root.mkdir()
    (root / ".atlas-characterization-root").write_text("owned by this pytest fixture\n", encoding="utf-8")
    try:
        yield root
    finally:
        cleanup_owned_root(root)


@pytest.fixture
def materialize_characterization_fixture(characterization_root):
    """Materialize a selected fixture using bounded relative paths only."""

    def materialize(fixture: dict) -> Path:
        child = characterization_root / "case"
        return materialize_fixture(fixture, child)

    return materialize
