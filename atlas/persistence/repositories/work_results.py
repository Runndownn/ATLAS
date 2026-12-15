"""Append-only persistence for coordinator result acceptance evidence."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Mapping
from uuid import uuid4

from atlas.execution.base import WorkResult
from atlas.models.contracts import aware_utc, bounded_text, json_safe, sha256_digest
from atlas.persistence.base import Transaction
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.persistence.sqlite_repositories import _connection_for_write


WORK_RESULT_EVIDENCE_SCHEMA_VERSION = "1.0"
MAX_EVIDENCE_DOCUMENT_BYTES = 16 * 1024 * 1024


def _opaque(value: object, *, field_name: str, maximum: int = 256) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=maximum)
    if any(character.isspace() for character in normalized):
        raise ValueError(f"{field_name} must not contain whitespace")
    return normalized


def _optional_opaque(value: object, *, field_name: str, maximum: int = 256) -> str | None:
    return None if value is None else _opaque(value, field_name=field_name, maximum=maximum)


def _token(value: object, *, field_name: str, maximum: int = 128) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=maximum)
    allowed = set("abcdefghijklmnopqrstuvwxyz0123456789._:-")
    if any(character not in allowed for character in normalized) or not normalized[0].isalnum():
        raise ValueError(f"{field_name} must be a lowercase evidence token")
    return normalized


def _canonical_payload(value: Mapping[str, Any], *, field_name: str) -> dict[str, Any]:
    normalized = json_safe(value, path=field_name)
    if not isinstance(normalized, dict):  # pragma: no cover - guarded by the annotation
        raise ValueError(f"{field_name} must be an object")
    encoded = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(encoded) > MAX_EVIDENCE_DOCUMENT_BYTES:
        raise ValueError(f"{field_name} exceeds the evidence byte bound")
    return normalized


def _evidence_digest(document: Mapping[str, Any]) -> str:
    normalized = _canonical_payload(document, field_name="evidence")
    encoded = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class WorkResultEvidence:
    """Immutable accepted/rejected observation retained by the coordinator."""

    evidence_id: str
    work_id: str
    spec_digest: str
    result_digest: str
    attempt_id: str | None
    phase_run_id: str | None
    job_id: str | None
    fencing_token: str
    status: str
    accepted: bool
    validation_code: str
    validation_issues: tuple[Mapping[str, Any], ...] = ()
    result_payload: Mapping[str, Any] = field(default_factory=dict)
    transition_id: str | None = None
    recorded_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = WORK_RESULT_EVIDENCE_SCHEMA_VERSION
    evidence_digest: str = ""

    def __post_init__(self) -> None:
        for field_name in ("evidence_id", "work_id", "fencing_token"):
            object.__setattr__(self, field_name, _opaque(getattr(self, field_name), field_name=field_name))
        for field_name in ("attempt_id", "phase_run_id", "job_id"):
            object.__setattr__(self, field_name, _optional_opaque(getattr(self, field_name), field_name=field_name))
        if (self.phase_run_id is None) != (self.job_id is None):
            raise ValueError("phase_run_id and job_id must be supplied together")
        for field_name in ("spec_digest", "result_digest"):
            object.__setattr__(self, field_name, sha256_digest(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "status", _token(self.status, field_name="status"))
        if not isinstance(self.accepted, bool):
            raise TypeError("accepted must be a boolean")
        object.__setattr__(self, "validation_code", _token(self.validation_code, field_name="validation_code"))
        if not isinstance(self.validation_issues, (tuple, list)):
            raise TypeError("validation_issues must be an array")
        normalized_issues = tuple(_canonical_payload(dict(item), field_name="validation_issue") for item in self.validation_issues)
        object.__setattr__(self, "validation_issues", normalized_issues)
        object.__setattr__(self, "result_payload", _canonical_payload(dict(self.result_payload), field_name="result_payload"))
        if self.transition_id is not None:
            object.__setattr__(self, "transition_id", _opaque(self.transition_id, field_name="transition_id"))
        object.__setattr__(self, "recorded_at", aware_utc(self.recorded_at, field_name="recorded_at"))
        if self.schema_version != WORK_RESULT_EVIDENCE_SCHEMA_VERSION:
            raise ValueError(f"unsupported work-result evidence schema {self.schema_version!r}")
        unsigned = self._unsigned_dict()
        expected = _evidence_digest(unsigned)
        if self.evidence_digest:
            supplied = sha256_digest(self.evidence_digest, field_name="evidence_digest")
            if supplied != expected:
                raise ValueError("evidence_digest does not match the retained result evidence")
        else:
            object.__setattr__(self, "evidence_digest", expected)

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "evidence_id": self.evidence_id,
            "work_id": self.work_id,
            "spec_digest": self.spec_digest,
            "result_digest": self.result_digest,
            "attempt_id": self.attempt_id,
            "phase_run_id": self.phase_run_id,
            "job_id": self.job_id,
            "fencing_token": self.fencing_token,
            "status": self.status,
            "accepted": self.accepted,
            "validation_code": self.validation_code,
            "validation_issues": list(self.validation_issues),
            "result_payload": dict(self.result_payload),
            "transition_id": self.transition_id,
            "recorded_at": self.recorded_at.isoformat(),
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "evidence_digest": self.evidence_digest}

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "WorkResultEvidence":
        return cls(
            evidence_id=row["evidence_id"],
            work_id=row["work_id"],
            spec_digest=row["spec_digest"],
            result_digest=row["result_digest"],
            attempt_id=row["attempt_id"],
            phase_run_id=row["phase_run_id"],
            job_id=row["job_id"],
            fencing_token=row["fencing_token"],
            status=row["status"],
            accepted=bool(row["accepted"]),
            validation_code=row["validation_code"],
            validation_issues=tuple(json.loads(row["validation_issues_json"])),
            result_payload=json.loads(row["result_payload_json"]),
            transition_id=row["transition_id"],
            recorded_at=datetime.fromisoformat(row["recorded_at"]),
            schema_version=row["schema_version"],
            evidence_digest=row["evidence_digest"],
        )


class SQLiteWorkResultRepository:
    """Own append-only result evidence and exact replay lookups."""

    def __init__(self, store: Any) -> None:
        self._store = store

    async def get_exact(self, work_id: str, result_digest: str) -> WorkResultEvidence | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_work_result_evidence WHERE work_id = ? AND result_digest = ?",
            (work_id, result_digest),
        ).fetchone()
        return None if row is None else WorkResultEvidence.from_row(row)

    async def list_by_work(self, work_id: str, *, limit: int = 100) -> list[WorkResultEvidence]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("work-result evidence limit must be a non-negative integer")
        rows = self._store._read_connection().execute(
            "SELECT * FROM atlas_work_result_evidence WHERE work_id = ? ORDER BY recorded_at, evidence_id LIMIT ?",
            (work_id, limit),
        ).fetchall()
        return [WorkResultEvidence.from_row(row) for row in rows]

    async def append(self, evidence: WorkResultEvidence, *, transaction: Transaction) -> WorkResultEvidence:
        connection = _connection_for_write(transaction)
        existing = connection.execute(
            "SELECT * FROM atlas_work_result_evidence WHERE work_id = ? AND result_digest = ?",
            (evidence.work_id, evidence.result_digest),
        ).fetchone()
        if existing is not None:
            current = WorkResultEvidence.from_row(existing)
            if current.to_dict() != evidence.to_dict():
                raise PersistenceError(
                    PersistenceErrorCode.CONSTRAINT,
                    operation="work_result.append",
                    retryable=False,
                    reason="identical work/result identity has conflicting retained evidence",
                )
            return current
        try:
            connection.execute(
                """
                INSERT INTO atlas_work_result_evidence (
                    evidence_id, work_id, spec_digest, result_digest,
                    attempt_id, phase_run_id, job_id, fencing_token, status,
                    accepted, validation_code, validation_issues_json,
                    result_payload_json, transition_id, recorded_at,
                    schema_version, evidence_digest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    evidence.evidence_id,
                    evidence.work_id,
                    evidence.spec_digest,
                    evidence.result_digest,
                    evidence.attempt_id,
                    evidence.phase_run_id,
                    evidence.job_id,
                    evidence.fencing_token,
                    evidence.status,
                    int(evidence.accepted),
                    evidence.validation_code,
                    json.dumps(list(evidence.validation_issues), ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    json.dumps(evidence.result_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    evidence.transition_id,
                    evidence.recorded_at.isoformat(),
                    evidence.schema_version,
                    evidence.evidence_digest,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="work_result.append",
                retryable=False,
                reason="work-result evidence identity or attempt ownership conflicts with retained state",
            ) from exc
        return evidence


def evidence_for_result(
    result: WorkResult | None,
    *,
    spec_digest: str,
    attempt_id: str,
    phase_run_id: str | None,
    job_id: str | None,
    fencing_token: str,
    accepted: bool,
    validation_code: str,
    validation_issues: tuple[Mapping[str, Any], ...],
    status: str | None = None,
    transition_id: str | None = None,
    malformed_payload_digest: str | None = None,
    work_id: str | None = None,
) -> WorkResultEvidence:
    """Build bounded evidence for a parsed or malformed result."""

    if result is not None:
        payload = result.to_dict()
        work_id = result.work_id
        result_digest = result.result_digest
        result_status = result.status
    else:
        work_id = work_id or f"invalid:{attempt_id}"
        payload = {"malformed": True, "validation_issues": list(validation_issues)}
        result_digest = malformed_payload_digest or _evidence_digest(payload)
        result_status = status or "rejected"
    return WorkResultEvidence(
        evidence_id=str(uuid4()),
        work_id=work_id,
        spec_digest=spec_digest,
        result_digest=result_digest,
        attempt_id=attempt_id,
        phase_run_id=phase_run_id,
        job_id=job_id,
        fencing_token=fencing_token,
        status=status or result_status,
        accepted=accepted,
        validation_code=validation_code,
        validation_issues=validation_issues,
        result_payload=payload,
        transition_id=transition_id,
    )


__all__ = [
    "MAX_EVIDENCE_DOCUMENT_BYTES",
    "SQLiteWorkResultRepository",
    "WORK_RESULT_EVIDENCE_SCHEMA_VERSION",
    "WorkResultEvidence",
    "evidence_for_result",
]
