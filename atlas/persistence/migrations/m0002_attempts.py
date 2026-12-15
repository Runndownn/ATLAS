"""Durable phase-run, attempt, and append-only outcome schema."""

from . import Migration

MIGRATION = Migration(
    version=2,
    name="phase_runs_attempts_and_outcomes",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_phase_runs (
            phase_run_id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL REFERENCES atlas_jobs(job_id) ON DELETE CASCADE,
            phase TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('pending', 'running', 'retry_wait', 'waiting_review', 'succeeded', 'failed', 'cancelled', 'skipped', 'blocked', 'degraded')),
            ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
            input_digest TEXT NOT NULL CHECK (length(input_digest) BETWEEN 1 AND 128),
            config_digest TEXT NOT NULL CHECK (length(config_digest) BETWEEN 1 AND 128),
            policy_digest TEXT NOT NULL CHECK (length(policy_digest) BETWEEN 1 AND 128),
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            started_at TIMESTAMP,
            ended_at TIMESTAMP,
            error_class TEXT CHECK (error_class IS NULL OR length(error_class) <= 128),
            checkpoint_ref TEXT CHECK (checkpoint_ref IS NULL OR length(checkpoint_ref) <= 128),
            result_digest TEXT CHECK (result_digest IS NULL OR length(result_digest) <= 128),
            predecessor_phase_run_id TEXT,
            predecessor_job_id TEXT,
            successor_phase_run_id TEXT,
            successor_job_id TEXT,
            UNIQUE (phase_run_id, job_id),
            UNIQUE (job_id, ordinal),
            CHECK ((predecessor_phase_run_id IS NULL) = (predecessor_job_id IS NULL)),
            CHECK ((successor_phase_run_id IS NULL) = (successor_job_id IS NULL)),
            FOREIGN KEY (predecessor_phase_run_id, predecessor_job_id)
                REFERENCES atlas_phase_runs(phase_run_id, job_id),
            FOREIGN KEY (successor_phase_run_id, successor_job_id)
                REFERENCES atlas_phase_runs(phase_run_id, job_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_attempts (
            attempt_id TEXT PRIMARY KEY,
            phase_run_id TEXT NOT NULL,
            job_id TEXT NOT NULL,
            ordinal INTEGER NOT NULL CHECK (ordinal >= 1),
            state TEXT NOT NULL CHECK (state IN ('ready', 'running', 'succeeded', 'failed', 'timed_out', 'cancelled', 'abandoned')),
            backend_id TEXT NOT NULL CHECK (length(backend_id) BETWEEN 1 AND 256),
            plugin_id TEXT CHECK (plugin_id IS NULL OR length(plugin_id) <= 256),
            plugin_version TEXT CHECK (plugin_version IS NULL OR length(plugin_version) <= 256),
            fencing_token TEXT NOT NULL CHECK (length(fencing_token) BETWEEN 1 AND 256),
            input_digest TEXT NOT NULL CHECK (length(input_digest) BETWEEN 1 AND 128),
            config_digest TEXT NOT NULL CHECK (length(config_digest) BETWEEN 1 AND 128),
            policy_digest TEXT NOT NULL CHECK (length(policy_digest) BETWEEN 1 AND 128),
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            started_at TIMESTAMP,
            ended_at TIMESTAMP,
            predecessor_attempt_id TEXT,
            predecessor_phase_run_id TEXT,
            predecessor_job_id TEXT,
            successor_attempt_id TEXT,
            successor_phase_run_id TEXT,
            successor_job_id TEXT,
            UNIQUE (attempt_id, phase_run_id, job_id),
            UNIQUE (phase_run_id, ordinal),
            UNIQUE (fencing_token),
            CHECK ((predecessor_attempt_id IS NULL) = (predecessor_phase_run_id IS NULL) AND (predecessor_attempt_id IS NULL) = (predecessor_job_id IS NULL)),
            CHECK ((successor_attempt_id IS NULL) = (successor_phase_run_id IS NULL) AND (successor_attempt_id IS NULL) = (successor_job_id IS NULL)),
            FOREIGN KEY (phase_run_id, job_id)
                REFERENCES atlas_phase_runs(phase_run_id, job_id) ON DELETE CASCADE,
            FOREIGN KEY (predecessor_attempt_id, predecessor_phase_run_id, predecessor_job_id)
                REFERENCES atlas_attempts(attempt_id, phase_run_id, job_id),
            FOREIGN KEY (successor_attempt_id, successor_phase_run_id, successor_job_id)
                REFERENCES atlas_attempts(attempt_id, phase_run_id, job_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_attempt_outcomes (
            outcome_id TEXT PRIMARY KEY,
            attempt_id TEXT NOT NULL,
            phase_run_id TEXT NOT NULL,
            job_id TEXT NOT NULL,
            sequence INTEGER NOT NULL CHECK (sequence >= 1),
            state TEXT NOT NULL CHECK (state IN ('ready', 'running', 'succeeded', 'failed', 'timed_out', 'cancelled', 'abandoned')),
            recorded_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            outcome_class TEXT CHECK (outcome_class IS NULL OR length(outcome_class) <= 128),
            error_class TEXT CHECK (error_class IS NULL OR length(error_class) <= 128),
            error_digest TEXT CHECK (error_digest IS NULL OR length(error_digest) <= 128),
            checkpoint_ref TEXT CHECK (checkpoint_ref IS NULL OR length(checkpoint_ref) <= 128),
            work_digest TEXT CHECK (work_digest IS NULL OR length(work_digest) <= 128),
            result_digest TEXT CHECK (result_digest IS NULL OR length(result_digest) <= 128),
            evidence_digest TEXT CHECK (evidence_digest IS NULL OR length(evidence_digest) <= 128),
            UNIQUE (attempt_id, sequence),
            FOREIGN KEY (attempt_id, phase_run_id, job_id)
                REFERENCES atlas_attempts(attempt_id, phase_run_id, job_id) ON DELETE CASCADE
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_phase_runs_job ON atlas_phase_runs(job_id, ordinal)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_attempts_phase_run ON atlas_attempts(phase_run_id, ordinal)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_attempts_job ON atlas_attempts(job_id, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_attempt_outcomes_attempt ON atlas_attempt_outcomes(attempt_id, sequence)",
        """
        CREATE TRIGGER IF NOT EXISTS atlas_attempts_immutable_update
        BEFORE UPDATE ON atlas_attempts
        BEGIN
            SELECT RAISE(ABORT, 'attempt identity is immutable; append an outcome instead');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_attempt_outcomes_append_only_update
        BEFORE UPDATE ON atlas_attempt_outcomes
        BEGIN
            SELECT RAISE(ABORT, 'attempt outcomes are append-only');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_attempt_outcomes_append_only_delete
        BEFORE DELETE ON atlas_attempt_outcomes
        BEGIN
            SELECT RAISE(ABORT, 'attempt outcomes are append-only');
        END
        """,
        """
        CREATE VIEW IF NOT EXISTS atlas_phase_run_compat AS
        SELECT
            phase_run_id AS phase_id,
            job_id,
            phase,
            CASE state
                WHEN 'succeeded' THEN 'completed'
                WHEN 'degraded' THEN 'completed'
                WHEN 'failed' THEN 'error'
                WHEN 'blocked' THEN 'blocked'
                WHEN 'cancelled' THEN 'cancelled'
                WHEN 'skipped' THEN 'skipped'
                ELSE state
            END AS status,
            CASE
                WHEN state IN ('succeeded', 'degraded', 'skipped') THEN 100.0
                ELSE 0.0
            END AS progress_percent,
            started_at,
            ended_at AS completed_at,
            error_class AS error,
            created_at,
            ended_at AS updated_at
        FROM atlas_phase_runs
        """,
    ),
)

__all__ = ["MIGRATION"]
