"""Immutable parent-to-child materialization lineage evidence."""

from . import Migration

MIGRATION = Migration(
    version=14,
    name="immutable_materialization_derivation_records",
    statements=(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_atlas_workspaces_workspace_attempt ON atlas_workspaces(workspace_id, attempt_id)",
        """
        CREATE TABLE IF NOT EXISTS atlas_derivation_records (
            derivation_id TEXT PRIMARY KEY CHECK (length(derivation_id) BETWEEN 1 AND 256),
            parent_content_id TEXT NOT NULL REFERENCES atlas_content_identities(content_id) ON DELETE RESTRICT,
            structural_report_id TEXT NOT NULL CHECK (length(structural_report_id) BETWEEN 1 AND 128),
            occurrence_id TEXT NOT NULL REFERENCES atlas_artifact_occurrences(occurrence_id) ON DELETE RESTRICT,
            attempt_id TEXT NOT NULL,
            phase_run_id TEXT NOT NULL,
            job_id TEXT NOT NULL,
            workspace_id TEXT NOT NULL,
            size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
            disposition TEXT NOT NULL CHECK (disposition IN ('verified', 'failed', 'partial', 'cancelled', 'rejected', 'cleanup_pending')),
            member_decision_id TEXT CHECK (member_decision_id IS NULL OR length(member_decision_id) BETWEEN 1 AND 256),
            member_path TEXT CHECK (member_path IS NULL OR length(member_path) BETWEEN 1 AND 4096),
            output_relative_path TEXT CHECK (output_relative_path IS NULL OR length(output_relative_path) BETWEEN 1 AND 4096),
            child_content_id TEXT REFERENCES atlas_content_identities(content_id) ON DELETE RESTRICT,
            error_reason TEXT CHECK (error_reason IS NULL OR length(error_reason) BETWEEN 1 AND 256),
            created_at TIMESTAMP NOT NULL,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64),
            CHECK (
                disposition != 'verified'
                OR (member_decision_id IS NOT NULL AND member_path IS NOT NULL
                    AND output_relative_path IS NOT NULL AND child_content_id IS NOT NULL
                    AND error_reason IS NULL)
            ),
            CHECK (disposition = 'verified' OR error_reason IS NOT NULL),
            FOREIGN KEY (attempt_id, phase_run_id, job_id)
                REFERENCES atlas_attempts(attempt_id, phase_run_id, job_id) ON DELETE RESTRICT,
            FOREIGN KEY (workspace_id, attempt_id)
                REFERENCES atlas_workspaces(workspace_id, attempt_id) ON DELETE RESTRICT
        )
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_atlas_derivation_member_attempt
        ON atlas_derivation_records(
            attempt_id,
            structural_report_id,
            COALESCE(member_decision_id, ''),
            COALESCE(output_relative_path, '')
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_derivation_parent ON atlas_derivation_records(parent_content_id, created_at, derivation_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_derivation_child ON atlas_derivation_records(child_content_id, created_at, derivation_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_derivation_occurrence ON atlas_derivation_records(occurrence_id, created_at, derivation_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_derivation_attempt ON atlas_derivation_records(attempt_id, created_at, derivation_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_derivation_workspace ON atlas_derivation_records(workspace_id, created_at, derivation_id)",
        """
        CREATE TRIGGER IF NOT EXISTS atlas_derivation_records_immutable_update
        BEFORE UPDATE ON atlas_derivation_records
        BEGIN
            SELECT RAISE(ABORT, 'derivation records are immutable; append a new attempt');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_derivation_records_immutable_delete
        BEFORE DELETE ON atlas_derivation_records
        BEGIN
            SELECT RAISE(ABORT, 'derivation records are retained evidence and cannot be deleted');
        END
        """,
    ),
)

__all__ = ["MIGRATION"]
