"""Versioned command ledger for CLI, Python, and daemon control surfaces."""

from . import Migration

MIGRATION = Migration(
    version=31,
    name="canonical_command_ledger",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_commands (
            command_id TEXT PRIMARY KEY CHECK (length(command_id) BETWEEN 1 AND 256),
            action TEXT NOT NULL CHECK (action IN (
                'submit', 'pause', 'resume', 'cancel', 'retry', 'reconcile', 'review'
            )),
            job_id TEXT,
            scope TEXT NOT NULL CHECK (scope IN ('submission', 'job', 'phase', 'attempt')),
            phase_run_id TEXT,
            attempt_id TEXT,
            actor TEXT NOT NULL CHECK (length(actor) BETWEEN 1 AND 256),
            correlation_id TEXT NOT NULL CHECK (length(correlation_id) BETWEEN 1 AND 256),
            idempotency_key TEXT NOT NULL UNIQUE CHECK (length(idempotency_key) BETWEEN 1 AND 256),
            reason TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 1024),
            expected_state TEXT CHECK (expected_state IS NULL OR length(expected_state) BETWEEN 1 AND 256),
            expected_version INTEGER CHECK (expected_version IS NULL OR expected_version >= 0),
            payload_digest TEXT CHECK (payload_digest IS NULL OR length(payload_digest) = 64),
            requested_at TIMESTAMP NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('pending', 'applied', 'rejected', 'conflict')),
            decided_by TEXT CHECK (decided_by IS NULL OR length(decided_by) BETWEEN 1 AND 256),
            decision_reason TEXT CHECK (decision_reason IS NULL OR length(decision_reason) BETWEEN 1 AND 1024),
            result_code TEXT CHECK (result_code IS NULL OR length(result_code) BETWEEN 1 AND 256),
            result_ref TEXT CHECK (result_ref IS NULL OR length(result_ref) BETWEEN 1 AND 256),
            result_digest TEXT CHECK (result_digest IS NULL OR length(result_digest) = 64),
            decided_at TIMESTAMP,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            request_digest TEXT NOT NULL CHECK (length(request_digest) = 64),
            record_digest TEXT NOT NULL CHECK (length(record_digest) = 64),
            state_version INTEGER NOT NULL DEFAULT 0 CHECK (state_version >= 0),
            CHECK ((expected_state IS NULL) = (expected_version IS NULL)),
            CHECK (
                (scope = 'submission' AND job_id IS NULL AND phase_run_id IS NULL AND attempt_id IS NULL)
                OR (scope = 'job' AND job_id IS NOT NULL AND phase_run_id IS NULL AND attempt_id IS NULL)
                OR (scope = 'phase' AND job_id IS NOT NULL AND phase_run_id IS NOT NULL AND attempt_id IS NULL)
                OR (scope = 'attempt' AND job_id IS NOT NULL AND phase_run_id IS NOT NULL AND attempt_id IS NOT NULL)
            ),
            CHECK (
                (state = 'pending' AND decided_by IS NULL AND decision_reason IS NULL
                    AND result_code IS NULL AND result_ref IS NULL AND result_digest IS NULL AND decided_at IS NULL)
                OR (state != 'pending' AND decided_by IS NOT NULL AND decision_reason IS NOT NULL AND decided_at IS NOT NULL)
            ),
            FOREIGN KEY (job_id) REFERENCES atlas_jobs(job_id) ON DELETE CASCADE,
            FOREIGN KEY (phase_run_id, job_id)
                REFERENCES atlas_phase_runs(phase_run_id, job_id) ON DELETE CASCADE,
            FOREIGN KEY (attempt_id, phase_run_id, job_id)
                REFERENCES atlas_attempts(attempt_id, phase_run_id, job_id) ON DELETE CASCADE
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_commands_pending ON atlas_commands(state, requested_at, command_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_commands_job ON atlas_commands(job_id, requested_at, command_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_commands_target ON atlas_commands(job_id, scope, phase_run_id, attempt_id, state)",
    ),
)

__all__ = ["MIGRATION"]
