"""Durable attempt claims, leases, fencing generations, and heartbeats."""

from . import Migration


MIGRATION = Migration(
    version=30,
    name="durable_attempt_claims_and_heartbeats",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_claims (
            claim_id TEXT PRIMARY KEY CHECK (length(claim_id) BETWEEN 1 AND 256),
            job_id TEXT NOT NULL REFERENCES atlas_jobs(job_id) ON DELETE CASCADE,
            phase_run_id TEXT NOT NULL,
            attempt_id TEXT NOT NULL,
            owner_id TEXT NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 256),
            fencing_generation INTEGER NOT NULL CHECK (fencing_generation >= 1),
            fencing_token TEXT NOT NULL CHECK (length(fencing_token) BETWEEN 1 AND 256),
            state TEXT NOT NULL CHECK (state IN ('active', 'released', 'expired', 'fenced', 'completed')),
            state_version INTEGER NOT NULL CHECK (state_version >= 0),
            attempt_fencing_epoch INTEGER NOT NULL CHECK (attempt_fencing_epoch >= 0),
            acquired_at TIMESTAMP NOT NULL,
            lease_expires_at TIMESTAMP NOT NULL,
            last_heartbeat_at TIMESTAMP NOT NULL,
            released_at TIMESTAMP,
            release_reason TEXT CHECK (release_reason IS NULL OR length(release_reason) BETWEEN 1 AND 2048),
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            record_digest TEXT NOT NULL CHECK (length(record_digest) = 64 AND record_digest NOT GLOB '*[^0-9a-f]*'),
            UNIQUE (attempt_id, fencing_generation),
            CHECK (lease_expires_at > acquired_at),
            CHECK (lease_expires_at > last_heartbeat_at),
            CHECK ((state = 'active' AND released_at IS NULL AND release_reason IS NULL) OR state != 'active'),
            CHECK ((state = 'active' AND released_at IS NULL) OR (state != 'active' AND released_at IS NOT NULL)),
            FOREIGN KEY (phase_run_id, job_id)
                REFERENCES atlas_phase_runs(phase_run_id, job_id) ON DELETE CASCADE,
            FOREIGN KEY (attempt_id, phase_run_id, job_id)
                REFERENCES atlas_attempts(attempt_id, phase_run_id, job_id) ON DELETE CASCADE
        )
        """,
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_atlas_claims_one_active_attempt ON atlas_claims(attempt_id) WHERE state = 'active'",
        "CREATE INDEX IF NOT EXISTS idx_atlas_claims_owner_state ON atlas_claims(owner_id, state, lease_expires_at, claim_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_claims_expiry ON atlas_claims(state, lease_expires_at, claim_id)",
        """
        CREATE TABLE IF NOT EXISTS atlas_claim_heartbeats (
            heartbeat_id TEXT PRIMARY KEY CHECK (length(heartbeat_id) BETWEEN 1 AND 256),
            claim_id TEXT NOT NULL REFERENCES atlas_claims(claim_id) ON DELETE CASCADE,
            job_id TEXT NOT NULL,
            phase_run_id TEXT NOT NULL,
            attempt_id TEXT NOT NULL,
            owner_id TEXT NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 256),
            fencing_generation INTEGER NOT NULL CHECK (fencing_generation >= 1),
            sequence INTEGER NOT NULL CHECK (sequence >= 1),
            observed_at TIMESTAMP NOT NULL,
            lease_expires_at TIMESTAMP NOT NULL,
            state_version INTEGER NOT NULL CHECK (state_version >= 0),
            outcome TEXT NOT NULL CHECK (outcome IN ('acquired', 'renewed', 'renewal_rejected', 'released', 'expired', 'fenced', 'stale_result', 'recovery_required')),
            reason TEXT CHECK (reason IS NULL OR length(reason) BETWEEN 1 AND 2048),
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            record_digest TEXT NOT NULL CHECK (length(record_digest) = 64 AND record_digest NOT GLOB '*[^0-9a-f]*'),
            UNIQUE (claim_id, sequence),
            FOREIGN KEY (claim_id)
                REFERENCES atlas_claims(claim_id) ON DELETE CASCADE,
            FOREIGN KEY (attempt_id, phase_run_id, job_id)
                REFERENCES atlas_attempts(attempt_id, phase_run_id, job_id) ON DELETE CASCADE
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_claim_heartbeats_claim ON atlas_claim_heartbeats(claim_id, sequence)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_claim_heartbeats_observed ON atlas_claim_heartbeats(observed_at, heartbeat_id)",
    ),
)


__all__ = ["MIGRATION"]
