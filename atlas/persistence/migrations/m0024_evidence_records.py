"""Typed evidence records, immutable citations, and supersession history."""

from . import Migration


MIGRATION = Migration(
    version=24,
    name="evidence_records_and_immutable_citations",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_evidence_records (
            evidence_id TEXT PRIMARY KEY CHECK (length(evidence_id) = 64 AND evidence_id NOT GLOB '*[^0-9a-f]*'),
            identity_digest TEXT NOT NULL UNIQUE CHECK (length(identity_digest) = 64 AND identity_digest NOT GLOB '*[^0-9a-f]*'),
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            subject_kind TEXT NOT NULL CHECK (length(subject_kind) BETWEEN 1 AND 128),
            subject_ref TEXT NOT NULL CHECK (length(subject_ref) BETWEEN 1 AND 1024),
            evidence_type TEXT NOT NULL CHECK (evidence_type IN (
                'deterministic_observation', 'structural_validation',
                'extraction_verification', 'analyzer_corroboration',
                'policy_evaluation', 'external_verification'
            )),
            summary TEXT NOT NULL CHECK (length(summary) BETWEEN 1 AND 16384),
            assertion_json TEXT NOT NULL CHECK (length(assertion_json) BETWEEN 2 AND 49152),
            confidence TEXT NOT NULL CHECK (length(confidence) BETWEEN 1 AND 128),
            verifier_id TEXT NOT NULL CHECK (length(verifier_id) BETWEEN 1 AND 128),
            verifier_version TEXT NOT NULL CHECK (length(verifier_version) BETWEEN 1 AND 32),
            config_digest TEXT NOT NULL CHECK (length(config_digest) = 64 AND config_digest NOT GLOB '*[^0-9a-f]*'),
            policy_digest TEXT NOT NULL CHECK (length(policy_digest) = 64 AND policy_digest NOT GLOB '*[^0-9a-f]*'),
            provenance_complete INTEGER NOT NULL CHECK (provenance_complete = 1),
            status TEXT NOT NULL CHECK (status IN ('active', 'revoked', 'expired')),
            observed_at TIMESTAMP NOT NULL,
            recorded_at TIMESTAMP NOT NULL,
            expires_at TIMESTAMP,
            supersedes_evidence_id TEXT REFERENCES atlas_evidence_records(evidence_id) ON DELETE RESTRICT,
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64 AND record_digest NOT GLOB '*[^0-9a-f]*'),
            CHECK (evidence_id = identity_digest),
            CHECK (supersedes_evidence_id IS NULL OR supersedes_evidence_id != evidence_id),
            CHECK (recorded_at >= observed_at),
            CHECK (expires_at IS NULL OR expires_at > observed_at)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_evidence_citations (
            evidence_id TEXT NOT NULL REFERENCES atlas_evidence_records(evidence_id) ON DELETE RESTRICT,
            ordinal INTEGER NOT NULL CHECK (ordinal >= 0 AND ordinal < 128),
            source_kind TEXT NOT NULL CHECK (source_kind IN (
                'content_identity', 'finding', 'structural_report',
                'extraction_record', 'external_authority'
            )),
            source_ref TEXT NOT NULL CHECK (length(source_ref) BETWEEN 1 AND 1024),
            source_record_digest TEXT NOT NULL CHECK (length(source_record_digest) = 64 AND source_record_digest NOT GLOB '*[^0-9a-f]*'),
            source_schema_version TEXT NOT NULL CHECK (length(source_schema_version) BETWEEN 1 AND 32),
            authority_id TEXT,
            authority_label TEXT,
            authority_observed_at TIMESTAMP,
            PRIMARY KEY (evidence_id, ordinal),
            UNIQUE (evidence_id, source_kind, source_ref, source_record_digest),
            CHECK (
                (source_kind = 'external_authority'
                 AND authority_id IS NOT NULL
                 AND authority_label IS NOT NULL
                 AND authority_observed_at IS NOT NULL)
                OR
                (source_kind <> 'external_authority'
                 AND authority_id IS NULL
                 AND authority_label IS NULL
                 AND authority_observed_at IS NULL)
            )
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_evidence_subject ON atlas_evidence_records(subject_kind, subject_ref, observed_at, evidence_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_evidence_status ON atlas_evidence_records(status, observed_at, evidence_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_evidence_supersedes ON atlas_evidence_records(supersedes_evidence_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_evidence_citations_source ON atlas_evidence_citations(source_kind, source_ref, source_record_digest)",
        """
        CREATE TRIGGER IF NOT EXISTS atlas_evidence_records_immutable_update
        BEFORE UPDATE ON atlas_evidence_records
        BEGIN
            SELECT RAISE(ABORT, 'evidence records are immutable; append a superseding or revocation record');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_evidence_records_immutable_delete
        BEFORE DELETE ON atlas_evidence_records
        BEGIN
            SELECT RAISE(ABORT, 'evidence records are retained history');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_evidence_citations_immutable_update
        BEFORE UPDATE ON atlas_evidence_citations
        BEGIN
            SELECT RAISE(ABORT, 'evidence citations are immutable');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_evidence_citations_immutable_delete
        BEFORE DELETE ON atlas_evidence_citations
        BEGIN
            SELECT RAISE(ABORT, 'evidence citations are retained');
        END
        """,
    ),
)


__all__ = ["MIGRATION"]
