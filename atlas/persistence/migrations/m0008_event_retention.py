"""Auditable logical retention state and replay-gap metadata."""

from . import Migration

MIGRATION = Migration(
    version=8,
    name="event_retention_and_replay_metadata",
    statements=(
        "ALTER TABLE atlas_durable_events ADD COLUMN retention_state TEXT NOT NULL DEFAULT 'active' CHECK (retention_state IN ('active', 'archived'))",
        "ALTER TABLE atlas_durable_events ADD COLUMN archived_at TIMESTAMP",
        "ALTER TABLE atlas_durable_events ADD COLUMN archive_reason TEXT CHECK (archive_reason IS NULL OR length(archive_reason) BETWEEN 1 AND 256)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_durable_events_retention ON atlas_durable_events(stream_key, retention_state, local_sequence)",
        """
        CREATE TABLE IF NOT EXISTS atlas_event_retention_actions (
            action_id TEXT PRIMARY KEY CHECK (length(action_id) BETWEEN 1 AND 256),
            event_id TEXT NOT NULL REFERENCES atlas_durable_events(event_id) ON DELETE RESTRICT,
            stream_key TEXT NOT NULL CHECK (length(stream_key) BETWEEN 1 AND 256),
            previous_state TEXT NOT NULL CHECK (previous_state = 'active'),
            new_state TEXT NOT NULL CHECK (new_state = 'archived'),
            reason TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 256),
            actor TEXT NOT NULL CHECK (length(actor) BETWEEN 1 AND 128),
            recorded_at TIMESTAMP NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_event_retention_actions_stream ON atlas_event_retention_actions(stream_key, recorded_at)",
        """
        DROP TRIGGER IF EXISTS atlas_durable_events_immutable_update
        """,
        """
        CREATE TRIGGER atlas_durable_events_immutable_update
        BEFORE UPDATE ON atlas_durable_events
        WHEN OLD.event_id != NEW.event_id
          OR OLD.local_sequence != NEW.local_sequence
          OR OLD.stream_key != NEW.stream_key
          OR OLD.event_class != NEW.event_class
          OR OLD.schema_version != NEW.schema_version
          OR OLD.payload_version != NEW.payload_version
          OR OLD.occurred_at != NEW.occurred_at
          OR OLD.recorded_at != NEW.recorded_at
          OR OLD.correlation_id != NEW.correlation_id
          OR COALESCE(OLD.causation_id, '') != COALESCE(NEW.causation_id, '')
          OR OLD.actor != NEW.actor
          OR COALESCE(OLD.job_id, '') != COALESCE(NEW.job_id, '')
          OR COALESCE(OLD.phase_id, '') != COALESCE(NEW.phase_id, '')
          OR COALESCE(OLD.phase_run_id, '') != COALESCE(NEW.phase_run_id, '')
          OR COALESCE(OLD.attempt_id, '') != COALESCE(NEW.attempt_id, '')
          OR COALESCE(OLD.work_id, '') != COALESCE(NEW.work_id, '')
          OR COALESCE(OLD.content_id, '') != COALESCE(NEW.content_id, '')
          OR OLD.payload != NEW.payload
          OR OLD.payload_digest != NEW.payload_digest
        BEGIN
            SELECT RAISE(ABORT, 'durable event identity and payload are immutable');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_event_retention_actions_immutable_update
        BEFORE UPDATE ON atlas_event_retention_actions
        BEGIN
            SELECT RAISE(ABORT, 'event retention actions are immutable');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_event_retention_actions_immutable_delete
        BEFORE DELETE ON atlas_event_retention_actions
        BEGIN
            SELECT RAISE(ABORT, 'event retention actions are append-only');
        END
        """,
    ),
)

__all__ = ["MIGRATION"]
