"""SQLite persistence for guarded, evidence-bound promotion decisions."""

from __future__ import annotations

import sqlite3
from typing import Any

from atlas.models.review import (
    PromotionDecision,
    ReviewIntegrityError,
    ReviewStaleError,
)
from atlas.persistence.base import Transaction
from atlas.persistence.sqlite_repositories import _connection_for_write


def _row_decision(row: sqlite3.Row) -> PromotionDecision:
    payload = {
        "decision_id": row["decision_id"],
        "schema_version": row["schema_version"],
        "job_id": row["job_id"],
        "phase_run_id": row["phase_run_id"],
        "attempt_id": row["attempt_id"],
        "subject_kind": row["subject_kind"],
        "subject_ref": row["subject_ref"],
        "policy_scope": row["policy_scope"],
        "evidence_set_digest": row["evidence_set_digest"],
        "policy_id": row["policy_id"],
        "policy_version": row["policy_version"],
        "policy_digest": row["policy_digest"],
        "actor_type": row["actor_type"],
        "actor_id": row["actor_id"],
        "decision": row["decision"],
        "reason_code": row["reason_code"],
        "reason": row["reason"],
        "lifecycle_version": row["lifecycle_version"],
        "command_id": row["command_id"],
        "decided_at": row["decided_at"],
        "valid_until": row["valid_until"],
        "supersedes_decision_id": row["supersedes_decision_id"],
        "record_digest": row["record_digest"],
    }
    try:
        return PromotionDecision.from_dict(payload)
    except (TypeError, ValueError) as exc:
        raise ReviewIntegrityError("persisted promotion decision is malformed") from exc


class SQLiteReviewRepository:
    """Append-only decision history plus one guarded current head per scope."""

    def __init__(self, store: Any) -> None:
        self._store = store

    @staticmethod
    def _scope_values(decision: PromotionDecision) -> tuple[object, ...]:
        return (decision.subject_kind, decision.subject_ref, decision.policy_id, decision.policy_scope)

    @staticmethod
    def _values(decision: PromotionDecision) -> tuple[object, ...]:
        payload = decision.to_dict()
        return (
            payload["decision_id"],
            payload["decision_id"],
            payload["schema_version"],
            payload["job_id"],
            payload["phase_run_id"],
            payload["attempt_id"],
            payload["subject_kind"],
            payload["subject_ref"],
            payload["policy_scope"],
            payload["evidence_set_digest"],
            payload["policy_id"],
            payload["policy_version"],
            payload["policy_digest"],
            payload["actor_type"],
            payload["actor_id"],
            payload["decision"],
            payload["reason_code"],
            payload["reason"],
            payload["lifecycle_version"],
            payload["command_id"],
            payload["decided_at"],
            payload["valid_until"],
            payload["supersedes_decision_id"],
            payload["record_digest"],
        )

    async def get(self, decision_id: str) -> PromotionDecision | None:
        if not isinstance(decision_id, str) or len(decision_id) != 64:
            raise ValueError("decision_id must be a SHA-256 identity digest")
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_promotion_decisions WHERE decision_id = ?",
            (decision_id,),
        ).fetchone()
        return None if row is None else _row_decision(row)

    async def get_by_command(self, command_id: str) -> PromotionDecision | None:
        if not isinstance(command_id, str) or not command_id:
            raise ValueError("command_id must be a bounded non-empty string")
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_promotion_decisions WHERE command_id = ?",
            (command_id,),
        ).fetchone()
        return None if row is None else _row_decision(row)

    async def get_current(
        self,
        *,
        subject_kind: str,
        subject_ref: str,
        policy_id: str,
        policy_scope: str,
    ) -> PromotionDecision | None:
        row = self._store._read_connection().execute(
            """
            SELECT d.*
            FROM atlas_promotion_decision_heads h
            JOIN atlas_promotion_decisions d ON d.decision_id = h.decision_id
            WHERE h.subject_kind = ? AND h.subject_ref = ?
              AND h.policy_id = ? AND h.policy_scope = ?
            """,
            (subject_kind, subject_ref, policy_id, policy_scope),
        ).fetchone()
        return None if row is None else _row_decision(row)

    async def list_history(
        self,
        *,
        subject_kind: str,
        subject_ref: str,
        policy_id: str,
        policy_scope: str,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[PromotionDecision, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        connection = self._store._read_connection()
        rows = connection.execute(
            """
            SELECT * FROM atlas_promotion_decisions
            WHERE subject_kind = ? AND subject_ref = ?
              AND policy_id = ? AND policy_scope = ?
            ORDER BY decided_at, decision_id
            LIMIT ? OFFSET ?
            """,
            (subject_kind, subject_ref, policy_id, policy_scope, limit, offset),
        ).fetchall()
        return tuple(_row_decision(row) for row in rows)

    async def append_guarded(
        self,
        decision: PromotionDecision,
        *,
        expected_current_decision_id: str | None,
        expected_lifecycle_version: int,
        transaction: Transaction,
    ) -> tuple[PromotionDecision, bool]:
        """Append one decision iff the command still owns the current head.

        The boolean is ``True`` for a new decision and ``False`` for an exact
        command replay.  A command ID can never be reused for a different
        decision, and a scope can have only one head row.
        """

        if not isinstance(decision, PromotionDecision):
            raise TypeError("decision must be a PromotionDecision")
        if isinstance(expected_lifecycle_version, bool) or not isinstance(expected_lifecycle_version, int) or expected_lifecycle_version < 0:
            raise ValueError("expected_lifecycle_version must be a non-negative integer")
        connection = _connection_for_write(transaction)
        existing_row = connection.execute(
            "SELECT * FROM atlas_promotion_decisions WHERE command_id = ?",
            (decision.command_id,),
        ).fetchone()
        if existing_row is not None:
            existing = _row_decision(existing_row)
            if existing.to_dict() != decision.to_dict():
                raise ReviewIntegrityError("command_id already has a conflicting retained decision")
            return existing, False

        head = connection.execute(
            """
            SELECT * FROM atlas_promotion_decision_heads
            WHERE subject_kind = ? AND subject_ref = ?
              AND policy_id = ? AND policy_scope = ?
            """,
            self._scope_values(decision),
        ).fetchone()
        current_id = None if head is None else head["decision_id"]
        if current_id != expected_current_decision_id:
            raise ReviewStaleError(
                "review command is stale: expected current decision does not match the durable head"
            )
        if decision.lifecycle_version != expected_lifecycle_version:
            raise ReviewStaleError("review command lifecycle version does not match the decision record")
        if head is None:
            if decision.supersedes_decision_id is not None:
                raise ReviewIntegrityError("initial decision cannot supersede an absent decision")
        elif decision.supersedes_decision_id != current_id:
            raise ReviewStaleError("new decision must supersede the current durable decision")

        try:
            connection.execute(
                """
                INSERT INTO atlas_promotion_decisions (
                    decision_id, identity_digest, schema_version, job_id,
                    phase_run_id, attempt_id, subject_kind, subject_ref,
                    policy_scope, evidence_set_digest, policy_id, policy_version,
                    policy_digest, actor_type, actor_id, decision, reason_code,
                    reason, lifecycle_version, command_id, decided_at, valid_until,
                    supersedes_decision_id, record_digest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                self._values(decision),
            )
            if head is None:
                connection.execute(
                    """
                    INSERT INTO atlas_promotion_decision_heads (
                        subject_kind, subject_ref, policy_id, policy_scope,
                        decision_id, lifecycle_version, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (*self._scope_values(decision), decision.decision_id, decision.lifecycle_version, decision.decided_at.isoformat()),
                )
            else:
                connection.execute(
                    """
                    UPDATE atlas_promotion_decision_heads
                    SET decision_id = ?, lifecycle_version = ?, updated_at = ?
                    WHERE subject_kind = ? AND subject_ref = ?
                      AND policy_id = ? AND policy_scope = ?
                    """,
                    (
                        decision.decision_id,
                        decision.lifecycle_version,
                        decision.decided_at.isoformat(),
                        *self._scope_values(decision),
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise ReviewIntegrityError("decision identity or current-head binding conflicts with retained state") from exc
        return decision, True


__all__ = ["SQLiteReviewRepository"]
