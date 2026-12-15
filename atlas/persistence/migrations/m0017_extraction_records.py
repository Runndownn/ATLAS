"""Immutable extraction-attempt records and output-manifest rows."""

from . import Migration


MIGRATION = Migration(
    version=17,
    name="immutable_extraction_records_and_output_manifests",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_extraction_records (
            extraction_id TEXT PRIMARY KEY CHECK (length(extraction_id) BETWEEN 1 AND 256),
            structural_report_id TEXT REFERENCES atlas_structural_reports(report_id) ON DELETE RESTRICT,
            plan_digest TEXT NOT NULL CHECK (length(plan_digest) = 64),
            parent_content_id TEXT REFERENCES atlas_content_identities(content_id) ON DELETE RESTRICT,
            occurrence_id TEXT REFERENCES atlas_artifact_occurrences(occurrence_id) ON DELETE RESTRICT,
            attempt_id TEXT NOT NULL,
            phase_run_id TEXT NOT NULL,
            job_id TEXT NOT NULL,
            workspace_id TEXT REFERENCES atlas_workspaces(workspace_id) ON DELETE RESTRICT,
            status TEXT NOT NULL CHECK (status IN ('planned', 'running', 'complete', 'partial', 'cancelled', 'blocked', 'failed')),
            cleanup_status TEXT NOT NULL CHECK (cleanup_status IN ('not_required', 'pending', 'complete', 'failed', 'unknown')),
            planned_members INTEGER NOT NULL CHECK (planned_members >= 0),
            members_seen INTEGER NOT NULL CHECK (members_seen >= 0),
            files_written INTEGER NOT NULL CHECK (files_written >= 0),
            bytes_written INTEGER NOT NULL CHECK (bytes_written >= 0),
            output_count INTEGER NOT NULL CHECK (output_count >= 0),
            output_manifest_digest TEXT NOT NULL CHECK (length(output_manifest_digest) = 64),
            budget_start_json TEXT NOT NULL CHECK (length(budget_start_json) BETWEEN 2 AND 65536),
            budget_end_json TEXT NOT NULL CHECK (length(budget_end_json) BETWEEN 2 AND 65536),
            error_code TEXT CHECK (error_code IS NULL OR length(error_code) BETWEEN 1 AND 128),
            error TEXT CHECK (error IS NULL OR length(error) BETWEEN 1 AND 512),
            created_at TIMESTAMP NOT NULL,
            completed_at TIMESTAMP,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64),
            FOREIGN KEY (attempt_id, phase_run_id, job_id)
                REFERENCES atlas_attempts(attempt_id, phase_run_id, job_id) ON DELETE RESTRICT,
            CHECK (completed_at IS NULL OR completed_at >= created_at),
            CHECK (status != 'complete' OR (completed_at IS NOT NULL AND error IS NULL AND cleanup_status IN ('not_required', 'complete'))),
            CHECK (status NOT IN ('partial', 'cancelled', 'blocked', 'failed') OR error IS NOT NULL),
            CHECK (status != 'complete' OR (structural_report_id IS NOT NULL AND parent_content_id IS NOT NULL AND workspace_id IS NOT NULL))
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_extraction_outputs (
            output_id TEXT PRIMARY KEY CHECK (length(output_id) BETWEEN 1 AND 256),
            extraction_id TEXT NOT NULL REFERENCES atlas_extraction_records(extraction_id) ON DELETE RESTRICT,
            ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
            output_relative_path TEXT NOT NULL CHECK (length(output_relative_path) BETWEEN 1 AND 4096),
            size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
            sha256 TEXT CHECK (sha256 IS NULL OR length(sha256) = 64),
            member_decision_id TEXT CHECK (member_decision_id IS NULL OR length(member_decision_id) BETWEEN 1 AND 256),
            member_path TEXT CHECK (member_path IS NULL OR length(member_path) BETWEEN 1 AND 4096),
            child_content_id TEXT REFERENCES atlas_content_identities(content_id) ON DELETE RESTRICT,
            derivation_id TEXT REFERENCES atlas_derivation_records(derivation_id) ON DELETE RESTRICT,
            status TEXT NOT NULL CHECK (status IN ('verified', 'partial', 'cancelled', 'blocked', 'failed')),
            error_reason TEXT CHECK (error_reason IS NULL OR length(error_reason) BETWEEN 1 AND 512),
            UNIQUE (extraction_id, ordinal),
            UNIQUE (derivation_id),
            CHECK (status != 'verified' OR (sha256 IS NOT NULL AND child_content_id = 'sha256:' || sha256 AND derivation_id IS NOT NULL AND error_reason IS NULL)),
            CHECK (status = 'verified' OR (derivation_id IS NOT NULL AND error_reason IS NOT NULL))
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_extraction_records_attempt ON atlas_extraction_records(attempt_id, created_at, extraction_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_extraction_records_parent ON atlas_extraction_records(parent_content_id, created_at, extraction_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_extraction_records_report ON atlas_extraction_records(structural_report_id, created_at, extraction_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_extraction_outputs_extraction ON atlas_extraction_outputs(extraction_id, ordinal)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_extraction_outputs_child ON atlas_extraction_outputs(child_content_id, extraction_id, ordinal)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_extraction_outputs_derivation ON atlas_extraction_outputs(derivation_id)",
        """
        CREATE TRIGGER IF NOT EXISTS atlas_extraction_records_immutable_update
        BEFORE UPDATE ON atlas_extraction_records
        BEGIN
            SELECT RAISE(ABORT, 'extraction records are immutable; append a new attempt record');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_extraction_records_immutable_delete
        BEFORE DELETE ON atlas_extraction_records
        BEGIN
            SELECT RAISE(ABORT, 'extraction records are retained evidence');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_extraction_outputs_immutable_update
        BEFORE UPDATE ON atlas_extraction_outputs
        BEGIN
            SELECT RAISE(ABORT, 'extraction output manifests are immutable');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_extraction_outputs_immutable_delete
        BEFORE DELETE ON atlas_extraction_outputs
        BEGIN
            SELECT RAISE(ABORT, 'extraction output manifests are retained evidence');
        END
        """,
    ),
)


__all__ = ["MIGRATION"]
