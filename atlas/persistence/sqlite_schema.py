"""Compatibility view of the immutable baseline migration.

The numbered migration is the only schema owner.  This module remains so
older imports of ``SQLITE_BASELINE_SCHEMA`` continue to work during the
compatibility window.
"""

from atlas.persistence.migrations.m0001_baseline import MIGRATION

SQLITE_BASELINE_SCHEMA = ";\n".join(statement.strip().rstrip(";") for statement in MIGRATION.statements) + ";\n"

__all__ = ["SQLITE_BASELINE_SCHEMA"]
