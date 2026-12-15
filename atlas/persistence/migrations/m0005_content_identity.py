"""Canonical content identities and immutable occurrence read links."""

from . import Migration

MIGRATION = Migration(
    version=5,
    name="content_identities_and_occurrence_content_links",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_content_identities (
            content_id TEXT PRIMARY KEY CHECK (
                length(content_id) = 71
                AND content_id LIKE 'sha256:%'
                AND content_id = 'sha256:' || digest
            ),
            algorithm TEXT NOT NULL CHECK (algorithm = 'sha256'),
            digest TEXT NOT NULL UNIQUE CHECK (
                length(digest) = 64
                AND digest NOT GLOB '*[^0-9a-f]*'
            ),
            size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
            first_verified_at TIMESTAMP NOT NULL,
            last_verified_at TIMESTAMP NOT NULL,
            secondary_algorithm TEXT CHECK (secondary_algorithm IS NULL OR secondary_algorithm = 'blake3'),
            secondary_digest TEXT CHECK (
                secondary_digest IS NULL
                OR (length(secondary_digest) = 64 AND secondary_digest NOT GLOB '*[^0-9a-f]*')
            ),
            verification_count INTEGER NOT NULL DEFAULT 1 CHECK (verification_count >= 1),
            integrity_status TEXT NOT NULL CHECK (integrity_status IN ('verified', 'conflict', 'invalidated')),
            blob_retained INTEGER NOT NULL DEFAULT 0 CHECK (blob_retained IN (0, 1)),
            replayable INTEGER NOT NULL DEFAULT 0 CHECK (replayable IN (0, 1)),
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            CHECK ((secondary_algorithm IS NULL) = (secondary_digest IS NULL)),
            CHECK (replayable = 0 OR blob_retained = 1),
            CHECK (last_verified_at >= first_verified_at)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_occurrence_content_links (
            link_id TEXT PRIMARY KEY,
            occurrence_id TEXT NOT NULL REFERENCES atlas_artifact_occurrences(occurrence_id) ON DELETE RESTRICT,
            content_id TEXT REFERENCES atlas_content_identities(content_id) ON DELETE RESTRICT,
            attempt_id TEXT NOT NULL CHECK (length(attempt_id) BETWEEN 1 AND 256),
            error_reason TEXT CHECK (error_reason IS NULL OR length(error_reason) BETWEEN 1 AND 256),
            read_started_at TIMESTAMP NOT NULL,
            read_completed_at TIMESTAMP,
            start_size_bytes INTEGER CHECK (start_size_bytes IS NULL OR start_size_bytes >= 0),
            end_size_bytes INTEGER CHECK (end_size_bytes IS NULL OR end_size_bytes >= 0),
            start_modified_time_ns INTEGER CHECK (start_modified_time_ns IS NULL OR start_modified_time_ns >= 0),
            end_modified_time_ns INTEGER CHECK (end_modified_time_ns IS NULL OR end_modified_time_ns >= 0),
            start_device_id INTEGER CHECK (start_device_id IS NULL OR start_device_id >= 0),
            start_inode INTEGER CHECK (start_inode IS NULL OR start_inode >= 0),
            end_device_id INTEGER CHECK (end_device_id IS NULL OR end_device_id >= 0),
            end_inode INTEGER CHECK (end_inode IS NULL OR end_inode >= 0),
            mutation_result TEXT NOT NULL CHECK (mutation_result IN ('unchanged', 'changed', 'missing', 'unreadable', 'not_checked')),
            capture_status TEXT NOT NULL CHECK (capture_status IN ('verified', 'failed', 'conflict')),
            algorithm_version TEXT NOT NULL CHECK (length(algorithm_version) BETWEEN 1 AND 64),
            config_digest TEXT NOT NULL CHECK (length(config_digest) BETWEEN 1 AND 128),
            created_at TIMESTAMP NOT NULL,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            UNIQUE (occurrence_id, attempt_id),
            CHECK ((start_device_id IS NULL) = (start_inode IS NULL)),
            CHECK ((end_device_id IS NULL) = (end_inode IS NULL)),
            CHECK (capture_status != 'verified' OR (
                content_id IS NOT NULL
                AND error_reason IS NULL
                AND mutation_result = 'unchanged'
                AND read_completed_at IS NOT NULL
            )),
            CHECK (capture_status = 'verified' OR (content_id IS NULL AND error_reason IS NOT NULL)),
            CHECK (read_completed_at IS NULL OR read_completed_at >= read_started_at)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_content_identities_status ON atlas_content_identities(integrity_status, last_verified_at)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_occurrence_content_links_content ON atlas_occurrence_content_links(content_id, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_occurrence_content_links_occurrence ON atlas_occurrence_content_links(occurrence_id, created_at)",
        """
        CREATE TRIGGER IF NOT EXISTS atlas_content_identities_immutable_digest
        BEFORE UPDATE ON atlas_content_identities
        WHEN OLD.content_id != NEW.content_id
          OR OLD.algorithm != NEW.algorithm
          OR OLD.digest != NEW.digest
          OR OLD.size_bytes != NEW.size_bytes
          OR OLD.first_verified_at != NEW.first_verified_at
          OR COALESCE(OLD.secondary_algorithm, '') != COALESCE(NEW.secondary_algorithm, '')
          OR COALESCE(OLD.secondary_digest, '') != COALESCE(NEW.secondary_digest, '')
          OR OLD.schema_version != NEW.schema_version
        BEGIN
            SELECT RAISE(ABORT, 'content identity digest fields are immutable; record an integrity incident');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_content_identities_immutable_delete
        BEFORE DELETE ON atlas_content_identities
        BEGIN
            SELECT RAISE(ABORT, 'content identities are immutable; retain provenance');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_occurrence_content_links_immutable_update
        BEFORE UPDATE ON atlas_occurrence_content_links
        BEGIN
            SELECT RAISE(ABORT, 'occurrence content links are immutable; append a new attempt');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_occurrence_content_links_immutable_delete
        BEFORE DELETE ON atlas_occurrence_content_links
        BEGIN
            SELECT RAISE(ABORT, 'occurrence content links are immutable; retain read evidence');
        END
        """,
    ),
)

__all__ = ["MIGRATION"]
