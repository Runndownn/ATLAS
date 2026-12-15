"""Durable current progress and projection metadata."""

from . import Migration

MIGRATION = Migration(
    version=9,
    name="durable_progress_current_and_job_projection",
    statements=(
        "ALTER TABLE atlas_jobs ADD COLUMN progress_sequence INTEGER NOT NULL DEFAULT 0 CHECK (progress_sequence >= 0)",
        "ALTER TABLE atlas_jobs ADD COLUMN progress_generation INTEGER NOT NULL DEFAULT 0 CHECK (progress_generation >= 0)",
        "ALTER TABLE atlas_jobs ADD COLUMN progress_updated_at TIMESTAMP",
        """
        CREATE TABLE IF NOT EXISTS atlas_progress_current (
            phase_run_id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL,
            attempt_id TEXT NOT NULL,
            retry_generation INTEGER NOT NULL DEFAULT 0 CHECK (retry_generation >= 0),
            sequence INTEGER NOT NULL CHECK (sequence >= 1),
            percent REAL NOT NULL CHECK (percent >= 0.0 AND percent <= 100.0),
            units_completed INTEGER NOT NULL CHECK (units_completed >= 0),
            units_total INTEGER CHECK (units_total IS NULL OR units_total >= 0),
            message_code TEXT CHECK (message_code IS NULL OR length(message_code) BETWEEN 1 AND 128),
            message TEXT NOT NULL DEFAULT '' CHECK (length(message) <= 512),
            resource_counters TEXT NOT NULL DEFAULT '{}',
            history_sample_ref TEXT CHECK (history_sample_ref IS NULL OR length(history_sample_ref) BETWEEN 1 AND 256),
            observed_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP NOT NULL,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            UNIQUE (phase_run_id, job_id),
            FOREIGN KEY (phase_run_id, job_id)
                REFERENCES atlas_phase_runs(phase_run_id, job_id) ON DELETE CASCADE,
            FOREIGN KEY (attempt_id, phase_run_id, job_id)
                REFERENCES atlas_attempts(attempt_id, phase_run_id, job_id) ON DELETE CASCADE
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_progress_current_job ON atlas_progress_current(job_id, phase_run_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_progress_current_updated ON atlas_progress_current(updated_at)",
    ),
)

__all__ = ["MIGRATION"]
