"""Durable normalized analyzer findings and typed relationship edges."""

from . import Migration


MIGRATION = Migration(
    version=23,
    name="analysis_findings_and_typed_relationships",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_analysis_findings (
            finding_id TEXT PRIMARY KEY CHECK (length(finding_id) = 64 AND finding_id NOT GLOB '*[^0-9a-f]*'),
            identity_digest TEXT NOT NULL UNIQUE CHECK (length(identity_digest) = 64 AND identity_digest NOT GLOB '*[^0-9a-f]*'),
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            job_id TEXT NOT NULL REFERENCES atlas_jobs(job_id) ON DELETE RESTRICT,
            phase_run_id TEXT NOT NULL,
            attempt_id TEXT NOT NULL,
            input_content_ref TEXT NOT NULL REFERENCES atlas_content_identities(content_id) ON DELETE RESTRICT,
            subject_kind TEXT NOT NULL CHECK (subject_kind IN ('content', 'derived_artifact', 'occurrence', 'external')),
            subject_ref TEXT NOT NULL CHECK (length(subject_ref) BETWEEN 1 AND 1024),
            predicate TEXT NOT NULL CHECK (length(predicate) BETWEEN 1 AND 128),
            value_json TEXT NOT NULL CHECK (length(value_json) BETWEEN 2 AND 49152),
            observation TEXT NOT NULL CHECK (length(observation) BETWEEN 1 AND 16384),
            analyzer_id TEXT NOT NULL CHECK (length(analyzer_id) BETWEEN 1 AND 128),
            analyzer_version TEXT NOT NULL CHECK (length(analyzer_version) BETWEEN 1 AND 32),
            output_schema_version TEXT NOT NULL CHECK (length(output_schema_version) BETWEEN 1 AND 32),
            config_digest TEXT NOT NULL CHECK (length(config_digest) = 64 AND config_digest NOT GLOB '*[^0-9a-f]*'),
            policy_digest TEXT NOT NULL CHECK (length(policy_digest) = 64 AND policy_digest NOT GLOB '*[^0-9a-f]*'),
            registry_digest TEXT NOT NULL CHECK (length(registry_digest) = 64 AND registry_digest NOT GLOB '*[^0-9a-f]*'),
            source_ref TEXT NOT NULL CHECK (length(source_ref) BETWEEN 1 AND 1024),
            source_occurrence_id TEXT REFERENCES atlas_artifact_occurrences(occurrence_id) ON DELETE RESTRICT,
            severity TEXT NOT NULL CHECK (length(severity) BETWEEN 1 AND 128),
            confidence TEXT NOT NULL CHECK (length(confidence) BETWEEN 1 AND 128),
            evidence_type TEXT NOT NULL CHECK (length(evidence_type) BETWEEN 1 AND 128),
            status TEXT NOT NULL CHECK (status IN ('observed', 'unverified', 'superseded', 'invalidated')),
            authority TEXT NOT NULL CHECK (authority = 'none'),
            legacy INTEGER NOT NULL CHECK (legacy IN (0, 1)),
            observed_at TIMESTAMP NOT NULL,
            recorded_at TIMESTAMP NOT NULL,
            supersedes_finding_id TEXT REFERENCES atlas_analysis_findings(finding_id) ON DELETE RESTRICT,
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64 AND record_digest NOT GLOB '*[^0-9a-f]*'),
            FOREIGN KEY (attempt_id, phase_run_id, job_id)
                REFERENCES atlas_attempts(attempt_id, phase_run_id, job_id) ON DELETE RESTRICT,
            CHECK (finding_id = identity_digest),
            CHECK (supersedes_finding_id IS NULL OR supersedes_finding_id != finding_id),
            CHECK (recorded_at >= observed_at),
            CHECK (legacy = 0 OR status = 'unverified')
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_analysis_finding_relationships (
            finding_id TEXT NOT NULL REFERENCES atlas_analysis_findings(finding_id) ON DELETE RESTRICT,
            ordinal INTEGER NOT NULL CHECK (ordinal >= 0 AND ordinal < 256),
            relation TEXT NOT NULL CHECK (length(relation) BETWEEN 1 AND 128),
            target_kind TEXT NOT NULL CHECK (length(target_kind) BETWEEN 1 AND 128),
            target_ref TEXT NOT NULL CHECK (length(target_ref) BETWEEN 1 AND 1024),
            PRIMARY KEY (finding_id, ordinal),
            UNIQUE (finding_id, relation, target_kind, target_ref)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_analysis_findings_content ON atlas_analysis_findings(input_content_ref, observed_at, finding_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_analysis_findings_attempt ON atlas_analysis_findings(attempt_id, observed_at, finding_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_analysis_findings_occurrence ON atlas_analysis_findings(source_occurrence_id, observed_at, finding_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_analysis_findings_subject ON atlas_analysis_findings(subject_kind, subject_ref, observed_at, finding_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_analysis_findings_status ON atlas_analysis_findings(status, observed_at, finding_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_analysis_finding_relationships_target ON atlas_analysis_finding_relationships(target_kind, target_ref, finding_id)",
        """
        CREATE TRIGGER IF NOT EXISTS atlas_analysis_findings_immutable_update
        BEFORE UPDATE ON atlas_analysis_findings
        BEGIN
            SELECT RAISE(ABORT, 'analysis findings are immutable; append a superseding finding');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_analysis_findings_immutable_delete
        BEFORE DELETE ON atlas_analysis_findings
        BEGIN
            SELECT RAISE(ABORT, 'analysis findings are retained observations');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_analysis_finding_relationships_immutable_update
        BEFORE UPDATE ON atlas_analysis_finding_relationships
        BEGIN
            SELECT RAISE(ABORT, 'analysis finding relationships are immutable');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_analysis_finding_relationships_immutable_delete
        BEFORE DELETE ON atlas_analysis_finding_relationships
        BEGIN
            SELECT RAISE(ABORT, 'analysis finding relationships are retained');
        END
        """,
    ),
)


__all__ = ["MIGRATION"]
