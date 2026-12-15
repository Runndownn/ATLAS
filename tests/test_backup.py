"""Verified backup, restore, migration recovery, and failure-path tests."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from pathlib import Path

import pytest

from atlas.core.job_store import JobRecord, PhaseRecord
from atlas.persistence.backup import (
    backup_database,
    inspect_database,
    migrate_database,
    restore_database,
    scan_recovery_artifacts,
    verify_backup,
)
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.persistence.migrations import SCHEMA_VERSION
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.persistence.sqlite_schema import SQLITE_BASELINE_SCHEMA
import atlas.persistence.backup as backup_module

ROOT = Path(__file__).resolve().parents[1]


async def _create_current_database(path: Path) -> str:
    store = SQLiteStateStore(path)
    await store.connect()
    job = JobRecord.create("./source", metadata={"operator_note": "secret-value"})
    async with store.transaction() as transaction:
        await store.jobs.create(job, transaction=transaction)
        await store.phases.add(
            PhaseRecord(phase_id="phase-1", job_id=job.job_id, phase="reconnaissance"),
            transaction=transaction,
        )
        await store.events.store(
            job.job_id,
            "atlas.test",
            {"payload": "secret-value"},
            transaction=transaction,
        )
    await store.close()
    return job.job_id


def _create_legacy_database(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.executescript(SQLITE_BASELINE_SCHEMA)
    connection.execute(
        "INSERT INTO atlas_jobs (job_id, root_id, source_path, status, metadata) VALUES (?, ?, ?, ?, ?)",
        ("legacy-job", "legacy-root", "./legacy", "pending", "{}"),
    )
    connection.commit()
    connection.close()


def _insert_intake_records(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute(
        """
        INSERT INTO atlas_source_roots (
            source_root_id, provider_type, normalized_locator,
            allowed_root_policy, policy_digest, registered_at, schema_version
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "root-intake-1",
            "local_filesystem",
            "/tmp/atlas-source",
            '{"case_sensitive":true}',
            "policy-digest-1",
            "2026-11-10T00:00:00+00:00",
            "1.0",
        ),
    )
    connection.execute(
        """
        INSERT INTO atlas_intake_generations (
            generation_id, source_root_id, state, traversal_policy_digest,
            manifest_digest, created_at, completed_at, observed_entry_count,
            included_entry_count, schema_version
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "generation-intake-1",
            "root-intake-1",
            "building",
            "traversal-digest-1",
            None,
            "2026-11-10T00:00:00+00:00",
            None,
            1,
            1,
            "1.0",
        ),
    )
    connection.execute(
        """
        INSERT INTO atlas_artifact_occurrences (
            occurrence_id, generation_id, source_root_id, relative_path,
            path_key, entry_type, observation_sequence, decision, size_bytes,
            observed_at, link_status, schema_version
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "occurrence-intake-1",
            "generation-intake-1",
            "root-intake-1",
            "README.md",
            "README.md",
            "file",
            1,
            "included",
            17,
            "2026-11-10T00:00:01+00:00",
            "none",
            "1.0",
        ),
    )
    connection.execute(
        """
        UPDATE atlas_intake_generations
        SET state = 'accepted', manifest_digest = ?, completed_at = ?
        WHERE generation_id = ?
        """,
        (
            "manifest-digest-1",
            "2026-11-10T00:00:01+00:00",
            "generation-intake-1",
        ),
    )
    connection.execute(
        """
        INSERT INTO atlas_content_identities (
            content_id, algorithm, digest, size_bytes, first_verified_at,
            last_verified_at, verification_count, integrity_status,
            blob_retained, replayable, schema_version
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "sha256:" + "a" * 64,
            "sha256",
            "a" * 64,
            17,
            "2026-11-10T00:00:01+00:00",
            "2026-11-10T00:00:01+00:00",
            1,
            "verified",
            0,
            0,
            "1.0",
        ),
    )
    connection.execute(
        """
        INSERT INTO atlas_occurrence_content_links (
            link_id, occurrence_id, content_id, attempt_id,
            read_started_at, read_completed_at, start_size_bytes, end_size_bytes,
            mutation_result, capture_status, algorithm_version, config_digest,
            created_at, schema_version
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "link-intake-1",
            "occurrence-intake-1",
            "sha256:" + "a" * 64,
            "attempt-intake-1",
            "2026-11-10T00:00:01+00:00",
            "2026-11-10T00:00:02+00:00",
            17,
            17,
            "unchanged",
            "verified",
            "sha256-stream-v1",
            "config-digest-1",
            "2026-11-10T00:00:02+00:00",
            "1.0",
        ),
    )
    connection.commit()
    connection.close()


@pytest.mark.asyncio
async def test_backup_restore_and_manifest_are_independently_verified(tmp_path: Path):
    live_dir = tmp_path / "live"
    backup_dir = tmp_path / "backups"
    restore_dir = tmp_path / "restores"
    live_dir.mkdir()
    backup_dir.mkdir()
    restore_dir.mkdir()
    database = live_dir / "state.sqlite3"
    backup = backup_dir / "state.sqlite3"
    restored = restore_dir / "state.sqlite3"
    job_id = await _create_current_database(database)

    result = backup_database(database, backup, source_root=live_dir)
    manifest_text = result.manifest_path and Path(result.manifest_path).read_text(encoding="utf-8")
    assert "secret-value" not in manifest_text
    assert verify_backup(backup).row_counts == {
        "atlas_jobs": 1,
        "atlas_phases": 1,
        "atlas_events": 1,
        "atlas_phase_runs": 0,
        "atlas_attempts": 0,
        "atlas_attempt_outcomes": 0,
        "atlas_transition_events": 0,
        "atlas_source_roots": 0,
        "atlas_intake_generations": 0,
        "atlas_artifact_occurrences": 0,
        "atlas_content_identities": 0,
        "atlas_occurrence_content_links": 0,
        "atlas_durable_events": 0,
        "atlas_event_outbox": 0,
        "atlas_event_delivery_attempts": 0,
        "atlas_event_retention_actions": 0,
        "atlas_progress_current": 0,
        "atlas_control_requests": 0,
        "atlas_checkpoints": 0,
        "atlas_checkpoint_supersessions": 0,
        "atlas_checkpoint_decisions": 0,
        "atlas_workspaces": 0,
        "atlas_derivation_records": 0,
        "atlas_blob_records": 0,
        "atlas_blob_references": 0,
        "atlas_blob_leases": 0,
        "atlas_blob_quota_policies": 0,
        "atlas_blob_quota_reservations": 0,
        "atlas_blob_integrity_events": 0,
        "atlas_structural_reports": 0,
        "atlas_structural_members": 0,
        "atlas_structural_reuse_records": 0,
        "atlas_extraction_records": 0,
        "atlas_extraction_outputs": 0,
        "atlas_deterministic_result_index": 0,
        "atlas_deterministic_reuse_decisions": 0,
        "atlas_resource_budget_policies": 0,
        "atlas_resource_budget_state": 0,
        "atlas_resource_budget_reservations": 0,
        "atlas_analysis_findings": 0,
        "atlas_analysis_finding_relationships": 0,
        "atlas_evidence_records": 0,
        "atlas_evidence_citations": 0,
        "atlas_promotion_decisions": 0,
        "atlas_promotion_decision_heads": 0,
        "atlas_publication_requests": 0,
        "atlas_publication_attempts": 0,
        "atlas_publication_attempt_events": 0,
        "atlas_destination_publications": 0,
            "atlas_idempotency_records": 0,
            "atlas_retry_schedules": 0,
            "atlas_recovery_decisions": 0,
            "atlas_claims": 0,
            "atlas_claim_heartbeats": 0,
            "atlas_commands": 0,
    }

    restore = restore_database(backup, restored, source_root=backup_dir)
    assert restore.restored is not None
    assert restore.restored.row_fingerprint == restore.source.row_fingerprint
    assert inspect_database(restored).row_fingerprint == restore.source.row_fingerprint

    restored_store = SQLiteStateStore(restored)
    await restored_store.connect()
    assert (await restored_store.jobs.get(job_id)).job_id == job_id
    assert len(await restored_store.events.list(job_id)) == 1
    await restored_store.close()


@pytest.mark.asyncio
async def test_backup_fingerprints_authoritative_intake_records(tmp_path: Path):
    live_dir = tmp_path / "live"
    backup_dir = tmp_path / "backups"
    live_dir.mkdir()
    backup_dir.mkdir()
    database = live_dir / "state.sqlite3"
    backup = backup_dir / "state.sqlite3"
    await _create_current_database(database)
    _insert_intake_records(database)

    backup_database(database, backup, source_root=live_dir)
    inspection = verify_backup(backup)
    assert inspection.row_counts["atlas_source_roots"] == 1
    assert inspection.row_counts["atlas_intake_generations"] == 1
    assert inspection.row_counts["atlas_artifact_occurrences"] == 1
    assert inspection.row_counts["atlas_content_identities"] == 1
    assert inspection.row_counts["atlas_occurrence_content_links"] == 1
    with sqlite3.connect(backup) as connection:
        assert connection.execute(
            "SELECT relative_path FROM atlas_artifact_occurrences"
        ).fetchone()[0] == "README.md"


@pytest.mark.asyncio
async def test_migration_creates_verified_backup_before_upgrading_legacy_database(tmp_path: Path):
    live_dir = tmp_path / "legacy"
    backup_dir = tmp_path / "backups"
    live_dir.mkdir()
    backup_dir.mkdir()
    database = live_dir / "state.sqlite3"
    backup = backup_dir / "pre-migration.sqlite3"
    _create_legacy_database(database)

    result = await migrate_database(database, backup, source_root=live_dir)
    assert result.backup is not None
    assert result.before.migration_state == "legacy-inline"
    assert result.after is not None
    assert result.after.migration_state == "current"
    assert result.before.baseline_row_fingerprint == result.after.baseline_row_fingerprint
    assert result.before.row_fingerprint != result.after.row_fingerprint
    assert verify_backup(backup).schema_version == "legacy-inline"
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == SCHEMA_VERSION
        assert connection.execute("SELECT COUNT(*) FROM atlas_jobs").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_dry_run_and_restore_plan_do_not_mutate_files(tmp_path: Path):
    live_dir = tmp_path / "live"
    backup_dir = tmp_path / "backups"
    restore_dir = tmp_path / "restores"
    live_dir.mkdir()
    backup_dir.mkdir()
    restore_dir.mkdir()
    database = live_dir / "state.sqlite3"
    backup = backup_dir / "state.sqlite3"
    restore = restore_dir / "state.sqlite3"
    await _create_current_database(database)
    backup_database(database, backup, source_root=live_dir)

    restore_plan = restore_database(backup, restore, dry_run=True)
    assert restore_plan.dry_run is True
    assert not restore.exists()
    migration_plan = await migrate_database(database, backup_dir / "would-be.sqlite3", dry_run=True)
    assert migration_plan.dry_run is True
    assert not (backup_dir / "would-be.sqlite3").exists()


def test_corrupt_or_truncated_backup_fails_verification(tmp_path: Path):
    database = tmp_path / "state.sqlite3"
    backup = tmp_path / "backup.sqlite3"
    database.parent.mkdir(exist_ok=True)
    # Build a small current database without requiring an event loop in this
    # synchronous negative test.
    connection = sqlite3.connect(database)
    connection.executescript(SQLITE_BASELINE_SCHEMA)
    connection.commit()
    connection.close()
    # The source is intentionally legacy-inline and is still a valid backup
    # candidate; the malformed destination must be rejected on verification.
    backup_database(database, backup)
    backup.write_bytes(backup.read_bytes()[:32])
    with pytest.raises(PersistenceError) as error:
        verify_backup(backup)
    assert error.value.code in {PersistenceErrorCode.CORRUPTION, PersistenceErrorCode.VERIFICATION}


@pytest.mark.asyncio
async def test_migration_failure_preserves_original_and_verified_backup(tmp_path: Path):
    live_dir = tmp_path / "live"
    backup_dir = tmp_path / "backups"
    live_dir.mkdir()
    backup_dir.mkdir()
    database = live_dir / "state.sqlite3"
    backup = backup_dir / "state.sqlite3"
    _create_legacy_database(database)
    connection = sqlite3.connect(database)
    connection.execute("PRAGMA foreign_keys = OFF")
    connection.execute("ALTER TABLE atlas_jobs RENAME TO atlas_jobs_original")
    connection.execute(
        "CREATE TABLE atlas_jobs (job_id TEXT PRIMARY KEY, root_id TEXT NOT NULL, status TEXT NOT NULL)"
    )
    connection.execute("INSERT INTO atlas_jobs VALUES ('legacy-job', 'legacy-root', 'pending')")
    connection.commit()
    connection.close()

    with pytest.raises(PersistenceError) as error:
        await migrate_database(database, backup, source_root=live_dir)
    assert error.value.code is PersistenceErrorCode.SCHEMA_MISMATCH
    assert backup.exists()
    assert verify_backup(backup).migration_state == "legacy-inline"
    assert inspect_database(database).migration_state == "legacy-inline"
    assert not database.with_name(database.name + ".manifest.json").exists()


def test_recovery_artifact_and_no_overwrite_guards(tmp_path: Path):
    root = tmp_path / "recovery"
    root.mkdir()
    orphan = root / ".state.sqlite3.atlas-backup-orphan.tmp"
    orphan.write_bytes(b"partial")
    artifacts = scan_recovery_artifacts(root)
    assert artifacts[0]["kind"] == "orphan_temp"
    orphan.unlink()

    database = root / "state.sqlite3"
    backup = root / "backup.sqlite3"
    connection = sqlite3.connect(database)
    connection.executescript(SQLITE_BASELINE_SCHEMA)
    connection.commit()
    connection.close()
    backup_database(database, backup)
    with pytest.raises(PersistenceError) as error:
        backup_database(database, backup)
    assert error.value.code is PersistenceErrorCode.BACKUP
    assert json.loads(Path(str(backup) + ".manifest.json").read_text(encoding="utf-8"))["manifest_version"] == "atlas-backup/v1"


def test_database_cli_reports_inspect_backup_verify_and_restore(tmp_path: Path):
    source_dir = tmp_path / "source"
    backup_dir = tmp_path / "backup"
    restore_dir = tmp_path / "restore"
    source_dir.mkdir()
    backup_dir.mkdir()
    restore_dir.mkdir()
    database = source_dir / "state.sqlite3"
    backup = backup_dir / "state.sqlite3"
    restored = restore_dir / "state.sqlite3"
    _create_legacy_database(database)

    def run(*arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", "from atlas.cli import app; app()", *arguments],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )

    inspected = run("database", "inspect", str(database))
    assert inspected.returncode == 0, inspected.stderr
    assert json.loads(inspected.stdout)["migration_state"] == "legacy-inline"

    backed_up = run("database", "backup", str(database), str(backup), "--source-root", str(source_dir))
    assert backed_up.returncode == 0, backed_up.stderr
    assert json.loads(backed_up.stdout)["manifest"]["manifest_version"] == "atlas-backup/v1"

    verified = run("database", "verify", str(backup))
    assert verified.returncode == 0, verified.stderr
    assert json.loads(verified.stdout)["schema_version"] == "legacy-inline"

    planned = run("database", "restore", str(backup), str(restored), "--dry-run")
    assert planned.returncode == 0, planned.stderr
    assert json.loads(planned.stdout)["dry_run"] is True
    assert not restored.exists()

    restored_result = run("database", "restore", str(backup), str(restored))
    assert restored_result.returncode == 0, restored_result.stderr
    assert json.loads(restored_result.stdout)["restored"]["row_counts"]["atlas_jobs"] == 1


def test_backup_rejects_disk_full_before_creating_artifact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    database = tmp_path / "state.sqlite3"
    backup = tmp_path / "backup.sqlite3"
    connection = sqlite3.connect(database)
    connection.executescript(SQLITE_BASELINE_SCHEMA)
    connection.commit()
    connection.close()
    monkeypatch.setattr(backup_module.shutil, "disk_usage", lambda _path: SimpleNamespace(free=0))
    with pytest.raises(PersistenceError) as error:
        backup_database(database, backup)
    assert error.value.code is PersistenceErrorCode.STORAGE_EXHAUSTED
    assert not backup.exists()


def test_backup_publication_permission_failure_leaves_no_partial_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    database = tmp_path / "state.sqlite3"
    backup = tmp_path / "backup.sqlite3"
    connection = sqlite3.connect(database)
    connection.executescript(SQLITE_BASELINE_SCHEMA)
    connection.commit()
    connection.close()

    def deny_link(*_args: object, **_kwargs: object) -> None:
        raise PermissionError("test publication denial")

    monkeypatch.setattr(backup_module.os, "link", deny_link)
    with pytest.raises(PersistenceError) as error:
        backup_database(database, backup)
    assert error.value.code is PersistenceErrorCode.BACKUP
    assert not backup.exists()
    assert not Path(str(backup) + ".manifest.json").exists()
