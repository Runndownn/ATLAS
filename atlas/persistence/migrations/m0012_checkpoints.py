"""Immutable reference-based checkpoints and resume decision evidence."""

from . import Migration

MIGRATION = Migration(
    version=12,
    name="immutable_checkpoints_and_resume_decisions",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_checkpoints (
            checkpoint_id TEXT PRIMARY KEY CHECK (length(checkpoint_id) BETWEEN 1 AND 256),
            job_id TEXT NOT NULL,
            phase_run_id TEXT NOT NULL,
            attempt_id TEXT NOT NULL,
            phase TEXT NOT NULL CHECK (length(phase) BETWEEN 1 AND 256),
            operation TEXT NOT NULL CHECK (length(operation) BETWEEN 1 AND 256),
            phase_version TEXT NOT NULL CHECK (length(phase_version) BETWEEN 1 AND 256),
            operation_version TEXT NOT NULL CHECK (length(operation_version) BETWEEN 1 AND 256),
            input_version TEXT NOT NULL CHECK (length(input_version) BETWEEN 1 AND 256),
            config_version TEXT NOT NULL CHECK (length(config_version) BETWEEN 1 AND 256),
            policy_version TEXT NOT NULL CHECK (length(policy_version) BETWEEN 1 AND 256),
            input_digest TEXT NOT NULL CHECK (length(input_digest) = 64),
            config_digest TEXT NOT NULL CHECK (length(config_digest) = 64),
            policy_digest TEXT NOT NULL CHECK (length(policy_digest) = 64),
            cursor_json TEXT NOT NULL CHECK (json_valid(cursor_json) AND json_type(cursor_json) = 'object'),
            output_refs_json TEXT NOT NULL CHECK (json_valid(output_refs_json) AND json_type(output_refs_json) = 'array'),
            safe_point_class TEXT NOT NULL CHECK (safe_point_class IN ('none', 'item', 'batch', 'phase_boundary', 'terminal')),
            backend_id TEXT NOT NULL CHECK (length(backend_id) BETWEEN 1 AND 256),
            plugin_version TEXT NOT NULL CHECK (length(plugin_version) BETWEEN 1 AND 256),
            fencing_epoch INTEGER NOT NULL CHECK (fencing_epoch >= 0),
            predecessor_checkpoint_id TEXT,
            created_at TIMESTAMP NOT NULL,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            integrity_digest TEXT NOT NULL CHECK (length(integrity_digest) = 64),
            UNIQUE (checkpoint_id, job_id, phase_run_id, attempt_id),
            UNIQUE (integrity_digest),
            FOREIGN KEY (phase_run_id, job_id)
                REFERENCES atlas_phase_runs(phase_run_id, job_id) ON DELETE RESTRICT,
            FOREIGN KEY (attempt_id, phase_run_id, job_id)
                REFERENCES atlas_attempts(attempt_id, phase_run_id, job_id) ON DELETE RESTRICT,
            FOREIGN KEY (predecessor_checkpoint_id, job_id, phase_run_id, attempt_id)
                REFERENCES atlas_checkpoints(checkpoint_id, job_id, phase_run_id, attempt_id) ON DELETE RESTRICT
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_checkpoints_execution ON atlas_checkpoints(job_id, phase, created_at DESC, checkpoint_id DESC)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_checkpoints_attempt ON atlas_checkpoints(attempt_id, created_at DESC)",
        """
        CREATE TABLE IF NOT EXISTS atlas_checkpoint_supersessions (
            checkpoint_id TEXT PRIMARY KEY REFERENCES atlas_checkpoints(checkpoint_id) ON DELETE RESTRICT,
            superseded_by_id TEXT NOT NULL REFERENCES atlas_checkpoints(checkpoint_id) ON DELETE RESTRICT,
            reason TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 1024),
            recorded_at TIMESTAMP NOT NULL,
            record_digest TEXT NOT NULL CHECK (length(record_digest) = 64),
            UNIQUE (superseded_by_id),
            CHECK (checkpoint_id != superseded_by_id)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_checkpoint_supersessions_successor ON atlas_checkpoint_supersessions(superseded_by_id)",
        """
        CREATE TABLE IF NOT EXISTS atlas_checkpoint_decisions (
            record_digest TEXT PRIMARY KEY CHECK (length(record_digest) = 64),
            checkpoint_id TEXT NOT NULL REFERENCES atlas_checkpoints(checkpoint_id) ON DELETE RESTRICT,
            decision TEXT NOT NULL CHECK (decision IN ('resume', 'retry_attempt', 'restart_phase', 'block', 'reject')),
            reason TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 1024),
            evaluated_at TIMESTAMP NOT NULL,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0')
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_checkpoint_decisions_checkpoint ON atlas_checkpoint_decisions(checkpoint_id, evaluated_at DESC)",
        """
        CREATE TRIGGER IF NOT EXISTS atlas_checkpoints_immutable_update
        BEFORE UPDATE ON atlas_checkpoints
        BEGIN
            SELECT RAISE(ABORT, 'checkpoints are immutable');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_checkpoints_immutable_delete
        BEFORE DELETE ON atlas_checkpoints
        BEGIN
            SELECT RAISE(ABORT, 'checkpoints are retained evidence and cannot be deleted');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_checkpoint_decisions_append_only_update
        BEFORE UPDATE ON atlas_checkpoint_decisions
        BEGIN
            SELECT RAISE(ABORT, 'checkpoint decisions are append-only');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_checkpoint_decisions_append_only_delete
        BEFORE DELETE ON atlas_checkpoint_decisions
        BEGIN
            SELECT RAISE(ABORT, 'checkpoint decisions are retained evidence and cannot be deleted');
        END
        """,
    ),
)

__all__ = ["MIGRATION"]
