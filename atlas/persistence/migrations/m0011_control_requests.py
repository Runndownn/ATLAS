"""Durable idempotent control requests and safe-point acknowledgements."""

from . import Migration

MIGRATION = Migration(
    version=11,
    name="durable_control_requests",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_control_requests (
            request_id TEXT PRIMARY KEY CHECK (length(request_id) BETWEEN 1 AND 256),
            job_id TEXT NOT NULL REFERENCES atlas_jobs(job_id) ON DELETE CASCADE,
            action TEXT NOT NULL CHECK (action IN ('pause', 'resume', 'cancel')),
            scope TEXT NOT NULL CHECK (scope IN ('job', 'phase', 'attempt')),
            phase_run_id TEXT,
            attempt_id TEXT,
            actor TEXT NOT NULL CHECK (length(actor) BETWEEN 1 AND 256),
            correlation_id TEXT NOT NULL CHECK (length(correlation_id) BETWEEN 1 AND 256),
            idempotency_key TEXT NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 256),
            reason TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 1024),
            expected_state TEXT CHECK (expected_state IS NULL OR length(expected_state) BETWEEN 1 AND 256),
            expected_version INTEGER CHECK (expected_version IS NULL OR expected_version >= 0),
            requested_at TIMESTAMP NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('pending', 'applied', 'rejected', 'superseded')),
            decided_by TEXT CHECK (decided_by IS NULL OR length(decided_by) BETWEEN 1 AND 256),
            decision_reason TEXT CHECK (decision_reason IS NULL OR length(decision_reason) BETWEEN 1 AND 1024),
            decided_at TIMESTAMP,
            checkpoint_ref TEXT CHECK (checkpoint_ref IS NULL OR length(checkpoint_ref) BETWEEN 1 AND 256),
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            request_digest TEXT NOT NULL CHECK (length(request_digest) = 64),
            record_digest TEXT NOT NULL CHECK (length(record_digest) = 64),
            state_version INTEGER NOT NULL DEFAULT 0 CHECK (state_version >= 0),
            CHECK ((expected_state IS NULL) = (expected_version IS NULL)),
            CHECK ((scope = 'job' AND phase_run_id IS NULL AND attempt_id IS NULL)
                OR (scope = 'phase' AND phase_run_id IS NOT NULL AND attempt_id IS NULL)
                OR (scope = 'attempt' AND phase_run_id IS NOT NULL AND attempt_id IS NOT NULL)),
            CHECK ((state = 'pending' AND decided_by IS NULL AND decision_reason IS NULL AND decided_at IS NULL AND checkpoint_ref IS NULL)
                OR (state != 'pending' AND decided_by IS NOT NULL AND decision_reason IS NOT NULL AND decided_at IS NOT NULL)),
            UNIQUE (job_id, idempotency_key),
            FOREIGN KEY (phase_run_id, job_id)
                REFERENCES atlas_phase_runs(phase_run_id, job_id) ON DELETE CASCADE,
            FOREIGN KEY (attempt_id, phase_run_id, job_id)
                REFERENCES atlas_attempts(attempt_id, phase_run_id, job_id) ON DELETE CASCADE
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_control_requests_pending ON atlas_control_requests(job_id, state, requested_at, request_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_control_requests_target ON atlas_control_requests(job_id, scope, phase_run_id, attempt_id, state)",
    ),
)

__all__ = ["MIGRATION"]
