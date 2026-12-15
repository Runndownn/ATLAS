"""Persist the versioned operation-semantics reference on executions."""

from . import Migration


_DEFAULT_SEMANTICS_ID = "legacy.unknown"
_DEFAULT_SEMANTICS_VERSION = "1.0.0"
_DEFAULT_SEMANTICS_DIGEST = "7fa95be145c71224f474b468ed42771ac77e12d67ec1a9c28658b5587153ef2b"


MIGRATION = Migration(
    version=27,
    name="persist_operation_semantics_references",
    statements=(
        f"ALTER TABLE atlas_phase_runs ADD COLUMN operation_semantics_id TEXT NOT NULL DEFAULT '{_DEFAULT_SEMANTICS_ID}' CHECK (length(operation_semantics_id) BETWEEN 1 AND 128)",
        f"ALTER TABLE atlas_phase_runs ADD COLUMN operation_semantics_version TEXT NOT NULL DEFAULT '{_DEFAULT_SEMANTICS_VERSION}' CHECK (length(operation_semantics_version) BETWEEN 1 AND 32)",
        f"ALTER TABLE atlas_phase_runs ADD COLUMN operation_semantics_digest TEXT NOT NULL DEFAULT '{_DEFAULT_SEMANTICS_DIGEST}' CHECK (length(operation_semantics_digest) = 64 AND operation_semantics_digest NOT GLOB '*[^0-9a-f]*')",
        f"ALTER TABLE atlas_attempts ADD COLUMN operation_semantics_id TEXT NOT NULL DEFAULT '{_DEFAULT_SEMANTICS_ID}' CHECK (length(operation_semantics_id) BETWEEN 1 AND 128)",
        f"ALTER TABLE atlas_attempts ADD COLUMN operation_semantics_version TEXT NOT NULL DEFAULT '{_DEFAULT_SEMANTICS_VERSION}' CHECK (length(operation_semantics_version) BETWEEN 1 AND 32)",
        f"ALTER TABLE atlas_attempts ADD COLUMN operation_semantics_digest TEXT NOT NULL DEFAULT '{_DEFAULT_SEMANTICS_DIGEST}' CHECK (length(operation_semantics_digest) = 64 AND operation_semantics_digest NOT GLOB '*[^0-9a-f]*')",
        "CREATE INDEX IF NOT EXISTS idx_atlas_phase_runs_semantics ON atlas_phase_runs(operation_semantics_id, operation_semantics_version, operation_semantics_digest, phase_run_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_attempts_semantics ON atlas_attempts(operation_semantics_id, operation_semantics_version, operation_semantics_digest, attempt_id)",
    ),
)


__all__ = ["MIGRATION"]
