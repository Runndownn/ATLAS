"""SQLite persistence for immutable extraction outcomes and manifests."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any, Iterable

from atlas.artifacts import (
    ContentIntegrityStatus,
    ExtractionOutput,
    ExtractionOutputPage,
    ExtractionRecord,
    ExtractionIntegrityError,
    extraction_output_manifest_digest,
    canonical_content_id,
)
from atlas.persistence.base import Transaction
from atlas.persistence.sqlite_repositories import _connection_for_write


_RECORD_COLUMNS = (
    "extraction_id",
    "structural_report_id",
    "plan_digest",
    "parent_content_id",
    "occurrence_id",
    "attempt_id",
    "phase_run_id",
    "job_id",
    "workspace_id",
    "status",
    "cleanup_status",
    "planned_members",
    "members_seen",
    "files_written",
    "bytes_written",
    "output_count",
    "output_manifest_digest",
    "budget_start_json",
    "budget_end_json",
    "error_code",
    "error",
    "created_at",
    "completed_at",
    "schema_version",
    "record_digest",
)
_OUTPUT_COLUMNS = (
    "output_id",
    "extraction_id",
    "ordinal",
    "output_relative_path",
    "size_bytes",
    "sha256",
    "member_decision_id",
    "member_path",
    "child_content_id",
    "derivation_id",
    "status",
    "error_reason",
)


def _bounded_page(limit: int, offset: int) -> tuple[int, int]:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    return limit, offset


def _row_record(row: sqlite3.Row) -> ExtractionRecord:
    try:
        return ExtractionRecord(
            extraction_id=row["extraction_id"],
            structural_report_id=row["structural_report_id"],
            plan_digest=row["plan_digest"],
            parent_content_id=row["parent_content_id"],
            occurrence_id=row["occurrence_id"],
            attempt_id=row["attempt_id"],
            phase_run_id=row["phase_run_id"],
            job_id=row["job_id"],
            workspace_id=row["workspace_id"],
            status=row["status"],
            cleanup_status=row["cleanup_status"],
            planned_members=row["planned_members"],
            members_seen=row["members_seen"],
            files_written=row["files_written"],
            bytes_written=row["bytes_written"],
            output_count=row["output_count"],
            output_manifest_digest=row["output_manifest_digest"],
            budget_start=json.loads(row["budget_start_json"]),
            budget_end=json.loads(row["budget_end_json"]),
            error_code=row["error_code"],
            error=row["error"],
            created_at=datetime.fromisoformat(row["created_at"]),
            completed_at=datetime.fromisoformat(row["completed_at"]) if row["completed_at"] else None,
            schema_version=row["schema_version"],
            record_digest=row["record_digest"],
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ExtractionIntegrityError("persisted extraction record is malformed") from exc


def _row_output(row: sqlite3.Row) -> ExtractionOutput:
    try:
        return ExtractionOutput(
            output_id=row["output_id"],
            extraction_id=row["extraction_id"],
            ordinal=row["ordinal"],
            output_relative_path=row["output_relative_path"],
            size_bytes=row["size_bytes"],
            sha256=row["sha256"],
            member_decision_id=row["member_decision_id"],
            member_path=row["member_path"],
            child_content_id=row["child_content_id"],
            derivation_id=row["derivation_id"],
            status=row["status"],
            error_reason=row["error_reason"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ExtractionIntegrityError("persisted extraction output is malformed") from exc


class SQLiteExtractionRepository:
    """Append-only extraction record and output-manifest authority."""

    def __init__(self, store: Any) -> None:
        self._store = store

    @staticmethod
    def _record_values(record: ExtractionRecord) -> tuple[object, ...]:
        payload = record.to_dict()
        return (
            payload["extraction_id"],
            payload["structural_report_id"],
            payload["plan_digest"],
            payload["parent_content_id"],
            payload["occurrence_id"],
            payload["attempt_id"],
            payload["phase_run_id"],
            payload["job_id"],
            payload["workspace_id"],
            payload["status"],
            payload["cleanup_status"],
            payload["planned_members"],
            payload["members_seen"],
            payload["files_written"],
            payload["bytes_written"],
            payload["output_count"],
            payload["output_manifest_digest"],
            json.dumps(payload["budget_start"], ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            json.dumps(payload["budget_end"], ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            payload["error_code"],
            payload["error"],
            payload["created_at"],
            payload["completed_at"],
            payload["schema_version"],
            payload["record_digest"],
        )

    @staticmethod
    def _output_values(output: ExtractionOutput) -> tuple[object, ...]:
        payload = output.to_dict()
        return tuple(payload[column] for column in _OUTPUT_COLUMNS)

    @staticmethod
    def _validate_manifest(record: ExtractionRecord, outputs: tuple[ExtractionOutput, ...]) -> None:
        if any(output.extraction_id != record.extraction_id for output in outputs):
            raise ExtractionIntegrityError("output manifest row belongs to a different extraction")
        ordinals = [output.ordinal for output in outputs]
        if len(set(ordinals)) != len(ordinals) or ordinals != list(range(len(outputs))):
            raise ExtractionIntegrityError("output manifest ordinals must be contiguous and deterministic")
        if record.output_count != len(outputs):
            raise ExtractionIntegrityError("record output_count does not match the output manifest")
        verified_outputs = tuple(output for output in outputs if output.status == "verified")
        if record.files_written != len(verified_outputs):
            raise ExtractionIntegrityError("record files_written does not match verified output rows")
        if record.bytes_written != sum(output.size_bytes for output in verified_outputs):
            raise ExtractionIntegrityError("record bytes_written does not match verified output rows")
        if extraction_output_manifest_digest(outputs) != record.output_manifest_digest:
            raise ExtractionIntegrityError("output_manifest_digest does not match output rows")
        if record.status == "complete" and any(output.status != "verified" for output in outputs):
            raise ExtractionIntegrityError("complete extraction records cannot contain non-verified outputs")

    @staticmethod
    def _validate_bindings(
        connection: sqlite3.Connection,
        record: ExtractionRecord,
        outputs: tuple[ExtractionOutput, ...],
    ) -> None:
        if record.parent_content_id is not None:
            identity = connection.execute(
                "SELECT integrity_status FROM atlas_content_identities WHERE content_id = ?",
                (record.parent_content_id,),
            ).fetchone()
            if identity is None or identity[0] != ContentIntegrityStatus.VERIFIED.value:
                raise ExtractionIntegrityError("parent content identity is absent or not verified")
        if record.structural_report_id is not None:
            report = connection.execute(
                "SELECT parent_content_id FROM atlas_structural_reports WHERE report_id = ?",
                (record.structural_report_id,),
            ).fetchone()
            if report is None:
                raise ExtractionIntegrityError("structural report binding is absent")
            if record.parent_content_id is not None and report[0] != record.parent_content_id:
                raise ExtractionIntegrityError("extraction parent differs from structural report parent")
        for output in outputs:
            if output.status == "verified":
                child = connection.execute(
                    "SELECT integrity_status, size_bytes, digest FROM atlas_content_identities WHERE content_id = ?",
                    (output.child_content_id,),
                ).fetchone()
                if child is None or child[0] != ContentIntegrityStatus.VERIFIED.value:
                    raise ExtractionIntegrityError("verified output child identity is absent or not verified")
                if int(child[1]) != output.size_bytes or child[2] != output.sha256:
                    raise ExtractionIntegrityError("verified output does not match its child identity")
            elif output.sha256 is not None or output.child_content_id is not None:
                raise ExtractionIntegrityError("non-verified output cannot publish child identity facts")
            if output.derivation_id is None:
                if output.status == "verified":
                    raise ExtractionIntegrityError("verified output derivation is absent")
                continue
            derivation = connection.execute(
                """
                SELECT
                    parent_content_id, structural_report_id, occurrence_id,
                    attempt_id, phase_run_id, job_id, workspace_id,
                    child_content_id, disposition, member_decision_id,
                    member_path, output_relative_path, size_bytes, error_reason
                FROM atlas_derivation_records WHERE derivation_id = ?
                """,
                (output.derivation_id,),
            ).fetchone()
            if derivation is None:
                raise ExtractionIntegrityError("output derivation is absent")
            if derivation[0] != record.parent_content_id:
                raise ExtractionIntegrityError("output derivation parent does not match extraction parent")
            if derivation[1] != record.structural_report_id:
                raise ExtractionIntegrityError("output derivation report does not match extraction report")
            if derivation[2] != record.occurrence_id:
                raise ExtractionIntegrityError("output derivation occurrence does not match extraction occurrence")
            if derivation[3] != record.attempt_id or derivation[4] != record.phase_run_id or derivation[5] != record.job_id:
                raise ExtractionIntegrityError("output derivation execution identity does not match extraction attempt")
            if derivation[6] != record.workspace_id:
                raise ExtractionIntegrityError("output derivation workspace does not match extraction workspace")
            if derivation[9] != output.member_decision_id or derivation[10] != output.member_path:
                raise ExtractionIntegrityError("output derivation member does not match output manifest")
            if derivation[11] != output.output_relative_path:
                raise ExtractionIntegrityError("output derivation path does not match output manifest")
            if output.status == "verified":
                if derivation[8] != "verified":
                    raise ExtractionIntegrityError("verified output derivation is not verified")
                if derivation[7] != output.child_content_id:
                    raise ExtractionIntegrityError("verified output does not match its derivation child")
            else:
                if derivation[8] == "verified":
                    raise ExtractionIntegrityError("non-verified output cannot reference a verified derivation")
                expected_disposition = {
                    "partial": "partial",
                    "cancelled": "cancelled",
                    "blocked": "rejected",
                    "failed": "failed",
                }[output.status]
                if derivation[8] != expected_disposition:
                    raise ExtractionIntegrityError("output status does not match its derivation disposition")
                if derivation[7] is not None:
                    raise ExtractionIntegrityError("non-verified output derivation cannot publish a child")
            if derivation[12] != output.size_bytes:
                raise ExtractionIntegrityError("output size does not match its derivation")
            if derivation[13] != output.error_reason:
                raise ExtractionIntegrityError("output error does not match its derivation")

    async def append(
        self,
        record: ExtractionRecord,
        outputs: Iterable[ExtractionOutput] = (),
        *,
        transaction: Transaction,
    ) -> ExtractionRecord:
        if not isinstance(record, ExtractionRecord):
            raise TypeError("record must be an ExtractionRecord")
        normalized_outputs = tuple(outputs)
        self._validate_manifest(record, normalized_outputs)
        connection = _connection_for_write(transaction)
        existing = connection.execute(
            "SELECT * FROM atlas_extraction_records WHERE extraction_id = ?",
            (record.extraction_id,),
        ).fetchone()
        if existing is not None:
            current = _row_record(existing)
            current_outputs = tuple(
                _row_output(row)
                for row in connection.execute(
                    "SELECT * FROM atlas_extraction_outputs WHERE extraction_id = ? ORDER BY ordinal",
                    (record.extraction_id,),
                ).fetchall()
            )
            if current != record or current_outputs != normalized_outputs:
                raise ExtractionIntegrityError("extraction identity already has conflicting evidence")
            return record
        self._validate_bindings(connection, record, normalized_outputs)
        record_columns = ", ".join(_RECORD_COLUMNS)
        record_placeholders = ", ".join("?" for _ in _RECORD_COLUMNS)
        output_columns = ", ".join(_OUTPUT_COLUMNS)
        output_placeholders = ", ".join("?" for _ in _OUTPUT_COLUMNS)
        try:
            connection.execute(
                f"INSERT INTO atlas_extraction_records ({record_columns}) VALUES ({record_placeholders})",
                self._record_values(record),
            )
            for output in normalized_outputs:
                connection.execute(
                    f"INSERT INTO atlas_extraction_outputs ({output_columns}) VALUES ({output_placeholders})",
                    self._output_values(output),
                )
        except sqlite3.IntegrityError as exc:
            raise ExtractionIntegrityError("extraction record or output manifest could not be persisted") from exc
        return record

    async def get(self, extraction_id: str) -> ExtractionRecord | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_extraction_records WHERE extraction_id = ?",
            (extraction_id,),
        ).fetchone()
        return None if row is None else _row_record(row)

    async def list_outputs(self, extraction_id: str, *, limit: int = 100, offset: int = 0) -> ExtractionOutputPage:
        limit, offset = _bounded_page(limit, offset)
        connection = self._store._read_connection()
        total = int(connection.execute(
            "SELECT COUNT(*) FROM atlas_extraction_outputs WHERE extraction_id = ?",
            (extraction_id,),
        ).fetchone()[0])
        rows = connection.execute(
            "SELECT * FROM atlas_extraction_outputs WHERE extraction_id = ? ORDER BY ordinal LIMIT ? OFFSET ?",
            (extraction_id, limit, offset),
        ).fetchall()
        return ExtractionOutputPage(
            outputs=tuple(_row_output(row) for row in rows),
            total=total,
            offset=offset,
            limit=limit,
        )

    async def get_output(self, output_id: str) -> ExtractionOutput | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_extraction_outputs WHERE output_id = ?",
            (output_id,),
        ).fetchone()
        return None if row is None else _row_output(row)

    async def _list_output_rows(
        self,
        column: str,
        value: str,
        *,
        limit: int,
        offset: int,
    ) -> list[ExtractionOutput]:
        limit, offset = _bounded_page(limit, offset)
        rows = self._store._read_connection().execute(
            f"SELECT * FROM atlas_extraction_outputs WHERE {column} = ? ORDER BY extraction_id, ordinal LIMIT ? OFFSET ?",
            (value, limit, offset),
        ).fetchall()
        return [_row_output(row) for row in rows]

    async def list_outputs_by_child(
        self,
        child_content_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[ExtractionOutput]:
        return await self._list_output_rows(
            "child_content_id",
            canonical_content_id(child_content_id),
            limit=limit,
            offset=offset,
        )

    async def list_outputs_by_derivation(
        self,
        derivation_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[ExtractionOutput]:
        return await self._list_output_rows("derivation_id", derivation_id, limit=limit, offset=offset)

    async def get_with_outputs(self, extraction_id: str, *, limit: int = 1000) -> tuple[ExtractionRecord, tuple[ExtractionOutput, ...]] | None:
        record = await self.get(extraction_id)
        if record is None:
            return None
        page = await self.list_outputs(extraction_id, limit=limit)
        if page.total > limit:
            raise ExtractionIntegrityError("full output-manifest load exceeds the explicit limit")
        return record, page.outputs

    async def _list_records(self, column: str, value: str, *, limit: int, offset: int) -> list[ExtractionRecord]:
        limit, offset = _bounded_page(limit, offset)
        rows = self._store._read_connection().execute(
            f"SELECT * FROM atlas_extraction_records WHERE {column} = ? ORDER BY created_at, extraction_id LIMIT ? OFFSET ?",
            (value, limit, offset),
        ).fetchall()
        return [_row_record(row) for row in rows]

    async def list_by_parent(self, parent_content_id: str, *, limit: int = 100, offset: int = 0) -> list[ExtractionRecord]:
        return await self._list_records("parent_content_id", parent_content_id, limit=limit, offset=offset)

    async def list_by_attempt(self, attempt_id: str, *, limit: int = 100, offset: int = 0) -> list[ExtractionRecord]:
        return await self._list_records("attempt_id", attempt_id, limit=limit, offset=offset)

    async def verify(self, extraction_id: str) -> ExtractionRecord:
        record = await self.get(extraction_id)
        if record is None:
            raise ExtractionIntegrityError("extraction record is absent")
        outputs: list[ExtractionOutput] = []
        offset = 0
        while True:
            page = await self.list_outputs(extraction_id, limit=1000, offset=offset)
            outputs.extend(page.outputs)
            if page.next_offset is None:
                break
            if page.next_offset <= offset:
                raise ExtractionIntegrityError("output-manifest pagination did not advance")
            offset = page.next_offset
        self._validate_manifest(record, outputs)
        self._validate_bindings(self._store._read_connection(), record, outputs)
        return record


__all__ = ["SQLiteExtractionRepository"]
