"""Versioned retention policy, hold, plan, attempt, and tombstone evidence."""

from . import Migration


MIGRATION = Migration(
    version=33,
    name="reference_safe_retention_and_cleanup_evidence",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_retention_policies (
            policy_digest TEXT PRIMARY KEY CHECK (length(policy_digest) = 64 AND policy_digest NOT GLOB '*[^0-9a-f]*'),
            policy_version TEXT NOT NULL CHECK (length(policy_version) BETWEEN 3 AND 32),
            policy_json TEXT NOT NULL CHECK (length(policy_json) BETWEEN 2 AND 65536),
            deletion_enabled INTEGER NOT NULL CHECK (deletion_enabled IN (0, 1)),
            created_at TIMESTAMP NOT NULL,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64 AND record_digest NOT GLOB '*[^0-9a-f]*')
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_retention_objects (
            object_id TEXT PRIMARY KEY CHECK (length(object_id) BETWEEN 1 AND 256),
            object_kind TEXT NOT NULL CHECK (length(object_kind) BETWEEN 1 AND 256),
            provider TEXT NOT NULL CHECK (length(provider) BETWEEN 1 AND 256),
            provider_key TEXT NOT NULL CHECK (length(provider_key) BETWEEN 1 AND 4096),
            retention_class TEXT NOT NULL CHECK (retention_class IN ('authoritative_history', 'replay_critical', 'publication', 'workspace', 'cache', 'plugin_output', 'diagnostic', 'telemetry', 'unknown')),
            size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
            created_at TIMESTAMP NOT NULL,
            last_referenced_at TIMESTAMP,
            reference_count INTEGER NOT NULL CHECK (reference_count >= 0),
            lease_count INTEGER NOT NULL CHECK (lease_count >= 0),
            lifecycle_state TEXT NOT NULL CHECK (length(lifecycle_state) BETWEEN 1 AND 64),
            ownership_state TEXT NOT NULL CHECK (length(ownership_state) BETWEEN 1 AND 64),
            backup_state TEXT NOT NULL CHECK (length(backup_state) BETWEEN 1 AND 64),
            status TEXT NOT NULL CHECK (status IN ('active', 'deleting', 'deleted', 'blocked')),
            managed_root_id TEXT CHECK (managed_root_id IS NULL OR length(managed_root_id) BETWEEN 1 AND 256),
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64 AND record_digest NOT GLOB '*[^0-9a-f]*'),
            UNIQUE (provider, provider_key)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_retention_holds (
            hold_id TEXT PRIMARY KEY CHECK (length(hold_id) BETWEEN 1 AND 256),
            object_id TEXT NOT NULL REFERENCES atlas_retention_objects(object_id) ON DELETE RESTRICT,
            kind TEXT NOT NULL CHECK (kind IN ('legal', 'incident', 'replay', 'publication', 'operator')),
            reason TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 2048),
            actor TEXT NOT NULL CHECK (length(actor) BETWEEN 1 AND 256),
            created_at TIMESTAMP NOT NULL,
            released_at TIMESTAMP,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64 AND record_digest NOT GLOB '*[^0-9a-f]*'),
            CHECK (released_at IS NULL OR released_at >= created_at)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_retention_plans (
            plan_id TEXT PRIMARY KEY CHECK (length(plan_id) BETWEEN 1 AND 256),
            policy_version TEXT NOT NULL CHECK (length(policy_version) BETWEEN 3 AND 32),
            policy_digest TEXT NOT NULL REFERENCES atlas_retention_policies(policy_digest) ON DELETE RESTRICT,
            policy_json TEXT NOT NULL CHECK (length(policy_json) BETWEEN 2 AND 65536),
            created_at TIMESTAMP NOT NULL,
            actor TEXT NOT NULL CHECK (length(actor) BETWEEN 1 AND 256),
            reason TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 2048),
            status TEXT NOT NULL CHECK (status IN ('planned', 'confirmed', 'executing', 'completed', 'partial', 'blocked', 'interrupted')),
            item_count INTEGER NOT NULL CHECK (item_count >= 0),
            eligible_count INTEGER NOT NULL CHECK (eligible_count >= 0 AND eligible_count <= item_count),
            eligible_bytes INTEGER NOT NULL CHECK (eligible_bytes >= 0),
            precondition_digest TEXT NOT NULL CHECK (length(precondition_digest) = 64 AND precondition_digest NOT GLOB '*[^0-9a-f]*'),
            confirmed_at TIMESTAMP,
            confirmed_by TEXT,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64 AND record_digest NOT GLOB '*[^0-9a-f]*'),
            CHECK ((status = 'confirmed' AND confirmed_at IS NOT NULL AND confirmed_by IS NOT NULL) OR status != 'confirmed')
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_retention_plan_items (
            item_id TEXT PRIMARY KEY CHECK (length(item_id) BETWEEN 1 AND 256),
            plan_id TEXT NOT NULL REFERENCES atlas_retention_plans(plan_id) ON DELETE RESTRICT,
            object_id TEXT NOT NULL REFERENCES atlas_retention_objects(object_id) ON DELETE RESTRICT,
            decision TEXT NOT NULL CHECK (decision IN ('retain', 'eligible', 'blocked')),
            reason_code TEXT NOT NULL CHECK (length(reason_code) BETWEEN 1 AND 256),
            reason TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 2048),
            object_digest TEXT NOT NULL CHECK (length(object_digest) = 64 AND object_digest NOT GLOB '*[^0-9a-f]*'),
            hold_digest TEXT NOT NULL CHECK (length(hold_digest) = 64 AND hold_digest NOT GLOB '*[^0-9a-f]*'),
            precondition_digest TEXT NOT NULL CHECK (length(precondition_digest) = 64 AND precondition_digest NOT GLOB '*[^0-9a-f]*'),
            size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
            execution_status TEXT NOT NULL CHECK (execution_status IN ('pending', 'in_flight', 'deleted', 'already_absent', 'retained', 'blocked', 'failed', 'unknown')),
            last_attempt_id TEXT,
            tombstone_id TEXT,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64 AND record_digest NOT GLOB '*[^0-9a-f]*'),
            UNIQUE (plan_id, object_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_retention_cleanup_attempts (
            attempt_id TEXT PRIMARY KEY CHECK (length(attempt_id) BETWEEN 1 AND 256),
            plan_id TEXT NOT NULL REFERENCES atlas_retention_plans(plan_id) ON DELETE RESTRICT,
            item_id TEXT NOT NULL REFERENCES atlas_retention_plan_items(item_id) ON DELETE RESTRICT,
            object_id TEXT NOT NULL REFERENCES atlas_retention_objects(object_id) ON DELETE RESTRICT,
            attempt_number INTEGER NOT NULL CHECK (attempt_number >= 1),
            status TEXT NOT NULL CHECK (status IN ('in_flight', 'deleted', 'already_absent', 'blocked', 'failed', 'unknown')),
            started_at TIMESTAMP NOT NULL,
            finished_at TIMESTAMP,
            provider_status TEXT,
            error_code TEXT,
            error_reason TEXT,
            precondition_digest TEXT NOT NULL CHECK (length(precondition_digest) = 64 AND precondition_digest NOT GLOB '*[^0-9a-f]*'),
            tombstone_id TEXT,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64 AND record_digest NOT GLOB '*[^0-9a-f]*'),
            UNIQUE (item_id, attempt_number),
            CHECK (finished_at IS NULL OR finished_at >= started_at)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_retention_tombstones (
            tombstone_id TEXT PRIMARY KEY CHECK (length(tombstone_id) BETWEEN 1 AND 256),
            plan_id TEXT NOT NULL REFERENCES atlas_retention_plans(plan_id) ON DELETE RESTRICT,
            item_id TEXT NOT NULL REFERENCES atlas_retention_plan_items(item_id) ON DELETE RESTRICT,
            attempt_id TEXT NOT NULL REFERENCES atlas_retention_cleanup_attempts(attempt_id) ON DELETE RESTRICT,
            object_id TEXT NOT NULL REFERENCES atlas_retention_objects(object_id) ON DELETE RESTRICT,
            provider TEXT NOT NULL CHECK (length(provider) BETWEEN 1 AND 256),
            provider_key TEXT NOT NULL CHECK (length(provider_key) BETWEEN 1 AND 4096),
            status TEXT NOT NULL CHECK (status IN ('requested', 'deleted', 'already_absent', 'blocked', 'failed', 'unknown')),
            bytes_deleted INTEGER NOT NULL CHECK (bytes_deleted >= 0),
            observed_at TIMESTAMP NOT NULL,
            reason TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 2048),
            precondition_digest TEXT NOT NULL CHECK (length(precondition_digest) = 64 AND precondition_digest NOT GLOB '*[^0-9a-f]*'),
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64 AND record_digest NOT GLOB '*[^0-9a-f]*')
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_retention_objects_status ON atlas_retention_objects(status, retention_class, created_at, object_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_retention_holds_object ON atlas_retention_holds(object_id, released_at, created_at, hold_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_retention_plan_items_plan ON atlas_retention_plan_items(plan_id, execution_status, item_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_retention_attempts_item ON atlas_retention_cleanup_attempts(item_id, attempt_number)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_retention_tombstones_object ON atlas_retention_tombstones(object_id, observed_at, tombstone_id)",
        """
        CREATE TRIGGER IF NOT EXISTS atlas_retention_policies_immutable_delete
        BEFORE DELETE ON atlas_retention_policies
        BEGIN SELECT RAISE(ABORT, 'retention policies are immutable evidence'); END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_retention_objects_immutable_delete
        BEFORE DELETE ON atlas_retention_objects
        BEGIN SELECT RAISE(ABORT, 'retention objects are immutable evidence'); END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_retention_holds_immutable_delete
        BEFORE DELETE ON atlas_retention_holds
        BEGIN SELECT RAISE(ABORT, 'retention holds are immutable evidence'); END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_retention_plans_immutable_delete
        BEFORE DELETE ON atlas_retention_plans
        BEGIN SELECT RAISE(ABORT, 'retention plans are immutable evidence'); END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_retention_plan_items_immutable_delete
        BEFORE DELETE ON atlas_retention_plan_items
        BEGIN SELECT RAISE(ABORT, 'retention plan items are immutable evidence'); END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_retention_attempts_immutable_delete
        BEFORE DELETE ON atlas_retention_cleanup_attempts
        BEGIN SELECT RAISE(ABORT, 'retention cleanup attempts are immutable evidence'); END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_retention_tombstones_immutable_delete
        BEFORE DELETE ON atlas_retention_tombstones
        BEGIN SELECT RAISE(ABORT, 'retention tombstones are immutable evidence'); END
        """,
    ),
)


__all__ = ["MIGRATION"]
