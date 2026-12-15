"""Fenced outbox leases and bounded delivery-attempt evidence."""

from . import Migration

MIGRATION = Migration(
    version=7,
    name="outbox_delivery_leases",
    statements=(
        "ALTER TABLE atlas_event_outbox ADD COLUMN lease_token TEXT CHECK (lease_token IS NULL OR length(lease_token) BETWEEN 1 AND 256)",
        "ALTER TABLE atlas_event_outbox ADD COLUMN leased_by TEXT CHECK (leased_by IS NULL OR length(leased_by) BETWEEN 1 AND 128)",
        "ALTER TABLE atlas_event_outbox ADD COLUMN dead_lettered_at TIMESTAMP",
        "CREATE INDEX IF NOT EXISTS idx_atlas_event_outbox_lease ON atlas_event_outbox(status, leased_until, lease_token)",
        """
        CREATE TABLE IF NOT EXISTS atlas_event_delivery_attempts (
            delivery_attempt_id TEXT PRIMARY KEY CHECK (length(delivery_attempt_id) BETWEEN 1 AND 256),
            outbox_id TEXT NOT NULL REFERENCES atlas_event_outbox(outbox_id) ON DELETE RESTRICT,
            event_id TEXT NOT NULL REFERENCES atlas_durable_events(event_id) ON DELETE RESTRICT,
            attempt_number INTEGER NOT NULL CHECK (attempt_number >= 1),
            lease_token TEXT NOT NULL CHECK (length(lease_token) BETWEEN 1 AND 256),
            worker_id TEXT NOT NULL CHECK (length(worker_id) BETWEEN 1 AND 128),
            disposition TEXT NOT NULL CHECK (disposition IN ('started', 'delivered', 'retryable_failure', 'permanent_failure', 'unknown', 'expired', 'skipped')),
            error TEXT CHECK (error IS NULL OR length(error) BETWEEN 1 AND 512),
            started_at TIMESTAMP NOT NULL,
            finished_at TIMESTAMP,
            UNIQUE (outbox_id, attempt_number),
            CHECK (disposition = 'started' OR finished_at IS NOT NULL)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_event_delivery_attempts_outbox ON atlas_event_delivery_attempts(outbox_id, attempt_number)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_event_delivery_attempts_event ON atlas_event_delivery_attempts(event_id, started_at)",
        """
        CREATE TRIGGER IF NOT EXISTS atlas_event_delivery_attempts_identity_immutable
        BEFORE UPDATE ON atlas_event_delivery_attempts
        WHEN OLD.delivery_attempt_id != NEW.delivery_attempt_id
          OR OLD.outbox_id != NEW.outbox_id
          OR OLD.event_id != NEW.event_id
          OR OLD.attempt_number != NEW.attempt_number
          OR OLD.lease_token != NEW.lease_token
          OR OLD.worker_id != NEW.worker_id
          OR OLD.started_at != NEW.started_at
        BEGIN
            SELECT RAISE(ABORT, 'delivery attempt identity is immutable');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_event_delivery_attempts_no_delete
        BEFORE DELETE ON atlas_event_delivery_attempts
        BEGIN
            SELECT RAISE(ABORT, 'delivery attempts are append-only');
        END
        """,
    ),
)

__all__ = ["MIGRATION"]
