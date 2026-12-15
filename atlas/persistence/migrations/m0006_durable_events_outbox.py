"""Versioned durable event history and transactional outbox schema."""

from . import Migration

MIGRATION = Migration(
    version=6,
    name="durable_events_and_outbox",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_durable_events (
            event_id TEXT PRIMARY KEY CHECK (length(event_id) BETWEEN 1 AND 256),
            local_sequence INTEGER NOT NULL CHECK (local_sequence >= 1),
            stream_key TEXT NOT NULL CHECK (length(stream_key) BETWEEN 1 AND 256),
            event_class TEXT NOT NULL CHECK (event_class IN ('state_transition', 'lifecycle', 'control', 'progress', 'diagnostic')),
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            payload_version TEXT NOT NULL CHECK (length(payload_version) BETWEEN 1 AND 64),
            occurred_at TIMESTAMP NOT NULL,
            recorded_at TIMESTAMP NOT NULL,
            correlation_id TEXT NOT NULL CHECK (length(correlation_id) BETWEEN 1 AND 256),
            causation_id TEXT CHECK (causation_id IS NULL OR length(causation_id) BETWEEN 1 AND 256),
            actor TEXT NOT NULL CHECK (length(actor) BETWEEN 1 AND 128),
            job_id TEXT CHECK (job_id IS NULL OR length(job_id) BETWEEN 1 AND 256),
            phase_id TEXT CHECK (phase_id IS NULL OR length(phase_id) BETWEEN 1 AND 256),
            phase_run_id TEXT CHECK (phase_run_id IS NULL OR length(phase_run_id) BETWEEN 1 AND 256),
            attempt_id TEXT CHECK (attempt_id IS NULL OR length(attempt_id) BETWEEN 1 AND 256),
            work_id TEXT CHECK (work_id IS NULL OR length(work_id) BETWEEN 1 AND 256),
            content_id TEXT CHECK (content_id IS NULL OR length(content_id) BETWEEN 1 AND 256),
            payload TEXT NOT NULL CHECK (length(payload) <= 65536),
            payload_digest TEXT NOT NULL CHECK (length(payload_digest) = 64 AND payload_digest NOT GLOB '*[^0-9a-f]*'),
            UNIQUE (stream_key, local_sequence)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_event_outbox (
            outbox_id TEXT PRIMARY KEY CHECK (length(outbox_id) BETWEEN 1 AND 256),
            event_id TEXT NOT NULL REFERENCES atlas_durable_events(event_id) ON DELETE RESTRICT,
            destination TEXT NOT NULL CHECK (length(destination) BETWEEN 1 AND 128),
            delivery_key TEXT NOT NULL CHECK (length(delivery_key) BETWEEN 1 AND 256),
            routing_key TEXT NOT NULL CHECK (length(routing_key) BETWEEN 1 AND 256),
            transport_payload TEXT NOT NULL CHECK (length(transport_payload) <= 65536),
            transport_headers TEXT NOT NULL CHECK (length(transport_headers) <= 65536),
            status TEXT NOT NULL CHECK (status IN ('pending', 'leased', 'retry', 'delivered', 'dead_letter', 'cancelled')),
            attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            next_attempt_at TIMESTAMP,
            leased_until TIMESTAMP,
            last_error TEXT CHECK (last_error IS NULL OR length(last_error) BETWEEN 1 AND 512),
            created_at TIMESTAMP NOT NULL,
            delivered_at TIMESTAMP,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            UNIQUE (destination, delivery_key),
            CHECK (status = 'delivered' OR delivered_at IS NULL),
            CHECK (status != 'delivered' OR delivered_at IS NOT NULL),
            CHECK (status != 'leased' OR leased_until IS NOT NULL)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_durable_events_stream ON atlas_durable_events(stream_key, local_sequence)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_durable_events_job ON atlas_durable_events(job_id, recorded_at)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_durable_events_correlation ON atlas_durable_events(correlation_id, recorded_at)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_event_outbox_status ON atlas_event_outbox(status, next_attempt_at, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_event_outbox_event ON atlas_event_outbox(event_id)",
        """
        CREATE TRIGGER IF NOT EXISTS atlas_durable_events_immutable_update
        BEFORE UPDATE ON atlas_durable_events
        BEGIN
            SELECT RAISE(ABORT, 'durable event history is immutable');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_durable_events_immutable_delete
        BEFORE DELETE ON atlas_durable_events
        BEGIN
            SELECT RAISE(ABORT, 'durable event history is immutable');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_event_outbox_identity_immutable
        BEFORE UPDATE ON atlas_event_outbox
        WHEN OLD.outbox_id != NEW.outbox_id
          OR OLD.event_id != NEW.event_id
          OR OLD.destination != NEW.destination
          OR OLD.delivery_key != NEW.delivery_key
          OR OLD.routing_key != NEW.routing_key
          OR OLD.transport_payload != NEW.transport_payload
          OR OLD.transport_headers != NEW.transport_headers
          OR OLD.created_at != NEW.created_at
          OR OLD.schema_version != NEW.schema_version
        BEGIN
            SELECT RAISE(ABORT, 'outbox identity is immutable');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_event_outbox_immutable_delete
        BEFORE DELETE ON atlas_event_outbox
        BEGIN
            SELECT RAISE(ABORT, 'outbox history is immutable');
        END
        """,
    ),
)

__all__ = ["MIGRATION"]
