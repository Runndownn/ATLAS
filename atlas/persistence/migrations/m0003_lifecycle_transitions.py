"""Compare-and-set lifecycle versions, fencing epochs, and audit history."""

from . import Migration

MIGRATION = Migration(
    version=3,
    name="guarded_lifecycle_transitions",
    statements=(
        "ALTER TABLE atlas_jobs ADD COLUMN lifecycle_state TEXT NOT NULL DEFAULT 'pending'",
        "ALTER TABLE atlas_jobs ADD COLUMN state_version INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE atlas_jobs ADD COLUMN fencing_epoch INTEGER NOT NULL DEFAULT 0",
        """
        UPDATE atlas_jobs
        SET lifecycle_state = CASE status
            WHEN 'pending' THEN 'pending'
            WHEN 'running' THEN 'running'
            WHEN 'paused' THEN 'paused'
            WHEN 'completed' THEN 'succeeded'
            WHEN 'error' THEN 'failed'
            WHEN 'cancelled' THEN 'cancelled'
            ELSE 'blocked'
        END
        """,
        "ALTER TABLE atlas_phase_runs ADD COLUMN state_version INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE atlas_phase_runs ADD COLUMN fencing_epoch INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE atlas_attempts ADD COLUMN state_version INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE atlas_attempts ADD COLUMN fencing_epoch INTEGER NOT NULL DEFAULT 0",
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
          OR COALESCE(OLD.successor_attempt_id, '') != COALESCE(NEW.successor_attempt_id, '')
          OR COALESCE(OLD.successor_phase_run_id, '') != COALESCE(NEW.successor_phase_run_id, '')
          OR COALESCE(OLD.successor_job_id, '') != COALESCE(NEW.successor_job_id, '')
        BEGIN
            SELECT RAISE(ABORT, 'attempt identity is immutable; use the lifecycle coordinator');
        END
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_transition_events (
            transition_id TEXT PRIMARY KEY,
            entity TEXT NOT NULL CHECK (entity IN ('job', 'phase', 'attempt', 'control_request')),
            entity_id TEXT NOT NULL,
            job_id TEXT,
            phase_run_id TEXT,
            attempt_id TEXT,
            expected_state TEXT NOT NULL,
            requested_state TEXT NOT NULL,
            observed_state TEXT NOT NULL,
            expected_version INTEGER NOT NULL CHECK (expected_version >= 0),
            observed_version INTEGER NOT NULL CHECK (observed_version >= 0),
            resulting_version INTEGER CHECK (resulting_version IS NULL OR resulting_version >= 0),
            expected_fencing_epoch INTEGER CHECK (expected_fencing_epoch IS NULL OR expected_fencing_epoch >= 0),
            resulting_fencing_epoch INTEGER CHECK (resulting_fencing_epoch IS NULL OR resulting_fencing_epoch >= 0),
            actor TEXT NOT NULL CHECK (length(actor) BETWEEN 1 AND 128),
            reason TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 128),
            correlation_id TEXT NOT NULL CHECK (length(correlation_id) BETWEEN 1 AND 256),
            idempotency_key TEXT CHECK (idempotency_key IS NULL OR length(idempotency_key) BETWEEN 1 AND 256),
            fencing_token_digest TEXT CHECK (fencing_token_digest IS NULL OR length(fencing_token_digest) = 64),
            evidence_digest TEXT CHECK (evidence_digest IS NULL OR length(evidence_digest) = 64),
            outcome TEXT NOT NULL CHECK (outcome IN ('applied', 'rejected', 'noop')),
            error_code TEXT CHECK (error_code IS NULL OR length(error_code) BETWEEN 1 AND 128),
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_transition_events_entity ON atlas_transition_events(entity, entity_id, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_transition_events_job ON atlas_transition_events(job_id, created_at)",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_atlas_transition_idempotency ON atlas_transition_events(entity, entity_id, idempotency_key) WHERE idempotency_key IS NOT NULL",
    ),
)

__all__ = ["MIGRATION"]
