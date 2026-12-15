"""Source-root, generation, occurrence, and intake schema contracts."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from atlas.artifacts import (
    ArtifactEntryType,
    ArtifactOccurrence,
    IntakeGeneration,
    IntakeGenerationState,
    SourceAccessPolicy,
    SourceProvider,
    SourceRoot,
    artifact_schema_document,
    normalize_local_locator,
    normalize_relative_path,
)
from atlas.persistence.sqlite import SQLiteStateStore

STAMP = datetime(2026, 11, 10, tzinfo=UTC)


def _source_root() -> SourceRoot:
    return SourceRoot(
        source_root_id="root-1",
        provider_type=SourceProvider.LOCAL_FILESYSTEM,
        normalized_locator="/tmp/atlas-source/../atlas-source",
        allowed_root_policy=SourceAccessPolicy(case_sensitive=False, max_entries=64, max_bytes=4096),
        registered_at=STAMP,
    )


def _generation(*, state: IntakeGenerationState = IntakeGenerationState.BUILDING, **kwargs: object) -> IntakeGeneration:
    return IntakeGeneration(
        generation_id=kwargs.pop("generation_id", "generation-1"),
        source_root_id=kwargs.pop("source_root_id", "root-1"),
        traversal_policy_digest=kwargs.pop("traversal_policy_digest", _source_root().policy_digest),
        state=state,
        created_at=STAMP,
        **kwargs,
    )


def test_schema_document_separates_occurrence_from_content_identity() -> None:
    document = artifact_schema_document()
    assert document["schema_version"] == "1.0"
    assert set(document["records"]) == {
        "source_root",
        "intake_generation",
        "artifact_occurrence",
        "content_identity",
        "occurrence_content_link",
        "blob_record",
        "derivation_record",
        "structural_report",
        "extraction_record",
    }
    assert all(
        not document["records"][name]["content_identity_fields"]
        for name in ("source_root", "intake_generation", "artifact_occurrence")
    )
    assert document["records"]["content_identity"]["canonical_algorithms"] == ["sha256"]
    assert document["relationships"]["occurrence_generation"] == "many-to-one required"


def test_source_root_normalization_policy_digest_and_provider_boundary() -> None:
    root = _source_root()
    assert root.normalized_locator == "/tmp/atlas-source"
    assert root.policy_digest == root.allowed_root_policy.digest
    assert root.to_dict()["authority"] == "intake_service"
    assert normalize_local_locator("/tmp/atlas-source/./") == "/tmp/atlas-source"
    with pytest.raises(ValueError, match="absolute"):
        normalize_local_locator("relative/source")
    with pytest.raises(ValueError, match="only the local_filesystem"):
        SourceRoot("root-unsupported", "s3", "/tmp/source", registered_at=STAMP)


def test_generation_state_contract_and_occurrence_path_identity() -> None:
    with pytest.raises(ValueError, match="manifest_digest"):
        _generation(state=IntakeGenerationState.ACCEPTED, completed_at=STAMP)
    accepted = _generation(
        state=IntakeGenerationState.ACCEPTED,
        manifest_digest="sha256:manifest-1",
        completed_at=STAMP,
        observed_entry_count=1,
        included_entry_count=1,
    )
    failed = _generation(
        generation_id="generation-failed",
        state=IntakeGenerationState.FAILED,
        completed_at=STAMP,
        failure_reason="permission_denied",
    )
    assert accepted.state == IntakeGenerationState.ACCEPTED.value
    assert failed.failure_reason == "permission_denied"
    assert accepted.to_dict()["manifest_digest"] == "sha256:manifest-1"

    normalized, key = normalize_relative_path("A\u030a/file.txt", case_sensitive=False)
    assert normalized == "Å/file.txt"
    assert key == "å/file.txt"
    occurrence = ArtifactOccurrence.from_relative_path(
        occurrence_id="occurrence-1",
        generation_id=accepted.generation_id,
        source_root_id=accepted.source_root_id,
        relative_path="A\u030a/file.txt",
        case_sensitive=False,
        entry_type=ArtifactEntryType.FILE,
        observation_sequence=1,
        size_bytes=4,
        mode_bits=0o644,
        observed_at=STAMP,
        device_id=1,
        inode=2,
    )
    assert occurrence.relative_path == normalized
    assert occurrence.path_key == key
    assert "content_digest" not in occurrence.to_dict()
    with pytest.raises(ValueError, match="must not be absolute"):
        normalize_relative_path("/escape")
    with pytest.raises(ValueError, match="remain under"):
        normalize_relative_path("../escape")


@pytest.mark.asyncio
async def test_intake_schema_enforces_composite_ownership_uniqueness_and_immutability(tmp_path: Path) -> None:
    store = SQLiteStateStore(tmp_path / "intake.sqlite3")
    await store.connect()
    connection = store._read_connection()
    root = _source_root()
    policy_json = json.dumps(root.allowed_root_policy.to_dict(), sort_keys=True, separators=(",", ":"))
    connection.execute(
        "INSERT INTO atlas_source_roots VALUES (?, ?, ?, ?, ?, ?, ?)",
        (root.source_root_id, root.provider_type, root.normalized_locator, policy_json, root.policy_digest, root.registered_at.isoformat(), root.schema_version),
    )
    generation = _generation()
    connection.execute(
        """
        INSERT INTO atlas_intake_generations
            (generation_id, source_root_id, state, traversal_policy_digest, created_at, schema_version)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (generation.generation_id, generation.source_root_id, generation.state, generation.traversal_policy_digest, generation.created_at.isoformat(), generation.schema_version),
    )
    occurrence = ArtifactOccurrence.from_relative_path(
        occurrence_id="occurrence-1",
        generation_id=generation.generation_id,
        source_root_id=root.source_root_id,
        relative_path="A\u030a/file.txt",
        case_sensitive=False,
        entry_type=ArtifactEntryType.FILE,
        observation_sequence=1,
        size_bytes=4,
        mode_bits=0o644,
        observed_at=STAMP,
        device_id=1,
        inode=2,
    )
    connection.execute(
        """
        INSERT INTO atlas_artifact_occurrences
            (occurrence_id, generation_id, source_root_id, relative_path, path_key,
             entry_type, observation_sequence, decision, size_bytes, mode_bits,
             observed_at, modified_time_ns, device_id, inode, link_status,
             special_kind, exclusion_reason, error_reason, schema_version)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (occurrence.occurrence_id, occurrence.generation_id, occurrence.source_root_id, occurrence.relative_path, occurrence.path_key,
         occurrence.entry_type, occurrence.observation_sequence, occurrence.decision, occurrence.size_bytes, occurrence.mode_bits,
         occurrence.observed_at.isoformat(), occurrence.modified_time_ns, occurrence.device_id, occurrence.inode, occurrence.link_status,
         occurrence.special_kind, occurrence.exclusion_reason, occurrence.error_reason, occurrence.schema_version),
    )
    connection.commit()

    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            "INSERT INTO atlas_artifact_occurrences (occurrence_id, generation_id, source_root_id, relative_path, path_key, entry_type, observation_sequence, decision, observed_at, link_status, schema_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("occurrence-duplicate", "generation-1", "root-1", "other.txt", "å/file.txt", "file", 2, "included", STAMP.isoformat(), "none", "1.0"),
        )
    connection.rollback()
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            "INSERT INTO atlas_artifact_occurrences (occurrence_id, generation_id, source_root_id, relative_path, path_key, entry_type, observation_sequence, decision, observed_at, link_status, schema_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("occurrence-cross-root", "generation-1", "missing-root", "other.txt", "other.txt", "file", 2, "included", STAMP.isoformat(), "none", "1.0"),
        )
    connection.rollback()
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        connection.execute("UPDATE atlas_artifact_occurrences SET relative_path = 'changed.txt' WHERE occurrence_id = 'occurrence-1'")
    connection.rollback()

    connection.execute(
        "UPDATE atlas_intake_generations SET state = 'accepted', manifest_digest = 'sha256:manifest-1', completed_at = ? WHERE generation_id = 'generation-1'",
        (STAMP.isoformat(),),
    )
    connection.commit()
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        connection.execute("UPDATE atlas_intake_generations SET state = 'failed' WHERE generation_id = 'generation-1'")
    connection.rollback()
    with pytest.raises(sqlite3.IntegrityError, match="accepted"):
        connection.execute(
            "INSERT INTO atlas_artifact_occurrences (occurrence_id, generation_id, source_root_id, relative_path, path_key, entry_type, observation_sequence, decision, observed_at, link_status, schema_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("occurrence-after-acceptance", "generation-1", "root-1", "new.txt", "new.txt", "file", 2, "included", STAMP.isoformat(), "none", "1.0"),
        )
    connection.rollback()
    await store.close()
