"""SQLite persistence for immutable startup-recovery decisions."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from atlas.recovery.models import RecoveryDecision
from atlas.persistence.base import Transaction
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.persistence.sqlite_repositories import _connection_for_write


def _row_decision(row: sqlite3.Row) -> RecoveryDecision:
    try:
        evidence_refs = tuple(json.loads(row["evidence_refs_json"]))
        decision = RecoveryDecision(
            decision_id=row["decision_id"],
            job_id=row["job_id"],
            phase_run_id=row["phase_run_id"],
            attempt_id=row["attempt_id"],
            phase=row["phase"],
            phase_state=row["phase_state"],
            attempt_state=row["attempt_state"],
            operation_id=row["operation_id"],
            operation_semantics_id=row["operation_semantics_id"],
            operation_semantics_version=row["operation_semantics_version"],
            operation_semantics_digest=row["operation_semantics_digest"],
            policy_id=row["policy_id"],
            policy_version=row["policy_version"],
            policy_digest=row["policy_digest"],
            disposition=row["disposition"],
            reason_code=row["reason_code"],
            reason=row["reason"],
            evidence_refs=evidence_refs,
            effect_boundary=row["effect_boundary"],
            next_action=row["next_action"],
            checkpoint_ref=row["checkpoint_ref"],
            startup_generation=row["startup_generation"],
            evaluated_at=datetime.fromisoformat(row["evaluated_at"]),
            schema_version=row["schema_version"],
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise PersistenceError(
            PersistenceErrorCode.SCHEMA_MISMATCH,
            operation="recovery_decision.read",
            retryable=False,
            reason="persisted recovery decision is malformed",
        ) from exc
    if decision.decision_digest != row["decision_digest"]:
        raise PersistenceError(
            PersistenceErrorCode.CORRUPTION,
            operation="recovery_decision.read",
            retryable=False,
            reason="persisted recovery decision digest does not match its content",
        )
    return decision


class SQLiteRecoveryDecisionRepository:
    """Write-once decision authority keyed by immutable attempt identity."""

    def __init__(self, store: Any) -> None:
        self._store = store

    async def create_or_get(
        self,
        decision: RecoveryDecision,
        *,
        transaction: Transaction,
    ) -> tuple[RecoveryDecision, bool]:
        connection = _connection_for_write(transaction)
        existing_row = connection.execute(
            "SELECT * FROM atlas_recovery_decisions WHERE attempt_id = ?",
            (decision.attempt_id,),
        ).fetchone()
        if existing_row is not None:
            return _row_decision(existing_row), False
        payload = decision.to_dict()
        try:
            connection.execute(
                """
                INSERT INTO atlas_recovery_decisions (
                    decision_id, job_id, phase_run_id, attempt_id, phase,
                    phase_state, attempt_state, operation_id,
                    operation_semantics_id, operation_semantics_version,
                    operation_semantics_digest, policy_id, policy_version,
                    policy_digest, disposition, reason_code, reason,
                    evidence_refs_json, effect_boundary, next_action,
                    checkpoint_ref, startup_generation, evaluated_at,
                    schema_version, decision_digest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload["decision_id"],
                    payload["job_id"],
                    payload["phase_run_id"],
                    payload["attempt_id"],
                    payload["phase"],
                    payload["phase_state"],
                    payload["attempt_state"],
                    payload["operation_id"],
                    payload["operation_semantics_id"],
                    payload["operation_semantics_version"],
                    payload["operation_semantics_digest"],
                    payload["policy_id"],
                    payload["policy_version"],
                    payload["policy_digest"],
                    payload["disposition"],
                    payload["reason_code"],
                    payload["reason"],
                    json.dumps(payload["evidence_refs"], ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    payload["effect_boundary"],
                    payload["next_action"],
                    payload["checkpoint_ref"],
                    payload["startup_generation"],
                    payload["evaluated_at"],
                    payload["schema_version"],
                    payload["decision_digest"],
                ),
            )
        except sqlite3.IntegrityError:
            existing_row = connection.execute(
                "SELECT * FROM atlas_recovery_decisions WHERE attempt_id = ?",
                (decision.attempt_id,),
            ).fetchone()
            if existing_row is None:
                raise
            return _row_decision(existing_row), False
        return decision, True

    async def get(self, decision_id: str) -> RecoveryDecision | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_recovery_decisions WHERE decision_id = ?",
            (decision_id,),
        ).fetchone()
        return None if row is None else _row_decision(row)

    async def get_for_attempt(self, attempt_id: str) -> RecoveryDecision | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_recovery_decisions WHERE attempt_id = ?",
            (attempt_id,),
        ).fetchone()
        return None if row is None else _row_decision(row)

    async def list(
        self,
        *,
        job_id: str | None = None,
        disposition: str | None = None,
        limit: int = 1000,
    ) -> list[RecoveryDecision]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0 or limit > 10_000:
            raise ValueError("recovery decision limit must be between 0 and 10000")
        rows = self._store._read_connection().execute(
            """
            SELECT * FROM atlas_recovery_decisions
            WHERE (? IS NULL OR job_id = ?)
              AND (? IS NULL OR disposition = ?)
            ORDER BY evaluated_at, decision_id
            LIMIT ?
            """,
            (job_id, job_id, disposition, disposition, limit),
        ).fetchall()
        return [_row_decision(row) for row in rows]


__all__ = ["SQLiteRecoveryDecisionRepository"]
