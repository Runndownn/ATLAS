"""Durable attempt-owned workspace lifecycle and quota state."""

from . import Migration

MIGRATION = Migration(
    version=13,
    name="durable_attempt_owned_workspaces",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_workspaces (
            workspace_id TEXT PRIMARY KEY CHECK (length(workspace_id) BETWEEN 1 AND 256),
            job_id TEXT NOT NULL,
            phase_id TEXT NOT NULL CHECK (length(phase_id) BETWEEN 1 AND 256),
            phase_run_id TEXT NOT NULL,
            attempt_id TEXT NOT NULL,
            root_path TEXT NOT NULL UNIQUE CHECK (length(root_path) BETWEEN 1 AND 4096),
            quota_bytes INTEGER NOT NULL CHECK (quota_bytes > 0),
            quota_files INTEGER NOT NULL CHECK (quota_files > 0),
            permissions_mode INTEGER NOT NULL CHECK (permissions_mode = 448),
            provider TEXT NOT NULL CHECK (provider = 'local-fs'),
            manifest_digest TEXT NOT NULL CHECK (length(manifest_digest) = 64),
            status TEXT NOT NULL CHECK (status IN ('CREATED', 'ACTIVE', 'SEALED', 'CLEANUP_PENDING', 'CLEANED', 'ORPHANED', 'BLOCKED')),
            usage_bytes INTEGER NOT NULL CHECK (usage_bytes >= 0),
            usage_files INTEGER NOT NULL CHECK (usage_files >= 0),
            created_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP NOT NULL,
            sealed_at TIMESTAMP,
            cleaned_at TIMESTAMP,
            status_reason TEXT CHECK (status_reason IS NULL OR length(status_reason) BETWEEN 1 AND 1024),
            root_device INTEGER NOT NULL CHECK (root_device >= 0),
            root_inode INTEGER NOT NULL CHECK (root_inode >= 0),
            state_version INTEGER NOT NULL CHECK (state_version >= 0),
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64),
            UNIQUE (attempt_id),
            FOREIGN KEY (phase_run_id, job_id)
                REFERENCES atlas_phase_runs(phase_run_id, job_id) ON DELETE RESTRICT,
            FOREIGN KEY (attempt_id, phase_run_id, job_id)
                REFERENCES atlas_attempts(attempt_id, phase_run_id, job_id) ON DELETE RESTRICT
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_workspaces_status ON atlas_workspaces(status, updated_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_workspaces_attempt ON atlas_workspaces(attempt_id)",
        """
        CREATE TRIGGER IF NOT EXISTS atlas_workspaces_no_delete
        BEFORE DELETE ON atlas_workspaces
        BEGIN
            SELECT RAISE(ABORT, 'workspace lifecycle records are retained evidence and cannot be deleted');
        END
        """,
    ),
)

__all__ = ["MIGRATION"]
