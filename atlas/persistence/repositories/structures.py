"""SQLite persistence for immutable structural reports and member manifests."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from atlas.artifacts import (
    ContentIntegrityStatus,
    MemberDecision,
    StructuralMemberPage,
    StructuralReport,
    StructuralReportIntegrityError,
    canonical_content_id,
)
from atlas.models.contracts import bounded_text
from atlas.persistence.base import Transaction
from atlas.persistence.sqlite_repositories import _connection_for_write


_REPORT_COLUMNS = (
    "report_id",
    "parent_content_id",
    "root_name",
    "inspector_name",
    "inspector_version",
    "operation_version",
    "config_digest",
    "policy_digest",
    "schema_version",
    "member_manifest_digest",
    "member_count",
    "nested_archive_count",
    "safe",
    "complete",
    "unknown",
    "partial",
    "confidence",
    "acceptance_decision",
    "cacheable",
    "deterministic",
    "capability_version",
    "reuse_key",
    "budget_json",
    "warnings_json",
    "error",
    "supersedes_report_id",
    "created_at",
    "record_digest",
)
_MEMBER_COLUMNS = (
    "report_id",
    "ordinal",
    "decision_id",
    "parent_decision_id",
    "depth",
    "raw_name",
    "canonical_name",
    "decision",
    "reason",
    "declared_bytes",
    "compressed_bytes",
    "actual_bytes",
    "is_container",
    "content_type",
)


def _bounded_page(limit: int, offset: int) -> tuple[int, int]:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    return limit, offset


def _row_report(connection: sqlite3.Connection, row: sqlite3.Row, *, include_members: bool) -> StructuralReport:
    if include_members:
        member_rows = connection.execute(
            "SELECT * FROM atlas_structural_members WHERE report_id = ? ORDER BY ordinal",
            (row["report_id"],),
        ).fetchall()
        decisions = tuple(
            MemberDecision(
                decision_id=item["decision_id"],
                parent_decision_id=item["parent_decision_id"],
                depth=item["depth"],
                raw_name=item["raw_name"],
                canonical_name=item["canonical_name"],
                decision=item["decision"],
                reason=item["reason"],
                declared_bytes=item["declared_bytes"],
                compressed_bytes=item["compressed_bytes"],
                actual_bytes=item["actual_bytes"],
                is_container=bool(item["is_container"]),
                content_type=item["content_type"],
            )
            for item in member_rows
        )
    else:
        decisions = ()
    from atlas.artifacts.structural_inspection import BudgetSnapshot

    try:
        budget = BudgetSnapshot.from_dict(json.loads(row["budget_json"]))
        warnings = tuple(json.loads(row["warnings_json"]))
        return StructuralReport(
            report_id=row["report_id"],
            parent_content_id=row["parent_content_id"],
            root_name=row["root_name"],
            safe=bool(row["safe"]),
            complete=bool(row["complete"]),
            unknown=bool(row["unknown"]),
            partial=bool(row["partial"]),
            decisions=decisions,
            budget=budget,
            warnings=warnings,
            error=row["error"],
            schema_version=row["schema_version"],
            inspector_name=row["inspector_name"],
            inspector_version=row["inspector_version"],
            operation_version=row["operation_version"],
            config_digest=row["config_digest"],
            policy_digest=row["policy_digest"],
            member_manifest_digest=row["member_manifest_digest"],
            confidence=row["confidence"],
            acceptance_decision=row["acceptance_decision"],
            cacheable=bool(row["cacheable"]),
            deterministic=bool(row["deterministic"]),
            capability_version=row["capability_version"],
            reuse_key=row["reuse_key"],
            supersedes_report_id=row["supersedes_report_id"],
            created_at=datetime.fromisoformat(row["created_at"]),
            record_digest=row["record_digest"],
            member_count_total=row["member_count"],
            members_loaded=include_members,
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise StructuralReportIntegrityError("persisted structural report is malformed") from exc


def _row_member(row: sqlite3.Row):
    return MemberDecision(
        decision_id=row["decision_id"],
        parent_decision_id=row["parent_decision_id"],
        depth=row["depth"],
        raw_name=row["raw_name"],
        canonical_name=row["canonical_name"],
        decision=row["decision"],
        reason=row["reason"],
        declared_bytes=row["declared_bytes"],
        compressed_bytes=row["compressed_bytes"],
        actual_bytes=row["actual_bytes"],
        is_container=bool(row["is_container"]),
        content_type=row["content_type"],
    )


class SQLiteStructuralRepository:
    """Append-only report authority with bounded manifest reads."""

    def __init__(self, store: Any) -> None:
        self._store = store

    @staticmethod
    def _report_values(report: StructuralReport) -> tuple[object, ...]:
        # Header serialization intentionally excludes the normalized member
        # list; member rows are inserted one at a time below.
        payload = report.header().to_dict()
        return (
            payload["report_id"],
            payload["parent_content_id"],
            payload["root_name"],
            payload["inspector_name"],
            payload["inspector_version"],
            payload["operation_version"],
            payload["config_digest"],
            payload["policy_digest"],
            payload["schema_version"],
            payload["member_manifest_digest"],
            payload["member_count"],
            payload["nested_archive_count"],
            int(payload["safe"]),
            int(payload["complete"]),
            int(payload["unknown"]),
            int(payload["partial"]),
            payload["confidence"],
            payload["acceptance_decision"],
            int(payload["cacheable"]),
            int(payload["deterministic"]),
            payload["capability_version"],
            payload["reuse_key"],
            json.dumps(payload["budget"], sort_keys=True, separators=(",", ":")),
            json.dumps(payload["warnings"], sort_keys=True, separators=(",", ":")),
            payload["error"],
            payload["supersedes_report_id"],
            payload["created_at"],
            payload["record_digest"],
        )

    @staticmethod
    def _member_values(report_id: str, ordinal: int, member: Any) -> tuple[object, ...]:
        payload = member.to_dict()
        return (
            report_id,
            ordinal,
            payload["decision_id"],
            payload["parent_decision_id"],
            payload["depth"],
            payload["raw_name"],
            payload["canonical_name"],
            payload["decision"],
            payload["reason"],
            payload["declared_bytes"],
            payload["compressed_bytes"],
            payload["actual_bytes"],
            int(payload["is_container"]),
            payload["content_type"],
        )

    def _validate_authoritative_bindings(self, connection: sqlite3.Connection, report: StructuralReport) -> None:
        if report.parent_content_id is None or report.config_digest is None or report.policy_digest is None:
            raise StructuralReportIntegrityError("structural report is not durably bound to core identities")
        identity = connection.execute(
            "SELECT integrity_status FROM atlas_content_identities WHERE content_id = ?",
            (report.parent_content_id,),
        ).fetchone()
        if identity is None or identity[0] != ContentIntegrityStatus.VERIFIED.value:
            raise StructuralReportIntegrityError("parent content identity is absent or not verified")
        if report.supersedes_report_id is not None:
            seen: set[str] = {report.report_id}
            predecessor_id: str | None = report.supersedes_report_id
            while predecessor_id is not None:
                if predecessor_id in seen:
                    raise StructuralReportIntegrityError("structural report supersession contains a cycle")
                seen.add(predecessor_id)
                previous = connection.execute(
                    "SELECT parent_content_id, supersedes_report_id FROM atlas_structural_reports WHERE report_id = ?",
                    (predecessor_id,),
                ).fetchone()
                if previous is None:
                    raise StructuralReportIntegrityError("superseded structural report is absent")
                if previous[0] != report.parent_content_id:
                    raise StructuralReportIntegrityError("supersession must retain the exact parent content identity")
                predecessor_id = previous[1]

    async def append(self, report: StructuralReport, *, transaction: Transaction) -> StructuralReport:
        if not isinstance(report, StructuralReport):
            raise TypeError("report must be a durable StructuralReport")
        connection = _connection_for_write(transaction)
        existing = connection.execute(
            "SELECT * FROM atlas_structural_reports WHERE report_id = ?",
            (report.report_id,),
        ).fetchone()
        if existing is not None:
            current = _row_report(connection, existing, include_members=True)
            if current.to_dict() != report.to_dict():
                raise StructuralReportIntegrityError("report identity already has conflicting evidence")
            return report
        reuse = connection.execute(
            "SELECT report_id FROM atlas_structural_reports WHERE reuse_key = ?",
            (report.reuse_key,),
        ).fetchone()
        if reuse is not None and reuse[0] != report.report_id:
            raise StructuralReportIntegrityError("deterministic report reuse key already belongs to different evidence")
        self._validate_authoritative_bindings(connection, report)
        columns = ", ".join(_REPORT_COLUMNS)
        placeholders = ", ".join("?" for _ in _REPORT_COLUMNS)
        try:
            connection.execute(
                f"INSERT INTO atlas_structural_reports ({columns}) VALUES ({placeholders})",
                self._report_values(report),
            )
            member_columns = ", ".join(_MEMBER_COLUMNS)
            member_placeholders = ", ".join("?" for _ in _MEMBER_COLUMNS)
            for ordinal, member in enumerate(report.decisions):
                connection.execute(
                    f"INSERT INTO atlas_structural_members ({member_columns}) VALUES ({member_placeholders})",
                    self._member_values(report.report_id, ordinal, member),
                )
        except sqlite3.IntegrityError as exc:
            raise StructuralReportIntegrityError("structural report could not be persisted") from exc
        return report

    async def get(self, report_id: str, *, include_members: bool = False) -> StructuralReport | None:
        report_id = bounded_text(report_id, field_name="report_id", maximum=128)
        connection = self._store._read_connection()
        row = connection.execute(
            "SELECT * FROM atlas_structural_reports WHERE report_id = ?",
            (report_id,),
        ).fetchone()
        return None if row is None else _row_report(connection, row, include_members=include_members)

    async def get_by_reuse_key(self, reuse_key: str, *, include_members: bool = False) -> StructuralReport | None:
        reuse_key = bounded_text(reuse_key, field_name="reuse_key", maximum=128)
        connection = self._store._read_connection()
        row = connection.execute(
            "SELECT * FROM atlas_structural_reports WHERE reuse_key = ?",
            (reuse_key,),
        ).fetchone()
        return None if row is None else _row_report(connection, row, include_members=include_members)

    async def find_reusable(
        self,
        *,
        parent_content_id: str,
        inspector_name: str,
        inspector_version: str,
        operation_version: str,
        config_digest: str,
        policy_digest: str,
        schema_version: str,
        deterministic: bool,
        capability_version: str,
        limit: int = 100,
        offset: int = 0,
    ) -> list[StructuralReport]:
        """Return bounded candidates matching every structural reuse key field."""

        limit, offset = _bounded_page(limit, offset)
        content_id = canonical_content_id(parent_content_id)
        if not isinstance(deterministic, bool):
            raise ValueError("deterministic must be boolean")
        connection = self._store._read_connection()
        rows = connection.execute(
            """
            SELECT * FROM atlas_structural_reports
            WHERE parent_content_id = ?
              AND inspector_name = ?
              AND inspector_version = ?
              AND operation_version = ?
              AND config_digest = ?
              AND policy_digest = ?
              AND schema_version = ?
              AND deterministic = ?
              AND capability_version = ?
              AND safe = 1
              AND complete = 1
              AND unknown = 0
              AND partial = 0
              AND acceptance_decision = 'accepted'
              AND cacheable = 1
            ORDER BY created_at, report_id
            LIMIT ? OFFSET ?
            """,
            (
                content_id,
                inspector_name,
                inspector_version,
                operation_version,
                config_digest,
                policy_digest,
                schema_version,
                int(deterministic),
                capability_version,
                limit,
                offset,
            ),
        ).fetchall()
        return [_row_report(connection, row, include_members=False) for row in rows]

    async def has_superseding(self, report_id: str) -> bool:
        """Return whether an immutable report has a durable successor."""

        report_id = bounded_text(report_id, field_name="report_id", maximum=128)
        row = self._store._read_connection().execute(
            "SELECT 1 FROM atlas_structural_reports WHERE supersedes_report_id = ? LIMIT 1",
            (report_id,),
        ).fetchone()
        return row is not None

    async def list_by_parent(
        self,
        parent_content_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[StructuralReport]:
        limit, offset = _bounded_page(limit, offset)
        connection = self._store._read_connection()
        rows = connection.execute(
            """
            SELECT * FROM atlas_structural_reports
            WHERE parent_content_id = ?
            ORDER BY created_at, report_id
            LIMIT ? OFFSET ?
            """,
            (parent_content_id, limit, offset),
        ).fetchall()
        return [_row_report(connection, row, include_members=False) for row in rows]

    async def list_members(
        self,
        report_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> StructuralMemberPage:
        limit, offset = _bounded_page(limit, offset)
        report_id = bounded_text(report_id, field_name="report_id", maximum=128)
        connection = self._store._read_connection()
        total = int(connection.execute(
            "SELECT COUNT(*) FROM atlas_structural_members WHERE report_id = ?",
            (report_id,),
        ).fetchone()[0])
        rows = connection.execute(
            "SELECT * FROM atlas_structural_members WHERE report_id = ? ORDER BY ordinal LIMIT ? OFFSET ?",
            (report_id, limit, offset),
        ).fetchall()
        return StructuralMemberPage(
            members=tuple(_row_member(row) for row in rows),
            total=total,
            offset=offset,
            limit=limit,
        )

    async def verify(self, report_id: str) -> StructuralReport:
        report = await self.get(report_id, include_members=True)
        if report is None:
            raise StructuralReportIntegrityError("structural report is absent")
        return report


__all__ = ["SQLiteStructuralRepository"]
