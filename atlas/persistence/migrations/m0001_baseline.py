"""Initial ATLAS schema migration; do not edit after application."""

from . import Migration

# These are the columns that existed before numbered migrations introduced
# lifecycle coordination metadata.  Recovery uses this immutable projection to
# prove that a forward migration preserved the source rows while still using
# the full current-row fingerprint for ordinary backup and restore verification.
BASELINE_DATA_COLUMNS = {
    "atlas_jobs": (
        "job_id",
        "root_id",
        "source_path",
        "phase",
        "status",
        "progress_percent",
        "error_count",
        "last_error",
        "started_at",
        "paused_at",
        "completed_at",
        "cancelled_at",
        "resumed_at",
        "created_at",
        "updated_at",
        "metadata",
    ),
    "atlas_phases": (
        "phase_id",
        "job_id",
        "phase",
        "status",
        "progress_percent",
        "started_at",
        "completed_at",
        "error",
        "created_at",
        "updated_at",
    ),
    "atlas_events": (
        "event_id",
        "job_id",
        "routing_key",
        "payload",
        "created_at",
    ),
}

MIGRATION = Migration(
    version=1,
    name="baseline_job_phase_event_state",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_jobs (
            job_id          TEXT PRIMARY KEY,
            root_id         TEXT NOT NULL,
            source_path     TEXT,
            phase           TEXT,
            status          TEXT NOT NULL,
            progress_percent REAL DEFAULT 0.0,
            error_count     INTEGER DEFAULT 0,
            last_error      TEXT,
            started_at      TIMESTAMP,
            paused_at       TIMESTAMP,
            completed_at    TIMESTAMP,
            cancelled_at    TIMESTAMP,
            resumed_at      TIMESTAMP,
            created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            metadata        TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_phases (
            phase_id          TEXT PRIMARY KEY,
            job_id            TEXT NOT NULL REFERENCES atlas_jobs(job_id) ON DELETE CASCADE,
            phase             TEXT NOT NULL,
            status            TEXT NOT NULL,
            progress_percent  REAL DEFAULT 0.0,
            started_at        TIMESTAMP,
            completed_at      TIMESTAMP,
            error             TEXT,
            created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_events (
            event_id       TEXT PRIMARY KEY,
            job_id         TEXT,
            routing_key    TEXT NOT NULL,
            payload        TEXT NOT NULL,
            created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_phases_job ON atlas_phases(job_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_events_job ON atlas_events(job_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_events_created ON atlas_events(created_at)",
    ),
)

__all__ = ["BASELINE_DATA_COLUMNS", "MIGRATION"]
