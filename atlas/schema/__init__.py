"""Public schema and immutable migration APIs for ATLAS state."""

from atlas.persistence.migrations import (
    DEFAULT_MIGRATION_RUNNER,
    MIGRATIONS,
    SCHEMA_VERSION,
    Migration,
    MigrationReport,
    MigrationRunner,
    schema_fingerprint,
)
from atlas.persistence.sqlite_schema import SQLITE_BASELINE_SCHEMA

# Preserve the historical import while making the numbered registry the owner.
CORE_SCHEMA = SQLITE_BASELINE_SCHEMA

__all__ = [
    "CORE_SCHEMA",
    "DEFAULT_MIGRATION_RUNNER",
    "MIGRATIONS",
    "Migration",
    "MigrationReport",
    "MigrationRunner",
    "SCHEMA_VERSION",
    "schema_fingerprint",
]
