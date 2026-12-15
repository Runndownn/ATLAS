"""SQLite persistence for durable attempt claims and lease heartbeats."""

from __future__ import annotations

import hmac
import sqlite3
from dataclasses import replace
from datetime import datetime
from typing import Any
from uuid import uuid4

from atlas.models.claims import (
    ClaimAuthorization,
    ClaimAuthority,
    ClaimHeartbeatRecord,
    ClaimState,
    JobClaim,
)
from atlas.models.contracts import aware_utc, bounded_text, positive_integer
from atlas.persistence.base import Transaction
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.persistence.sqlite_repositories import _connection_for_write

MAX_REPOSITORY_PAGE = 4096


def _timestamp(value: datetime) -> str:
    return aware_utc(value, field_name="timestamp").isoformat()


def _from_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _limit(value: object, *, field_name: str = "limit") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > MAX_REPOSITORY_PAGE:
        raise ValueError(f"{field_name} must be between 0 and {MAX_REPOSITORY_PAGE}")
    return value


def _row_claim(row: sqlite3.Row) -> JobClaim:
    try:
        claim = JobClaim(
            claim_id=row["claim_id"],
            job_id=row["job_id"],
            phase_run_id=row["phase_run_id"],
            attempt_id=row["attempt_id"],
            owner_id=row["owner_id"],
            fencing_generation=row["fencing_generation"],
            fencing_token=row["fencing_token"],
            state_version=row["state_version"],
            attempt_fencing_epoch=row["attempt_fencing_epoch"],
            state=row["state"],
            acquired_at=_from_timestamp(row["acquired_at"]),
            lease_expires_at=_from_timestamp(row["lease_expires_at"]),
            last_heartbeat_at=_from_timestamp(row["last_heartbeat_at"]),
            released_at=None if row["released_at"] is None else _from_timestamp(row["released_at"]),
            release_reason=row["release_reason"],
            schema_version=row["schema_version"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise PersistenceError(
            PersistenceErrorCode.SCHEMA_MISMATCH,
            operation="claim.read",
            retryable=False,
            reason="persisted claim is malformed",
        ) from exc
    if not hmac.compare_digest(claim.record_digest, str(row["record_digest"])):
        raise PersistenceError(
            PersistenceErrorCode.CORRUPTION,
            operation="claim.read",
            retryable=False,
            reason="persisted claim digest does not match its content",
        )
    return claim


def _row_heartbeat(row: sqlite3.Row) -> ClaimHeartbeatRecord:
    try:
        heartbeat = ClaimHeartbeatRecord(
            heartbeat_id=row["heartbeat_id"],
            claim_id=row["claim_id"],
            job_id=row["job_id"],
            phase_run_id=row["phase_run_id"],
            attempt_id=row["attempt_id"],
            owner_id=row["owner_id"],
            fencing_generation=row["fencing_generation"],
            sequence=row["sequence"],
            observed_at=_from_timestamp(row["observed_at"]),
            lease_expires_at=_from_timestamp(row["lease_expires_at"]),
            state_version=row["state_version"],
            outcome=row["outcome"],
            reason=row["reason"],
            schema_version=row["schema_version"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise PersistenceError(
            PersistenceErrorCode.SCHEMA_MISMATCH,
            operation="claim_heartbeat.read",
            retryable=False,
            reason="persisted claim heartbeat is malformed",
        ) from exc
    if not hmac.compare_digest(heartbeat.record_digest, str(row["record_digest"])):
        raise PersistenceError(
            PersistenceErrorCode.CORRUPTION,
            operation="claim_heartbeat.read",
            retryable=False,
            reason="persisted claim heartbeat digest does not match its content",
        )
    return heartbeat


class SQLiteClaimRepository:
    """Claim repository with compare-and-set lease mutation semantics."""

    def __init__(self, store: Any) -> None:
        self._store = store

    async def get(self, claim_id: str) -> JobClaim | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_claims WHERE claim_id = ?", (claim_id,)
        ).fetchone()
        return None if row is None else _row_claim(row)

    async def get_active_for_attempt(self, attempt_id: str) -> JobClaim | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_claims WHERE attempt_id = ? AND state = 'active'", (attempt_id,)
        ).fetchone()
        return None if row is None else _row_claim(row)

    async def list_for_attempt(self, attempt_id: str, *, limit: int = 100) -> list[JobClaim]:
        bounded_limit = _limit(limit)
        rows = self._store._read_connection().execute(
            """
            SELECT * FROM atlas_claims
            WHERE attempt_id = ?
            ORDER BY fencing_generation, claim_id
            LIMIT ?
            """,
            (attempt_id, bounded_limit),
        ).fetchall()
        return [_row_claim(row) for row in rows]

    async def list_for_owner(
        self,
        owner_id: str,
        *,
        active_only: bool = False,
        limit: int = 100,
    ) -> list[JobClaim]:
        owner = bounded_text(owner_id, field_name="owner_id", maximum=256)
        bounded_limit = _limit(limit)
        rows = self._store._read_connection().execute(
            """
            SELECT * FROM atlas_claims
            WHERE owner_id = ? AND (? = 0 OR state = 'active')
            ORDER BY acquired_at, claim_id
            LIMIT ?
            """,
            (owner, int(active_only), bounded_limit),
        ).fetchall()
        return [_row_claim(row) for row in rows]

    async def next_generation(self, attempt_id: str, *, transaction: Transaction) -> int:
        connection = _connection_for_write(transaction)
        row = connection.execute(
            "SELECT COALESCE(MAX(fencing_generation), 0) + 1 FROM atlas_claims WHERE attempt_id = ?",
            (attempt_id,),
        ).fetchone()
        return positive_integer(int(row[0]), field_name="fencing_generation")

    async def create(self, claim: JobClaim, *, transaction: Transaction) -> JobClaim:
        connection = _connection_for_write(transaction)
        payload = claim.to_dict(include_token=True)
        connection.execute(
            """
            INSERT INTO atlas_claims (
                claim_id, job_id, phase_run_id, attempt_id, owner_id,
                fencing_generation, fencing_token, state, state_version,
                attempt_fencing_epoch, acquired_at, lease_expires_at,
                last_heartbeat_at, released_at, release_reason, schema_version,
                record_digest
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload["claim_id"],
                payload["job_id"],
                payload["phase_run_id"],
                payload["attempt_id"],
                payload["owner_id"],
                payload["fencing_generation"],
                payload["fencing_token"],
                payload["state"],
                payload["state_version"],
                payload["attempt_fencing_epoch"],
                payload["acquired_at"],
                payload["lease_expires_at"],
                payload["last_heartbeat_at"],
                payload["released_at"],
                payload["release_reason"],
                payload["schema_version"],
                payload["record_digest"],
            ),
        )
        return claim

    async def renew(
        self,
        claim_id: str,
        *,
        owner_id: str,
        fencing_generation: int,
        fencing_token: str,
        expected_state_version: int,
        now: datetime,
        lease_expires_at: datetime,
        transaction: Transaction,
    ) -> JobClaim | None:
        connection = _connection_for_write(transaction)
        current = aware_utc(now, field_name="now")
        expiry = aware_utc(lease_expires_at, field_name="lease_expires_at")
        row = connection.execute("SELECT * FROM atlas_claims WHERE claim_id = ?", (claim_id,)).fetchone()
        if row is None:
            return None
        existing = _row_claim(row)
        if (
            existing.state != ClaimState.ACTIVE.value
            or existing.owner_id != owner_id
            or existing.fencing_generation != fencing_generation
            or not hmac.compare_digest(existing.fencing_token, fencing_token)
            or existing.state_version != expected_state_version
            or existing.lease_expires_at <= current
            or current < existing.last_heartbeat_at
            or expiry <= current
        ):
            return None
        updated = replace(existing, lease_expires_at=expiry, last_heartbeat_at=current)
        cursor = connection.execute(
            """
            UPDATE atlas_claims
            SET lease_expires_at = ?, last_heartbeat_at = ?, record_digest = ?
            WHERE claim_id = ? AND state = 'active' AND owner_id = ?
              AND fencing_generation = ? AND fencing_token = ?
              AND state_version = ? AND lease_expires_at > ?
              AND last_heartbeat_at <= ?
            """,
            (
                updated.lease_expires_at.isoformat(),
                updated.last_heartbeat_at.isoformat(),
                updated.record_digest,
                claim_id,
                owner_id,
                fencing_generation,
                fencing_token,
                expected_state_version,
                current.isoformat(),
                current.isoformat(),
            ),
        )
        return updated if cursor.rowcount == 1 else None

    async def release(
        self,
        authority: ClaimAuthority,
        *,
        now: datetime,
        reason: str,
        final_state: str,
        transaction: Transaction,
    ) -> JobClaim | None:
        connection = _connection_for_write(transaction)
        current = aware_utc(now, field_name="now")
        normalized_state = getattr(final_state, "value", final_state)
        if normalized_state not in {
            ClaimState.RELEASED.value,
            ClaimState.FENCED.value,
            ClaimState.COMPLETED.value,
        }:
            raise ValueError("claim release state is not terminal")
        bounded_reason = bounded_text(reason, field_name="reason", maximum=2048)
        row = connection.execute("SELECT * FROM atlas_claims WHERE claim_id = ?", (authority.claim_id,)).fetchone()
        if row is None:
            return None
        existing = _row_claim(row)
        if not _authority_matches(existing, authority) or existing.state != ClaimState.ACTIVE.value:
            return None
        updated = replace(existing, state=normalized_state, released_at=current, release_reason=bounded_reason)
        cursor = connection.execute(
            """
            UPDATE atlas_claims
            SET state = ?, released_at = ?, release_reason = ?, record_digest = ?
            WHERE claim_id = ? AND state = 'active' AND owner_id = ?
              AND fencing_generation = ? AND fencing_token = ?
            """,
            (
                updated.state,
                updated.released_at.isoformat(),
                updated.release_reason,
                updated.record_digest,
                authority.claim_id,
                authority.owner_id,
                authority.fencing_generation,
                authority.fencing_token,
            ),
        )
        return updated if cursor.rowcount == 1 else None

    async def expire(
        self,
        claim_id: str,
        *,
        now: datetime,
        reason: str,
        final_state: str,
        expected_generation: int | None = None,
        transaction: Transaction,
    ) -> JobClaim | None:
        connection = _connection_for_write(transaction)
        current = aware_utc(now, field_name="now")
        normalized_state = getattr(final_state, "value", final_state)
        if normalized_state not in {ClaimState.EXPIRED.value, ClaimState.FENCED.value}:
            raise ValueError("claim expiry state must be expired or fenced")
        bounded_reason = bounded_text(reason, field_name="reason", maximum=2048)
        row = connection.execute("SELECT * FROM atlas_claims WHERE claim_id = ?", (claim_id,)).fetchone()
        if row is None:
            return None
        existing = _row_claim(row)
        if existing.state != ClaimState.ACTIVE.value or existing.lease_expires_at > current:
            return None
        if expected_generation is not None and existing.fencing_generation != expected_generation:
            return None
        updated = replace(existing, state=normalized_state, released_at=current, release_reason=bounded_reason)
        cursor = connection.execute(
            """
            UPDATE atlas_claims
            SET state = ?, released_at = ?, release_reason = ?, record_digest = ?
            WHERE claim_id = ? AND state = 'active' AND lease_expires_at <= ?
            """,
            (
                updated.state,
                updated.released_at.isoformat(),
                updated.release_reason,
                updated.record_digest,
                claim_id,
                current.isoformat(),
            ),
        )
        return updated if cursor.rowcount == 1 else None

    async def next_heartbeat_sequence(self, claim_id: str, *, transaction: Transaction) -> int:
        connection = _connection_for_write(transaction)
        row = connection.execute(
            "SELECT COALESCE(MAX(sequence), 0) + 1 FROM atlas_claim_heartbeats WHERE claim_id = ?",
            (claim_id,),
        ).fetchone()
        return positive_integer(int(row[0]), field_name="heartbeat_sequence")

    async def append_heartbeat(self, heartbeat: ClaimHeartbeatRecord, *, transaction: Transaction) -> None:
        connection = _connection_for_write(transaction)
        payload = heartbeat.to_dict()
        connection.execute(
            """
            INSERT INTO atlas_claim_heartbeats (
                heartbeat_id, claim_id, job_id, phase_run_id, attempt_id,
                owner_id, fencing_generation, sequence, observed_at,
                lease_expires_at, state_version, outcome, reason,
                schema_version, record_digest
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload["heartbeat_id"],
                payload["claim_id"],
                payload["job_id"],
                payload["phase_run_id"],
                payload["attempt_id"],
                payload["owner_id"],
                payload["fencing_generation"],
                payload["sequence"],
                payload["observed_at"],
                payload["lease_expires_at"],
                payload["state_version"],
                payload["outcome"],
                payload["reason"],
                payload["schema_version"],
                payload["record_digest"],
            ),
        )

    async def list_heartbeats(self, claim_id: str, *, limit: int = 100) -> list[ClaimHeartbeatRecord]:
        bounded_limit = _limit(limit)
        rows = self._store._read_connection().execute(
            """
            SELECT * FROM atlas_claim_heartbeats
            WHERE claim_id = ?
            ORDER BY sequence
            LIMIT ?
            """,
            (claim_id, bounded_limit),
        ).fetchall()
        return [_row_heartbeat(row) for row in rows]

    async def authorize(
        self,
        authority: ClaimAuthority,
        *,
        now: datetime,
        transaction: Transaction,
    ) -> ClaimAuthorization:
        connection = _connection_for_write(transaction)
        current = aware_utc(now, field_name="now")
        row = connection.execute("SELECT * FROM atlas_claims WHERE claim_id = ?", (authority.claim_id,)).fetchone()
        if row is None:
            return ClaimAuthorization(False, "claim.not_found")
        claim = _row_claim(row)
        if (
            claim.attempt_id != authority.attempt_id
            or claim.job_id != authority.job_id
            or claim.phase_run_id != authority.phase_run_id
        ):
            return ClaimAuthorization(False, "claim.scope_mismatch", claim)
        if claim.owner_id != authority.owner_id:
            return ClaimAuthorization(False, "claim.owner_mismatch", claim)
        if claim.fencing_generation != authority.fencing_generation:
            return ClaimAuthorization(False, "claim.generation_mismatch", claim)
        if not hmac.compare_digest(claim.fencing_token, authority.fencing_token):
            return ClaimAuthorization(False, "claim.token_mismatch", claim)
        if claim.state != ClaimState.ACTIVE.value:
            return ClaimAuthorization(False, "claim.not_active", claim)
        if claim.lease_expires_at <= current:
            return ClaimAuthorization(False, "claim.lease_expired", claim)
        if claim.state_version != authority.state_version:
            return ClaimAuthorization(False, "claim.state_version_stale", claim)
        if claim.attempt_fencing_epoch != authority.attempt_fencing_epoch:
            return ClaimAuthorization(False, "claim.attempt_epoch_stale", claim)
        attempt_row = connection.execute(
            "SELECT state, state_version, fencing_epoch FROM atlas_attempts WHERE attempt_id = ? AND phase_run_id = ? AND job_id = ?",
            (authority.attempt_id, authority.phase_run_id, authority.job_id),
        ).fetchone()
        if attempt_row is None:
            return ClaimAuthorization(False, "claim.attempt_not_found", claim)
        if attempt_row["state"] != "running":
            return ClaimAuthorization(False, "claim.attempt_not_running", claim)
        if attempt_row["state_version"] != authority.state_version:
            return ClaimAuthorization(False, "claim.attempt_state_version_stale", claim)
        if attempt_row["fencing_epoch"] != authority.attempt_fencing_epoch:
            return ClaimAuthorization(False, "claim.attempt_epoch_mismatch", claim)
        return ClaimAuthorization(True, "accepted", claim)

    async def record_failure(
        self,
        authority: ClaimAuthority,
        *,
        now: datetime,
        code: str,
        outcome: str,
        transaction: Transaction,
    ) -> None:
        connection = _connection_for_write(transaction)
        current = aware_utc(now, field_name="now")
        row = connection.execute("SELECT * FROM atlas_claims WHERE claim_id = ?", (authority.claim_id,)).fetchone()
        if row is None:
            return
        claim = _row_claim(row)
        sequence = await self.next_heartbeat_sequence(claim.claim_id, transaction=transaction)
        heartbeat = ClaimHeartbeatRecord(
            heartbeat_id=f"{claim.claim_id}:heartbeat:{sequence}:{uuid4().hex}",
            claim_id=claim.claim_id,
            job_id=claim.job_id,
            phase_run_id=claim.phase_run_id,
            attempt_id=claim.attempt_id,
            owner_id=claim.owner_id,
            fencing_generation=claim.fencing_generation,
            sequence=sequence,
            observed_at=current,
            lease_expires_at=max(claim.lease_expires_at, current),
            state_version=claim.state_version,
            outcome=outcome,
            reason=bounded_text(code, field_name="code", maximum=128),
        )
        await self.append_heartbeat(heartbeat, transaction=transaction)


def _authority_matches(claim: JobClaim, authority: ClaimAuthority) -> bool:
    return (
        claim.claim_id == authority.claim_id
        and claim.attempt_id == authority.attempt_id
        and claim.job_id == authority.job_id
        and claim.phase_run_id == authority.phase_run_id
        and claim.owner_id == authority.owner_id
        and claim.fencing_generation == authority.fencing_generation
        and hmac.compare_digest(claim.fencing_token, authority.fencing_token)
        and claim.state_version == authority.state_version
        and claim.attempt_fencing_epoch == authority.attempt_fencing_epoch
    )


__all__ = ["SQLiteClaimRepository"]
