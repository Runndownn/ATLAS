"""Append-only coordinator evidence for accepted and rejected work results."""

from . import Migration


MIGRATION = Migration(
    version=19,
    name="work_result_acceptance_evidence",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_work_result_evidence (
            evidence_id TEXT PRIMARY KEY CHECK (length(evidence_id) BETWEEN 1 AND 256),
            work_id TEXT NOT NULL CHECK (length(work_id) BETWEEN 1 AND 256),
            spec_digest TEXT NOT NULL CHECK (length(spec_digest) = 64 AND spec_digest NOT GLOB '*[^0-9a-f]*'),
            result_digest TEXT NOT NULL CHECK (length(result_digest) = 64 AND result_digest NOT GLOB '*[^0-9a-f]*'),
            attempt_id TEXT,
            phase_run_id TEXT,
            job_id TEXT,
            fencing_token TEXT NOT NULL CHECK (length(fencing_token) BETWEEN 1 AND 256),
            status TEXT NOT NULL CHECK (length(status) BETWEEN 1 AND 128),
            accepted INTEGER NOT NULL CHECK (accepted IN (0, 1)),
            validation_code TEXT NOT NULL CHECK (length(validation_code) BETWEEN 1 AND 128),
            validation_issues_json TEXT NOT NULL CHECK (json_valid(validation_issues_json) AND json_type(validation_issues_json) = 'array'),
            result_payload_json TEXT NOT NULL CHECK (json_valid(result_payload_json) AND json_type(result_payload_json) = 'object'),
            transition_id TEXT CHECK (transition_id IS NULL OR length(transition_id) BETWEEN 1 AND 256),
            recorded_at TIMESTAMP NOT NULL,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            evidence_digest TEXT NOT NULL UNIQUE CHECK (length(evidence_digest) = 64 AND evidence_digest NOT GLOB '*[^0-9a-f]*'),
            UNIQUE (work_id, result_digest),
            FOREIGN KEY (attempt_id, phase_run_id, job_id)
                REFERENCES atlas_attempts(attempt_id, phase_run_id, job_id) ON DELETE RESTRICT
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_work_result_evidence_attempt ON atlas_work_result_evidence(attempt_id, recorded_at, evidence_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_work_result_evidence_work ON atlas_work_result_evidence(work_id, recorded_at, evidence_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_work_result_evidence_validation ON atlas_work_result_evidence(accepted, validation_code, recorded_at)",
        """
        CREATE TRIGGER IF NOT EXISTS atlas_work_result_evidence_immutable_update
        BEFORE UPDATE ON atlas_work_result_evidence
        BEGIN
            SELECT RAISE(ABORT, 'work-result evidence is immutable; append a new observation');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_work_result_evidence_immutable_delete
        BEFORE DELETE ON atlas_work_result_evidence
        BEGIN
            SELECT RAISE(ABORT, 'work-result evidence is retained and cannot be deleted');
        END
        """,
    ),
)


__all__ = ["MIGRATION"]
