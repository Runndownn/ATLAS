"""Durable hierarchical resource-budget policy, reservation, and usage state."""

from . import Migration


MIGRATION = Migration(
    version=22,
    name="resource_budget_authority",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_resource_budget_policies (
            scope_kind TEXT NOT NULL CHECK (length(scope_kind) BETWEEN 1 AND 128),
            scope_id TEXT NOT NULL CHECK (length(scope_id) BETWEEN 1 AND 256),
            parent_scope_kind TEXT,
            parent_scope_id TEXT,
            limits_json TEXT NOT NULL CHECK (json_valid(limits_json) AND json_type(limits_json) = 'array' AND length(limits_json) BETWEEN 2 AND 1048576),
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            policy_digest TEXT NOT NULL UNIQUE CHECK (length(policy_digest) = 64 AND policy_digest NOT GLOB '*[^0-9a-f]*'),
            updated_at TIMESTAMP NOT NULL,
            PRIMARY KEY (scope_kind, scope_id),
            CHECK ((parent_scope_kind IS NULL AND parent_scope_id IS NULL) OR (parent_scope_kind IS NOT NULL AND parent_scope_id IS NOT NULL)),
            CHECK (parent_scope_kind IS NULL OR length(parent_scope_kind) BETWEEN 1 AND 128),
            CHECK (parent_scope_id IS NULL OR length(parent_scope_id) BETWEEN 1 AND 256),
            FOREIGN KEY (parent_scope_kind, parent_scope_id)
                REFERENCES atlas_resource_budget_policies(scope_kind, scope_id) ON DELETE RESTRICT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_resource_budget_state (
            scope_kind TEXT NOT NULL,
            scope_id TEXT NOT NULL,
            dimension TEXT NOT NULL CHECK (length(dimension) BETWEEN 1 AND 128),
            soft_limit REAL,
            hard_limit REAL,
            enforcement TEXT NOT NULL CHECK (enforcement IN ('enforced', 'advisory', 'unavailable')),
            reserved REAL NOT NULL DEFAULT 0 CHECK (reserved >= 0),
            used REAL NOT NULL DEFAULT 0 CHECK (used >= 0),
            reservation_count INTEGER NOT NULL DEFAULT 0 CHECK (reservation_count >= 0),
            updated_at TIMESTAMP NOT NULL,
            version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
            PRIMARY KEY (scope_kind, scope_id, dimension),
            FOREIGN KEY (scope_kind, scope_id)
                REFERENCES atlas_resource_budget_policies(scope_kind, scope_id) ON DELETE RESTRICT,
            CHECK (soft_limit IS NULL OR soft_limit >= 0),
            CHECK (hard_limit IS NULL OR hard_limit >= 0),
            CHECK (soft_limit IS NULL OR hard_limit IS NULL OR soft_limit <= hard_limit)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_resource_budget_reservations (
            reservation_id TEXT PRIMARY KEY CHECK (length(reservation_id) = 64 AND reservation_id NOT GLOB '*[^0-9a-f]*'),
            idempotency_key TEXT NOT NULL UNIQUE CHECK (length(idempotency_key) BETWEEN 1 AND 512),
            owner_id TEXT NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 256),
            operation_id TEXT NOT NULL CHECK (length(operation_id) BETWEEN 1 AND 256),
            scopes_json TEXT NOT NULL CHECK (json_valid(scopes_json) AND json_type(scopes_json) = 'array' AND length(scopes_json) BETWEEN 2 AND 1048576),
            requested_json TEXT NOT NULL CHECK (json_valid(requested_json) AND json_type(requested_json) = 'object' AND length(requested_json) BETWEEN 2 AND 1048576),
            state TEXT NOT NULL CHECK (state IN ('active', 'committed', 'released', 'expired', 'abandoned', 'exceeded')),
            reserved_at TIMESTAMP NOT NULL,
            expires_at TIMESTAMP NOT NULL,
            used_json TEXT NOT NULL CHECK (json_valid(used_json) AND json_type(used_json) = 'object' AND length(used_json) BETWEEN 2 AND 1048576),
            violation_code TEXT CHECK (violation_code IS NULL OR length(violation_code) BETWEEN 1 AND 128),
            updated_at TIMESTAMP NOT NULL,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64 AND record_digest NOT GLOB '*[^0-9a-f]*'),
            CHECK (expires_at > reserved_at),
            CHECK (updated_at >= reserved_at)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_resource_budget_reservations_state_expiry ON atlas_resource_budget_reservations(state, expires_at, reservation_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_resource_budget_reservations_owner ON atlas_resource_budget_reservations(owner_id, state, updated_at, reservation_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_resource_budget_state_dimension ON atlas_resource_budget_state(dimension, scope_kind, scope_id)",
        """
        CREATE TRIGGER IF NOT EXISTS atlas_resource_budget_reservations_retained_delete
        BEFORE DELETE ON atlas_resource_budget_reservations
        BEGIN
            SELECT RAISE(ABORT, 'resource budget reservations are retained evidence');
        END
        """,
    ),
)


__all__ = ["MIGRATION"]
