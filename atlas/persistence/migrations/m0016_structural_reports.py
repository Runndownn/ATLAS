"""Immutable exact-byte structural reports and normalized member manifests."""

from . import Migration


MIGRATION = Migration(
    version=16,
    name="immutable_structural_reports_and_member_manifests",
    statements=(
        """
        CREATE TABLE IF NOT EXISTS atlas_structural_reports (
            report_id TEXT PRIMARY KEY CHECK (length(report_id) = 64),
            parent_content_id TEXT NOT NULL REFERENCES atlas_content_identities(content_id) ON DELETE RESTRICT,
            root_name TEXT NOT NULL CHECK (length(root_name) BETWEEN 1 AND 4096),
            inspector_name TEXT NOT NULL CHECK (length(inspector_name) BETWEEN 1 AND 128),
            inspector_version TEXT NOT NULL CHECK (length(inspector_version) BETWEEN 1 AND 128),
            operation_version TEXT NOT NULL CHECK (length(operation_version) BETWEEN 1 AND 128),
            config_digest TEXT NOT NULL CHECK (length(config_digest) = 64),
            policy_digest TEXT NOT NULL CHECK (length(policy_digest) = 64),
            schema_version TEXT NOT NULL CHECK (schema_version = '1.0'),
            member_manifest_digest TEXT NOT NULL CHECK (length(member_manifest_digest) = 64),
            member_count INTEGER NOT NULL CHECK (member_count >= 0),
            nested_archive_count INTEGER NOT NULL CHECK (nested_archive_count >= 0),
            safe INTEGER NOT NULL CHECK (safe IN (0, 1)),
            complete INTEGER NOT NULL CHECK (complete IN (0, 1)),
            unknown INTEGER NOT NULL CHECK (unknown IN (0, 1)),
            partial INTEGER NOT NULL CHECK (partial IN (0, 1)),
            confidence TEXT NOT NULL CHECK (confidence IN ('high', 'medium', 'low', 'unknown')),
            acceptance_decision TEXT NOT NULL CHECK (acceptance_decision IN ('accepted', 'rejected', 'unknown')),
            cacheable INTEGER NOT NULL CHECK (cacheable IN (0, 1)),
            reuse_key TEXT NOT NULL UNIQUE CHECK (length(reuse_key) = 64),
            budget_json TEXT NOT NULL CHECK (length(budget_json) BETWEEN 2 AND 65536),
            warnings_json TEXT NOT NULL CHECK (length(warnings_json) BETWEEN 2 AND 65536),
            error TEXT CHECK (error IS NULL OR length(error) BETWEEN 1 AND 512),
            supersedes_report_id TEXT REFERENCES atlas_structural_reports(report_id) ON DELETE RESTRICT,
            created_at TIMESTAMP NOT NULL,
            record_digest TEXT NOT NULL UNIQUE CHECK (length(record_digest) = 64),
            CHECK (acceptance_decision != 'accepted' OR (safe = 1 AND complete = 1 AND unknown = 0 AND partial = 0)),
            CHECK (cacheable = 0 OR (complete = 1 AND unknown = 0 AND partial = 0))
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS atlas_structural_members (
            report_id TEXT NOT NULL REFERENCES atlas_structural_reports(report_id) ON DELETE RESTRICT,
            ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
            decision_id TEXT NOT NULL CHECK (length(decision_id) BETWEEN 1 AND 128),
            parent_decision_id TEXT CHECK (parent_decision_id IS NULL OR length(parent_decision_id) BETWEEN 1 AND 128),
            depth INTEGER NOT NULL CHECK (depth >= 0),
            raw_name TEXT NOT NULL CHECK (length(raw_name) BETWEEN 1 AND 4096),
            canonical_name TEXT CHECK (canonical_name IS NULL OR length(canonical_name) BETWEEN 1 AND 4096),
            decision TEXT NOT NULL CHECK (decision IN ('accepted', 'rejected', 'skipped', 'unknown')),
            reason TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 128),
            declared_bytes INTEGER NOT NULL CHECK (declared_bytes >= 0),
            compressed_bytes INTEGER NOT NULL CHECK (compressed_bytes >= 0),
            actual_bytes INTEGER NOT NULL CHECK (actual_bytes >= 0),
            is_container INTEGER NOT NULL CHECK (is_container IN (0, 1)),
            content_type TEXT NOT NULL CHECK (length(content_type) BETWEEN 1 AND 128),
            PRIMARY KEY (report_id, decision_id),
            UNIQUE (report_id, ordinal)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_atlas_structural_reports_parent ON atlas_structural_reports(parent_content_id, created_at, report_id)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_structural_reports_inspector ON atlas_structural_reports(inspector_name, inspector_version, operation_version, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_atlas_structural_members_parent ON atlas_structural_members(report_id, parent_decision_id, ordinal)",
        """
        CREATE TRIGGER IF NOT EXISTS atlas_structural_reports_immutable_update
        BEFORE UPDATE ON atlas_structural_reports
        BEGIN
            SELECT RAISE(ABORT, 'structural reports are immutable; append a superseding report');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_structural_reports_immutable_delete
        BEFORE DELETE ON atlas_structural_reports
        BEGIN
            SELECT RAISE(ABORT, 'structural reports are retained evidence and cannot be deleted');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_structural_members_immutable_update
        BEFORE UPDATE ON atlas_structural_members
        BEGIN
            SELECT RAISE(ABORT, 'structural member evidence is immutable');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS atlas_structural_members_immutable_delete
        BEFORE DELETE ON atlas_structural_members
        BEGIN
            SELECT RAISE(ABORT, 'structural member evidence is retained');
        END
        """,
    ),
)


__all__ = ["MIGRATION"]
