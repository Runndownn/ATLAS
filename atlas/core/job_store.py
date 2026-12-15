"""Public job/phase record models and the legacy JobStore facade.

Persistence authority lives in :mod:`atlas.persistence.sqlite`. This module
keeps the original import and method surface stable for existing callers while
routing every operation through the StateStore repositories.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from atlas.events.recorder import DurableEventRecorder
from atlas.persistence.base import StateStore
from atlas.persistence.sqlite_schema import SQLITE_BASELINE_SCHEMA as _DB_SCHEMA
from atlas.models.attempts import AttemptOutcomeRecord, AttemptRecord, PhaseRunRecord


@dataclass
class JobRecord:
    """A pipeline job record."""

    job_id: str
    root_id: str
    source_path: str
    phase: str = "reconnaissance"
    status: str = "pending"
    progress_percent: float = 0.0
    progress_sequence: int = 0
    progress_generation: int = 0
    progress_updated_at: datetime | None = None
    error_count: int = 0
    last_error: str | None = None
    started_at: datetime | None = None
    paused_at: datetime | None = None
    completed_at: datetime | None = None
    cancelled_at: datetime | None = None
    resumed_at: datetime | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    metadata: dict[str, Any] = field(default_factory=dict)
    lifecycle_state: str = "pending"
    state_version: int = 0
    fencing_epoch: int = 0

    @classmethod
    def create(
        cls,
        source_path: str,
        metadata: dict[str, Any] | None = None,
    ) -> "JobRecord":
        """Create a new job record with generated IDs."""

        now = datetime.now(UTC)
        return cls(
            job_id=str(uuid4()),
            root_id=str(uuid4()),
            source_path=source_path,
            metadata=metadata or {},
            created_at=now,
            updated_at=now,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the record to backend-safe scalar values."""

        data = asdict(self)
        for key in (
            "started_at",
            "paused_at",
            "completed_at",
            "cancelled_at",
            "resumed_at",
            "created_at",
            "updated_at",
            "progress_updated_at",
        ):
            if data[key] is not None:
                data[key] = data[key].isoformat()
        data["status"] = getattr(data["status"], "value", data["status"])

        def _json_safe(obj: Any) -> Any:
            if isinstance(obj, datetime):
                return obj.isoformat()
            if isinstance(obj, Path):
                return str(obj)
            if isinstance(obj, dict):
                return {key: _json_safe(value) for key, value in obj.items()}
            if isinstance(obj, (list, tuple)):
                return [_json_safe(value) for value in obj]
            if hasattr(obj, "__dataclass_fields__"):
                return _json_safe(asdict(obj))
            if hasattr(obj, "value") and not isinstance(obj, (str, int, float, bool, dict, list, tuple)):
                return obj.value
            return obj

        data["metadata"] = json.dumps(_json_safe(data["metadata"]))
        return data


@dataclass
class PhaseRecord:
    """A phase execution record within a job."""

    phase_id: str
    job_id: str
    phase: str
    status: str = "pending"
    progress_percent: float = 0.0
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def to_dict(self) -> dict[str, Any]:
        """Serialize the record to backend-safe scalar values."""

        data = asdict(self)
        for key in ("started_at", "completed_at", "created_at", "updated_at"):
            if data[key] is not None:
                data[key] = data[key].isoformat()
        data["status"] = getattr(data["status"], "value", data["status"])
        return data


class JobStore:
    """Compatibility facade over the canonical StateStore backend."""

    def __init__(self, db_path: str = ":memory:", *, state_store: StateStore | None = None):
        self._db_path = db_path
        if state_store is None:
            from atlas.persistence.sqlite import SQLiteStateStore

            state_store = SQLiteStateStore(db_path)
        self._state_store = state_store
        self._event_recorder = DurableEventRecorder(state_store)
        self._initialized = False

    async def connect(self) -> None:
        """Connect the delegated StateStore and verify its startup policy."""

        if self._initialized:
            return
        await self._state_store.connect()
        self._initialized = True

    async def close(self) -> None:
        """Close the delegated StateStore."""

        await self._state_store.close()
        self._initialized = False

    @property
    def state_store(self) -> StateStore:
        """Expose the canonical store for core-owned lifecycle coordination."""

        return self._state_store

    async def create_job(self, job: JobRecord) -> None:
        async with self._state_store.transaction() as transaction:
            await self._state_store.jobs.create(job, transaction=transaction)

    async def update_job(self, job: JobRecord) -> None:
        async with self._state_store.transaction() as transaction:
            await self._state_store.jobs.update(job, transaction=transaction)

    async def add_phase_record(self, phase: PhaseRecord) -> None:
        async with self._state_store.transaction() as transaction:
            await self._state_store.phases.add(phase, transaction=transaction)

    async def update_phase_record(self, phase: PhaseRecord) -> None:
        async with self._state_store.transaction() as transaction:
            await self._state_store.phases.update(phase, transaction=transaction)

    async def create_phase_execution(
        self,
        phase: PhaseRecord,
        phase_run: PhaseRunRecord,
        attempt: AttemptRecord | None = None,
    ) -> None:
        """Atomically persist the compatibility phase and canonical execution identity."""

        async with self._state_store.transaction() as transaction:
            await self._state_store.phases.add(phase, transaction=transaction)
            await self._state_store.phase_runs.create(phase_run, transaction=transaction)
            if attempt is not None:
                await self._state_store.attempts.create(attempt, transaction=transaction)

    async def append_attempt_outcome(self, outcome: AttemptOutcomeRecord) -> None:
        async with self._state_store.transaction() as transaction:
            await self._state_store.attempts.append_outcome(outcome, transaction=transaction)

    async def list_phase_runs(self, job_id: str) -> list[PhaseRunRecord]:
        return await self._state_store.phase_runs.list(job_id)

    async def list_attempts(self, phase_run_id: str) -> list[AttemptRecord]:
        return await self._state_store.attempts.list(phase_run_id)

    async def list_attempt_outcomes(self, attempt_id: str) -> list[AttemptOutcomeRecord]:
        return await self._state_store.attempts.list_outcomes(attempt_id)

    async def get_job(self, job_id: str) -> JobRecord | None:
        return await self._state_store.jobs.get(job_id)

    async def list_jobs(self) -> list[JobRecord]:
        return await self._state_store.jobs.list()

    async def list_phases(self, job_id: str) -> list[PhaseRecord]:
        return await self._state_store.phases.list(job_id)

    async def store_event(
        self,
        job_id: str,
        routing_key: str,
        payload: dict[str, Any],
        queue: str = "atlas.events",
    ) -> str:
        async with self._state_store.transaction() as transaction:
            event_id = await self._state_store.events.store(
                job_id,
                routing_key,
                payload,
                transaction=transaction,
                queue=queue,
            )
            # Preserve the pre-v1 delegated-store contract for test doubles
            # and external adapters that have not adopted the durable-event
            # repository yet. Canonical StateStore backends expose it and take
            # the atomic legacy-table + durable-event + outbox path above.
            if getattr(self._state_store, "durable_events", None) is not None:
                await self._event_recorder.record_compatibility_event(
                    legacy_event_id=event_id,
                    job_id=job_id,
                    routing_key=routing_key,
                    payload=payload,
                    queue=queue,
                    transaction=transaction,
                )
            return event_id

    async def list_events(self, job_id: str | None = None, limit: int = 1000) -> list[dict[str, Any]]:
        return await self._state_store.events.list(job_id, limit=limit)


__all__ = ["JobRecord", "JobStore", "PhaseRecord", "_DB_SCHEMA"]
