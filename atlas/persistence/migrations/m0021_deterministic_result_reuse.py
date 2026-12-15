"""Exact-key deterministic result index and current-attempt reuse evidence."""

from . import Migration


MIGRATION = Migration(
    version=21,
    name="deterministic_result_reuse",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_deterministic_result_index (
            result_id TEXT PRIMARY KEY CHECK (length(result_id) = 64),
            reuse_key TEXT NOT NULL CHECK (length(reuse_key) = 64),
            key_json TEXT NOT NULL CHECK (length(key_json) BETWEEN 2 AND 1048576),
            result_digest TEXT NOT NULL CHECK (length(result_digest) = 64),
            output_refs_json TEXT NOT NULL CHECK (length(output_refs_json) BETWEEN 2 AND 16777216),
            findings_json TEXT NOT NULL CHECK (length(findings_json) BETWEEN 2 AND 16777216),
            report_ids_json TEXT NOT NULL CHECK (length(report_ids_json) BETWEEN 2 AND 1048576),
            source_work_id TEXT NOT NULL CHECK (length(source_work_id) BETWEEN 1 AND 256),
            source_attempt_id TEXT NOT NULL REFERENCES atlas_attempts(attempt_id) ON DELETE RESTRICT,
            integrity_status TEXT NOT NULL CHECK (integrity_status IN ('verified', 'invalidated', 'incident')),
            invalidation_reason TEXT,
            created_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP NOT NULL,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64),
            UNIQUE (reuse_key, result_digest),
            CHECK (updated_at >= created_at),
            CHECK (
                (integrity_status = 'verified' AND invalidation_reason IS NULL)
                OR (integrity_status IN ('invalidated', 'incident') AND invalidation_reason IS NOT NULL)
            )
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_deterministic_result_key ON atlas_deterministic_result_index(reuse_key, integrity_status, created_at, result_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_deterministic_result_digest ON atlas_deterministic_result_index(result_digest, result_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_deterministic_result_attempt ON atlas_deterministic_result_index(source_attempt_id, created_at, result_id)",
        """
        CREATE TABLE IF NOT EXISTS atlas_deterministic_reuse_decisions (
            reuse_id TEXT PRIMARY KEY CHECK (length(reuse_id) = 64),
            reuse_key TEXT NOT NULL CHECK (length(reuse_key) = 64),
            key_json TEXT NOT NULL CHECK (length(key_json) BETWEEN 2 AND 1048576),
            result_id TEXT REFERENCES atlas_deterministic_result_index(result_id) ON DELETE RESTRICT,
            job_id TEXT NOT NULL,
            phase_run_id TEXT NOT NULL,
            attempt_id TEXT NOT NULL,
            work_id TEXT NOT NULL CHECK (length(work_id) BETWEEN 1 AND 256),
            decision TEXT NOT NULL CHECK (decision IN ('reused', 'miss', 'ineligible', 'invalid')),
            reason TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 512),
            recorded_at TIMESTAMP NOT NULL,
            evidence_digest TEXT NOT NULL UNIQUE CHECK (length(evidence_digest) = 64),
            FOREIGN KEY (attempt_id, phase_run_id, job_id)
                REFERENCES atlas_attempts(attempt_id, phase_run_id, job_id) ON DELETE RESTRICT,
            CHECK ((decision = 'reused' AND result_id IS NOT NULL) OR (decision <> 'reused'))
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_deterministic_decisions_key ON atlas_deterministic_reuse_decisions(reuse_key, recorded_at, reuse_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_deterministic_decisions_result ON atlas_deterministic_reuse_decisions(result_id, recorded_at, reuse_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_deterministic_decisions_attempt ON atlas_deterministic_reuse_decisions(attempt_id, recorded_at, reuse_id)",
        """
        CREATE TRIGGER IF NOT EXISTS atlas_deterministic_result_index_immutable_delete
        BEFORE DELETE ON atlas_deterministic_result_index
        BEGIN
            SELECT RAISE(ABORT, 'deterministic result evidence is retained');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_deterministic_reuse_decisions_immutable_update
        BEFORE UPDATE ON atlas_deterministic_reuse_decisions
        BEGIN
            SELECT RAISE(ABORT, 'deterministic reuse decisions are immutable');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_deterministic_reuse_decisions_immutable_delete
        BEFORE DELETE ON atlas_deterministic_reuse_decisions
        BEGIN
            SELECT RAISE(ABORT, 'deterministic reuse decisions are retained evidence');
        END
        """,
    ),
)


__all__ = ["MIGRATION"]
