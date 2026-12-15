"""Durable managed-byte provenance, references, leases, and quotas."""

from . import Migration


MIGRATION = Migration(
    version=15,
    name="managed_blob_provenance_references_and_quotas",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_blob_records (
            blob_id TEXT PRIMARY KEY CHECK (length(blob_id) BETWEEN 1 AND 256),
            content_id TEXT NOT NULL REFERENCES atlas_content_identities(content_id) ON DELETE RESTRICT,
            provider TEXT NOT NULL CHECK (length(provider) BETWEEN 1 AND 128),
            provider_key TEXT NOT NULL CHECK (length(provider_key) BETWEEN 1 AND 4096),
            status TEXT NOT NULL CHECK (status IN ('STAGING', 'COMMITTED', 'ORPHANED', 'CORRUPT', 'MISSING', 'DELETING', 'DELETED')),
            integrity TEXT NOT NULL CHECK (integrity IN ('absent', 'corrupt', 'unknown', 'verified')),
            size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
            retention_mode TEXT NOT NULL CHECK (retention_mode IN ('required', 'preferred', 'identity_only')),
            source_occurrence_id TEXT,
            capture_attempt_id TEXT,
            created_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP NOT NULL,
            verified_at TIMESTAMP,
            reference_count INTEGER NOT NULL DEFAULT 0 CHECK (reference_count >= 0),
            lease_count INTEGER NOT NULL DEFAULT 0 CHECK (lease_count >= 0),
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64),
            UNIQUE (provider, content_id),
            CHECK (updated_at >= created_at),
            CHECK (status != 'COMMITTED' OR (integrity = 'verified' AND verified_at IS NOT NULL)),
            CHECK (status != 'CORRUPT' OR integrity = 'corrupt'),
            CHECK (status NOT IN ('MISSING', 'DELETED') OR integrity = 'absent')
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_blob_references (
            reference_id TEXT PRIMARY KEY CHECK (length(reference_id) BETWEEN 1 AND 256),
            content_id TEXT NOT NULL,
            provider TEXT NOT NULL,
            owner_id TEXT NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 256),
            reference_kind TEXT NOT NULL CHECK (length(reference_kind) BETWEEN 1 AND 128),
            active INTEGER NOT NULL CHECK (active IN (0, 1)),
            created_at TIMESTAMP NOT NULL,
            released_at TIMESTAMP,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            FOREIGN KEY (provider, content_id)
                REFERENCES atlas_blob_records(provider, content_id) ON DELETE RESTRICT,
            UNIQUE (provider, content_id, owner_id, reference_kind),
            CHECK (active = 1 OR released_at IS NOT NULL),
            CHECK (active = 0 OR released_at IS NULL)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_blob_leases (
            lease_id TEXT PRIMARY KEY CHECK (length(lease_id) BETWEEN 1 AND 256),
            content_id TEXT NOT NULL,
            provider TEXT NOT NULL,
            owner_id TEXT NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 256),
            expires_at TIMESTAMP NOT NULL,
            released_at TIMESTAMP,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            FOREIGN KEY (provider, content_id)
                REFERENCES atlas_blob_records(provider, content_id) ON DELETE RESTRICT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_blob_quota_policies (
            scope TEXT NOT NULL CHECK (scope IN ('provider', 'job', 'global')),
            scope_id TEXT NOT NULL CHECK (length(scope_id) BETWEEN 1 AND 256),
            limit_bytes INTEGER NOT NULL CHECK (limit_bytes > 0),
            used_bytes INTEGER NOT NULL DEFAULT 0 CHECK (used_bytes >= 0),
            reserved_bytes INTEGER NOT NULL DEFAULT 0 CHECK (reserved_bytes >= 0),
            state_version INTEGER NOT NULL DEFAULT 0 CHECK (state_version >= 0),
            updated_at TIMESTAMP NOT NULL,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            PRIMARY KEY (scope, scope_id),
            CHECK (used_bytes + reserved_bytes >= 0)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_blob_quota_reservations (
            reservation_id TEXT NOT NULL CHECK (length(reservation_id) BETWEEN 1 AND 256),
            scope TEXT NOT NULL,
            scope_id TEXT NOT NULL,
            content_id TEXT NOT NULL,
            provider TEXT NOT NULL,
            bytes_reserved INTEGER NOT NULL CHECK (bytes_reserved > 0),
            state TEXT NOT NULL CHECK (state IN ('reserved', 'committed', 'released', 'expired')),
            created_at TIMESTAMP NOT NULL,
            expires_at TIMESTAMP NOT NULL,
            finalized_at TIMESTAMP,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            PRIMARY KEY (reservation_id, scope, scope_id),
            FOREIGN KEY (scope, scope_id)
                REFERENCES atlas_blob_quota_policies(scope, scope_id) ON DELETE RESTRICT,
            CHECK (expires_at >= created_at)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_blob_integrity_events (
            event_id TEXT PRIMARY KEY CHECK (length(event_id) BETWEEN 1 AND 256),
            content_id TEXT NOT NULL,
            provider TEXT NOT NULL CHECK (length(provider) BETWEEN 1 AND 128),
            availability TEXT NOT NULL CHECK (availability IN ('absent', 'corrupt', 'unknown', 'verified')),
            status TEXT CHECK (status IS NULL OR status IN ('STAGING', 'COMMITTED', 'ORPHANED', 'CORRUPT', 'MISSING', 'DELETING', 'DELETED')),
            size_bytes INTEGER CHECK (size_bytes IS NULL OR size_bytes >= 0),
            reason TEXT CHECK (reason IS NULL OR length(reason) BETWEEN 1 AND 512),
            observed_at TIMESTAMP NOT NULL,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            event_digest TEXT NOT NULL UNIQUE CHECK (length(event_digest) = 64)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_blob_records_content ON atlas_blob_records(content_id, provider)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_blob_records_status ON atlas_blob_records(status, integrity, updated_at)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_blob_references_blob ON atlas_blob_references(provider, content_id, active)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_blob_leases_blob ON atlas_blob_leases(provider, content_id, released_at, expires_at)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_blob_quota_reservations_state ON atlas_blob_quota_reservations(state, expires_at)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_blob_integrity_events_blob ON atlas_blob_integrity_events(provider, content_id, observed_at)",
        """
        CREATE TRIGGER IF NOT EXISTS atlas_blob_integrity_events_immutable_update
        BEFORE UPDATE ON atlas_blob_integrity_events
        BEGIN
            SELECT RAISE(ABORT, 'blob integrity events are immutable; append a new observation');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_blob_integrity_events_immutable_delete
        BEFORE DELETE ON atlas_blob_integrity_events
        BEGIN
            SELECT RAISE(ABORT, 'blob integrity events are retained evidence and cannot be deleted');
        END
        """,
    ),
)


__all__ = ["MIGRATION"]
