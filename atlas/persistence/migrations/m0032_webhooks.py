"""Durable signed webhook subscriptions, logical deliveries, and attempts."""

from . import Migration


MIGRATION = Migration(
    version=32,
    name="signed_webhook_subscriptions_deliveries_and_attempts",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_webhook_subscriptions (
            subscription_id TEXT PRIMARY KEY CHECK (length(subscription_id) BETWEEN 1 AND 256),
            endpoint_url TEXT NOT NULL CHECK (length(endpoint_url) BETWEEN 1 AND 2048),
            secret_ref TEXT NOT NULL CHECK (length(secret_ref) BETWEEN 1 AND 256),
            event_classes_json TEXT NOT NULL CHECK (length(event_classes_json) BETWEEN 2 AND 4096),
            status TEXT NOT NULL CHECK (status IN ('active', 'disabled')),
            timeout_seconds REAL NOT NULL CHECK (timeout_seconds >= 0.1 AND timeout_seconds <= 120.0),
            max_attempts INTEGER NOT NULL CHECK (max_attempts BETWEEN 1 AND 20),
            max_response_bytes INTEGER NOT NULL CHECK (max_response_bytes BETWEEN 1 AND 65536),
            disable_after_failures INTEGER NOT NULL CHECK (disable_after_failures BETWEEN 1 AND 100),
            consecutive_failures INTEGER NOT NULL CHECK (consecutive_failures >= 0),
            created_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP NOT NULL,
            disabled_at TIMESTAMP,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64 AND record_digest NOT GLOB '*[^0-9a-f]*'),
            CHECK ((status = 'active' AND disabled_at IS NULL) OR (status = 'disabled' AND disabled_at IS NOT NULL)),
            CHECK (updated_at >= created_at)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_webhook_deliveries (
            delivery_id TEXT PRIMARY KEY CHECK (length(delivery_id) = 64 AND delivery_id NOT GLOB '*[^0-9a-f]*'),
            subscription_id TEXT NOT NULL REFERENCES atlas_webhook_subscriptions(subscription_id) ON DELETE RESTRICT,
            event_id TEXT NOT NULL REFERENCES atlas_durable_events(event_id) ON DELETE RESTRICT,
            stream_key TEXT NOT NULL CHECK (length(stream_key) BETWEEN 1 AND 256),
            local_sequence INTEGER NOT NULL CHECK (local_sequence >= 1),
            event_schema_version TEXT NOT NULL CHECK (length(event_schema_version) BETWEEN 1 AND 64),
            body_digest TEXT NOT NULL CHECK (length(body_digest) = 64 AND body_digest NOT GLOB '*[^0-9a-f]*'),
            status TEXT NOT NULL CHECK (status IN ('pending', 'in_flight', 'delivered', 'retry', 'dead_letter', 'unknown', 'disabled')),
            attempt_count INTEGER NOT NULL CHECK (attempt_count >= 0 AND attempt_count <= 20),
            next_attempt_at TIMESTAMP,
            last_response_status INTEGER CHECK (last_response_status IS NULL OR last_response_status BETWEEN 100 AND 599),
            last_response_content_type TEXT CHECK (last_response_content_type IS NULL OR length(last_response_content_type) BETWEEN 1 AND 256),
            last_response_length INTEGER CHECK (last_response_length IS NULL OR last_response_length BETWEEN 0 AND 65536),
            last_error_code TEXT CHECK (last_error_code IS NULL OR length(last_error_code) BETWEEN 1 AND 128),
            last_error_reason TEXT CHECK (last_error_reason IS NULL OR length(last_error_reason) BETWEEN 1 AND 512),
            created_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP NOT NULL,
            delivered_at TIMESTAMP,
            dead_lettered_at TIMESTAMP,
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64 AND record_digest NOT GLOB '*[^0-9a-f]*'),
            UNIQUE (subscription_id, event_id),
            CHECK (updated_at >= created_at),
            CHECK ((status = 'delivered' AND delivered_at IS NOT NULL) OR (status != 'delivered' AND delivered_at IS NULL)),
            CHECK ((status = 'dead_letter' AND dead_lettered_at IS NOT NULL) OR (status != 'dead_letter' AND dead_lettered_at IS NULL))
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_webhook_delivery_attempts (
            attempt_id TEXT PRIMARY KEY CHECK (length(attempt_id) BETWEEN 1 AND 256),
            delivery_id TEXT NOT NULL REFERENCES atlas_webhook_deliveries(delivery_id) ON DELETE RESTRICT,
            subscription_id TEXT NOT NULL REFERENCES atlas_webhook_subscriptions(subscription_id) ON DELETE RESTRICT,
            attempt_number INTEGER NOT NULL CHECK (attempt_number BETWEEN 1 AND 20),
            event_id TEXT NOT NULL REFERENCES atlas_durable_events(event_id) ON DELETE RESTRICT,
            local_sequence INTEGER NOT NULL CHECK (local_sequence >= 1),
            event_schema_version TEXT NOT NULL CHECK (length(event_schema_version) BETWEEN 1 AND 64),
            body_digest TEXT NOT NULL CHECK (length(body_digest) = 64 AND body_digest NOT GLOB '*[^0-9a-f]*'),
            signed_at TIMESTAMP NOT NULL,
            nonce TEXT NOT NULL CHECK (length(nonce) BETWEEN 1 AND 256),
            status TEXT NOT NULL CHECK (status IN ('in_flight', 'delivered', 'retry', 'dead_letter', 'unknown', 'disabled')),
            started_at TIMESTAMP NOT NULL,
            finished_at TIMESTAMP,
            response_status INTEGER CHECK (response_status IS NULL OR response_status BETWEEN 100 AND 599),
            response_content_type TEXT CHECK (response_content_type IS NULL OR length(response_content_type) BETWEEN 1 AND 256),
            response_length INTEGER CHECK (response_length IS NULL OR response_length BETWEEN 0 AND 65536),
            error_code TEXT CHECK (error_code IS NULL OR length(error_code) BETWEEN 1 AND 128),
            error_reason TEXT CHECK (error_reason IS NULL OR length(error_reason) BETWEEN 1 AND 512),
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64 AND record_digest NOT GLOB '*[^0-9a-f]*'),
            UNIQUE (delivery_id, attempt_number),
            CHECK (finished_at IS NULL OR finished_at >= started_at),
            CHECK ((status = 'in_flight' AND finished_at IS NULL) OR (status != 'in_flight' AND finished_at IS NOT NULL))
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_webhook_subscriptions_status ON atlas_webhook_subscriptions(status, updated_at, subscription_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_webhook_deliveries_due ON atlas_webhook_deliveries(status, next_attempt_at, updated_at, delivery_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_webhook_deliveries_subscription ON atlas_webhook_deliveries(subscription_id, created_at, delivery_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_webhook_attempts_delivery ON atlas_webhook_delivery_attempts(delivery_id, attempt_number)",
        """
        CREATE TRIGGER IF NOT EXISTS atlas_webhook_subscriptions_immutable_identity
        BEFORE UPDATE ON atlas_webhook_subscriptions
        WHEN OLD.subscription_id != NEW.subscription_id OR OLD.created_at != NEW.created_at OR OLD.schema_version != NEW.schema_version
        BEGIN
            SELECT RAISE(ABORT, 'webhook subscription identity is immutable');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_webhook_subscriptions_immutable_delete
        BEFORE DELETE ON atlas_webhook_subscriptions
        BEGIN
            SELECT RAISE(ABORT, 'webhook subscriptions are retained policy evidence');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_webhook_deliveries_immutable_identity
        BEFORE UPDATE ON atlas_webhook_deliveries
        WHEN OLD.delivery_id != NEW.delivery_id OR OLD.subscription_id != NEW.subscription_id
          OR OLD.event_id != NEW.event_id OR OLD.stream_key != NEW.stream_key
          OR OLD.local_sequence != NEW.local_sequence OR OLD.event_schema_version != NEW.event_schema_version
          OR OLD.body_digest != NEW.body_digest OR OLD.created_at != NEW.created_at
          OR OLD.schema_version != NEW.schema_version
        BEGIN
            SELECT RAISE(ABORT, 'webhook delivery identity is immutable');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_webhook_deliveries_immutable_delete
        BEFORE DELETE ON atlas_webhook_deliveries
        BEGIN
            SELECT RAISE(ABORT, 'webhook deliveries are retained evidence');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_webhook_attempts_immutable_update
        BEFORE UPDATE ON atlas_webhook_delivery_attempts
        WHEN OLD.attempt_id != NEW.attempt_id OR OLD.delivery_id != NEW.delivery_id
          OR OLD.subscription_id != NEW.subscription_id OR OLD.attempt_number != NEW.attempt_number
          OR OLD.event_id != NEW.event_id OR OLD.local_sequence != NEW.local_sequence
          OR OLD.event_schema_version != NEW.event_schema_version OR OLD.body_digest != NEW.body_digest
          OR OLD.signed_at != NEW.signed_at OR OLD.nonce != NEW.nonce
          OR OLD.started_at != NEW.started_at OR OLD.schema_version != NEW.schema_version
        BEGIN
            SELECT RAISE(ABORT, 'webhook attempt identity is immutable');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_webhook_attempts_immutable_delete
        BEFORE DELETE ON atlas_webhook_delivery_attempts
        BEGIN
            SELECT RAISE(ABORT, 'webhook attempts are retained evidence');
        END
        """,
    ),
)


__all__ = ["MIGRATION"]
