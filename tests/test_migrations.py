"""Forward migration, convergence, and fail-closed startup tests."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.persistence.migrations import (
    MIGRATIONS,
    SCHEMA_VERSION,
    TOOL_VERSION,
    Migration,
    MigrationRunner,
)
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.persistence.sqlite_schema import SQLITE_BASELINE_SCHEMA


@pytest.mark.asyncio
async def test_fresh_and_legacy_databases_converge_without_losing_rows(tmp_path: Path):
    fresh_path = tmp_path / "fresh.sqlite3"
    legacy_path = tmp_path / "legacy.sqlite3"

    fresh = SQLiteStateStore(fresh_path)
    await fresh.connect()
    fresh_capabilities = fresh.capabilities
    await fresh.close()

    legacy_connection = sqlite3.connect(legacy_path)
    legacy_connection.execute("PRAGMA foreign_keys = ON")
    legacy_connection.executescript(SQLITE_BASELINE_SCHEMA)
    legacy_connection.execute(
        """
        INSERT INTO atlas_jobs (job_id, root_id, source_path, status, metadata)
        VALUES (?, ?, ?, ?, ?)
        """,
        ("legacy-job", "legacy-root", "./legacy-source", "pending", "{}"),
    )
    legacy_connection.commit()
    legacy_connection.close()

    upgraded = SQLiteStateStore(legacy_path)
    await upgraded.connect()
    assert upgraded.capabilities.schema_version == fresh_capabilities.schema_version == str(SCHEMA_VERSION)
    assert upgraded.capabilities.schema_fingerprint == fresh_capabilities.schema_fingerprint
    assert (await upgraded.jobs.get("legacy-job")).root_id == "legacy-root"
    await upgraded.close()

    with sqlite3.connect(legacy_path) as verification:
        migration_rows = verification.execute(
            "SELECT version, checksum, applied_at, tool_version, result FROM schema_migrations ORDER BY version"
        ).fetchall()
    assert [row[0] for row in migration_rows] == list(range(1, SCHEMA_VERSION + 1))
    assert [row[1] for row in migration_rows] == [migration.checksum for migration in MIGRATIONS]
    assert all(row[2] for row in migration_rows)
    assert all(row[3] == TOOL_VERSION for row in migration_rows)
    assert all(row[4] == "applied" for row in migration_rows)


@pytest.mark.asyncio
async def test_checksum_drift_fails_startup_with_stable_diagnostic(tmp_path: Path):
    db_path = tmp_path / "drift.sqlite3"
    initial = SQLiteStateStore(db_path)
    await initial.connect()
    await initial.close()

    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "UPDATE schema_migrations SET checksum = ? WHERE version = 1",
            ("0" * 64,),
        )
        connection.commit()

    reopened = SQLiteStateStore(db_path)
    with pytest.raises(PersistenceError) as error:
        await reopened.connect()
    assert error.value.code is PersistenceErrorCode.SCHEMA_MISMATCH
    assert error.value.operation == "migration.verify"
    assert error.value.reason == "applied migration checksum drift detected"
    assert "0" * 64 not in str(error.value)


@pytest.mark.asyncio
async def test_newer_schema_version_fails_closed(tmp_path: Path):
    db_path = tmp_path / "newer.sqlite3"
    initial = SQLiteStateStore(db_path)
    await initial.connect()
    await initial.close()

    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO schema_migrations
                (version, checksum, applied_at, tool_version, result)
            VALUES (?, ?, ?, ?, ?)
            """,
            (999, "untrusted-checksum", "2026-11-10T00:00:00+00:00", "future", "applied"),
        )
        connection.commit()

    reopened = SQLiteStateStore(db_path)
    with pytest.raises(PersistenceError) as error:
        await reopened.connect()
    assert error.value.code is PersistenceErrorCode.SCHEMA_MISMATCH
    assert error.value.operation == "migration.verify"
    assert error.value.reason == "database schema is newer than this binary"
    assert "untrusted-checksum" not in str(error.value)


def test_missing_migration_version_fails_closed():
    migrations = (
        Migration(1, "one", ("CREATE TABLE migration_one (value TEXT NOT NULL)",)),
        Migration(2, "two", ("CREATE TABLE migration_two (value TEXT NOT NULL)",)),
    )
    runner = MigrationRunner(migrations)
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute(
            """
            CREATE TABLE schema_migrations (
                version INTEGER PRIMARY KEY,
                checksum TEXT NOT NULL,
                applied_at TEXT NOT NULL,
                tool_version TEXT NOT NULL,
                result TEXT NOT NULL
            )
            """
        )
        connection.execute(
            "INSERT INTO schema_migrations VALUES (?, ?, ?, ?, ?)",
            (2, migrations[1].checksum, "2026-11-10T00:00:00+00:00", TOOL_VERSION, "applied"),
        )
        connection.commit()

        with pytest.raises(PersistenceError) as error:
            runner.apply(connection)
        assert error.value.code is PersistenceErrorCode.SCHEMA_MISMATCH
        assert error.value.reason == "migration history contains a missing version"
    finally:
        connection.close()


def test_failed_migration_rolls_back_ddl_and_metadata():
    migration = Migration(
        1,
        "conflicting_table",
        ("CREATE TABLE IF NOT EXISTS conflicting_table (value TEXT NOT NULL)",),
    )
    runner = MigrationRunner((migration,))
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("CREATE VIEW conflicting_table AS SELECT 1 AS value")
        connection.commit()

        with pytest.raises(PersistenceError) as error:
            runner.apply(connection)
        assert error.value.code is PersistenceErrorCode.SCHEMA_MISMATCH
        assert error.value.operation == "migration.v1"
        assert connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT type FROM sqlite_master WHERE name = 'conflicting_table'"
        ).fetchone()[0] == "view"
    finally:
        connection.close()
