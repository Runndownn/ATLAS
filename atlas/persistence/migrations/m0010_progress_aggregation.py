"""Persist the aggregation semantics selected for current progress."""

from . import Migration

MIGRATION = Migration(
    version=10,
    name="progress_aggregation_semantics",
    statements=(
        "ALTER TABLE atlas_progress_current ADD COLUMN aggregation TEXT NOT NULL DEFAULT 'monotonic_max' CHECK (aggregation IN ('monotonic_max', 'weighted_phase'))",
    ),
)

__all__ = ["MIGRATION"]
