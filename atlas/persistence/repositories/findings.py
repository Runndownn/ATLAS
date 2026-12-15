"""SQLite authority for immutable normalized analysis findings."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from atlas.models.findings import (
    AnalysisFinding,
    AnalysisFindingPage,
    FindingIntegrityError,
)
from atlas.persistence.base import Transaction
from atlas.persistence.sqlite_repositories import _connection_for_write


def _page_bounds(limit: int, offset: int) -> tuple[int, int]:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    return limit, offset


def _row_finding(connection: sqlite3.Connection, row: sqlite3.Row) -> AnalysisFinding:
    relationships = connection.execute(
        """
        SELECT relation, target_kind, target_ref
        FROM atlas_analysis_finding_relationships
        WHERE finding_id = ?
        ORDER BY ordinal
        """,
        (row["finding_id"],),
    ).fetchall()
    payload = {
        "finding_id": row["finding_id"],
        "schema_version": row["schema_version"],
        "job_id": row["job_id"],
        "phase_run_id": row["phase_run_id"],
        "attempt_id": row["attempt_id"],
        "input_content_ref": row["input_content_ref"],
        "subject_kind": row["subject_kind"],
        "subject_ref": row["subject_ref"],
        "predicate": row["predicate"],
        "value": json.loads(row["value_json"]),
        "observation": row["observation"],
        "analyzer_id": row["analyzer_id"],
        "analyzer_version": row["analyzer_version"],
        "output_schema_version": row["output_schema_version"],
        "config_digest": row["config_digest"],
        "policy_digest": row["policy_digest"],
        "registry_digest": row["registry_digest"],
        "source_ref": row["source_ref"],
        "source_occurrence_id": row["source_occurrence_id"],
        "severity": row["severity"],
        "confidence": row["confidence"],
        "evidence_type": row["evidence_type"],
        "status": row["status"],
        "authority": row["authority"],
        "legacy": bool(row["legacy"]),
        "relationships": [dict(item) for item in relationships],
        "observed_at": row["observed_at"],
        "recorded_at": row["recorded_at"],
        "supersedes_finding_id": row["supersedes_finding_id"],
        "record_digest": row["record_digest"],
    }
    try:
        return AnalysisFinding.from_dict(payload)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise FindingIntegrityError("persisted analysis finding is malformed") from exc


class SQLiteFindingRepository:
    """Append-only finding persistence with explicit duplicate policy.

    Duplicate policy is exact identity convergence: an existing ``finding_id``
    is returned only when its complete record and relationship set match.  A
    conflicting record with the same identity is rejected; no row is updated.
    Supersession is represented by a new immutable row pointing to its
    predecessor, and default queries hide predecessors without deleting them.
    """

    def __init__(self, store: Any) -> None:
        self._store = store

    @staticmethod
    def _validate_binding(connection: sqlite3.Connection, finding: AnalysisFinding) -> None:
        content = connection.execute(
            "SELECT integrity_status FROM atlas_content_identities WHERE content_id = ?",
            (finding.input_content_ref,),
        ).fetchone()
        if content is None or content[0] != "verified":
            raise FindingIntegrityError("finding input content must be a persisted verified identity")
        attempt = connection.execute(
            """
            SELECT 1 FROM atlas_attempts
            WHERE attempt_id = ? AND phase_run_id = ? AND job_id = ?
            """,
            (finding.attempt_id, finding.phase_run_id, finding.job_id),
        ).fetchone()
        if attempt is None:
            raise FindingIntegrityError("finding must bind to an existing phase attempt")
        if finding.source_occurrence_id is not None:
            occurrence = connection.execute(
                "SELECT 1 FROM atlas_artifact_occurrences WHERE occurrence_id = ?",
                (finding.source_occurrence_id,),
            ).fetchone()
            if occurrence is None:
                raise FindingIntegrityError("finding source occurrence is absent")
            link = connection.execute(
                """
                SELECT 1 FROM atlas_occurrence_content_links
                WHERE occurrence_id = ? AND content_id = ? AND capture_status = 'verified'
                LIMIT 1
                """,
                (finding.source_occurrence_id, finding.input_content_ref),
            ).fetchone()
            if link is None:
                raise FindingIntegrityError("finding occurrence is not durably linked to its input content")
        if finding.supersedes_finding_id is not None:
            predecessor = connection.execute(
                """
                SELECT finding_id, input_content_ref, subject_kind, subject_ref,
                       supersedes_finding_id
                FROM atlas_analysis_findings
                WHERE finding_id = ?
                """,
                (finding.supersedes_finding_id,),
            ).fetchone()
            if predecessor is None:
                raise FindingIntegrityError("superseded finding is absent")
            if (
                predecessor["input_content_ref"] != finding.input_content_ref
                or predecessor["subject_kind"] != finding.subject_kind
                or predecessor["subject_ref"] != finding.subject_ref
            ):
                raise FindingIntegrityError("supersession must retain the exact subject and input content")
            seen = {finding.finding_id}
            predecessor_id = predecessor["finding_id"]
            while predecessor_id is not None:
                if predecessor_id in seen:
                    raise FindingIntegrityError("finding supersession contains a cycle")
                seen.add(predecessor_id)
                row = connection.execute(
                    "SELECT supersedes_finding_id FROM atlas_analysis_findings WHERE finding_id = ?",
                    (predecessor_id,),
                ).fetchone()
                predecessor_id = None if row is None else row[0]

    @staticmethod
    def _values(finding: AnalysisFinding) -> tuple[object, ...]:
        payload = finding.to_dict()
        value = payload["value"]
        return (
            payload["finding_id"],
            payload["finding_id"],
            payload["schema_version"],
            payload["job_id"],
            payload["phase_run_id"],
            payload["attempt_id"],
            payload["input_content_ref"],
            payload["subject_kind"],
            payload["subject_ref"],
            payload["predicate"],
            json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            payload["observation"],
            payload["analyzer_id"],
            payload["analyzer_version"],
            payload["output_schema_version"],
            payload["config_digest"],
            payload["policy_digest"],
            payload["registry_digest"],
            payload["source_ref"],
            payload["source_occurrence_id"],
            payload["severity"],
            payload["confidence"],
            payload["evidence_type"],
            payload["status"],
            payload["authority"],
            int(payload["legacy"]),
            payload["observed_at"],
            payload["recorded_at"],
            payload["supersedes_finding_id"],
            payload["record_digest"],
        )

    async def append(self, finding: AnalysisFinding, *, transaction: Transaction) -> AnalysisFinding:
        if not isinstance(finding, AnalysisFinding):
            raise TypeError("finding must be a durable AnalysisFinding")
        connection = _connection_for_write(transaction)
        existing = connection.execute(
            "SELECT * FROM atlas_analysis_findings WHERE finding_id = ?",
            (finding.finding_id,),
        ).fetchone()
        if existing is not None:
            current = _row_finding(connection, existing)
            if current.to_dict() != finding.to_dict():
                raise FindingIntegrityError("finding identity already has conflicting retained evidence")
            return current
        self._validate_binding(connection, finding)
        try:
            connection.execute(
                """
                INSERT INTO atlas_analysis_findings (
                    finding_id, identity_digest, schema_version, job_id,
                    phase_run_id, attempt_id, input_content_ref, subject_kind,
                    subject_ref, predicate, value_json, observation, analyzer_id,
                    analyzer_version, output_schema_version, config_digest,
                    policy_digest, registry_digest, source_ref,
                    source_occurrence_id, severity, confidence, evidence_type,
                    status, authority, legacy, observed_at, recorded_at,
                    supersedes_finding_id, record_digest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                self._values(finding),
            )
            for ordinal, relationship in enumerate(finding.relationships):
                connection.execute(
                    """
                    INSERT INTO atlas_analysis_finding_relationships
                        (finding_id, ordinal, relation, target_kind, target_ref)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        finding.finding_id,
                        ordinal,
                        relationship.relation,
                        relationship.target_kind,
                        relationship.target_ref,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise FindingIntegrityError("analysis finding identity or binding conflicts with retained state") from exc
        return finding

    async def append_many(
        self,
        findings: tuple[AnalysisFinding, ...] | list[AnalysisFinding],
        *,
        transaction: Transaction,
    ) -> tuple[AnalysisFinding, ...]:
        if len(findings) > 4096:
            raise ValueError("finding batch exceeds the bounded persistence limit")
        results: list[AnalysisFinding] = []
        for finding in findings:
            results.append(await self.append(finding, transaction=transaction))
        return tuple(results)

    async def get(self, finding_id: str) -> AnalysisFinding | None:
        if not isinstance(finding_id, str) or len(finding_id) != 64:
            raise ValueError("finding_id must be a SHA-256 identity digest")
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_analysis_findings WHERE finding_id = ?",
            (finding_id,),
        ).fetchone()
        return None if row is None else _row_finding(self._store._read_connection(), row)

    async def list(
        self,
        *,
        job_id: str | None = None,
        phase_run_id: str | None = None,
        attempt_id: str | None = None,
        input_content_ref: str | None = None,
        source_occurrence_id: str | None = None,
        subject_ref: str | None = None,
        include_superseded: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> AnalysisFindingPage:
        limit, offset = _page_bounds(limit, offset)
        if not isinstance(include_superseded, bool):
            raise ValueError("include_superseded must be a boolean")
        clauses: list[str] = []
        values: list[object] = []
        for column, value in (
            ("job_id", job_id),
            ("phase_run_id", phase_run_id),
            ("attempt_id", attempt_id),
            ("input_content_ref", input_content_ref),
            ("source_occurrence_id", source_occurrence_id),
            ("subject_ref", subject_ref),
        ):
            if value is not None:
                if not isinstance(value, str) or not value:
                    raise ValueError(f"{column} must be a bounded non-empty string")
                clauses.append(f"f.{column} = ?")
                values.append(value)
        if not include_superseded:
            clauses.append(
                "NOT EXISTS (SELECT 1 FROM atlas_analysis_findings successor "
                "WHERE successor.supersedes_finding_id = f.finding_id)"
            )
        where = " AND ".join(clauses) if clauses else "1 = 1"
        connection = self._store._read_connection()
        total = int(connection.execute(f"SELECT COUNT(*) FROM atlas_analysis_findings f WHERE {where}", values).fetchone()[0])
        rows = connection.execute(
            f"""
            SELECT f.* FROM atlas_analysis_findings f
            WHERE {where}
            ORDER BY f.observed_at, f.finding_id
            LIMIT ? OFFSET ?
            """,
            [*values, limit, offset],
        ).fetchall()
        return AnalysisFindingPage(
            findings=tuple(_row_finding(connection, row) for row in rows),
            total=total,
            offset=offset,
            limit=limit,
        )

    async def list_by_attempt(
        self,
        attempt_id: str,
        *,
        include_superseded: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> AnalysisFindingPage:
        return await self.list(
            attempt_id=attempt_id,
            include_superseded=include_superseded,
            limit=limit,
            offset=offset,
        )

    async def list_by_content(
        self,
        input_content_ref: str,
        *,
        include_superseded: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> AnalysisFindingPage:
        return await self.list(
            input_content_ref=input_content_ref,
            include_superseded=include_superseded,
            limit=limit,
            offset=offset,
        )

    async def verify(self, finding_id: str) -> AnalysisFinding:
        finding = await self.get(finding_id)
        if finding is None:
            raise FindingIntegrityError("analysis finding is absent")
        return finding


__all__ = ["SQLiteFindingRepository"]
