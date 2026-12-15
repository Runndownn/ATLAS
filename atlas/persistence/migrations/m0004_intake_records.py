"""Registered source roots, immutable intake generations, and occurrences."""

from . import Migration

MIGRATION = Migration(
    version=4,
    name="source_roots_intake_generations_and_occurrences",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_source_roots (
            source_root_id TEXT PRIMARY KEY,
            provider_type TEXT NOT NULL CHECK (provider_type IN ('local_filesystem')),
            normalized_locator TEXT NOT NULL UNIQUE CHECK (length(normalized_locator) BETWEEN 1 AND 4096),
            allowed_root_policy TEXT NOT NULL CHECK (length(allowed_root_policy) BETWEEN 2 AND 8192),
            policy_digest TEXT NOT NULL CHECK (length(policy_digest) BETWEEN 1 AND 128),
            registered_at TIMESTAMP NOT NULL,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0')
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_intake_generations (
            generation_id TEXT PRIMARY KEY,
            source_root_id TEXT NOT NULL REFERENCES atlas_source_roots(source_root_id) ON DELETE RESTRICT,
            state TEXT NOT NULL CHECK (state IN ('building', 'accepted', 'failed', 'blocked')),
            traversal_policy_digest TEXT NOT NULL CHECK (length(traversal_policy_digest) BETWEEN 1 AND 128),
            manifest_digest TEXT CHECK (manifest_digest IS NULL OR length(manifest_digest) BETWEEN 1 AND 128),
            created_at TIMESTAMP NOT NULL,
            completed_at TIMESTAMP,
            supersedes_generation_id TEXT,
            observed_entry_count INTEGER NOT NULL DEFAULT 0 CHECK (observed_entry_count >= 0),
            included_entry_count INTEGER NOT NULL DEFAULT 0 CHECK (included_entry_count >= 0),
            excluded_entry_count INTEGER NOT NULL DEFAULT 0 CHECK (excluded_entry_count >= 0),
            error_count INTEGER NOT NULL DEFAULT 0 CHECK (error_count >= 0),
            total_bytes INTEGER NOT NULL DEFAULT 0 CHECK (total_bytes >= 0),
            failure_reason TEXT CHECK (failure_reason IS NULL OR length(failure_reason) BETWEEN 1 AND 256),
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            UNIQUE (generation_id, source_root_id),
            UNIQUE (source_root_id, supersedes_generation_id),
            CHECK (included_entry_count + excluded_entry_count + error_count <= observed_entry_count),
            CHECK (state != 'accepted' OR (manifest_digest IS NOT NULL AND completed_at IS NOT NULL AND failure_reason IS NULL)),
            CHECK (state NOT IN ('failed', 'blocked') OR (failure_reason IS NOT NULL AND completed_at IS NOT NULL AND manifest_digest IS NULL)),
            CHECK (state != 'building' OR (manifest_digest IS NULL AND completed_at IS NULL AND failure_reason IS NULL)),
            CHECK (supersedes_generation_id IS NULL OR supersedes_generation_id != generation_id),
            FOREIGN KEY (supersedes_generation_id, source_root_id)
                REFERENCES atlas_intake_generations(generation_id, source_root_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_artifact_occurrences (
            occurrence_id TEXT PRIMARY KEY,
            generation_id TEXT NOT NULL,
            source_root_id TEXT NOT NULL,
            relative_path TEXT NOT NULL CHECK (length(relative_path) BETWEEN 1 AND 4096),
            path_key TEXT NOT NULL CHECK (length(path_key) BETWEEN 1 AND 4096),
            entry_type TEXT NOT NULL CHECK (entry_type IN ('file', 'directory', 'symlink', 'special')),
            observation_sequence INTEGER NOT NULL CHECK (observation_sequence >= 1),
            decision TEXT NOT NULL CHECK (decision IN ('included', 'excluded', 'error')),
            size_bytes INTEGER CHECK (size_bytes IS NULL OR size_bytes >= 0),
            mode_bits INTEGER CHECK (mode_bits IS NULL OR mode_bits BETWEEN 0 AND 65535),
            observed_at TIMESTAMP NOT NULL,
            modified_time_ns INTEGER CHECK (modified_time_ns IS NULL OR modified_time_ns >= 0),
            device_id INTEGER CHECK (device_id IS NULL OR device_id >= 0),
            inode INTEGER CHECK (inode IS NULL OR inode >= 0),
            link_status TEXT NOT NULL CHECK (link_status IN ('none', 'resolved', 'not_followed', 'dangling', 'loop')),
            special_kind TEXT CHECK (special_kind IS NULL OR length(special_kind) BETWEEN 1 AND 64),
            exclusion_reason TEXT CHECK (exclusion_reason IS NULL OR length(exclusion_reason) BETWEEN 1 AND 256),
            error_reason TEXT CHECK (error_reason IS NULL OR length(error_reason) BETWEEN 1 AND 256),
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            UNIQUE (generation_id, path_key),
            UNIQUE (generation_id, observation_sequence),
            CHECK ((device_id IS NULL) = (inode IS NULL)),
            CHECK ((entry_type = 'symlink' AND link_status != 'none') OR (entry_type != 'symlink' AND link_status = 'none')),
            CHECK ((entry_type = 'special' AND special_kind IS NOT NULL) OR (entry_type != 'special' AND special_kind IS NULL)),
            CHECK ((decision = 'included' AND exclusion_reason IS NULL AND error_reason IS NULL)
                OR (decision = 'excluded' AND exclusion_reason IS NOT NULL AND error_reason IS NULL)
                OR (decision = 'error' AND error_reason IS NOT NULL AND exclusion_reason IS NULL)),
            FOREIGN KEY (generation_id, source_root_id)
                REFERENCES atlas_intake_generations(generation_id, source_root_id) ON DELETE RESTRICT
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_intake_generations_root_state ON atlas_intake_generations(source_root_id, state, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_occurrences_generation_sequence ON atlas_artifact_occurrences(generation_id, observation_sequence)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_occurrences_source_path ON atlas_artifact_occurrences(source_root_id, path_key)",
        """
        CREATE TRIGGER IF NOT EXISTS atlas_source_roots_immutable_update
        BEFORE UPDATE ON atlas_source_roots
        BEGIN
            SELECT RAISE(ABORT, 'source roots are immutable; register a new root');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_source_roots_immutable_delete
        BEFORE DELETE ON atlas_source_roots
        BEGIN
            SELECT RAISE(ABORT, 'source roots are immutable; retain provenance');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_intake_generations_accepted_immutable
        BEFORE UPDATE ON atlas_intake_generations
        WHEN OLD.state = 'accepted'
        BEGIN
            SELECT RAISE(ABORT, 'accepted intake generations are immutable; create a superseding generation');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_intake_generations_immutable_delete
        BEFORE DELETE ON atlas_intake_generations
        BEGIN
            SELECT RAISE(ABORT, 'intake generations are immutable; retain observation history');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_artifact_occurrences_immutable_update
        BEFORE UPDATE ON atlas_artifact_occurrences
        BEGIN
            SELECT RAISE(ABORT, 'artifact occurrences are immutable; append a new generation');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_artifact_occurrences_after_acceptance
        BEFORE INSERT ON atlas_artifact_occurrences
        WHEN EXISTS (
            SELECT 1 FROM atlas_intake_generations
            WHERE generation_id = NEW.generation_id
              AND source_root_id = NEW.source_root_id
              AND state = 'accepted'
        )
        BEGIN
            SELECT RAISE(ABORT, 'accepted intake generations cannot receive new occurrences');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_artifact_occurrences_immutable_delete
        BEFORE DELETE ON atlas_artifact_occurrences
        BEGIN
            SELECT RAISE(ABORT, 'artifact occurrences are immutable; retain observation history');
        END
        """,
    ),
)

__all__ = ["MIGRATION"]
