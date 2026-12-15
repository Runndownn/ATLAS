"""Read-only status queries over the canonical versioned projection."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from atlas.models.contracts import aware_utc, bounded_text, document_digest
from atlas.persistence.base import StateStore
from atlas.status.models import (
    JobStatusPage,
    JobStatusV1,
    PhaseStatusV1,
    STATUS_PAGE_SCHEMA_VERSION,
    STATUS_SCHEMA_VERSION,
)
from atlas.status.projection import StatusProjection


STATUS_SERVICE_SCHEMA_VERSION = STATUS_SCHEMA_VERSION
_MAX_PAGE_LIMIT = 1000


class StatusReadError(RuntimeError):
    """Raised when an authoritative status query cannot be read safely."""


# Kept as names for downstream compatibility.  The v1 records add the
# authority/completeness sections without removing the old read properties.
JobStatusView = JobStatusV1
PhaseStatusView = PhaseStatusV1


def _cursor_filters(state: str | None, phase: str | None) -> dict[str, str | None]:
    return {"state": state, "phase": phase}


def _encode_cursor(created_at: datetime, job_id: str, *, state: str | None, phase: str | None) -> str:
    payload = {
        "schema_version": STATUS_PAGE_SCHEMA_VERSION,
        "created_at": aware_utc(created_at, field_name="cursor.created_at").isoformat(),
        "job_id": bounded_text(job_id, field_name="cursor.job_id", maximum=256),
        "filters_digest": document_digest(_cursor_filters(state, phase)),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str | None, *, state: str | None, phase: str | None) -> tuple[datetime, str] | None:
    if cursor is None:
        return None
    if not isinstance(cursor, str) or not cursor or len(cursor) > 2048:
        raise ValueError("status cursor must be a bounded non-empty token")
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("status cursor is malformed") from exc
    if not isinstance(payload, dict) or set(payload) != {"schema_version", "created_at", "job_id", "filters_digest"}:
        raise ValueError("status cursor fields are invalid")
    if payload["schema_version"] != STATUS_PAGE_SCHEMA_VERSION:
        raise ValueError("status cursor schema is unsupported")
    if payload["filters_digest"] != document_digest(_cursor_filters(state, phase)):
        raise ValueError("status cursor does not match the requested filters")
    try:
        timestamp = aware_utc(datetime.fromisoformat(payload["created_at"]), field_name="cursor.created_at")
        job_id = bounded_text(payload["job_id"], field_name="cursor.job_id", maximum=256)
    except (TypeError, ValueError) as exc:
        raise ValueError("status cursor position is invalid") from exc
    return timestamp, job_id


class StatusService:
    """Expose bounded status queries without hydrating or mutating runtime state."""

    def __init__(self, state_store: StateStore, *, projection: StatusProjection | None = None) -> None:
        self._state_store = state_store
        self._projection = projection or StatusProjection(state_store)

    async def get_job(self, job_id: str, *, include_sensitive: bool = False) -> JobStatusV1 | None:
        try:
            return await self._projection.project_job(job_id, include_sensitive=include_sensitive)
        except StatusReadError:
            raise
        except Exception as exc:
            raise StatusReadError("authoritative status read failed") from exc

    async def list_jobs_page(
        self,
        *,
        limit: int = 100,
        cursor: str | None = None,
        state: str | None = None,
        phase: str | None = None,
        include_sensitive: bool = False,
    ) -> JobStatusPage:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= _MAX_PAGE_LIMIT:
            raise ValueError(f"status limit must be between 1 and {_MAX_PAGE_LIMIT}")
        if not isinstance(include_sensitive, bool):
            raise TypeError("include_sensitive must be a boolean")
        state = self._optional_filter(state, "state")
        phase = self._optional_filter(phase, "phase")
        position = _decode_cursor(cursor, state=state, phase=phase)
        rows: list[Any] = []
        query_mode = "keyset"
        statuses: list[JobStatusV1] = []
        failure: Exception | None = None
        snapshot = datetime.now(UTC)
        async with self._state_store.transaction() as transaction:
            try:
                rows, query_mode = await self._job_page_rows(
                    limit=limit,
                    position=position,
                    state=state,
                    phase=phase,
                )
                for job in rows[:limit]:
                    status_view = await self._projection.project_job_in_transaction(
                        job.job_id,
                        transaction=transaction,
                        include_sensitive=include_sensitive,
                    )
                    if status_view is not None:
                        statuses.append(status_view)
                snapshot = datetime.now(UTC)
            except Exception as exc:
                failure = exc
        if failure is not None:
            raise StatusReadError("authoritative job status listing failed") from failure

        has_next = len(rows) > limit
        next_cursor = None
        if has_next and rows[:limit]:
            last = rows[limit - 1]
            next_cursor = _encode_cursor(last.created_at, last.job_id, state=state, phase=phase)
        filters: dict[str, str | None] = _cursor_filters(state, phase)
        if query_mode != "keyset":
            filters["query_mode"] = query_mode
        return JobStatusPage(
            items=tuple(statuses),
            next_cursor=next_cursor,
            limit=limit,
            cursor=cursor,
            filters=filters,
            snapshot_at=snapshot,
        )

    async def _job_page_rows(
        self,
        *,
        limit: int,
        position: tuple[datetime, str] | None,
        state: str | None,
        phase: str | None,
    ) -> tuple[list[Any], str]:
        repository = self._state_store.jobs
        list_page = getattr(repository, "list_page", None)
        if callable(list_page):
            return list(
                await list_page(
                    limit=limit + 1,
                    after_created_at=position[0] if position else None,
                    after_job_id=position[1] if position else None,
                    state=state,
                    phase=phase,
                )
            ), "keyset"

        # Compatibility fallback for non-SQLite stores.  It remains bounded at
        # the response boundary and is explicitly labelled degraded in the
        # page rather than silently claiming keyset performance.
        rows = list(await repository.list())
        rows = [
            item
            for item in rows
            if (state is None or str(getattr(getattr(item, "lifecycle_state", None), "value", getattr(item, "lifecycle_state", None))) == state)
            and (phase is None or str(getattr(item, "phase", None)) == phase)
        ]
        rows.sort(key=lambda item: (item.created_at, item.job_id), reverse=True)
        if position is not None:
            rows = [
                item
                for item in rows
                if item.created_at < position[0] or (item.created_at == position[0] and item.job_id < position[1])
            ]
        return rows[: limit + 1], "compatibility_fallback"

    @staticmethod
    def _optional_filter(value: str | None, field_name: str) -> str | None:
        if value is None:
            return None
        return bounded_text(value, field_name=field_name, maximum=128)

    async def list_jobs(
        self,
        *,
        include_sensitive: bool = False,
        limit: int = 1000,
    ) -> tuple[JobStatusV1, ...]:
        page = await self.list_jobs_page(limit=limit, include_sensitive=include_sensitive)
        return page.items

    async def watch_job(
        self,
        job_id: str,
        *,
        interval_seconds: float = 0.5,
        timeout_seconds: float = 30.0,
        max_updates: int = 100,
        include_sensitive: bool = False,
    ) -> AsyncIterator[JobStatusV1]:
        """Yield digest changes with bounded polling and no lifecycle writes."""

        if isinstance(interval_seconds, bool) or not isinstance(interval_seconds, (int, float)) or not 0 <= interval_seconds <= 60:
            raise ValueError("interval_seconds must be between 0 and 60")
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or not 0 < timeout_seconds <= 3600:
            raise ValueError("timeout_seconds must be between 0 and 3600")
        if isinstance(max_updates, bool) or not isinstance(max_updates, int) or not 0 < max_updates <= 1000:
            raise ValueError("max_updates must be between 1 and 1000")
        started = asyncio.get_running_loop().time()
        last_digest: str | None = None
        yielded = 0
        while yielded < max_updates and asyncio.get_running_loop().time() - started <= timeout_seconds:
            status = await self.get_job(job_id, include_sensitive=include_sensitive)
            if status is None:
                return
            if status.projection_digest != last_digest:
                last_digest = status.projection_digest
                yielded += 1
                yield status
            if yielded >= max_updates:
                return
            remaining = timeout_seconds - (asyncio.get_running_loop().time() - started)
            if remaining <= 0:
                return
            await asyncio.sleep(min(float(interval_seconds), remaining))

    async def export_job(self, job_id: str, *, include_sensitive: bool = False) -> dict[str, Any] | None:
        status = await self.get_job(job_id, include_sensitive=include_sensitive)
        return None if status is None else status.to_dict()

    async def get_command(self, command_id: str):
        command_id = bounded_text(command_id, field_name="command_id", maximum=256)
        try:
            return await self._state_store.commands.get(command_id)
        except Exception as exc:
            raise StatusReadError("authoritative command read failed") from exc


__all__ = [
    "JobStatusPage",
    "JobStatusV1",
    "JobStatusView",
    "PhaseStatusV1",
    "PhaseStatusView",
    "STATUS_SERVICE_SCHEMA_VERSION",
    "StatusReadError",
    "StatusService",
]
