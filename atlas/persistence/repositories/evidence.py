"""SQLite persistence for provenance-complete evidence records."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

from atlas.models.contracts import document_digest
from atlas.models.evidence import (
    EvidenceCitation,
    EvidenceIntegrityError,
    EvidenceRecord,
    EvidenceStatus,
)
from atlas.persistence.base import Transaction
from atlas.persistence.sqlite_repositories import _connection_for_write


def _page_bounds(limit: int, offset: int) -> tuple[int, int]:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    return limit, offset


def _content_source_payload(row: sqlite3.Row) -> dict[str, Any]:
    """Return only the immutable byte-identity fields of a content row."""

    return {
        "schema_version": row["schema_version"],
        "authority": "content_identity_service",
        "content_id": row["content_id"],
        "algorithm": row["algorithm"],
        "digest": row["digest"],
        "size_bytes": row["size_bytes"],
        "first_verified_at": row["first_verified_at"],
        "secondary_algorithm": row["secondary_algorithm"],
        "secondary_digest": row["secondary_digest"],
    }


def _row_evidence(connection: sqlite3.Connection, row: sqlite3.Row) -> EvidenceRecord:
    citation_rows = connection.execute(
        """
        SELECT source_kind, source_ref, source_record_digest,
               source_schema_version, authority_id, authority_label,
               authority_observed_at
        FROM atlas_evidence_citations
        WHERE evidence_id = ?
        ORDER BY ordinal
        """,
        (row["evidence_id"],),
    ).fetchall()
    payload = {
        "evidence_id": row["evidence_id"],
        "schema_version": row["schema_version"],
        "subject_kind": row["subject_kind"],
        "subject_ref": row["subject_ref"],
        "evidence_type": row["evidence_type"],
        "summary": row["summary"],
        "assertion": json.loads(row["assertion_json"]),
        "confidence": row["confidence"],
        "citations": [
            {
                "source_kind": item["source_kind"],
                "source_ref": item["source_ref"],
                "source_record_digest": item["source_record_digest"],
                "source_schema_version": item["source_schema_version"],
                "authority_id": item["authority_id"],
                "authority_label": item["authority_label"],
                "authority_observed_at": item["authority_observed_at"],
            }
            for item in citation_rows
        ],
        "verifier_id": row["verifier_id"],
        "verifier_version": row["verifier_version"],
        "config_digest": row["config_digest"],
        "policy_digest": row["policy_digest"],
        "provenance_complete": bool(row["provenance_complete"]),
        "status": row["status"],
        "observed_at": row["observed_at"],
        "recorded_at": row["recorded_at"],
        "expires_at": row["expires_at"],
        "supersedes_evidence_id": row["supersedes_evidence_id"],
        "record_digest": row["record_digest"],
    }
    try:
        return EvidenceRecord.from_dict(payload)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise EvidenceIntegrityError("persisted evidence record is malformed") from exc


class SQLiteEvidenceRepository:
    """Append-only evidence authority with source-resolution and current views."""

    def __init__(self, store: Any) -> None:
        self._store = store

    @staticmethod
    def _validate_source(
        connection: sqlite3.Connection,
        citation: EvidenceCitation,
        *,
        require_current_sources: bool,
        evidence_type: str,
    ) -> None:
        if citation.source_kind == "external_authority":
            return
        if citation.source_kind == "finding":
            row = connection.execute(
                """
                SELECT record_digest, schema_version, status, legacy, authority
                FROM atlas_analysis_findings
                WHERE finding_id = ?
                """,
                (citation.source_ref,),
            ).fetchone()
            if row is None:
                raise EvidenceIntegrityError("evidence citation resolves to no analysis finding")
            if row["record_digest"] != citation.source_record_digest or row["schema_version"] != citation.source_schema_version:
                raise EvidenceIntegrityError("evidence citation is stale for its finding source")
            if row["status"] != "observed" or bool(row["legacy"]) or row["authority"] != "none":
                raise EvidenceIntegrityError("unverified or legacy findings cannot become evidence sources")
            if evidence_type != "analyzer_corroboration":
                raise EvidenceIntegrityError("analysis findings may only support analyzer-corroboration evidence")
            if require_current_sources and connection.execute(
                "SELECT 1 FROM atlas_analysis_findings WHERE supersedes_finding_id = ? LIMIT 1",
                (citation.source_ref,),
            ).fetchone() is not None:
                raise EvidenceIntegrityError("evidence source finding has been superseded")
            return
        table_by_kind = {
            "structural_report": "atlas_structural_reports",
            "extraction_record": "atlas_extraction_records",
        }
        if citation.source_kind in table_by_kind:
            table = table_by_kind[citation.source_kind]
            row = connection.execute(
                f"SELECT record_digest, schema_version FROM {table} WHERE "
                f"{'report_id' if citation.source_kind == 'structural_report' else 'extraction_id'} = ?",
                (citation.source_ref,),
            ).fetchone()
            if row is None:
                raise EvidenceIntegrityError("evidence citation resolves to no immutable source record")
            if row["record_digest"] != citation.source_record_digest or row["schema_version"] != citation.source_schema_version:
                raise EvidenceIntegrityError("evidence citation is stale for its source record")
            return
        if citation.source_kind == "content_identity":
            row = connection.execute(
                "SELECT * FROM atlas_content_identities WHERE content_id = ?",
                (citation.source_ref,),
            ).fetchone()
            if row is None or row["integrity_status"] != "verified":
                raise EvidenceIntegrityError("evidence citation resolves to no verified content identity")
            if row["schema_version"] != citation.source_schema_version:
                raise EvidenceIntegrityError("evidence citation has an incompatible content schema")
            if document_digest(_content_source_payload(row)) != citation.source_record_digest:
                raise EvidenceIntegrityError("evidence citation is stale for its content identity")
            return
        raise EvidenceIntegrityError("unsupported evidence source kind")

    @classmethod
    def _validate_sources(
        cls,
        connection: sqlite3.Connection,
        record: EvidenceRecord,
        *,
        require_current_sources: bool,
    ) -> None:
        for citation in record.citations:
            cls._validate_source(
                connection,
                citation,
                require_current_sources=require_current_sources,
                evidence_type=record.evidence_type,
            )

    @staticmethod
    def _validate_supersession(connection: sqlite3.Connection, record: EvidenceRecord) -> None:
        predecessor_id = record.supersedes_evidence_id
        if predecessor_id is None:
            return
        predecessor = connection.execute(
            "SELECT evidence_id, subject_kind, subject_ref FROM atlas_evidence_records WHERE evidence_id = ?",
            (predecessor_id,),
        ).fetchone()
        if predecessor is None:
            raise EvidenceIntegrityError("superseded evidence is absent")
        if predecessor["subject_kind"] != record.subject_kind or predecessor["subject_ref"] != record.subject_ref:
            raise EvidenceIntegrityError("evidence supersession must retain the exact subject")
        if connection.execute(
            "SELECT 1 FROM atlas_evidence_records WHERE supersedes_evidence_id = ? LIMIT 1",
            (predecessor_id,),
        ).fetchone() is not None:
            raise EvidenceIntegrityError("evidence supersession already has a successor")
        seen = {record.evidence_id}
        cursor = predecessor_id
        while cursor is not None:
            if cursor in seen:
                raise EvidenceIntegrityError("evidence supersession contains a cycle")
            seen.add(cursor)
            row = connection.execute(
                "SELECT supersedes_evidence_id FROM atlas_evidence_records WHERE evidence_id = ?",
                (cursor,),
            ).fetchone()
            cursor = None if row is None else row[0]

    @staticmethod
    def _values(record: EvidenceRecord) -> tuple[object, ...]:
        payload = record.to_dict()
        return (
            payload["evidence_id"],
            payload["evidence_id"],
            payload["schema_version"],
            payload["subject_kind"],
            payload["subject_ref"],
            payload["evidence_type"],
            payload["summary"],
            json.dumps(payload["assertion"], ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            payload["confidence"],
            payload["verifier_id"],
            payload["verifier_version"],
            payload["config_digest"],
            payload["policy_digest"],
            int(payload["provenance_complete"]),
            payload["status"],
            payload["observed_at"],
            payload["recorded_at"],
            payload["expires_at"],
            payload["supersedes_evidence_id"],
            payload["record_digest"],
        )

    @staticmethod
    def _citation_values(evidence_id: str, ordinal: int, citation: EvidenceCitation) -> tuple[object, ...]:
        payload = citation.to_dict()
        return (
            evidence_id,
            ordinal,
            payload["source_kind"],
            payload["source_ref"],
            payload["source_record_digest"],
            payload["source_schema_version"],
            payload["authority_id"],
            payload["authority_label"],
            payload["authority_observed_at"],
        )

    async def append(self, record: EvidenceRecord, *, transaction: Transaction) -> EvidenceRecord:
        if not isinstance(record, EvidenceRecord):
            raise TypeError("record must be a durable EvidenceRecord")
        connection = _connection_for_write(transaction)
        existing = connection.execute(
            "SELECT * FROM atlas_evidence_records WHERE evidence_id = ?",
            (record.evidence_id,),
        ).fetchone()
        if existing is not None:
            current = _row_evidence(connection, existing)
            if current.to_dict() != record.to_dict():
                raise EvidenceIntegrityError("evidence identity already has conflicting retained evidence")
            return current
        self._validate_supersession(connection, record)
        self._validate_sources(connection, record, require_current_sources=True)
        try:
            connection.execute(
                """
                INSERT INTO atlas_evidence_records (
                    evidence_id, identity_digest, schema_version, subject_kind,
                    subject_ref, evidence_type, summary, assertion_json,
                    confidence, verifier_id, verifier_version, config_digest,
                    policy_digest, provenance_complete, status, observed_at,
                    recorded_at, expires_at, supersedes_evidence_id, record_digest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                self._values(record),
            )
            for ordinal, citation in enumerate(record.citations):
                connection.execute(
                    """
                    INSERT INTO atlas_evidence_citations (
                        evidence_id, ordinal, source_kind, source_ref,
                        source_record_digest, source_schema_version, authority_id,
                        authority_label, authority_observed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    self._citation_values(record.evidence_id, ordinal, citation),
                )
        except sqlite3.IntegrityError as exc:
            raise EvidenceIntegrityError("evidence identity or citation binding conflicts with retained state") from exc
        return record

    async def append_many(
        self,
        records: tuple[EvidenceRecord, ...] | list[EvidenceRecord],
        *,
        transaction: Transaction,
    ) -> tuple[EvidenceRecord, ...]:
        if len(records) > 4096:
            raise ValueError("evidence batch exceeds the bounded persistence limit")
        results: list[EvidenceRecord] = []
        for record in records:
            results.append(await self.append(record, transaction=transaction))
        return tuple(results)

    async def get(self, evidence_id: str) -> EvidenceRecord | None:
        if not isinstance(evidence_id, str) or len(evidence_id) != 64:
            raise ValueError("evidence_id must be a SHA-256 identity digest")
        connection = self._store._read_connection()
        row = connection.execute(
            "SELECT * FROM atlas_evidence_records WHERE evidence_id = ?",
            (evidence_id,),
        ).fetchone()
        return None if row is None else _row_evidence(connection, row)

    async def has_successor(self, evidence_id: str) -> bool:
        if not isinstance(evidence_id, str) or len(evidence_id) != 64:
            raise ValueError("evidence_id must be a SHA-256 identity digest")
        return self._store._read_connection().execute(
            "SELECT 1 FROM atlas_evidence_records WHERE supersedes_evidence_id = ? LIMIT 1",
            (evidence_id,),
        ).fetchone() is not None

    async def is_current(self, evidence_id: str, *, now: datetime | None = None) -> bool:
        record = await self.get(evidence_id)
        if record is None or record.status != EvidenceStatus.ACTIVE.value or record.is_expired(now):
            return False
        return not await self.has_successor(evidence_id)

    async def list(
        self,
        *,
        subject_kind: str | None = None,
        subject_ref: str | None = None,
        include_superseded: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[EvidenceRecord, ...]:
        limit, offset = _page_bounds(limit, offset)
        if not isinstance(include_superseded, bool):
            raise ValueError("include_superseded must be a boolean")
        clauses: list[str] = []
        values: list[object] = []
        for column, value in (("subject_kind", subject_kind), ("subject_ref", subject_ref)):
            if value is not None:
                if not isinstance(value, str) or not value:
                    raise ValueError(f"{column} must be a bounded non-empty string")
                clauses.append(f"e.{column} = ?")
                values.append(value)
        if not include_superseded:
            clauses.extend(
                [
                    "e.status = 'active'",
                    "(e.expires_at IS NULL OR e.expires_at > ?)",
                    "NOT EXISTS (SELECT 1 FROM atlas_evidence_records successor WHERE successor.supersedes_evidence_id = e.evidence_id)",
                ]
            )
            values.append(datetime.now(UTC).isoformat())
        where = " AND ".join(clauses) if clauses else "1 = 1"
        connection = self._store._read_connection()
        rows = connection.execute(
            f"""
            SELECT e.* FROM atlas_evidence_records e
            WHERE {where}
            ORDER BY e.observed_at, e.evidence_id
            LIMIT ? OFFSET ?
            """,
            [*values, limit, offset],
        ).fetchall()
        return tuple(_row_evidence(connection, row) for row in rows)

    async def list_by_subject(
        self,
        subject_kind: str,
        subject_ref: str,
        *,
        include_superseded: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[EvidenceRecord, ...]:
        return await self.list(
            subject_kind=subject_kind,
            subject_ref=subject_ref,
            include_superseded=include_superseded,
            limit=limit,
            offset=offset,
        )

    async def verify(self, evidence_id: str, *, require_current_sources: bool = False) -> EvidenceRecord:
        record = await self.get(evidence_id)
        if record is None:
            raise EvidenceIntegrityError("evidence record is absent")
        self._validate_sources(
            self._store._read_connection(),
            record,
            require_current_sources=require_current_sources,
        )
        return record

    async def assert_current(self, evidence_id: str) -> EvidenceRecord:
        record = await self.verify(evidence_id, require_current_sources=True)
        if record.status != EvidenceStatus.ACTIVE.value or record.is_expired() or await self.has_successor(evidence_id):
            raise EvidenceIntegrityError("evidence record is not current and cannot satisfy current policy")
        return record


__all__ = ["SQLiteEvidenceRepository"]
