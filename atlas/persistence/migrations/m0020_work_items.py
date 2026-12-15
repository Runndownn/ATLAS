"""Durable phase-local work plans, items, claims, and dependency edges."""

from . import Migration


MIGRATION = Migration(
    version=20,
    name="phase_work_items_and_claims",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_work_item_plans (
            phase_run_id TEXT PRIMARY KEY CHECK (length(phase_run_id) BETWEEN 1 AND 256),
            job_id TEXT NOT NULL CHECK (length(job_id) BETWEEN 1 AND 256),
            phase TEXT NOT NULL CHECK (length(phase) BETWEEN 1 AND 128),
            plan_digest TEXT NOT NULL UNIQUE CHECK (length(plan_digest) = 64 AND plan_digest NOT GLOB '*[^0-9a-f]*'),
            plan_json TEXT NOT NULL CHECK (json_valid(plan_json) AND json_type(plan_json) = 'object'),
            barrier_json TEXT NOT NULL CHECK (json_valid(barrier_json) AND json_type(barrier_json) = 'object'),
            created_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP NOT NULL,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            FOREIGN KEY (phase_run_id, job_id)
                REFERENCES atlas_phase_runs(phase_run_id, job_id) ON DELETE RESTRICT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_work_items (
            work_item_id TEXT PRIMARY KEY CHECK (length(work_item_id) BETWEEN 3 AND 256),
            phase_run_id TEXT NOT NULL CHECK (length(phase_run_id) BETWEEN 1 AND 256),
            job_id TEXT NOT NULL CHECK (length(job_id) BETWEEN 1 AND 256),
            ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
            item_digest TEXT NOT NULL CHECK (length(item_digest) = 64 AND item_digest NOT GLOB '*[^0-9a-f]*'),
            item_json TEXT NOT NULL CHECK (json_valid(item_json) AND json_type(item_json) = 'object'),
            state TEXT NOT NULL CHECK (state IN ('pending', 'ready', 'running', 'succeeded', 'failed', 'timed_out', 'cancelled', 'skipped', 'blocked')),
            required INTEGER NOT NULL CHECK (required IN (0, 1)),
            attempt_id TEXT,
            claim_owner TEXT,
            claim_token TEXT,
            claim_expires_at TIMESTAMP,
            state_version INTEGER NOT NULL DEFAULT 0 CHECK (state_version >= 0),
            fencing_epoch INTEGER NOT NULL DEFAULT 0 CHECK (fencing_epoch >= 0),
            attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
            result_ref TEXT,
            result_digest TEXT CHECK (result_digest IS NULL OR (length(result_digest) = 64 AND result_digest NOT GLOB '*[^0-9a-f]*')),
            created_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP NOT NULL,
            UNIQUE (phase_run_id, ordinal),
            FOREIGN KEY (phase_run_id, job_id)
                REFERENCES atlas_phase_runs(phase_run_id, job_id) ON DELETE RESTRICT,
            CHECK ((result_ref IS NULL) = (result_digest IS NULL)),
            CHECK ((claim_owner IS NULL AND claim_token IS NULL AND claim_expires_at IS NULL)
                   OR (claim_owner IS NOT NULL AND claim_token IS NOT NULL AND claim_expires_at IS NOT NULL)),
            CHECK (state <> 'running' OR (attempt_id IS NOT NULL AND claim_owner IS NOT NULL AND claim_token IS NOT NULL))
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_work_item_dependencies (
            work_item_id TEXT NOT NULL,
            dependency_id TEXT NOT NULL,
            PRIMARY KEY (work_item_id, dependency_id),
            FOREIGN KEY (work_item_id) REFERENCES atlas_work_items(work_item_id) ON DELETE CASCADE,
            FOREIGN KEY (dependency_id) REFERENCES atlas_work_items(work_item_id) ON DELETE RESTRICT,
            CHECK (work_item_id <> dependency_id)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_work_items_phase_state ON atlas_work_items(phase_run_id, state, ordinal, work_item_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_work_items_job_state ON atlas_work_items(job_id, state, ordinal, work_item_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_work_items_claim_expiry ON atlas_work_items(state, claim_expires_at, work_item_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_work_item_dependencies_dependency ON atlas_work_item_dependencies(dependency_id, work_item_id)",
        """
        CREATE TRIGGER IF NOT EXISTS atlas_work_items_identity_guard
        BEFORE UPDATE OF phase_run_id, job_id, ordinal, item_digest ON atlas_work_items
        BEGIN
            SELECT RAISE(ABORT, 'work-item planning identity is immutable');
        END
        """,
    ),
)


__all__ = ["MIGRATION"]
