"""StateStore contract skeleton and JobStore compatibility tests."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from atlas.core.job_store import JobRecord, JobStore, PhaseRecord
from atlas.persistence.base import StoreCapabilities, Transaction
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode, classify_persistence_error


@dataclass
class _ContractTransaction:
    store: "_ContractStore"
    active: bool = False
    committed: int = 0
    rolled_back: int = 0

    async def __aenter__(self) -> Transaction:
        if self.store.active_transaction is not None:
            raise PersistenceError(
                PersistenceErrorCode.NESTED_TRANSACTION,
                operation="contract.transaction",
                retryable=False,
                reason="nested independent transactions are not supported",
            )
        self.store.active_transaction = self
        self.active = True
        self.store.pending = list(self.store.values)
        return self

    async def __aexit__(self, exc_type: Any, exc: BaseException | None, traceback: Any) -> None:
        try:
            if exc_type is None:
                self.store.values = list(self.store.pending)
                self.committed += 1
            else:
                self.store.pending = list(self.store.values)
                self.rolled_back += 1
        finally:
            self.active = False
            self.store.active_transaction = None


class _ContractStore:
    """Minimal future-backend test double used by every backend conformance case."""

    def __init__(self) -> None:
        self.values: list[str] = []
        self.pending: list[str] = []
        self.active_transaction: _ContractTransaction | None = None
        self._last_transaction: _ContractTransaction | None = None
        self.capabilities = StoreCapabilities(backend="contract-double", schema_version="test-1")

    def transaction(self) -> _ContractTransaction:
        self._last_transaction = _ContractTransaction(self)
        return self._last_transaction

    async def connect(self) -> None: ...

    async def close(self) -> None: ...


class _JobRepository:
    def __init__(self) -> None:
        self.jobs: dict[str, JobRecord] = {}

    async def create(self, job: JobRecord, *, transaction: Transaction) -> None:
        assert transaction.active
        self.jobs[job.job_id] = job

    async def update(self, job: JobRecord, *, transaction: Transaction) -> None:
        assert transaction.active
        self.jobs[job.job_id] = job

    async def get(self, job_id: str) -> JobRecord | None:
        return self.jobs.get(job_id)

    async def list(self) -> list[JobRecord]:
        return list(self.jobs.values())


class _PhaseRepository:
    def __init__(self) -> None:
        self.phases: dict[str, PhaseRecord] = {}

    async def add(self, phase: PhaseRecord, *, transaction: Transaction) -> None:
        assert transaction.active
        self.phases[phase.phase_id] = phase

    async def update(self, phase: PhaseRecord, *, transaction: Transaction) -> None:
        assert transaction.active
        self.phases[phase.phase_id] = phase

    async def list(self, job_id: str) -> list[PhaseRecord]:
        return [phase for phase in self.phases.values() if phase.job_id == job_id]


class _EventRepository:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def store(self, job_id: str, routing_key: str, payload: dict[str, Any], *, transaction: Transaction, queue: str = "atlas.events", created_at=None) -> str:
        assert transaction.active
        event = {"event_id": f"event-{len(self.events)}", "job_id": job_id, "routing_key": routing_key, "payload": payload, "queue": queue}
        self.events.append(event)
        return event["event_id"]

    async def list(self, job_id: str | None = None, *, limit: int = 1000) -> list[dict[str, Any]]:
        events = self.events if job_id is None else [event for event in self.events if event["job_id"] == job_id]
        return list(events[:limit])


class _DelegatedStore:
    def __init__(self) -> None:
        self.jobs = _JobRepository()
        self.phases = _PhaseRepository()
        self.events = _EventRepository()
        self.capabilities = StoreCapabilities(backend="delegated-test", schema_version="test-1")
        self.transactions: list[_ContractTransaction] = []

    @asynccontextmanager
    async def transaction(self):
        transaction = _ContractTransaction(_ContractStore())
        self.transactions.append(transaction)
        async with transaction:
            yield transaction

    async def connect(self) -> None: ...

    async def close(self) -> None: ...


@pytest.mark.asyncio
async def test_backend_conformance_commit_rollback_and_nested_transaction_rules():
    store = _ContractStore()
    async with store.transaction() as transaction:
        store.pending.append("committed")
        assert transaction.active is True
    assert store.values == ["committed"]
    assert store._last_transaction is not None
    assert store._last_transaction.committed == 1

    with pytest.raises(RuntimeError, match="rollback marker"):
        async with store.transaction():
            store.pending.append("discarded")
            raise RuntimeError("rollback marker")
    assert store.values == ["committed"]
    assert store._last_transaction is not None
    assert store._last_transaction.rolled_back == 1

    async with store.transaction():
        with pytest.raises(PersistenceError) as error:
            async with store.transaction():
                pass
        assert error.value.code is PersistenceErrorCode.NESTED_TRANSACTION


@pytest.mark.asyncio
async def test_job_store_delegates_compatibility_calls_inside_transactions():
    delegated = _DelegatedStore()
    store = JobStore(state_store=delegated)
    await store.connect()
    job = JobRecord.create("./source")
    await store.create_job(job)
    job.status = "completed"
    await store.update_job(job)
    phase = PhaseRecord(phase_id="phase-1", job_id=job.job_id, phase="reconnaissance")
    await store.add_phase_record(phase)
    await store.update_phase_record(phase)
    event_id = await store.store_event(job.job_id, "atlas.test", {"ok": True})

    assert (await store.get_job(job.job_id)).status == "completed"
    assert [item.job_id for item in await store.list_jobs()] == [job.job_id]
    assert [item.phase_id for item in await store.list_phases(job.job_id)] == ["phase-1"]
    assert (await store.list_events(job.job_id))[0]["event_id"] == event_id
    assert len(delegated.transactions) == 5
    assert all(transaction.committed == 1 for transaction in delegated.transactions)
    await store.close()


@pytest.mark.asyncio
async def test_compatibility_sqlite_write_rollback_keeps_connection_usable(tmp_path: Path):
    store = JobStore(str(tmp_path / "jobs.sqlite3"))
    await store.connect()
    job = JobRecord.create("./source")
    await store.create_job(job)
    duplicate = JobRecord(
        job_id=job.job_id,
        root_id="different-root",
        source_path="./other",
    )
    with pytest.raises(sqlite3.IntegrityError):
        await store.create_job(duplicate)

    job.status = "completed"
    await store.update_job(job)
    assert (await store.get_job(job.job_id)).status == "completed"
    await store.close()


@pytest.mark.parametrize(
    ("exception", "code"),
    [
        (sqlite3.OperationalError("database is locked"), PersistenceErrorCode.CONTENTION),
        (sqlite3.DatabaseError("database disk image is malformed"), PersistenceErrorCode.CORRUPTION),
        (sqlite3.OperationalError("no such table: atlas_jobs"), PersistenceErrorCode.SCHEMA_MISMATCH),
        (sqlite3.IntegrityError("UNIQUE constraint failed"), PersistenceErrorCode.CONSTRAINT),
        (OSError(28, "No space left on device"), PersistenceErrorCode.STORAGE_EXHAUSTED),
    ],
)
def test_persistence_error_taxonomy_is_stable(exception: BaseException, code: PersistenceErrorCode):
    classified = classify_persistence_error(exception, operation="test.write")
    assert classified.code is code
    assert classified.operation == "test.write"
    assert classified.reason
    assert "UNIQUE constraint" not in str(classified)


def test_cancellation_is_classified_without_swallowing_it():
    classified = classify_persistence_error(asyncio.CancelledError(), operation="test.cancel")
    assert classified.code is PersistenceErrorCode.CANCELLED
    assert classified.retryable is False
