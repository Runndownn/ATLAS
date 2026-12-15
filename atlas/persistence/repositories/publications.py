"""SQLite persistence for staged publications and bidirectional lineage."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from atlas.models.contracts import document_digest
from atlas.models.publication import (
    DestinationPublication,
    PublicationAttempt,
    PublicationIntegrityError,
    PublicationRequest,
)
from atlas.persistence.base import Transaction
from atlas.persistence.sqlite_repositories import _connection_for_write


_REQUEST_COLUMNS = (
    "request_id",
    "request_digest",
    "schema_version",
    "job_id",
    "subject_kind",
    "subject_ref",
    "policy_scope",
    "decision_id",
    "evidence_set_digest",
    "evidence_ids_json",
    "content_id",
    "content_size_bytes",
    "adapter_id",
    "destination_id",
    "target_relative_path",
    "idempotency_key",
    "created_at",
    "record_digest",
)
_ATTEMPT_COLUMNS = (
    "attempt_id",
    "request_id",
    "request_digest",
    "idempotency_key",
    "adapter_id",
    "destination_id",
    "target_relative_path",
    "attempt_number",
    "status",
    "stage_ref",
    "stage_digest",
    "commit_mode",
    "publication_id",
    "destination_identity_digest",
    "verified_content_id",
    "verified_size_bytes",
    "error_code",
    "error_reason",
    "created_at",
    "updated_at",
    "ended_at",
    "state_version",
    "schema_version",
    "record_digest",
)
_PUBLICATION_COLUMNS = (
    "publication_id",
    "request_id",
    "attempt_id",
    "request_digest",
    "decision_id",
    "evidence_set_digest",
    "idempotency_key",
    "adapter_id",
    "destination_id",
    "target_relative_path",
    "content_id",
    "content_size_bytes",
    "commit_mode",
    "destination_identity_digest",
    "destination_device",
    "destination_inode",
    "destination_size_bytes",
    "destination_mtime_ns",
    "destination_mode",
    "verified_at",
    "schema_version",
    "record_digest",
)
_CONTENT_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _row_request(row: sqlite3.Row) -> PublicationRequest:
    payload = {column: row[column] for column in _REQUEST_COLUMNS if column != "evidence_ids_json"}
    try:
        evidence_ids = json.loads(row["evidence_ids_json"])
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise PublicationIntegrityError("publication request evidence identity list is malformed") from exc
    payload["evidence_ids"] = evidence_ids
    return PublicationRequest.from_dict(payload)


def _row_attempt(row: sqlite3.Row) -> PublicationAttempt:
    return PublicationAttempt.from_dict({column: row[column] for column in _ATTEMPT_COLUMNS})


def _row_publication(row: sqlite3.Row) -> DestinationPublication:
    return DestinationPublication.from_dict({column: row[column] for column in _PUBLICATION_COLUMNS})


def _bounded_limit(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= 1000:
        raise ValueError("publication limit must be between 1 and 1000")
    return limit


def _row_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {str(key): row[key] for key in row.keys()}


def _safe_json(value: str | None) -> Any:
    if value is None:
        return None
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


class SQLitePublicationRepository:
    """Persist intent before side effects and retain every effect observation."""

    def __init__(self, store: Any) -> None:
        self._store = store

    @staticmethod
    def _request_values(request: PublicationRequest) -> tuple[object, ...]:
        payload = request.to_dict()
        return tuple(
            json.dumps(payload["evidence_ids"], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            if column == "evidence_ids_json"
            else payload[column]
            for column in _REQUEST_COLUMNS
        )

    @staticmethod
    def _attempt_values(attempt: PublicationAttempt) -> tuple[object, ...]:
        payload = attempt.to_dict()
        return tuple(payload[column] for column in _ATTEMPT_COLUMNS)

    @staticmethod
    def _publication_values(publication: DestinationPublication) -> tuple[object, ...]:
        payload = publication.to_dict()
        return tuple(payload[column] for column in _PUBLICATION_COLUMNS)

    @staticmethod
    def _event_payload(
        attempt: PublicationAttempt,
        *,
        from_status: str | None,
        reason_code: str,
    ) -> dict[str, Any]:
        payload = {
            "attempt_id": attempt.attempt_id,
            "from_status": from_status,
            "to_status": attempt.status,
            "reason_code": reason_code,
            "occurred_at": attempt.updated_at.isoformat(),
        }
        payload["event_digest"] = document_digest(payload)
        payload["event_id"] = payload["event_digest"]
        return payload

    @classmethod
    def _append_event(
        cls,
        connection: sqlite3.Connection,
        attempt: PublicationAttempt,
        *,
        from_status: str | None,
        reason_code: str,
    ) -> None:
        payload = cls._event_payload(attempt, from_status=from_status, reason_code=reason_code)
        try:
            connection.execute(
                """
                INSERT INTO atlas_publication_attempt_events (
                    event_id, attempt_id, from_status, to_status, reason_code,
                    occurred_at, event_digest
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload["event_id"],
                    payload["attempt_id"],
                    payload["from_status"],
                    payload["to_status"],
                    reason_code,
                    payload["occurred_at"],
                    payload["event_digest"],
                ),
            )
        except sqlite3.IntegrityError as exc:
            existing = connection.execute(
                "SELECT * FROM atlas_publication_attempt_events WHERE event_id = ?",
                (payload["event_id"],),
            ).fetchone()
            if existing is None or _row_dict(existing) != payload:
                raise PublicationIntegrityError("publication attempt event conflicts with retained history") from exc

    async def create_or_get_request(
        self,
        request: PublicationRequest,
        *,
        transaction: Transaction,
    ) -> tuple[PublicationRequest, bool]:
        if not isinstance(request, PublicationRequest):
            raise TypeError("request must be a PublicationRequest")
        connection = _connection_for_write(transaction)
        existing_row = connection.execute(
            "SELECT * FROM atlas_publication_requests WHERE idempotency_key = ?",
            (request.idempotency_key,),
        ).fetchone()
        if existing_row is not None:
            existing = _row_request(existing_row)
            if existing.to_dict() != request.to_dict():
                raise PublicationIntegrityError("publication idempotency key has conflicting request evidence")
            return existing, False
        existing_row = connection.execute(
            "SELECT * FROM atlas_publication_requests WHERE request_id = ?",
            (request.request_id,),
        ).fetchone()
        if existing_row is not None:
            existing = _row_request(existing_row)
            if existing.to_dict() != request.to_dict():
                raise PublicationIntegrityError("request_id has conflicting publication intent")
            return existing, False
        try:
            connection.execute(
                f"INSERT INTO atlas_publication_requests ({', '.join(_REQUEST_COLUMNS)}) VALUES ({', '.join('?' for _ in _REQUEST_COLUMNS)})",
                self._request_values(request),
            )
        except sqlite3.IntegrityError as exc:
            raise PublicationIntegrityError("publication request conflicts with retained state") from exc
        return request, True

    async def get_request(self, request_id: str) -> PublicationRequest | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_publication_requests WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        return None if row is None else _row_request(row)

    async def list_requests(self, job_id: str, *, limit: int = 1000) -> tuple[PublicationRequest, ...]:
        limit = _bounded_limit(limit)
        rows = self._store._read_connection().execute(
            "SELECT * FROM atlas_publication_requests WHERE job_id = ? ORDER BY created_at, request_id LIMIT ?",
            (job_id, limit),
        ).fetchall()
        return tuple(_row_request(row) for row in rows)

    async def get_request_by_idempotency(self, idempotency_key: str) -> PublicationRequest | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_publication_requests WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        return None if row is None else _row_request(row)

    async def create_attempt(
        self,
        attempt: PublicationAttempt,
        *,
        transaction: Transaction,
        reason_code: str = "attempt_planned",
    ) -> PublicationAttempt:
        if not isinstance(attempt, PublicationAttempt):
            raise TypeError("attempt must be a PublicationAttempt")
        connection = _connection_for_write(transaction)
        request_row = connection.execute(
            "SELECT request_digest, idempotency_key, adapter_id, destination_id, target_relative_path FROM atlas_publication_requests WHERE request_id = ?",
            (attempt.request_id,),
        ).fetchone()
        if request_row is None:
            raise PublicationIntegrityError("publication attempt refers to an unknown request")
        if any(
            (
                attempt.request_digest != request_row["request_digest"],
                attempt.idempotency_key != request_row["idempotency_key"],
                attempt.adapter_id != request_row["adapter_id"],
                attempt.destination_id != request_row["destination_id"],
                attempt.target_relative_path != request_row["target_relative_path"],
            )
        ):
            raise PublicationIntegrityError("publication attempt does not match its immutable request")
        existing_row = connection.execute(
            "SELECT * FROM atlas_publication_attempts WHERE attempt_id = ?",
            (attempt.attempt_id,),
        ).fetchone()
        if existing_row is not None:
            existing = _row_attempt(existing_row)
            if existing.to_dict() != attempt.to_dict():
                raise PublicationIntegrityError("attempt_id has conflicting publication attempt evidence")
            return existing
        try:
            connection.execute(
                f"INSERT INTO atlas_publication_attempts ({', '.join(_ATTEMPT_COLUMNS)}) VALUES ({', '.join('?' for _ in _ATTEMPT_COLUMNS)})",
                self._attempt_values(attempt),
            )
            self._append_event(connection, attempt, from_status=None, reason_code=reason_code)
        except sqlite3.IntegrityError as exc:
            raise PublicationIntegrityError("publication attempt conflicts with retained state") from exc
        return attempt

    async def get_attempt(self, attempt_id: str) -> PublicationAttempt | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_publication_attempts WHERE attempt_id = ?",
            (attempt_id,),
        ).fetchone()
        return None if row is None else _row_attempt(row)

    async def list_attempts(self, request_id: str, *, limit: int = 1000) -> tuple[PublicationAttempt, ...]:
        limit = _bounded_limit(limit)
        rows = self._store._read_connection().execute(
            "SELECT * FROM atlas_publication_attempts WHERE request_id = ? ORDER BY attempt_number, attempt_id LIMIT ?",
            (request_id, limit),
        ).fetchall()
        return tuple(_row_attempt(row) for row in rows)

    async def list_unresolved_attempts(self, *, limit: int = 1000) -> tuple[PublicationAttempt, ...]:
        limit = _bounded_limit(limit)
        rows = self._store._read_connection().execute(
            """
            SELECT * FROM atlas_publication_attempts
            WHERE status IN ('planned', 'staged', 'unknown', 'reconciliation_required')
            ORDER BY created_at, attempt_id
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return tuple(_row_attempt(row) for row in rows)

    async def transition_attempt(
        self,
        attempt: PublicationAttempt,
        *,
        expected_state_version: int,
        transaction: Transaction,
        reason_code: str,
    ) -> PublicationAttempt:
        if not isinstance(attempt, PublicationAttempt):
            raise TypeError("attempt must be a PublicationAttempt")
        if isinstance(expected_state_version, bool) or not isinstance(expected_state_version, int) or expected_state_version < 0:
            raise ValueError("expected_state_version must be a non-negative integer")
        connection = _connection_for_write(transaction)
        current_row = connection.execute(
            "SELECT * FROM atlas_publication_attempts WHERE attempt_id = ?",
            (attempt.attempt_id,),
        ).fetchone()
        if current_row is None:
            raise PublicationIntegrityError("publication attempt does not exist")
        current = _row_attempt(current_row)
        if current.state_version != expected_state_version:
            raise PublicationIntegrityError("publication attempt state version is stale")
        identity_fields = (
            "request_id", "request_digest", "idempotency_key", "adapter_id",
            "destination_id", "target_relative_path", "attempt_number", "created_at",
        )
        if any(getattr(current, field_name) != getattr(attempt, field_name) for field_name in identity_fields):
            raise PublicationIntegrityError("publication attempt identity changed during transition")
        if attempt.state_version != expected_state_version + 1:
            raise PublicationIntegrityError("publication attempt transition must increment state_version by one")
        allowed = {
            "planned": {"staged", "failed", "unknown", "reconciliation_required"},
            "staged": {"succeeded", "failed", "unknown", "reconciliation_required"},
            "unknown": {"succeeded", "failed", "reconciliation_required"},
            "reconciliation_required": {"succeeded", "failed"},
            "succeeded": set(),
            "failed": set(),
        }
        if attempt.status not in allowed[current.status]:
            raise PublicationIntegrityError(f"invalid publication attempt transition {current.status}->{attempt.status}")
        mutable = (
            "status", "stage_ref", "stage_digest", "commit_mode", "publication_id",
            "destination_identity_digest", "verified_content_id", "verified_size_bytes",
            "error_code", "error_reason", "updated_at", "ended_at", "state_version",
            "record_digest",
        )
        payload = attempt.to_dict()
        assignments = ", ".join(f"{field_name} = ?" for field_name in mutable)
        arguments = [payload[field_name] for field_name in mutable]
        arguments.extend([attempt.attempt_id, expected_state_version])
        cursor = connection.execute(
            f"UPDATE atlas_publication_attempts SET {assignments} WHERE attempt_id = ? AND state_version = ?",
            arguments,
        )
        if cursor.rowcount != 1:
            raise PublicationIntegrityError("publication attempt transition lost its state fence")
        try:
            self._append_event(connection, attempt, from_status=current.status, reason_code=reason_code)
        except sqlite3.IntegrityError as exc:
            raise PublicationIntegrityError("publication attempt transition event conflicts with retained history") from exc
        return attempt

    async def get_publication(self, publication_id: str) -> DestinationPublication | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_destination_publications WHERE publication_id = ?",
            (publication_id,),
        ).fetchone()
        return None if row is None else _row_publication(row)

    async def get_publication_by_idempotency(self, idempotency_key: str) -> DestinationPublication | None:
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_destination_publications WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        return None if row is None else _row_publication(row)

    async def create_publication(
        self,
        publication: DestinationPublication,
        *,
        transaction: Transaction,
    ) -> DestinationPublication:
        if not isinstance(publication, DestinationPublication):
            raise TypeError("publication must be a DestinationPublication")
        connection = _connection_for_write(transaction)
        request_row = connection.execute(
            "SELECT request_digest, decision_id, evidence_set_digest, content_id, content_size_bytes, adapter_id, destination_id, target_relative_path, idempotency_key FROM atlas_publication_requests WHERE request_id = ?",
            (publication.request_id,),
        ).fetchone()
        if request_row is None:
            raise PublicationIntegrityError("verified publication refers to an unknown request")
        expected = (
            publication.request_digest,
            publication.decision_id,
            publication.evidence_set_digest,
            publication.content_id,
            publication.content_size_bytes,
            publication.adapter_id,
            publication.destination_id,
            publication.target_relative_path,
            publication.idempotency_key,
        )
        actual = tuple(request_row[field] for field in (
            "request_digest", "decision_id", "evidence_set_digest", "content_id", "content_size_bytes",
            "adapter_id", "destination_id", "target_relative_path", "idempotency_key",
        ))
        if actual != expected:
            raise PublicationIntegrityError("verified publication does not match its immutable request")
        existing_row = connection.execute(
            "SELECT * FROM atlas_destination_publications WHERE idempotency_key = ?",
            (publication.idempotency_key,),
        ).fetchone()
        if existing_row is not None:
            existing = _row_publication(existing_row)
            # Recovery may observe an already committed target as
            # ``existing_verified`` even though the original effect was
            # recorded as ``no_replace``.  Attempt identity, commit-mode
            # label, and observation time are not new destination effects;
            # the exact content and destination identity must still agree.
            effect_fields = (
                "request_id",
                "request_digest",
                "decision_id",
                "evidence_set_digest",
                "idempotency_key",
                "adapter_id",
                "destination_id",
                "target_relative_path",
                "content_id",
                "content_size_bytes",
                "destination_identity_digest",
                "destination_device",
                "destination_inode",
                "destination_size_bytes",
                "destination_mtime_ns",
                "destination_mode",
            )
            if any(getattr(existing, field_name) != getattr(publication, field_name) for field_name in effect_fields):
                raise PublicationIntegrityError("idempotency key has conflicting verified destination effects")
            return existing
        try:
            connection.execute(
                f"INSERT INTO atlas_destination_publications ({', '.join(_PUBLICATION_COLUMNS)}) VALUES ({', '.join('?' for _ in _PUBLICATION_COLUMNS)})",
                self._publication_values(publication),
            )
        except sqlite3.IntegrityError as exc:
            raise PublicationIntegrityError("verified destination publication conflicts with retained lineage") from exc
        return publication

    async def list_events(self, attempt_id: str, *, limit: int = 1000) -> tuple[dict[str, Any], ...]:
        limit = _bounded_limit(limit)
        rows = self._store._read_connection().execute(
            "SELECT * FROM atlas_publication_attempt_events WHERE attempt_id = ? ORDER BY occurred_at, event_id LIMIT ?",
            (attempt_id, limit),
        ).fetchall()
        return tuple(_row_dict(row) for row in rows)

    async def reverse_lineage(self, publication_id: str) -> dict[str, Any] | None:
        publication = await self.get_publication(publication_id)
        if publication is None:
            return None
        request = await self.get_request(publication.request_id)
        if request is None:
            raise PublicationIntegrityError("verified publication has no retained request")
        attempts = await self.list_attempts(request.request_id)
        connection = self._store._read_connection()
        content_row = connection.execute(
            "SELECT * FROM atlas_content_identities WHERE content_id = ?",
            (publication.content_id,),
        ).fetchone()
        source_rows = connection.execute(
            """
            SELECT
                link.link_id, link.occurrence_id, link.attempt_id AS content_attempt_id,
                link.content_id, link.capture_status, link.mutation_result,
                link.algorithm_version, link.config_digest, link.created_at AS link_created_at,
                occurrence.generation_id, occurrence.source_root_id, occurrence.relative_path,
                occurrence.path_key, occurrence.entry_type, occurrence.observation_sequence,
                occurrence.decision AS occurrence_decision, occurrence.size_bytes,
                occurrence.observed_at AS occurrence_observed_at,
                generation.state AS generation_state, generation.manifest_digest,
                generation.traversal_policy_digest, generation.created_at AS generation_created_at,
                generation.completed_at AS generation_completed_at,
                source.provider_type, source.normalized_locator,
                source.policy_digest AS source_policy_digest, source.registered_at AS source_registered_at
            FROM atlas_occurrence_content_links AS link
            JOIN atlas_artifact_occurrences AS occurrence ON occurrence.occurrence_id = link.occurrence_id
            JOIN atlas_intake_generations AS generation ON generation.generation_id = occurrence.generation_id
            JOIN atlas_source_roots AS source ON source.source_root_id = occurrence.source_root_id
            WHERE link.content_id = ? AND link.capture_status = 'verified'
            ORDER BY link.created_at, link.link_id
            """,
            (publication.content_id,),
        ).fetchall()
        derivation_rows = connection.execute(
            "SELECT * FROM atlas_derivation_records WHERE parent_content_id = ? OR child_content_id = ? ORDER BY created_at, derivation_id",
            (publication.content_id, publication.content_id),
        ).fetchall()
        finding_rows = connection.execute(
            "SELECT * FROM atlas_analysis_findings WHERE input_content_ref = ? ORDER BY observed_at, finding_id",
            (publication.content_id,),
        ).fetchall()
        evidence_ids = list(request.evidence_ids)
        placeholders = ", ".join("?" for _ in evidence_ids)
        evidence_rows = connection.execute(
            f"SELECT * FROM atlas_evidence_records WHERE evidence_id IN ({placeholders}) ORDER BY recorded_at, evidence_id",
            evidence_ids,
        ).fetchall()
        citation_rows: list[sqlite3.Row] = []
        if evidence_ids:
            placeholders = ", ".join("?" for _ in evidence_ids)
            citation_rows = connection.execute(
                f"SELECT * FROM atlas_evidence_citations WHERE evidence_id IN ({placeholders}) ORDER BY evidence_id, ordinal",
                evidence_ids,
            ).fetchall()
        decision_rows = connection.execute(
            "SELECT * FROM atlas_promotion_decisions WHERE subject_kind = ? AND subject_ref = ? ORDER BY decided_at, decision_id",
            (request.subject_kind, request.subject_ref),
        ).fetchall()
        return {
            "publication": publication.to_dict(),
            "request": request.to_dict(),
            "attempts": [item.to_dict() for item in attempts],
            "attempt_events": [item for attempt in attempts for item in await self.list_events(attempt.attempt_id)],
            "content_identity": None if content_row is None else _row_dict(content_row),
            "source_lineage": [_row_dict(row) for row in source_rows],
            "derivations": [_row_dict(row) for row in derivation_rows],
            "findings": [
                {**_row_dict(row), "value": _safe_json(row["value_json"])}
                for row in finding_rows
            ],
            "evidence_records": [
                {**_row_dict(row), "assertion": _safe_json(row["assertion_json"])}
                for row in evidence_rows
            ],
            "evidence_citations": [_row_dict(row) for row in citation_rows],
            "decision_history": [_row_dict(row) for row in decision_rows],
        }

    async def forward_lineage(self, content_id: str, *, limit: int = 100) -> tuple[dict[str, Any], ...]:
        if not isinstance(content_id, str) or _CONTENT_ID_RE.fullmatch(content_id) is None:
            raise ValueError("content_id must be exactly sha256:<64 lowercase hex characters>")
        canonical = content_id
        limit = _bounded_limit(limit)
        rows = self._store._read_connection().execute(
            "SELECT publication_id FROM atlas_destination_publications WHERE content_id = ? ORDER BY verified_at, publication_id LIMIT ?",
            (canonical, limit),
        ).fetchall()
        lineage: list[dict[str, Any]] = []
        for row in rows:
            item = await self.reverse_lineage(str(row["publication_id"]))
            if item is not None:
                lineage.append(item)
        return tuple(lineage)


__all__ = ["SQLitePublicationRepository"]
