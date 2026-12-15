"""Immutable, forward-only SQLite migration registry."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime

from atlas.persistence.errors import PersistenceError, PersistenceErrorCode, classify_persistence_error

TOOL_VERSION = "atlas-pipeline/0.1.0"
SCHEMA_VERSION = 33
_BOOTSTRAP_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version       INTEGER PRIMARY KEY,
    checksum      TEXT NOT NULL,
    applied_at    TEXT NOT NULL,
    tool_version  TEXT NOT NULL,
    result        TEXT NOT NULL
)
"""


@dataclass(frozen=True)
class Migration:
    """One immutable forward migration definition."""

    version: int
    name: str
    statements: tuple[str, ...]

    @property
    def checksum(self) -> str:
        canonical = "\n".join(
            [
                f"version={self.version}",
                f"name={self.name}",
                *(_normalize_sql(statement) for statement in self.statements),
            ]
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class MigrationReport:
    schema_version: int
    applied_versions: tuple[int, ...]
    schema_fingerprint: str


def _normalize_sql(sql: str) -> str:
    return re.sub(r"\s+", " ", sql.strip())


def schema_fingerprint(connection: sqlite3.Connection) -> str:
    """Return a deterministic digest of all application-owned schema objects."""

    rows = connection.execute(
        """
        SELECT type, name, COALESCE(tbl_name, ''), COALESCE(sql, '')
        FROM sqlite_master
        WHERE name NOT LIKE 'sqlite_%'
        ORDER BY type, name
        """
    ).fetchall()
    canonical = "\n".join(
        "|".join(str(value) for value in row[:3]) + "|" + _normalize_sql(str(row[3]))
        for row in rows
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class MigrationRunner:
    """Apply and verify the immutable migration registry."""

    def __init__(self, migrations: tuple[Migration, ...], *, tool_version: str = TOOL_VERSION) -> None:
        versions = [migration.version for migration in migrations]
        if versions != list(range(1, len(versions) + 1)):
            raise ValueError("migration versions must be contiguous and start at one")
        if len(set(versions)) != len(versions):
            raise ValueError("migration versions must be unique")
        if len({migration.checksum for migration in migrations}) != len(migrations):
            raise ValueError("migration checksums must be unique")
        self._migrations = migrations
        self._by_version = {migration.version: migration for migration in migrations}
        self._tool_version = tool_version
        self._expected_fingerprints = self._build_expected_fingerprints()

    @property
    def current_version(self) -> int:
        return self._migrations[-1].version if self._migrations else 0

    @property
    def expected_fingerprint(self) -> str:
        """Fingerprint of the complete schema supported by this registry."""

        return self._expected_fingerprints[self.current_version]

    def apply(self, connection: sqlite3.Connection) -> MigrationReport:
        bootstrap_in_transaction = False
        try:
            if self._has_bootstrap_table(connection):
                self._ensure_bootstrap(connection)
            else:
                # Keep first-time metadata creation in the same transaction as
                # the first migration. A failed first migration must not leave
                # a misleading partial marker behind.
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(_BOOTSTRAP_SCHEMA)
                bootstrap_in_transaction = True
            rows = connection.execute(
                "SELECT version, checksum, result FROM schema_migrations ORDER BY version"
            ).fetchall()
            applied = {int(row[0]): (str(row[1]), str(row[2])) for row in rows}
            self._verify_applied(applied)
        except BaseException:
            if bootstrap_in_transaction:
                try:
                    connection.rollback()
                except sqlite3.Error:
                    pass
            raise

        applied_now: list[int] = []
        for migration in self._migrations:
            if migration.version in applied:
                continue
            try:
                if not connection.in_transaction:
                    connection.execute("BEGIN IMMEDIATE")
                for statement in migration.statements:
                    connection.execute(statement)
                self._verify_foreign_keys(connection)
                # Verify the post-DDL schema before recording the migration.
                # The metadata row is deliberately the final write in the
                # transaction so a failed transform cannot look applied.
                candidate_fingerprint = schema_fingerprint(connection)
                if not self._schema_matches_expected(candidate_fingerprint, version=migration.version):
                    raise PersistenceError(
                        PersistenceErrorCode.SCHEMA_MISMATCH,
                        operation=f"migration.v{migration.version}",
                        retryable=False,
                        reason="migration produced an unexpected schema fingerprint",
                    )
                connection.execute(
                    """
                    INSERT INTO schema_migrations
                        (version, checksum, applied_at, tool_version, result)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        migration.version,
                        migration.checksum,
                        datetime.now(UTC).isoformat(),
                        self._tool_version,
                        "applied",
                    ),
                )
                connection.commit()
                applied_now.append(migration.version)
            except BaseException as exc:
                try:
                    connection.rollback()
                except sqlite3.Error:
                    pass
                if isinstance(exc, PersistenceError):
                    raise
                classified = classify_persistence_error(exc, operation=f"migration.v{migration.version}")
                raise PersistenceError(
                    PersistenceErrorCode.SCHEMA_MISMATCH,
                    operation=f"migration.v{migration.version}",
                    retryable=False,
                    reason="migration could not be applied",
                ) from classified

        if connection.in_transaction:
            connection.commit()

        fingerprint = schema_fingerprint(connection)
        if not self._schema_matches_expected(fingerprint):
            raise PersistenceError(
                PersistenceErrorCode.SCHEMA_MISMATCH,
                operation="migration.verify",
                retryable=False,
                reason="database schema fingerprint does not match the supported registry",
            )
        return MigrationReport(
            schema_version=self.current_version,
            applied_versions=tuple(applied_now),
            schema_fingerprint=fingerprint,
        )

    @staticmethod
    def _has_bootstrap_table(connection: sqlite3.Connection) -> bool:
        row = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
        ).fetchone()
        return row is not None

    def _ensure_bootstrap(self, connection: sqlite3.Connection) -> None:
        try:
            connection.execute(_BOOTSTRAP_SCHEMA)
            connection.commit()
        except BaseException as exc:
            classified = classify_persistence_error(exc, operation="migration.bootstrap")
            raise PersistenceError(
                PersistenceErrorCode.SCHEMA_MISMATCH,
                operation="migration.bootstrap",
                retryable=False,
                reason="schema migration metadata could not be initialized",
            ) from classified

    def _verify_applied(self, applied: dict[int, tuple[str, str]]) -> None:
        for version, (checksum, result) in applied.items():
            migration = self._by_version.get(version)
            if migration is None or version > self.current_version:
                raise PersistenceError(
                    PersistenceErrorCode.SCHEMA_MISMATCH,
                    operation="migration.verify",
                    retryable=False,
                    reason="database schema is newer than this binary",
                )
            if checksum != migration.checksum:
                raise PersistenceError(
                    PersistenceErrorCode.SCHEMA_MISMATCH,
                    operation="migration.verify",
                    retryable=False,
                    reason="applied migration checksum drift detected",
                )
            if result != "applied":
                raise PersistenceError(
                    PersistenceErrorCode.SCHEMA_MISMATCH,
                    operation="migration.verify",
                    retryable=False,
                    reason="migration result is not an approved applied state",
                )
        expected_prefix = set(range(1, max(applied, default=0) + 1))
        if set(applied) != expected_prefix:
            raise PersistenceError(
                PersistenceErrorCode.SCHEMA_MISMATCH,
                operation="migration.verify",
                retryable=False,
                reason="migration history contains a missing version",
            )

    def _build_expected_fingerprints(self) -> dict[int, str]:
        connection = sqlite3.connect(":memory:")
        try:
            self._ensure_bootstrap(connection)
            fingerprints: dict[int, str] = {}
            for migration in self._migrations:
                for statement in migration.statements:
                    connection.execute(statement)
                fingerprints[migration.version] = schema_fingerprint(connection)
            self._verify_foreign_keys(connection)
            return fingerprints
        finally:
            connection.close()

    def _schema_matches_expected(self, fingerprint: str, *, version: int | None = None) -> bool:
        target_version = self.current_version if version is None else version
        return fingerprint == self._expected_fingerprints[target_version]

    @staticmethod
    def _verify_foreign_keys(connection: sqlite3.Connection) -> None:
        violations = connection.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise PersistenceError(
                PersistenceErrorCode.SCHEMA_MISMATCH,
                operation="migration.foreign_key_check",
                retryable=False,
                reason="foreign-key integrity check failed",
            )


def _load_migrations() -> tuple[Migration, ...]:
    # Delayed import keeps the baseline module dependent on the completed
    # Migration definition without exposing a partially initialized package.
    from .m0001_baseline import MIGRATION as BASELINE_MIGRATION
    from .m0002_attempts import MIGRATION as ATTEMPTS_MIGRATION
    from .m0003_lifecycle_transitions import MIGRATION as TRANSITIONS_MIGRATION
    from .m0004_intake_records import MIGRATION as INTAKE_MIGRATION
    from .m0005_content_identity import MIGRATION as CONTENT_IDENTITY_MIGRATION
    from .m0006_durable_events_outbox import MIGRATION as DURABLE_EVENTS_MIGRATION
    from .m0007_outbox_delivery_leases import MIGRATION as OUTBOX_DELIVERY_LEASES_MIGRATION
    from .m0008_event_retention import MIGRATION as EVENT_RETENTION_MIGRATION
    from .m0009_progress import MIGRATION as PROGRESS_MIGRATION
    from .m0010_progress_aggregation import MIGRATION as PROGRESS_AGGREGATION_MIGRATION
    from .m0011_control_requests import MIGRATION as CONTROL_REQUESTS_MIGRATION
    from .m0012_checkpoints import MIGRATION as CHECKPOINTS_MIGRATION
    from .m0013_workspaces import MIGRATION as WORKSPACES_MIGRATION
    from .m0014_derivation_records import MIGRATION as DERIVATION_RECORDS_MIGRATION
    from .m0015_blob_storage import MIGRATION as BLOB_STORAGE_MIGRATION
    from .m0016_structural_reports import MIGRATION as STRUCTURAL_REPORTS_MIGRATION
    from .m0017_extraction_records import MIGRATION as EXTRACTION_RECORDS_MIGRATION
    from .m0018_structural_reuse import MIGRATION as STRUCTURAL_REUSE_MIGRATION
    from .m0019_work_result_evidence import MIGRATION as WORK_RESULT_EVIDENCE_MIGRATION
    from .m0020_work_items import MIGRATION as WORK_ITEMS_MIGRATION
    from .m0021_deterministic_result_reuse import MIGRATION as DETERMINISTIC_RESULT_REUSE_MIGRATION
    from .m0022_resource_budgets import MIGRATION as RESOURCE_BUDGET_MIGRATION
    from .m0023_analysis_findings import MIGRATION as ANALYSIS_FINDINGS_MIGRATION
    from .m0024_evidence_records import MIGRATION as EVIDENCE_RECORDS_MIGRATION
    from .m0025_promotion_decisions import MIGRATION as PROMOTION_DECISIONS_MIGRATION
    from .m0026_publications import MIGRATION as PUBLICATIONS_MIGRATION
    from .m0027_operation_semantics import MIGRATION as OPERATION_SEMANTICS_MIGRATION
    from .m0028_recovery_policy import MIGRATION as RECOVERY_POLICY_MIGRATION
    from .m0029_startup_recovery import MIGRATION as STARTUP_RECOVERY_MIGRATION
    from .m0030_claims import MIGRATION as CLAIMS_MIGRATION
    from .m0031_commands import MIGRATION as COMMANDS_MIGRATION
    from .m0032_webhooks import MIGRATION as WEBHOOKS_MIGRATION
    from .m0033_retention import MIGRATION as RETENTION_MIGRATION

    return (
        BASELINE_MIGRATION,
        ATTEMPTS_MIGRATION,
        TRANSITIONS_MIGRATION,
        INTAKE_MIGRATION,
        CONTENT_IDENTITY_MIGRATION,
        DURABLE_EVENTS_MIGRATION,
        OUTBOX_DELIVERY_LEASES_MIGRATION,
        EVENT_RETENTION_MIGRATION,
        PROGRESS_MIGRATION,
        PROGRESS_AGGREGATION_MIGRATION,
        CONTROL_REQUESTS_MIGRATION,
        CHECKPOINTS_MIGRATION,
        WORKSPACES_MIGRATION,
        DERIVATION_RECORDS_MIGRATION,
        BLOB_STORAGE_MIGRATION,
        STRUCTURAL_REPORTS_MIGRATION,
        EXTRACTION_RECORDS_MIGRATION,
        STRUCTURAL_REUSE_MIGRATION,
        WORK_RESULT_EVIDENCE_MIGRATION,
        WORK_ITEMS_MIGRATION,
        DETERMINISTIC_RESULT_REUSE_MIGRATION,
        RESOURCE_BUDGET_MIGRATION,
        ANALYSIS_FINDINGS_MIGRATION,
        EVIDENCE_RECORDS_MIGRATION,
        PROMOTION_DECISIONS_MIGRATION,
        PUBLICATIONS_MIGRATION,
        OPERATION_SEMANTICS_MIGRATION,
        RECOVERY_POLICY_MIGRATION,
        STARTUP_RECOVERY_MIGRATION,
        CLAIMS_MIGRATION,
        COMMANDS_MIGRATION,
        WEBHOOKS_MIGRATION,
        RETENTION_MIGRATION,
    )


MIGRATIONS: tuple[Migration, ...] = _load_migrations()
DEFAULT_MIGRATION_RUNNER = MigrationRunner(MIGRATIONS)


__all__ = [
    "DEFAULT_MIGRATION_RUNNER",
    "MIGRATIONS",
    "Migration",
    "MigrationReport",
    "MigrationRunner",
    "SCHEMA_VERSION",
    "schema_fingerprint",
]
