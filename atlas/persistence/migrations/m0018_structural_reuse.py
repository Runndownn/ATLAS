"""Exact-key structural-report reuse provenance and capability bindings."""

from . import Migration


MIGRATION = Migration(
    version=18,
    name="exact_structural_reuse_provenance",
    statements=(
        "ALTER TABLE atlas_structural_reports ADD COLUMN deterministic INTEGER NOT NULL DEFAULT 1 CHECK (deterministic IN (0, 1))",
        "ALTER TABLE atlas_structural_reports ADD COLUMN capability_version TEXT NOT NULL DEFAULT '1.0' CHECK (length(capability_version) BETWEEN 1 AND 128)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_structural_reports_reuse_binding ON atlas_structural_reports(parent_content_id, inspector_name, inspector_version, operation_version, config_digest, policy_digest, schema_version, deterministic, capability_version, created_at, report_id)",
        """
        CREATE TABLE IF NOT EXISTS atlas_structural_reuse_records (
            reuse_id TEXT PRIMARY KEY CHECK (length(reuse_id) = 64),
            report_id TEXT NOT NULL REFERENCES atlas_structural_reports(report_id) ON DELETE RESTRICT,
            reuse_key TEXT NOT NULL CHECK (length(reuse_key) = 64),
            parent_content_id TEXT NOT NULL REFERENCES atlas_content_identities(content_id) ON DELETE RESTRICT,
            inspector_name TEXT NOT NULL CHECK (length(inspector_name) BETWEEN 1 AND 128),
            inspector_version TEXT NOT NULL CHECK (length(inspector_version) BETWEEN 1 AND 128),
            operation_version TEXT NOT NULL CHECK (length(operation_version) BETWEEN 1 AND 128),
            config_digest TEXT NOT NULL CHECK (length(config_digest) = 64),
            policy_digest TEXT NOT NULL CHECK (length(policy_digest) = 64),
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            deterministic INTEGER NOT NULL CHECK (deterministic IN (0, 1)),
            capability_version TEXT NOT NULL CHECK (length(capability_version) BETWEEN 1 AND 128),
            occurrence_id TEXT NOT NULL REFERENCES atlas_artifact_occurrences(occurrence_id) ON DELETE RESTRICT,
            generation_id TEXT NOT NULL REFERENCES atlas_intake_generations(generation_id) ON DELETE RESTRICT,
            source_root_id TEXT NOT NULL REFERENCES atlas_source_roots(source_root_id) ON DELETE RESTRICT,
            job_id TEXT NOT NULL,
            phase_run_id TEXT NOT NULL,
            attempt_id TEXT NOT NULL,
            used_at TIMESTAMP NOT NULL,
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64),
            FOREIGN KEY (attempt_id, phase_run_id, job_id)
                REFERENCES atlas_attempts(attempt_id, phase_run_id, job_id) ON DELETE RESTRICT,
            CHECK (deterministic = 1)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_structural_reuse_report ON atlas_structural_reuse_records(report_id, used_at, reuse_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_structural_reuse_attempt ON atlas_structural_reuse_records(attempt_id, used_at, reuse_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_structural_reuse_key ON atlas_structural_reuse_records(reuse_key, used_at, reuse_id)",
        """
        CREATE TRIGGER IF NOT EXISTS atlas_structural_reuse_records_immutable_update
        BEFORE UPDATE ON atlas_structural_reuse_records
        BEGIN
            SELECT RAISE(ABORT, 'structural reuse provenance is immutable');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_structural_reuse_records_immutable_delete
        BEFORE DELETE ON atlas_structural_reuse_records
        BEGIN
            SELECT RAISE(ABORT, 'structural reuse provenance is retained evidence');
        END
        """,
    ),
)


__all__ = ["MIGRATION"]
