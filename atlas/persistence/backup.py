"""Verified SQLite backup, restore, and migration-recovery workflows.

This module is deliberately independent from the repository layer. It deals in
database files, schema/data fingerprints, and redacted operator metadata; it
never serializes authoritative row values into a manifest or diagnostic.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.persistence.migrations import (
    DEFAULT_MIGRATION_RUNNER,
    MIGRATIONS,
    schema_fingerprint,
)
from atlas.persistence.migrations.m0001_baseline import BASELINE_DATA_COLUMNS
from atlas.persistence.sqlite import SQLiteStateStore

MANIFEST_VERSION = "atlas-backup/v1"
BACKUP_TOOL_VERSION = "atlas-persistence/0.1.0"
DEFAULT_STALE_BACKUP_SECONDS = 30 * 24 * 60 * 60
# Keep the baseline tables separate from the full current data surface.  The
# former is used to recognize pre-numbered legacy databases and to prove that
# a forward migration preserved pre-existing rows; the latter is the complete
# authoritative row surface for ordinary backup/restore verification.
_BASELINE_DATA_TABLES = tuple(BASELINE_DATA_COLUMNS)
_DATA_TABLES = (
    *_BASELINE_DATA_TABLES,
    "atlas_phase_runs",
    "atlas_attempts",
    "atlas_attempt_outcomes",
    "atlas_transition_events",
    "atlas_source_roots",
    "atlas_intake_generations",
    "atlas_artifact_occurrences",
    "atlas_content_identities",
    "atlas_occurrence_content_links",
    "atlas_durable_events",
    "atlas_event_outbox",
    "atlas_event_delivery_attempts",
    "atlas_event_retention_actions",
    "atlas_progress_current",
    "atlas_control_requests",
    "atlas_checkpoints",
    "atlas_checkpoint_supersessions",
    "atlas_checkpoint_decisions",
    "atlas_workspaces",
    "atlas_derivation_records",
    "atlas_blob_records",
    "atlas_blob_references",
    "atlas_blob_leases",
    "atlas_blob_quota_policies",
    "atlas_blob_quota_reservations",
    "atlas_blob_integrity_events",
    "atlas_structural_reports",
    "atlas_structural_members",
    "atlas_structural_reuse_records",
    "atlas_extraction_records",
    "atlas_extraction_outputs",
    "atlas_deterministic_result_index",
    "atlas_deterministic_reuse_decisions",
    "atlas_resource_budget_policies",
    "atlas_resource_budget_state",
    "atlas_resource_budget_reservations",
    "atlas_analysis_findings",
    "atlas_analysis_finding_relationships",
    "atlas_evidence_records",
    "atlas_evidence_citations",
    "atlas_promotion_decisions",
    "atlas_promotion_decision_heads",
    "atlas_publication_requests",
    "atlas_publication_attempts",
    "atlas_publication_attempt_events",
    "atlas_destination_publications",
    "atlas_idempotency_records",
    "atlas_retry_schedules",
    "atlas_recovery_decisions",
    "atlas_claims",
    "atlas_claim_heartbeats",
    "atlas_commands",
)
_REQUIRED_TABLES = frozenset(("schema_migrations", *_BASELINE_DATA_TABLES))


@dataclass(frozen=True)
class DatabaseInspection:
    """Read-only integrity and fingerprint facts for one database file."""

    path: str
    sha256: str
    size_bytes: int
    schema_version: str
    schema_fingerprint: str
    row_counts: dict[str, int]
    row_fingerprint: str
    baseline_row_fingerprint: str
    integrity_ok: bool
    foreign_key_violations: int
    compatible_with_binary: bool
    migration_state: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "schema_version": self.schema_version,
            "schema_fingerprint": self.schema_fingerprint,
            "row_counts": dict(self.row_counts),
            "row_fingerprint": self.row_fingerprint,
            "baseline_row_fingerprint": self.baseline_row_fingerprint,
            "integrity_ok": self.integrity_ok,
            "foreign_key_violations": self.foreign_key_violations,
            "compatible_with_binary": self.compatible_with_binary,
            "migration_state": self.migration_state,
        }


@dataclass(frozen=True)
class BackupResult:
    """A published database backup and its verification manifest."""

    database_path: str
    manifest_path: str
    manifest: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "database_path": self.database_path,
            "manifest_path": self.manifest_path,
            "manifest": dict(self.manifest),
        }


@dataclass(frozen=True)
class RestoreResult:
    """Result of a verified restore or a non-mutating restore plan."""

    dry_run: bool
    source_path: str
    destination_path: str
    manifest_path: str
    source: DatabaseInspection
    restored: DatabaseInspection | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "source_path": self.source_path,
            "destination_path": self.destination_path,
            "manifest_path": self.manifest_path,
            "source": self.source.to_dict(),
            "restored": None if self.restored is None else self.restored.to_dict(),
        }


@dataclass(frozen=True)
class MigrationRecoveryResult:
    """Preflight, backup, migration, and postflight evidence."""

    dry_run: bool
    database_path: str
    backup: BackupResult | None
    before: DatabaseInspection
    after: DatabaseInspection | None
    recovery_artifacts: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "database_path": self.database_path,
            "backup": None if self.backup is None else self.backup.to_dict(),
            "before": self.before.to_dict(),
            "after": None if self.after is None else self.after.to_dict(),
            "recovery_artifacts": [dict(item) for item in self.recovery_artifacts],
        }


def _raise(code: PersistenceErrorCode, operation: str, reason: str) -> None:
    raise PersistenceError(code, operation=operation, retryable=False, reason=reason)


def _path(value: str | Path, *, operation: str) -> Path:
    candidate = Path(value).expanduser()
    if candidate.is_symlink():
        _raise(PersistenceErrorCode.VERIFICATION, operation, "symbolic-link paths are not accepted")
    return candidate.resolve(strict=False)


def _require_parent(path: Path, *, operation: str) -> None:
    if not path.parent.is_dir():
        _raise(PersistenceErrorCode.BACKUP, operation, "destination parent directory must already exist")


def _require_source(path: Path, *, operation: str) -> None:
    if not path.is_file() or path.is_symlink():
        _raise(PersistenceErrorCode.VERIFICATION, operation, "database must be an existing regular file")


def _require_new_destination(path: Path, *, operation: str) -> None:
    _require_parent(path, operation=operation)
    if path.exists() or path.is_symlink():
        _raise(PersistenceErrorCode.BACKUP, operation, "destination already exists; overwrite is prohibited")


def _assert_outside(path: Path, root: str | Path | None, *, operation: str) -> None:
    if root is None:
        return
    root_path = _path(root, operation=operation)
    try:
        path.relative_to(root_path)
    except ValueError:
        return
    _raise(PersistenceErrorCode.BACKUP, operation, "backup or restore destination must be outside the protected source root")


def _manifest_path(database_path: Path) -> Path:
    return database_path.with_name(database_path.name + ".manifest.json")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
    except OSError as exc:
        _raise(PersistenceErrorCode.VERIFICATION, "database.hash", "database artifact could not be hashed")
        raise AssertionError from exc
    return digest.hexdigest()


def _readonly_connection(path: Path) -> sqlite3.Connection:
    uri = f"file:{quote(str(path), safe='/')}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=2.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection
    except sqlite3.DatabaseError as exc:
        _raise(PersistenceErrorCode.CORRUPTION, "database.open_read_only", "database could not be opened for verification")
        raise AssertionError from exc


def _table_names(connection: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }


def _row_fingerprint(
    connection: sqlite3.Connection,
    tables: set[str],
    *,
    columns_by_table: dict[str, tuple[str, ...]] | None = None,
) -> tuple[dict[str, int], str]:
    digest = hashlib.sha256()
    counts: dict[str, int] = {}
    for table in _DATA_TABLES:
        if table not in tables:
            continue
        actual_columns = [str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})").fetchall()]
        if columns_by_table is None:
            columns = actual_columns
        else:
            # A baseline projection intentionally excludes tables introduced
            # by later migrations.  Do not turn those new tables into an
            # empty-column fingerprint: that would make every successful
            # migration look like it changed legacy data.
            if table not in columns_by_table:
                continue
            expected_columns = columns_by_table[table]
            columns = [column for column in expected_columns if column in actual_columns]
            # Keep inspection diagnostic for malformed legacy candidates.  The
            # migration runner remains responsible for rejecting an incomplete
            # schema; turning this projection into a read failure would hide
            # the actionable migration error and prevent backup preservation.
        rows = connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
        counts[table] = len(rows)
        digest.update(json.dumps([table, columns], separators=(",", ":")).encode("utf-8"))
        for row in rows:
            encoded = json.dumps([row[column] for column in columns], default=str, separators=(",", ":"))
            digest.update(encoded.encode("utf-8"))
    return counts, digest.hexdigest()


def _schema_version_and_state(connection: sqlite3.Connection, tables: set[str], fingerprint: str) -> tuple[str, str, bool]:
    if not _REQUIRED_TABLES.issubset(tables):
        if set(_BASELINE_DATA_TABLES).issubset(tables) and "schema_migrations" not in tables:
            return "legacy-inline", "legacy-inline", True
        return "unknown", "incomplete", False
    rows = connection.execute(
        "SELECT version, checksum, result FROM schema_migrations ORDER BY version"
    ).fetchall()
    if not rows:
        return "unknown", "partial", False
    versions = [int(row[0]) for row in rows]
    if any(version != expected for expected, version in enumerate(versions, start=1)):
        return str(max(versions)), "partial", False
    for row in rows:
        version = int(row[0])
        migration = next((item for item in MIGRATIONS if item.version == version), None)
        if migration is None:
            return str(version), "newer", False
        if str(row[1]) != migration.checksum:
            return str(version), "checksum-drift", False
        if str(row[2]) != "applied":
            return str(version), "partial", False
    version = str(max(versions))
    if max(versions) > DEFAULT_MIGRATION_RUNNER.current_version:
        return version, "newer", False
    if max(versions) < DEFAULT_MIGRATION_RUNNER.current_version:
        return version, "upgrade-needed", True
    if fingerprint != DEFAULT_MIGRATION_RUNNER.expected_fingerprint:
        return version, "schema-drift", False
    return version, "current", True


def inspect_database(database_path: str | Path) -> DatabaseInspection:
    """Inspect one database read-only without applying migrations."""

    path = _path(database_path, operation="database.inspect")
    _require_source(path, operation="database.inspect")
    try:
        size_bytes = path.stat().st_size
        file_hash = _sha256(path)
        connection = _readonly_connection(path)
    except PersistenceError:
        raise
    except OSError as exc:
        _raise(PersistenceErrorCode.VERIFICATION, "database.inspect", "database metadata could not be read")
        raise AssertionError from exc

    try:
        tables = _table_names(connection)
        integrity_rows = connection.execute("PRAGMA integrity_check").fetchall()
        integrity_ok = len(integrity_rows) == 1 and str(integrity_rows[0][0]).lower() == "ok"
        foreign_key_violations = len(connection.execute("PRAGMA foreign_key_check").fetchall())
        counts, row_hash = _row_fingerprint(connection, tables)
        _, baseline_row_hash = _row_fingerprint(connection, tables, columns_by_table=BASELINE_DATA_COLUMNS)
        schema_hash = schema_fingerprint(connection)
        schema_version, migration_state, compatible = _schema_version_and_state(connection, tables, schema_hash)
    except sqlite3.DatabaseError as exc:
        _raise(
            PersistenceErrorCode.CORRUPTION,
            "database.inspect",
            f"database read failed; sha256={file_hash}",
        )
        raise AssertionError from exc
    finally:
        connection.close()

    return DatabaseInspection(
        path=str(path),
        sha256=file_hash,
        size_bytes=size_bytes,
        schema_version=schema_version,
        schema_fingerprint=schema_hash,
        row_counts=counts,
        row_fingerprint=row_hash,
        baseline_row_fingerprint=baseline_row_hash,
        integrity_ok=integrity_ok,
        foreign_key_violations=foreign_key_violations,
        compatible_with_binary=compatible,
        migration_state=migration_state,
    )


def _require_migration_safe(inspection: DatabaseInspection, *, operation: str) -> None:
    if not inspection.integrity_ok:
        _raise(PersistenceErrorCode.VERIFICATION, operation, "SQLite integrity_check failed")
    if inspection.foreign_key_violations:
        _raise(PersistenceErrorCode.VERIFICATION, operation, "foreign-key integrity check failed")
    if inspection.migration_state in {"incomplete", "newer", "checksum-drift", "schema-drift", "partial"}:
        _raise(PersistenceErrorCode.VERIFICATION, operation, f"database migration state is {inspection.migration_state}")


def _staging_path(parent: Path, name: str, kind: str) -> Path:
    for _ in range(16):
        candidate = parent / f".{name}.atlas-{kind}-{uuid4().hex}.tmp"
        try:
            descriptor = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            continue
        os.close(descriptor)
        return candidate
    _raise(PersistenceErrorCode.BACKUP, "database.stage", "could not allocate a unique staging artifact")
    raise AssertionError


def _remove_owned(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _fsync_directory(path: Path) -> None:
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _publish_without_overwrite(staged: Path, destination: Path, *, operation: str) -> None:
    try:
        staged.chmod(stat.S_IRUSR | stat.S_IWUSR)
        os.link(staged, destination)
        staged.unlink()
        _fsync_directory(destination.parent)
    except FileExistsError:
        _raise(PersistenceErrorCode.BACKUP, operation, "destination appeared during publication; no overwrite was performed")
    except OSError as exc:
        _raise(PersistenceErrorCode.BACKUP, operation, "verified artifact could not be published atomically")
        raise AssertionError from exc


def _write_json_staged(parent: Path, name: str, payload: dict[str, Any]) -> Path:
    staged = _staging_path(parent, name, "manifest")
    try:
        encoded = (json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
        with staged.open("wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        return staged
    except OSError as exc:
        _remove_owned(staged)
        _raise(PersistenceErrorCode.BACKUP, "database.manifest", "backup manifest could not be written")
        raise AssertionError from exc


def _copy_sqlite(source: Path, destination: Path) -> None:
    source_connection: sqlite3.Connection | None = None
    destination_connection: sqlite3.Connection | None = None
    try:
        source_connection = _readonly_connection(source)
        destination_connection = sqlite3.connect(destination, timeout=2.0)
        destination_connection.execute("PRAGMA foreign_keys = ON")
        source_connection.backup(destination_connection, pages=128, sleep=0.01)
        destination_connection.commit()
    except sqlite3.DatabaseError as exc:
        _raise(PersistenceErrorCode.BACKUP, "database.copy", "SQLite online backup failed")
        raise AssertionError from exc
    finally:
        if source_connection is not None:
            source_connection.close()
        if destination_connection is not None:
            destination_connection.close()


def _manifest_for_backup(source: DatabaseInspection, backup: DatabaseInspection, destination: Path) -> dict[str, Any]:
    return {
        "manifest_version": MANIFEST_VERSION,
        "created_at": datetime.now(UTC).isoformat(),
        "tool_version": BACKUP_TOOL_VERSION,
        "source_path": source.path,
        "backup_path": str(destination),
        "source_sha256": source.sha256,
        "source_size_bytes": source.size_bytes,
        "backup_sha256": backup.sha256,
        "backup_size_bytes": backup.size_bytes,
        "schema_version": source.schema_version,
        "schema_fingerprint": source.schema_fingerprint,
        "row_counts": dict(source.row_counts),
        "row_fingerprint": source.row_fingerprint,
        "baseline_row_fingerprint": source.baseline_row_fingerprint,
        "integrity": "ok",
        "foreign_key_violations": 0,
    }


def _compare_to_manifest(inspection: DatabaseInspection, manifest: dict[str, Any], *, operation: str) -> None:
    comparisons = (
        ("sha256", inspection.sha256, manifest.get("backup_sha256")),
        ("size_bytes", inspection.size_bytes, manifest.get("backup_size_bytes")),
        ("schema_version", inspection.schema_version, manifest.get("schema_version")),
        ("schema_fingerprint", inspection.schema_fingerprint, manifest.get("schema_fingerprint")),
        ("row_fingerprint", inspection.row_fingerprint, manifest.get("row_fingerprint")),
        ("row_counts", inspection.row_counts, manifest.get("row_counts")),
    )
    for field, actual, expected in comparisons:
        if actual != expected:
            _raise(PersistenceErrorCode.VERIFICATION, operation, f"backup manifest mismatch at {field}")
    expected_baseline_fingerprint = manifest.get("baseline_row_fingerprint")
    if expected_baseline_fingerprint is not None and inspection.baseline_row_fingerprint != expected_baseline_fingerprint:
        _raise(PersistenceErrorCode.VERIFICATION, operation, "backup manifest mismatch at baseline_row_fingerprint")
    if not inspection.integrity_ok or inspection.foreign_key_violations:
        _raise(PersistenceErrorCode.VERIFICATION, operation, "backup integrity verification failed")


def backup_database(
    database_path: str | Path,
    destination_path: str | Path,
    *,
    source_root: str | Path | None = None,
) -> BackupResult:
    """Create and independently verify a non-overwriting SQLite backup."""

    source = _path(database_path, operation="database.backup")
    destination = _path(destination_path, operation="database.backup")
    _require_source(source, operation="database.backup")
    _require_new_destination(destination, operation="database.backup")
    if source == destination:
        _raise(PersistenceErrorCode.BACKUP, "database.backup", "source and backup destination must differ")
    _assert_outside(destination, source_root, operation="database.backup")
    manifest_path = _manifest_path(destination)
    if manifest_path.exists() or manifest_path.is_symlink():
        _raise(PersistenceErrorCode.BACKUP, "database.backup", "backup manifest destination already exists")

    before = inspect_database(source)
    _require_migration_safe(before, operation="database.backup.preflight")
    required_bytes = max(before.size_bytes, 4096)
    try:
        free_bytes = shutil.disk_usage(destination.parent).free
    except OSError as exc:
        _raise(PersistenceErrorCode.VERIFICATION, "database.backup.preflight", "free-space check could not be completed")
        raise AssertionError from exc
    if free_bytes < required_bytes:
        _raise(PersistenceErrorCode.STORAGE_EXHAUSTED, "database.backup.preflight", "insufficient free space for verified backup")

    staged_database: Path | None = None
    staged_manifest: Path | None = None
    published_database = False
    published_manifest = False
    try:
        staged_database = _staging_path(destination.parent, destination.name, "backup")
        _copy_sqlite(source, staged_database)
        staged_inspection = inspect_database(staged_database)
        if staged_inspection.schema_fingerprint != before.schema_fingerprint or staged_inspection.row_fingerprint != before.row_fingerprint or staged_inspection.row_counts != before.row_counts:
            _raise(PersistenceErrorCode.VERIFICATION, "database.backup.verify", "backup does not reproduce the source fingerprints")
        after = inspect_database(source)
        if after.schema_fingerprint != before.schema_fingerprint or after.row_fingerprint != before.row_fingerprint or after.row_counts != before.row_counts:
            _raise(PersistenceErrorCode.BACKUP, "database.backup.verify", "source changed during backup; no backup was published")

        manifest = _manifest_for_backup(before, staged_inspection, destination)
        staged_manifest = _write_json_staged(destination.parent, destination.name, manifest)
        _publish_without_overwrite(staged_database, destination, operation="database.backup.publish")
        published_database = True
        staged_database = None
        _publish_without_overwrite(staged_manifest, manifest_path, operation="database.manifest.publish")
        published_manifest = True
        staged_manifest = None
        return BackupResult(str(destination), str(manifest_path), manifest)
    except PersistenceError:
        raise
    finally:
        _remove_owned(staged_database)
        _remove_owned(staged_manifest)
        if published_database and not published_manifest:
            _remove_owned(destination)
        if published_manifest and not published_database:
            _remove_owned(manifest_path)


def _read_manifest(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        _raise(PersistenceErrorCode.VERIFICATION, "database.manifest", "backup manifest is unreadable")
        raise AssertionError from exc
    required = {
        "manifest_version",
        "backup_sha256",
        "backup_size_bytes",
        "schema_version",
        "schema_fingerprint",
        "row_counts",
        "row_fingerprint",
        "integrity",
        "foreign_key_violations",
    }
    if not isinstance(payload, dict) or not required.issubset(payload):
        _raise(PersistenceErrorCode.VERIFICATION, "database.manifest", "backup manifest is incomplete")
    if payload.get("manifest_version") != MANIFEST_VERSION or payload.get("integrity") != "ok":
        _raise(PersistenceErrorCode.VERIFICATION, "database.manifest", "backup manifest version or integrity marker is unsupported")
    return payload


def verify_backup(database_path: str | Path, manifest_path: str | Path | None = None) -> DatabaseInspection:
    """Verify a backup file and its sidecar without changing either artifact."""

    database = _path(database_path, operation="database.verify")
    _require_source(database, operation="database.verify")
    manifest = _path(manifest_path or _manifest_path(database), operation="database.verify")
    if not manifest.is_file() or manifest.is_symlink():
        _raise(PersistenceErrorCode.VERIFICATION, "database.verify", "verified backup manifest is required")
    inspection = inspect_database(database)
    _compare_to_manifest(inspection, _read_manifest(manifest), operation="database.verify")
    return inspection


def restore_database(
    backup_path: str | Path,
    destination_path: str | Path,
    *,
    manifest_path: str | Path | None = None,
    source_root: str | Path | None = None,
    dry_run: bool = False,
) -> RestoreResult:
    """Verify a backup, restore it to a new path, and verify the result."""

    backup = _path(backup_path, operation="database.restore")
    destination = _path(destination_path, operation="database.restore")
    _require_source(backup, operation="database.restore")
    if backup == destination:
        _raise(PersistenceErrorCode.RECOVERY, "database.restore", "backup and restore destination must differ")
    _assert_outside(destination, source_root, operation="database.restore")
    _require_parent(destination, operation="database.restore")
    if dry_run:
        if destination.exists() or destination.is_symlink():
            _raise(PersistenceErrorCode.RECOVERY, "database.restore.plan", "restore destination already exists")
    else:
        _require_new_destination(destination, operation="database.restore")
    manifest = _path(manifest_path or _manifest_path(backup), operation="database.restore")
    source = verify_backup(backup, manifest)
    if dry_run:
        return RestoreResult(True, str(backup), str(destination), str(manifest), source, None)

    staged: Path | None = None
    try:
        staged = _staging_path(destination.parent, destination.name, "restore")
        _copy_sqlite(backup, staged)
        restored = inspect_database(staged)
        _compare_to_manifest(restored, _read_manifest(manifest), operation="database.restore.verify")
        _publish_without_overwrite(staged, destination, operation="database.restore.publish")
        staged = None
        final = inspect_database(destination)
        _compare_to_manifest(final, _read_manifest(manifest), operation="database.restore.final_verify")
        return RestoreResult(False, str(backup), str(destination), str(manifest), source, final)
    finally:
        _remove_owned(staged)


def scan_recovery_artifacts(directory: str | Path, *, stale_after_seconds: int = DEFAULT_STALE_BACKUP_SECONDS) -> tuple[dict[str, Any], ...]:
    """Report bounded orphan/stale recovery artifacts without deleting them."""

    root = _path(directory, operation="database.recovery_scan")
    if not root.is_dir():
        return ()
    now = time.time()
    reports: list[dict[str, Any]] = []
    for candidate in sorted(root.iterdir(), key=lambda item: item.name)[:512]:
        if candidate.is_symlink():
            continue
        if candidate.is_file() and ".atlas-" in candidate.name and candidate.name.endswith(".tmp"):
            try:
                size_bytes = candidate.stat().st_size
            except OSError:
                size_bytes = -1
            reports.append({"kind": "orphan_temp", "name": candidate.name, "size_bytes": size_bytes})
            continue
        if not candidate.is_file() or not candidate.name.endswith(".manifest.json"):
            continue
        database = candidate.with_name(candidate.name[: -len(".manifest.json")])
        if not database.exists():
            reports.append({"kind": "orphan_manifest", "name": candidate.name})
            continue
        try:
            age = max(0, int(now - candidate.stat().st_mtime))
            if age >= stale_after_seconds:
                reports.append({"kind": "stale_backup_manifest", "name": candidate.name, "age_seconds": age})
        except OSError:
            reports.append({"kind": "unreadable_manifest", "name": candidate.name})
    return tuple(reports)


async def migrate_database(
    database_path: str | Path,
    backup_path: str | Path,
    *,
    source_root: str | Path | None = None,
    dry_run: bool = False,
) -> MigrationRecoveryResult:
    """Back up, migrate, and verify one database with restore evidence."""

    database = _path(database_path, operation="database.migrate")
    backup_destination = _path(backup_path, operation="database.migrate")
    _require_source(database, operation="database.migrate")
    artifacts = scan_recovery_artifacts(database.parent)
    blocking = {"orphan_temp", "orphan_manifest", "unreadable_manifest"}
    if any(item.get("kind") in blocking for item in artifacts):
        _raise(PersistenceErrorCode.RECOVERY, "database.migrate.preflight", "recovery directory contains unresolved temporary or manifest artifacts")
    before = inspect_database(database)
    _require_migration_safe(before, operation="database.migrate.preflight")
    if dry_run:
        _require_new_destination(backup_destination, operation="database.migrate.plan")
        return MigrationRecoveryResult(True, str(database), None, before, None, artifacts)

    backup = backup_database(database, backup_destination, source_root=source_root)
    store = SQLiteStateStore(database)
    try:
        await store.connect()
    except PersistenceError as exc:
        raise PersistenceError(
            exc.code,
            operation="database.migrate",
            retryable=False,
            reason=f"migration failed after verified backup sha256={backup.manifest['backup_sha256']}; preserve the original and restore the backup after review",
        ) from exc
    finally:
        if store.capabilities.backend == "sqlite":
            try:
                await store.close()
            except PersistenceError:
                pass

    after = inspect_database(database)
    _require_migration_safe(after, operation="database.migrate.postflight")
    before_baseline_counts = {
        table: before.row_counts.get(table, 0) for table in _BASELINE_DATA_TABLES
    }
    after_baseline_counts = {
        table: after.row_counts.get(table, 0) for table in _BASELINE_DATA_TABLES
    }
    if (
        after.baseline_row_fingerprint != before.baseline_row_fingerprint
        or after_baseline_counts != before_baseline_counts
    ):
        _raise(PersistenceErrorCode.RECOVERY, "database.migrate.postflight", "migration changed baseline authoritative row fingerprints")
    await _verify_representative_deserialization(database)
    verify_backup(backup.database_path, backup.manifest_path)
    return MigrationRecoveryResult(False, str(database), backup, before, after, artifacts)


async def _verify_representative_deserialization(database: Path) -> None:
    """Hydrate a bounded sample through the public repositories after migration."""

    store = SQLiteStateStore(database)
    try:
        await store.connect()
        jobs = await store.jobs.list()
        for job in jobs[:16]:
            await store.phases.list(job.job_id)
            await store.events.list(job.job_id, limit=32)
    except PersistenceError as exc:
        raise PersistenceError(
            PersistenceErrorCode.RECOVERY,
            operation="database.migrate.postflight.deserialize",
            retryable=False,
            reason="representative state rows could not be deserialized after migration",
        ) from exc
    finally:
        try:
            await store.close()
        except PersistenceError:
            pass


__all__ = [
    "BACKUP_TOOL_VERSION",
    "BackupResult",
    "DatabaseInspection",
    "MigrationRecoveryResult",
    "RestoreResult",
    "backup_database",
    "inspect_database",
    "migrate_database",
    "restore_database",
    "scan_recovery_artifacts",
    "verify_backup",
]
