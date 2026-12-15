"""Evidence-bound promotion decisions and one-current-decision heads."""

from . import Migration


MIGRATION = Migration(
    version=25,
    name="evidence_bound_promotion_decisions",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_promotion_decisions (
            decision_id TEXT PRIMARY KEY CHECK (length(decision_id) = 64 AND decision_id NOT GLOB '*[^0-9a-f]*'),
            identity_digest TEXT NOT NULL UNIQUE CHECK (length(identity_digest) = 64 AND identity_digest NOT GLOB '*[^0-9a-f]*'),
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            job_id TEXT NOT NULL REFERENCES atlas_jobs(job_id) ON DELETE RESTRICT,
            phase_run_id TEXT,
            attempt_id TEXT,
            subject_kind TEXT NOT NULL CHECK (length(subject_kind) BETWEEN 1 AND 128),
            subject_ref TEXT NOT NULL CHECK (length(subject_ref) BETWEEN 1 AND 1024),
            policy_scope TEXT NOT NULL CHECK (policy_scope IN ('local_index', 'knowledge_publication', 'external_publication')),
            evidence_set_digest TEXT NOT NULL CHECK (length(evidence_set_digest) = 64 AND evidence_set_digest NOT GLOB '*[^0-9a-f]*'),
            policy_id TEXT NOT NULL CHECK (length(policy_id) BETWEEN 1 AND 128),
            policy_version TEXT NOT NULL CHECK (length(policy_version) BETWEEN 1 AND 32),
            policy_digest TEXT NOT NULL CHECK (length(policy_digest) = 64 AND policy_digest NOT GLOB '*[^0-9a-f]*'),
            actor_type TEXT NOT NULL CHECK (actor_type IN ('human', 'local_policy', 'external_authority')),
            actor_id TEXT NOT NULL CHECK (length(actor_id) BETWEEN 1 AND 256),
            decision TEXT NOT NULL CHECK (decision IN ('approve', 'reject', 'hold')),
            reason_code TEXT NOT NULL CHECK (length(reason_code) BETWEEN 1 AND 128),
            reason TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 2048),
            lifecycle_version INTEGER NOT NULL CHECK (lifecycle_version >= 0),
            command_id TEXT NOT NULL UNIQUE CHECK (length(command_id) BETWEEN 1 AND 256),
            decided_at TIMESTAMP NOT NULL,
            valid_until TIMESTAMP,
            supersedes_decision_id TEXT REFERENCES atlas_promotion_decisions(decision_id) ON DELETE RESTRICT,
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64 AND record_digest NOT GLOB '*[^0-9a-f]*'),
            FOREIGN KEY (phase_run_id, job_id)
                REFERENCES atlas_phase_runs(phase_run_id, job_id) ON DELETE RESTRICT,
            FOREIGN KEY (attempt_id, phase_run_id, job_id)
                REFERENCES atlas_attempts(attempt_id, phase_run_id, job_id) ON DELETE RESTRICT,
            CHECK (decision_id = identity_digest),
            CHECK (attempt_id IS NULL OR phase_run_id IS NOT NULL),
            CHECK (supersedes_decision_id IS NULL OR supersedes_decision_id != decision_id),
            CHECK (valid_until IS NULL OR valid_until > decided_at)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_promotion_decision_heads (
            subject_kind TEXT NOT NULL CHECK (length(subject_kind) BETWEEN 1 AND 128),
            subject_ref TEXT NOT NULL CHECK (length(subject_ref) BETWEEN 1 AND 1024),
            policy_id TEXT NOT NULL CHECK (length(policy_id) BETWEEN 1 AND 128),
            policy_scope TEXT NOT NULL CHECK (policy_scope IN ('local_index', 'knowledge_publication', 'external_publication')),
            decision_id TEXT NOT NULL UNIQUE REFERENCES atlas_promotion_decisions(decision_id) ON DELETE RESTRICT,
            lifecycle_version INTEGER NOT NULL CHECK (lifecycle_version >= 0),
            updated_at TIMESTAMP NOT NULL,
            PRIMARY KEY (subject_kind, subject_ref, policy_id, policy_scope)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_promotion_decisions_subject ON atlas_promotion_decisions(subject_kind, subject_ref, policy_id, policy_scope, decided_at, decision_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_promotion_decisions_job ON atlas_promotion_decisions(job_id, decided_at, decision_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_promotion_decisions_supersedes ON atlas_promotion_decisions(supersedes_decision_id)",
        """
        CREATE TRIGGER IF NOT EXISTS atlas_promotion_decisions_immutable_update
        BEFORE UPDATE ON atlas_promotion_decisions
        BEGIN
            SELECT RAISE(ABORT, 'promotion decisions are immutable; append a superseding decision');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_promotion_decisions_immutable_delete
        BEFORE DELETE ON atlas_promotion_decisions
        BEGIN
            SELECT RAISE(ABORT, 'promotion decisions are retained history');
        END
        """,
    ),
)


__all__ = ["MIGRATION"]
