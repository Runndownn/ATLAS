"""Persist operation idempotency reservations and restart-safe retry schedules."""

from . import Migration


MIGRATION = Migration(
    version=28,
    name="recovery_policy_idempotency_and_retry_schedules",
    statements=(
        "DROP TRIGGER IF EXISTS atlas_attempts_immutable_update",
        """
        CREATE TRIGGER atlas_attempts_immutable_update
        BEFORE UPDATE ON atlas_attempts
        WHEN OLD.attempt_id != NEW.attempt_id
          OR OLD.phase_run_id != NEW.phase_run_id
          OR OLD.job_id != NEW.job_id
          OR OLD.ordinal != NEW.ordinal
          OR OLD.backend_id != NEW.backend_id
          OR COALESCE(OLD.plugin_id, '') != COALESCE(NEW.plugin_id, '')
          OR COALESCE(OLD.plugin_version, '') != COALESCE(NEW.plugin_version, '')
          OR OLD.fencing_token != NEW.fencing_token
          OR OLD.input_digest != NEW.input_digest
          OR OLD.config_digest != NEW.config_digest
          OR OLD.policy_digest != NEW.policy_digest
          OR OLD.created_at != NEW.created_at
          OR COALESCE(OLD.predecessor_attempt_id, '') != COALESCE(NEW.predecessor_attempt_id, '')
          OR COALESCE(OLD.predecessor_phase_run_id, '') != COALESCE(NEW.predecessor_phase_run_id, '')
          OR COALESCE(OLD.predecessor_job_id, '') != COALESCE(NEW.predecessor_job_id, '')
        BEGIN
            SELECT RAISE(ABORT, 'attempt identity is immutable; use the lifecycle coordinator');
        END
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_idempotency_records (
            idempotency_key TEXT PRIMARY KEY CHECK (length(idempotency_key) BETWEEN 1 AND 128),
            operation_id TEXT NOT NULL CHECK (length(operation_id) BETWEEN 1 AND 256),
            operation_version TEXT NOT NULL CHECK (length(operation_version) BETWEEN 1 AND 32),
            identity_digest TEXT NOT NULL CHECK (length(identity_digest) = 64 AND identity_digest NOT GLOB '*[^0-9a-f]*'),
            owner_id TEXT NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 256),
            status TEXT NOT NULL CHECK (status IN ('reserved', 'completed')),
            result_digest TEXT CHECK (result_digest IS NULL OR (length(result_digest) = 64 AND result_digest NOT GLOB '*[^0-9a-f]*')),
            result_json TEXT,
            semantics_id TEXT CHECK (semantics_id IS NULL OR length(semantics_id) BETWEEN 1 AND 128),
            semantics_version TEXT CHECK (semantics_version IS NULL OR length(semantics_version) BETWEEN 1 AND 32),
            semantics_digest TEXT CHECK (semantics_digest IS NULL OR (length(semantics_digest) = 64 AND semantics_digest NOT GLOB '*[^0-9a-f]*')),
            policy_id TEXT CHECK (policy_id IS NULL OR length(policy_id) BETWEEN 1 AND 128),
            policy_version TEXT CHECK (policy_version IS NULL OR length(policy_version) BETWEEN 1 AND 32),
            policy_digest TEXT CHECK (policy_digest IS NULL OR (length(policy_digest) = 64 AND policy_digest NOT GLOB '*[^0-9a-f]*')),
            created_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP NOT NULL,
            lease_expires_at TIMESTAMP,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            record_digest TEXT NOT NULL CHECK (length(record_digest) = 64 AND record_digest NOT GLOB '*[^0-9a-f]*'),
            CHECK (status != 'completed' OR result_digest IS NOT NULL)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_idempotency_operation ON atlas_idempotency_records(operation_id, operation_version, updated_at)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_idempotency_leases ON atlas_idempotency_records(status, lease_expires_at)",
        """
        CREATE TABLE IF NOT EXISTS atlas_retry_schedules (
            schedule_id TEXT PRIMARY KEY CHECK (length(schedule_id) BETWEEN 1 AND 256),
            job_id TEXT NOT NULL REFERENCES atlas_jobs(job_id) ON DELETE CASCADE,
            phase_run_id TEXT NOT NULL,
            predecessor_attempt_id TEXT NOT NULL,
            successor_attempt_id TEXT,
            operation_id TEXT NOT NULL CHECK (length(operation_id) BETWEEN 1 AND 256),
            attempt_number INTEGER NOT NULL CHECK (attempt_number >= 1),
            idempotency_key TEXT NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 128),
            checkpoint_ref TEXT CHECK (checkpoint_ref IS NULL OR length(checkpoint_ref) BETWEEN 1 AND 128),
            reason_code TEXT NOT NULL CHECK (length(reason_code) BETWEEN 1 AND 128),
            error_code TEXT NOT NULL CHECK (length(error_code) BETWEEN 1 AND 128),
            error_digest TEXT NOT NULL CHECK (length(error_digest) = 64 AND error_digest NOT GLOB '*[^0-9a-f]*'),
            policy_id TEXT NOT NULL CHECK (length(policy_id) BETWEEN 1 AND 128),
            policy_version TEXT NOT NULL CHECK (length(policy_version) BETWEEN 1 AND 32),
            policy_digest TEXT NOT NULL CHECK (length(policy_digest) = 64 AND policy_digest NOT GLOB '*[^0-9a-f]*'),
            semantics_id TEXT CHECK (semantics_id IS NULL OR length(semantics_id) BETWEEN 1 AND 128),
            semantics_version TEXT CHECK (semantics_version IS NULL OR length(semantics_version) BETWEEN 1 AND 32),
            semantics_digest TEXT CHECK (semantics_digest IS NULL OR (length(semantics_digest) = 64 AND semantics_digest NOT GLOB '*[^0-9a-f]*')),
            next_eligible_at TIMESTAMP NOT NULL,
            deadline_at TIMESTAMP NOT NULL,
            attempt_deadline_at TIMESTAMP NOT NULL,
            delay_seconds REAL NOT NULL CHECK (delay_seconds >= 0),
            state TEXT NOT NULL CHECK (state IN ('scheduled', 'claimed', 'cancelled', 'completed', 'exhausted')),
            claimed_by TEXT CHECK (claimed_by IS NULL OR length(claimed_by) BETWEEN 1 AND 256),
            claimed_at TIMESTAMP,
            created_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP NOT NULL,
            decision_digest TEXT NOT NULL CHECK (length(decision_digest) = 64 AND decision_digest NOT GLOB '*[^0-9a-f]*'),
            record_digest TEXT NOT NULL CHECK (length(record_digest) = 64 AND record_digest NOT GLOB '*[^0-9a-f]*'),
            UNIQUE (schedule_id, job_id),
            UNIQUE (predecessor_attempt_id, attempt_number, policy_digest),
            FOREIGN KEY (phase_run_id, job_id)
                REFERENCES atlas_phase_runs(phase_run_id, job_id) ON DELETE CASCADE,
            FOREIGN KEY (predecessor_attempt_id, phase_run_id, job_id)
                REFERENCES atlas_attempts(attempt_id, phase_run_id, job_id) ON DELETE CASCADE,
            FOREIGN KEY (successor_attempt_id, phase_run_id, job_id)
                REFERENCES atlas_attempts(attempt_id, phase_run_id, job_id) ON DELETE CASCADE
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_retry_schedules_due ON atlas_retry_schedules(state, next_eligible_at, schedule_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_retry_schedules_phase ON atlas_retry_schedules(phase_run_id, attempt_number)",
    ),
)


__all__ = ["MIGRATION"]
