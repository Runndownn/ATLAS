"""Persist one immutable startup-recovery decision per nonterminal attempt."""

from . import Migration


MIGRATION = Migration(
    version=29,
    name="startup_recovery_decisions",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_recovery_decisions (
            decision_id TEXT PRIMARY KEY CHECK (length(decision_id) BETWEEN 1 AND 256),
            job_id TEXT NOT NULL REFERENCES atlas_jobs(job_id) ON DELETE CASCADE,
            phase_run_id TEXT NOT NULL,
            attempt_id TEXT NOT NULL,
            phase TEXT NOT NULL CHECK (length(phase) BETWEEN 1 AND 256),
            phase_state TEXT NOT NULL CHECK (length(phase_state) BETWEEN 1 AND 64),
            attempt_state TEXT NOT NULL CHECK (length(attempt_state) BETWEEN 1 AND 64),
            operation_id TEXT NOT NULL CHECK (length(operation_id) BETWEEN 1 AND 128),
            operation_semantics_id TEXT NOT NULL CHECK (length(operation_semantics_id) BETWEEN 1 AND 128),
            operation_semantics_version TEXT NOT NULL CHECK (length(operation_semantics_version) BETWEEN 1 AND 32),
            operation_semantics_digest TEXT NOT NULL CHECK (length(operation_semantics_digest) = 64 AND operation_semantics_digest NOT GLOB '*[^0-9a-f]*'),
            policy_id TEXT NOT NULL CHECK (length(policy_id) BETWEEN 1 AND 128),
            policy_version TEXT NOT NULL CHECK (length(policy_version) BETWEEN 1 AND 32),
            policy_digest TEXT NOT NULL CHECK (length(policy_digest) = 64 AND policy_digest NOT GLOB '*[^0-9a-f]*'),
            disposition TEXT NOT NULL CHECK (disposition IN ('resume', 'retry', 'reconciliation_required', 'blocked', 'paused', 'cancelled')),
            reason_code TEXT NOT NULL CHECK (length(reason_code) BETWEEN 1 AND 128),
            reason TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 2048),
            evidence_refs_json TEXT NOT NULL,
            effect_boundary TEXT NOT NULL CHECK (effect_boundary IN ('none', 'checkpoint', 'workspace', 'idempotency', 'outbox', 'publication', 'unknown')),
            next_action TEXT NOT NULL CHECK (length(next_action) BETWEEN 1 AND 2048),
            checkpoint_ref TEXT,
            startup_generation TEXT NOT NULL CHECK (length(startup_generation) BETWEEN 1 AND 128),
            evaluated_at TIMESTAMP NOT NULL,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            decision_digest TEXT NOT NULL CHECK (length(decision_digest) = 64 AND decision_digest NOT GLOB '*[^0-9a-f]*'),
            UNIQUE (attempt_id),
            FOREIGN KEY (phase_run_id, job_id)
                REFERENCES atlas_phase_runs(phase_run_id, job_id) ON DELETE CASCADE,
            FOREIGN KEY (attempt_id, phase_run_id, job_id)
                REFERENCES atlas_attempts(attempt_id, phase_run_id, job_id) ON DELETE CASCADE
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_recovery_decisions_job ON atlas_recovery_decisions(job_id, evaluated_at, decision_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_recovery_decisions_disposition ON atlas_recovery_decisions(disposition, evaluated_at, decision_id)",
    ),
)


__all__ = ["MIGRATION"]
