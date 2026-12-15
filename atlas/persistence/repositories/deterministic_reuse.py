"""SQLite persistence for exact-key deterministic result reuse."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from atlas.artifacts import (
    DeterministicReuseError,
    DeterministicReuseKey,
    DeterministicReuseUse,
    DeterministicResultOutput,
    DeterministicResultRecord,
)
from atlas.models.contracts import bounded_text, sha256_digest
from atlas.persistence.base import Transaction
from atlas.persistence.sqlite_repositories import _connection_for_write


_RESULT_COLUMNS = (
    "result_id",
    "reuse_key",
    "key_json",
    "result_digest",
    "output_refs_json",
    "findings_json",
    "report_ids_json",
    "source_work_id",
    "source_attempt_id",
    "integrity_status",
    "invalidation_reason",
    "created_at",
    "updated_at",
    "schema_version",
    "record_digest",
)
_DECISION_COLUMNS = (
    "reuse_id",
    "reuse_key",
    "key_json",
    "result_id",
    "job_id",
    "phase_run_id",
    "attempt_id",
    "work_id",
    "decision",
    "reason",
    "recorded_at",
    "evidence_digest",
)


def _bounded_page(limit: int, offset: int) -> tuple[int, int]:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= 1000:
        raise ValueError("deterministic reuse limit must be between 1 and 1000")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("deterministic reuse offset must be non-negative")
    return limit, offset


def _row_record(row: sqlite3.Row) -> DeterministicResultRecord:
    try:
        key = DeterministicReuseKey.from_dict(json.loads(row["key_json"]))
        record = DeterministicResultRecord(
            key=key,
            result_digest=row["result_digest"],
            output_refs=tuple(DeterministicResultOutput.from_dict(item) for item in json.loads(row["output_refs_json"])),
            findings=tuple(json.loads(row["findings_json"])),
            report_ids=tuple(json.loads(row["report_ids_json"])),
            source_work_id=row["source_work_id"],
            source_attempt_id=row["source_attempt_id"],
            integrity_status=row["integrity_status"],
            invalidation_reason=row["invalidation_reason"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
            schema_version=row["schema_version"],
            result_id=row["result_id"],
            record_digest=row["record_digest"],
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise DeterministicReuseError("persisted deterministic result record is malformed") from exc
    if key.digest != row["reuse_key"]:
        raise DeterministicReuseError("persisted deterministic result key digest does not match its index")
    return record


def _row_use(row: sqlite3.Row, *, key: DeterministicReuseKey) -> DeterministicReuseUse:
    try:
        return DeterministicReuseUse(
            key=key,
            result_id=row["result_id"],
            job_id=row["job_id"],
            phase_run_id=row["phase_run_id"],
            attempt_id=row["attempt_id"],
            work_id=row["work_id"],
            decision=row["decision"],
            reason=row["reason"],
            recorded_at=datetime.fromisoformat(row["recorded_at"]),
            reuse_id=row["reuse_id"],
            evidence_digest=row["evidence_digest"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise DeterministicReuseError("persisted deterministic reuse decision is malformed") from exc


class SQLiteDeterministicResultRepository:
    """Persist immutable result evidence and append-only current-use decisions."""

    def __init__(self, store: Any) -> None:
        self._store = store

    @staticmethod
    def _result_values(record: DeterministicResultRecord) -> tuple[object, ...]:
        return (
            record.result_id,
            record.key.digest,
            json.dumps(record.key.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            record.result_digest,
            json.dumps([item.to_dict() for item in record.output_refs], ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            json.dumps(list(record.findings), ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            json.dumps(list(record.report_ids), ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            record.source_work_id,
            record.source_attempt_id,
            record.integrity_status,
            record.invalidation_reason,
            record.created_at.isoformat(),
            record.updated_at.isoformat(),
            record.schema_version,
            record.record_digest,
        )

    @staticmethod
    def _decision_values(use: DeterministicReuseUse) -> tuple[object, ...]:
        return (
            use.reuse_id,
            use.key.digest,
            json.dumps(use.key.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            use.result_id,
            use.job_id,
            use.phase_run_id,
            use.attempt_id,
            use.work_id,
            use.decision,
            use.reason,
            use.recorded_at.isoformat(),
            use.evidence_digest,
        )

    async def get(self, result_id: str) -> DeterministicResultRecord | None:
        result_id = sha256_digest(result_id, field_name="result_id")
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_deterministic_result_index WHERE result_id = ?",
            (result_id,),
        ).fetchone()
        return None if row is None else _row_record(row)

    async def find_by_key(self, reuse_key: str, *, limit: int = 100, offset: int = 0) -> list[DeterministicResultRecord]:
        reuse_key = sha256_digest(reuse_key, field_name="reuse_key")
        limit, offset = _bounded_page(limit, offset)
        rows = self._store._read_connection().execute(
            """
            SELECT * FROM atlas_deterministic_result_index
            WHERE reuse_key = ?
            ORDER BY created_at DESC, result_id DESC
            LIMIT ? OFFSET ?
            """,
            (reuse_key, limit, offset),
        ).fetchall()
        return [_row_record(row) for row in rows]

    async def append(self, record: DeterministicResultRecord, *, transaction: Transaction) -> DeterministicResultRecord:
        if not isinstance(record, DeterministicResultRecord):
            raise TypeError("record must be a DeterministicResultRecord")
        connection = _connection_for_write(transaction)
        existing = connection.execute(
            "SELECT * FROM atlas_deterministic_result_index WHERE result_id = ?",
            (record.result_id,),
        ).fetchone()
        if existing is not None:
            current = _row_record(existing)
            if (
                current.key != record.key
                or current.result_digest != record.result_digest
                or current.output_refs != record.output_refs
                or current.findings != record.findings
                or current.report_ids != record.report_ids
                or current.source_work_id != record.source_work_id
            ):
                raise DeterministicReuseError("result identity already has conflicting evidence")
            return current
        conflict = connection.execute(
            "SELECT result_id FROM atlas_deterministic_result_index WHERE reuse_key = ? AND result_digest = ?",
            (record.key.digest, record.result_digest),
        ).fetchone()
        if conflict is not None and conflict[0] != record.result_id:
            raise DeterministicReuseError("exact key/result identity already has conflicting evidence")
        try:
            columns = ", ".join(_RESULT_COLUMNS)
            placeholders = ", ".join("?" for _ in _RESULT_COLUMNS)
            connection.execute(
                f"INSERT INTO atlas_deterministic_result_index ({columns}) VALUES ({placeholders})",
                self._result_values(record),
            )
        except sqlite3.IntegrityError as exc:
            raise DeterministicReuseError("deterministic result could not be persisted") from exc
        return record

    async def invalidate(
        self,
        result_id: str,
        *,
        reason: str,
        incident: bool = False,
        transaction: Transaction,
    ) -> DeterministicResultRecord | None:
        result_id = sha256_digest(result_id, field_name="result_id")
        reason = bounded_text(reason, field_name="invalidation_reason", maximum=512)
        connection = _connection_for_write(transaction)
        row = connection.execute(
            "SELECT * FROM atlas_deterministic_result_index WHERE result_id = ?",
            (result_id,),
        ).fetchone()
        if row is None:
            return None
        current = _row_record(row)
        desired_status = "incident" if incident else "invalidated"
        if current.integrity_status != "verified":
            if current.integrity_status == desired_status and current.invalidation_reason == reason:
                return current
            raise DeterministicReuseError("result invalidation already has a different retained reason")
        updated = replace(
            current,
            integrity_status=desired_status,
            invalidation_reason=reason,
            updated_at=datetime.now(UTC),
            record_digest="",
        )
        connection.execute(
            """
            UPDATE atlas_deterministic_result_index
            SET integrity_status = ?, invalidation_reason = ?, updated_at = ?, record_digest = ?
            WHERE result_id = ? AND integrity_status = 'verified'
            """,
            (updated.integrity_status, updated.invalidation_reason, updated.updated_at.isoformat(), updated.record_digest, result_id),
        )
        return updated

    async def record_decision(self, use: DeterministicReuseUse, *, transaction: Transaction) -> DeterministicReuseUse:
        if not isinstance(use, DeterministicReuseUse):
            raise TypeError("use must be a DeterministicReuseUse")
        connection = _connection_for_write(transaction)
        if use.decision == "reused":
            if use.result_id is None:
                raise DeterministicReuseError("reused decisions require a result identity")
            result = connection.execute(
                "SELECT reuse_key FROM atlas_deterministic_result_index WHERE result_id = ?",
                (use.result_id,),
            ).fetchone()
            if result is None or result[0] != use.key.digest:
                raise DeterministicReuseError("reuse decision does not reference the exact result key")
        existing = connection.execute(
            "SELECT * FROM atlas_deterministic_reuse_decisions WHERE reuse_id = ?",
            (use.reuse_id,),
        ).fetchone()
        if existing is not None:
            key = use.key
            current = _row_use(existing, key=key)
            if (
                current.key != use.key
                or current.result_id != use.result_id
                or current.job_id != use.job_id
                or current.phase_run_id != use.phase_run_id
                or current.attempt_id != use.attempt_id
                or current.work_id != use.work_id
                or current.decision != use.decision
                or current.reason != use.reason
            ):
                raise DeterministicReuseError("reuse decision identity already has conflicting evidence")
            return current
        try:
            columns = ", ".join(_DECISION_COLUMNS)
            placeholders = ", ".join("?" for _ in _DECISION_COLUMNS)
            connection.execute(
                f"INSERT INTO atlas_deterministic_reuse_decisions ({columns}) VALUES ({placeholders})",
                self._decision_values(use),
            )
        except sqlite3.IntegrityError as exc:
            raise DeterministicReuseError("deterministic reuse decision could not be persisted") from exc
        return use

    async def list_decisions(
        self,
        *,
        attempt_id: str | None = None,
        reuse_key: str | None = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> list[DeterministicReuseUse]:
        limit, offset = _bounded_page(limit, offset)
        if attempt_id is None and reuse_key is None:
            raise ValueError("list_decisions requires attempt_id or reuse_key")
        if attempt_id is not None:
            attempt_id = bounded_text(attempt_id, field_name="attempt_id", maximum=256)
        if reuse_key is not None:
            reuse_key = sha256_digest(reuse_key, field_name="reuse_key")
        rows = self._store._read_connection().execute(
            """
            SELECT d.*
            FROM atlas_deterministic_reuse_decisions AS d
            WHERE (? IS NULL OR d.attempt_id = ?) AND (? IS NULL OR d.reuse_key = ?)
            ORDER BY d.recorded_at, d.reuse_id
            LIMIT ? OFFSET ?
            """,
            (attempt_id, attempt_id, reuse_key, reuse_key, limit, offset),
        ).fetchall()
        decisions: list[DeterministicReuseUse] = []
        for row in rows:
            key = DeterministicReuseKey.from_dict(json.loads(row["key_json"]))
            if key.digest != row["reuse_key"]:
                raise DeterministicReuseError("persisted reuse decision key digest does not match")
            decisions.append(_row_use(row, key=key))
        return decisions


__all__ = ["SQLiteDeterministicResultRepository"]
