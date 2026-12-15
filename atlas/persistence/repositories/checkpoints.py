"""SQLite persistence for immutable checkpoints and resume decisions."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from atlas.models.checkpoints import Checkpoint, ResumeDecision
from atlas.models.contracts import document_digest, redact_text
from atlas.persistence.base import Transaction
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.persistence.sqlite_repositories import _connection_for_write


def _row_checkpoint(row: sqlite3.Row) -> Checkpoint:
    payload = {
        "checkpoint_id": row["checkpoint_id"],
        "job_id": row["job_id"],
        "phase_run_id": row["phase_run_id"],
        "attempt_id": row["attempt_id"],
        "phase": row["phase"],
        "operation": row["operation"],
        "phase_version": row["phase_version"],
        "operation_version": row["operation_version"],
        "input_version": row["input_version"],
        "config_version": row["config_version"],
        "policy_version": row["policy_version"],
        "input_digest": row["input_digest"],
        "config_digest": row["config_digest"],
        "policy_digest": row["policy_digest"],
        "cursor": json.loads(row["cursor_json"]),
        "output_refs": tuple(json.loads(row["output_refs_json"])),
        "safe_point_class": row["safe_point_class"],
        "backend_id": row["backend_id"],
        "plugin_version": row["plugin_version"],
        "fencing_epoch": row["fencing_epoch"],
        "predecessor_checkpoint_id": row["predecessor_checkpoint_id"],
        "created_at": row["created_at"],
        "schema_version": row["schema_version"],
        "integrity_digest": row["integrity_digest"],
    }
    return Checkpoint.from_dict(payload)


def _row_decision(row: sqlite3.Row) -> ResumeDecision:
    payload = {
        "checkpoint_id": row["checkpoint_id"],
        "decision": row["decision"],
        "reason": row["reason"],
        "evaluated_at": row["evaluated_at"],
        "schema_version": row["schema_version"],
        "record_digest": row["record_digest"],
    }
    return ResumeDecision.from_dict(
        {
            **payload,
            "evaluated_at": datetime.fromisoformat(payload["evaluated_at"]).isoformat(),
        }
    )


class SQLiteCheckpointRepository:
    """Own immutable checkpoint rows, supersession links, and decisions."""

    def __init__(self, store: Any) -> None:
        self._store = store

    async def create(self, checkpoint: Checkpoint, *, transaction: Transaction) -> tuple[Checkpoint, bool]:
        connection = _connection_for_write(transaction)
        existing_row = connection.execute(
            "SELECT * FROM atlas_checkpoints WHERE checkpoint_id = ?",
            (checkpoint.checkpoint_id,),
        ).fetchone()
        if existing_row is not None:
            existing = _row_checkpoint(existing_row)
            if existing.integrity_digest != checkpoint.integrity_digest:
                raise ValueError("checkpoint identity conflicts with an existing immutable record")
            return existing, False
        try:
            connection.execute(
                """
                INSERT INTO atlas_checkpoints (
                    checkpoint_id, job_id, phase_run_id, attempt_id, phase,
                    operation, phase_version, operation_version, input_version,
                    config_version, policy_version, input_digest, config_digest,
                    policy_digest, cursor_json, output_refs_json, safe_point_class,
                    backend_id, plugin_version, fencing_epoch,
                    predecessor_checkpoint_id, created_at, schema_version,
                    integrity_digest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    checkpoint.checkpoint_id,
                    checkpoint.job_id,
                    checkpoint.phase_run_id,
                    checkpoint.attempt_id,
                    checkpoint.phase,
                    checkpoint.operation,
                    checkpoint.phase_version,
                    checkpoint.operation_version,
                    checkpoint.input_version,
                    checkpoint.config_version,
                    checkpoint.policy_version,
                    checkpoint.input_digest,
                    checkpoint.config_digest,
                    checkpoint.policy_digest,
                    json.dumps(dict(checkpoint.cursor), ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    json.dumps(list(checkpoint.output_refs), ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    checkpoint.safe_point_class,
                    checkpoint.backend_id,
                    checkpoint.plugin_version,
                    checkpoint.fencing_epoch,
                    checkpoint.predecessor_checkpoint_id,
                    checkpoint.created_at.isoformat(),
                    checkpoint.schema_version,
                    checkpoint.integrity_digest,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="checkpoint.create",
                retryable=False,
                reason="checkpoint identity or lifecycle binding rejected the write",
            ) from exc
        return checkpoint, True

    async def get(self, checkpoint_id: str) -> Checkpoint | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_checkpoints WHERE checkpoint_id = ?",
            (checkpoint_id,),
        ).fetchone()
        return None if row is None else _row_checkpoint(row)

    async def list(
        self,
        job_id: str,
        *,
        phase: str | None = None,
        phase_run_id: str | None = None,
        attempt_id: str | None = None,
        include_superseded: bool = False,
        limit: int = 100,
    ) -> list[Checkpoint]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("checkpoint limit must be a non-negative integer")
        superseded_clause = "" if include_superseded else (
            " AND NOT EXISTS (SELECT 1 FROM atlas_checkpoint_supersessions AS s "
            "WHERE s.checkpoint_id = c.checkpoint_id)"
        )
        rows = self._store._read_connection().execute(
            f"""
            SELECT c.*
            FROM atlas_checkpoints AS c
            WHERE c.job_id = ?
              AND (? IS NULL OR c.phase = ?)
              AND (? IS NULL OR c.phase_run_id = ?)
              AND (? IS NULL OR c.attempt_id = ?)
              {superseded_clause}
            ORDER BY c.created_at DESC, c.checkpoint_id DESC
            LIMIT ?
            """,
            (job_id, phase, phase, phase_run_id, phase_run_id, attempt_id, attempt_id, limit),
        ).fetchall()
        return [_row_checkpoint(row) for row in rows]

    async def supersede(
        self,
        checkpoint_id: str,
        superseded_by_id: str,
        *,
        reason: str,
        transaction: Transaction,
    ) -> bool:
        connection = _connection_for_write(transaction)
        reason = redact_text(reason, field_name="reason", maximum=1024)
        source = connection.execute(
            "SELECT job_id, phase_run_id, attempt_id FROM atlas_checkpoints WHERE checkpoint_id = ?",
            (checkpoint_id,),
        ).fetchone()
        successor = connection.execute(
            "SELECT job_id, phase_run_id, attempt_id FROM atlas_checkpoints WHERE checkpoint_id = ?",
            (superseded_by_id,),
        ).fetchone()
        if source is None or successor is None:
            raise ValueError("checkpoint supersession requires two existing checkpoints")
        if tuple(source) != tuple(successor):
            raise ValueError("checkpoint supersession must remain within one execution identity")
        record_digest = document_digest(
            {
                "checkpoint_id": checkpoint_id,
                "superseded_by_id": superseded_by_id,
                "reason": reason,
            }
        )
        try:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO atlas_checkpoint_supersessions
                    (checkpoint_id, superseded_by_id, reason, recorded_at, record_digest)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP, ?)
                """,
                (checkpoint_id, superseded_by_id, reason, record_digest),
            )
        except sqlite3.IntegrityError as exc:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="checkpoint.supersede",
                retryable=False,
                reason="checkpoint supersession conflicts with retained evidence",
            ) from exc
        return cursor.rowcount == 1

    async def record_decision(self, decision: ResumeDecision, *, transaction: Transaction) -> ResumeDecision:
        connection = _connection_for_write(transaction)
        connection.execute(
            """
            INSERT OR IGNORE INTO atlas_checkpoint_decisions
                (record_digest, checkpoint_id, decision, reason, evaluated_at, schema_version)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                decision.record_digest,
                decision.checkpoint_id,
                decision.decision,
                decision.reason,
                decision.evaluated_at.isoformat(),
                decision.schema_version,
            ),
        )
        return decision

    async def list_decisions(self, checkpoint_id: str, *, limit: int = 100) -> list[ResumeDecision]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("decision limit must be a non-negative integer")
        rows = self._store._read_connection().execute(
            """
            SELECT * FROM atlas_checkpoint_decisions
            WHERE checkpoint_id = ?
            ORDER BY evaluated_at DESC, record_digest DESC
            LIMIT ?
            """,
            (checkpoint_id, limit),
        ).fetchall()
        return [_row_decision(row) for row in rows]


__all__ = ["SQLiteCheckpointRepository"]
