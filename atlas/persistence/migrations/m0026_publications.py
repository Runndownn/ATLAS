"""Staged publication intents, attempts, verified effects, and audit history."""

from . import Migration


MIGRATION = Migration(
    version=26,
    name="staged_publication_requests_attempts_and_verified_effects",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_publication_requests (
            request_id TEXT PRIMARY KEY CHECK (length(request_id) BETWEEN 1 AND 256),
            request_digest TEXT NOT NULL UNIQUE CHECK (length(request_digest) = 64 AND request_digest NOT GLOB '*[^0-9a-f]*'),
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            job_id TEXT NOT NULL REFERENCES atlas_jobs(job_id) ON DELETE RESTRICT,
            subject_kind TEXT NOT NULL CHECK (length(subject_kind) BETWEEN 1 AND 128),
            subject_ref TEXT NOT NULL CHECK (length(subject_ref) BETWEEN 1 AND 1024),
            policy_scope TEXT NOT NULL CHECK (length(policy_scope) BETWEEN 1 AND 128),
            decision_id TEXT NOT NULL REFERENCES atlas_promotion_decisions(decision_id) ON DELETE RESTRICT,
            evidence_set_digest TEXT NOT NULL CHECK (length(evidence_set_digest) = 64 AND evidence_set_digest NOT GLOB '*[^0-9a-f]*'),
            evidence_ids_json TEXT NOT NULL CHECK (length(evidence_ids_json) BETWEEN 3 AND 65536),
            content_id TEXT NOT NULL REFERENCES atlas_content_identities(content_id) ON DELETE RESTRICT,
            content_size_bytes INTEGER NOT NULL CHECK (content_size_bytes >= 0),
            adapter_id TEXT NOT NULL CHECK (length(adapter_id) BETWEEN 1 AND 128),
            destination_id TEXT NOT NULL CHECK (length(destination_id) BETWEEN 1 AND 128),
            target_relative_path TEXT NOT NULL CHECK (length(target_relative_path) BETWEEN 1 AND 4096),
            idempotency_key TEXT NOT NULL UNIQUE CHECK (length(idempotency_key) = 64 AND idempotency_key NOT GLOB '*[^0-9a-f]*'),
            created_at TIMESTAMP NOT NULL,
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64 AND record_digest NOT GLOB '*[^0-9a-f]*'),
            UNIQUE (request_id, request_digest)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_publication_attempts (
            attempt_id TEXT PRIMARY KEY CHECK (length(attempt_id) BETWEEN 1 AND 256),
            request_id TEXT NOT NULL REFERENCES atlas_publication_requests(request_id) ON DELETE RESTRICT,
            request_digest TEXT NOT NULL CHECK (length(request_digest) = 64 AND request_digest NOT GLOB '*[^0-9a-f]*'),
            idempotency_key TEXT NOT NULL CHECK (length(idempotency_key) = 64 AND idempotency_key NOT GLOB '*[^0-9a-f]*'),
            adapter_id TEXT NOT NULL CHECK (length(adapter_id) BETWEEN 1 AND 128),
            destination_id TEXT NOT NULL CHECK (length(destination_id) BETWEEN 1 AND 128),
            target_relative_path TEXT NOT NULL CHECK (length(target_relative_path) BETWEEN 1 AND 4096),
            attempt_number INTEGER NOT NULL CHECK (attempt_number >= 1),
            status TEXT NOT NULL CHECK (status IN ('planned', 'staged', 'succeeded', 'failed', 'unknown', 'reconciliation_required')),
            stage_ref TEXT CHECK (stage_ref IS NULL OR length(stage_ref) BETWEEN 1 AND 4096),
            stage_digest TEXT CHECK (stage_digest IS NULL OR (length(stage_digest) = 64 AND stage_digest NOT GLOB '*[^0-9a-f]*')),
            commit_mode TEXT CHECK (commit_mode IS NULL OR commit_mode IN ('no_replace', 'expected_replace', 'existing_verified')),
            publication_id TEXT CHECK (publication_id IS NULL OR (length(publication_id) = 64 AND publication_id NOT GLOB '*[^0-9a-f]*')),
            destination_identity_digest TEXT CHECK (destination_identity_digest IS NULL OR (length(destination_identity_digest) = 64 AND destination_identity_digest NOT GLOB '*[^0-9a-f]*')),
            verified_content_id TEXT REFERENCES atlas_content_identities(content_id) ON DELETE RESTRICT,
            verified_size_bytes INTEGER CHECK (verified_size_bytes IS NULL OR verified_size_bytes >= 0),
            error_code TEXT CHECK (error_code IS NULL OR length(error_code) BETWEEN 1 AND 128),
            error_reason TEXT CHECK (error_reason IS NULL OR length(error_reason) BETWEEN 1 AND 512),
            created_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP NOT NULL,
            ended_at TIMESTAMP,
            state_version INTEGER NOT NULL CHECK (state_version >= 0),
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64 AND record_digest NOT GLOB '*[^0-9a-f]*'),
            UNIQUE (request_id, attempt_number),
            FOREIGN KEY (request_id, request_digest)
                REFERENCES atlas_publication_requests(request_id, request_digest) ON DELETE RESTRICT,
            CHECK (updated_at >= created_at),
            CHECK (ended_at IS NULL OR ended_at >= created_at),
            CHECK (
                (status = 'planned' AND stage_ref IS NULL AND stage_digest IS NULL AND commit_mode IS NULL
                    AND publication_id IS NULL AND error_code IS NULL AND error_reason IS NULL AND ended_at IS NULL)
                OR (status = 'staged' AND stage_ref IS NOT NULL AND stage_digest IS NOT NULL
                    AND publication_id IS NULL AND error_code IS NULL AND error_reason IS NULL AND ended_at IS NULL)
                OR (status = 'succeeded' AND publication_id IS NOT NULL AND destination_identity_digest IS NOT NULL
                    AND verified_content_id IS NOT NULL AND verified_size_bytes IS NOT NULL
                    AND commit_mode IS NOT NULL AND ended_at IS NOT NULL AND error_code IS NULL AND error_reason IS NULL)
                OR (status IN ('failed', 'unknown', 'reconciliation_required')
                    AND error_code IS NOT NULL AND error_reason IS NOT NULL AND ended_at IS NOT NULL
                    AND publication_id IS NULL)
            )
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_publication_attempt_events (
            event_id TEXT PRIMARY KEY CHECK (length(event_id) = 64 AND event_id NOT GLOB '*[^0-9a-f]*'),
            attempt_id TEXT NOT NULL REFERENCES atlas_publication_attempts(attempt_id) ON DELETE RESTRICT,
            from_status TEXT CHECK (from_status IS NULL OR from_status IN ('planned', 'staged', 'succeeded', 'failed', 'unknown', 'reconciliation_required')),
            to_status TEXT NOT NULL CHECK (to_status IN ('planned', 'staged', 'succeeded', 'failed', 'unknown', 'reconciliation_required')),
            reason_code TEXT NOT NULL CHECK (length(reason_code) BETWEEN 1 AND 128),
            occurred_at TIMESTAMP NOT NULL,
            event_digest TEXT NOT NULL UNIQUE CHECK (length(event_digest) = 64 AND event_digest NOT GLOB '*[^0-9a-f]*'),
            CHECK (from_status IS NULL OR from_status != to_status)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_destination_publications (
            publication_id TEXT PRIMARY KEY CHECK (length(publication_id) = 64 AND publication_id NOT GLOB '*[^0-9a-f]*'),
            request_id TEXT NOT NULL REFERENCES atlas_publication_requests(request_id) ON DELETE RESTRICT,
            attempt_id TEXT NOT NULL REFERENCES atlas_publication_attempts(attempt_id) ON DELETE RESTRICT,
            request_digest TEXT NOT NULL CHECK (length(request_digest) = 64 AND request_digest NOT GLOB '*[^0-9a-f]*'),
            decision_id TEXT NOT NULL REFERENCES atlas_promotion_decisions(decision_id) ON DELETE RESTRICT,
            evidence_set_digest TEXT NOT NULL CHECK (length(evidence_set_digest) = 64 AND evidence_set_digest NOT GLOB '*[^0-9a-f]*'),
            idempotency_key TEXT NOT NULL UNIQUE CHECK (length(idempotency_key) = 64 AND idempotency_key NOT GLOB '*[^0-9a-f]*'),
            adapter_id TEXT NOT NULL CHECK (length(adapter_id) BETWEEN 1 AND 128),
            destination_id TEXT NOT NULL CHECK (length(destination_id) BETWEEN 1 AND 128),
            target_relative_path TEXT NOT NULL CHECK (length(target_relative_path) BETWEEN 1 AND 4096),
            content_id TEXT NOT NULL REFERENCES atlas_content_identities(content_id) ON DELETE RESTRICT,
            content_size_bytes INTEGER NOT NULL CHECK (content_size_bytes >= 0),
            commit_mode TEXT NOT NULL CHECK (commit_mode IN ('no_replace', 'expected_replace', 'existing_verified')),
            destination_identity_digest TEXT NOT NULL CHECK (length(destination_identity_digest) = 64 AND destination_identity_digest NOT GLOB '*[^0-9a-f]*'),
            destination_device INTEGER NOT NULL CHECK (destination_device >= 0),
            destination_inode INTEGER NOT NULL CHECK (destination_inode >= 0),
            destination_size_bytes INTEGER NOT NULL CHECK (destination_size_bytes >= 0),
            destination_mtime_ns INTEGER NOT NULL CHECK (destination_mtime_ns >= 0),
            destination_mode INTEGER NOT NULL CHECK (destination_mode >= 0),
            verified_at TIMESTAMP NOT NULL,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64 AND record_digest NOT GLOB '*[^0-9a-f]*'),
            FOREIGN KEY (request_id, request_digest)
                REFERENCES atlas_publication_requests(request_id, request_digest) ON DELETE RESTRICT,
            CHECK (destination_size_bytes = content_size_bytes)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_publication_requests_subject ON atlas_publication_requests(subject_kind, subject_ref, created_at, request_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_publication_requests_content ON atlas_publication_requests(content_id, created_at, request_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_publication_attempts_request ON atlas_publication_attempts(request_id, attempt_number)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_publication_attempts_status ON atlas_publication_attempts(status, updated_at, attempt_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_publication_attempt_events_attempt ON atlas_publication_attempt_events(attempt_id, occurred_at, event_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_destination_publications_content ON atlas_destination_publications(content_id, verified_at, publication_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_destination_publications_target ON atlas_destination_publications(adapter_id, destination_id, target_relative_path)",
        """
        CREATE TRIGGER IF NOT EXISTS atlas_publication_requests_immutable_update
        BEFORE UPDATE ON atlas_publication_requests
        BEGIN
            SELECT RAISE(ABORT, 'publication requests are immutable');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_publication_requests_immutable_delete
        BEFORE DELETE ON atlas_publication_requests
        BEGIN
            SELECT RAISE(ABORT, 'publication requests are retained intent evidence');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_publication_attempts_immutable_identity
        BEFORE UPDATE ON atlas_publication_attempts
        WHEN OLD.attempt_id != NEW.attempt_id
          OR OLD.request_id != NEW.request_id
          OR OLD.request_digest != NEW.request_digest
          OR OLD.idempotency_key != NEW.idempotency_key
          OR OLD.adapter_id != NEW.adapter_id
          OR OLD.destination_id != NEW.destination_id
          OR OLD.target_relative_path != NEW.target_relative_path
          OR OLD.attempt_number != NEW.attempt_number
          OR OLD.created_at != NEW.created_at
          OR OLD.schema_version != NEW.schema_version
        BEGIN
            SELECT RAISE(ABORT, 'publication attempt identity is immutable');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_publication_attempts_immutable_delete
        BEFORE DELETE ON atlas_publication_attempts
        BEGIN
            SELECT RAISE(ABORT, 'publication attempts are retained evidence');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_publication_attempt_events_immutable_update
        BEFORE UPDATE ON atlas_publication_attempt_events
        BEGIN
            SELECT RAISE(ABORT, 'publication attempt events are immutable');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_publication_attempt_events_immutable_delete
        BEFORE DELETE ON atlas_publication_attempt_events
        BEGIN
            SELECT RAISE(ABORT, 'publication attempt events are retained');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_destination_publications_immutable_update
        BEFORE UPDATE ON atlas_destination_publications
        BEGIN
            SELECT RAISE(ABORT, 'verified destination publications are immutable');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_destination_publications_immutable_delete
        BEFORE DELETE ON atlas_destination_publications
        BEGIN
            SELECT RAISE(ABORT, 'verified destination publications are retained');
        END
        """,
    ),
)

__all__ = ["MIGRATION"]
