"""Reference SQLite backend policy, safety, and contention tests."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import stat
from pathlib import Path

import pytest

from atlas.core.job_store import JobRecord, PhaseRecord
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.persistence.sqlite import SQLiteStateStore


@pytest.mark.asyncio
async def test_startup_reports_capabilities_and_enforces_foreign_keys(tmp_path: Path):
    db_path = tmp_path / "state.sqlite3"
    store = SQLiteStateStore(db_path, busy_timeout_ms=125)
    await store.connect()

    capabilities = store.capabilities
    assert capabilities.backend == "sqlite"
    assert capabilities.foreign_keys is True
    assert capabilities.journal_mode == "WAL"
    assert capabilities.synchronous == "NORMAL"
    assert capabilities.busy_timeout_ms == 125
    health = await store.health()
    assert health.connected is True
    assert health.writable is True
    assert stat.S_IMODE(os.stat(db_path).st_mode) == 0o600

    job = JobRecord.create("./source")
    async with store.transaction() as transaction:
        await store.jobs.create(job, transaction=transaction)

    with pytest.raises(sqlite3.IntegrityError):
        async with store.transaction() as transaction:
            await store.phases.add(
                PhaseRecord(phase_id="orphan", job_id="missing", phase="reconnaissance"),
                transaction=transaction,
            )

    duplicate = JobRecord(job_id=job.job_id, root_id="other", source_path="./other")
    with pytest.raises(sqlite3.IntegrityError):
        async with store.transaction() as transaction:
            await store.jobs.create(duplicate, transaction=transaction)

    assert (await store.jobs.get(job.job_id)).job_id == job.job_id
    await store.close()
    with pytest.raises(PersistenceError) as closed:
        store.transaction()
    assert closed.value.code is PersistenceErrorCode.CONNECTION


@pytest.mark.asyncio
async def test_memory_backend_reports_actual_non_wal_journal_mode():
    store = SQLiteStateStore(":memory:")
    await store.connect()
    assert store.capabilities.journal_mode == "MEMORY"
    assert store.capabilities.foreign_keys is True
    await store.close()


@pytest.mark.asyncio
async def test_external_writer_contention_is_bounded_and_classified(tmp_path: Path):
    db_path = tmp_path / "contended.sqlite3"
    holder = SQLiteStateStore(db_path, busy_timeout_ms=50)
    contender = SQLiteStateStore(db_path, busy_timeout_ms=50)
    await holder.connect()
    await contender.connect()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def hold_write_lock() -> None:
        async with holder.transaction():
            entered.set()
            await release.wait()

    holder_task = asyncio.create_task(hold_write_lock())
    await asyncio.wait_for(entered.wait(), timeout=2)
    with pytest.raises(PersistenceError) as error:
        async with contender.transaction():
            pass
    assert error.value.code is PersistenceErrorCode.CONTENTION
    assert error.value.retryable is True
    health = await contender.health()
    assert health.metrics.contention_errors == 1
    assert health.metrics.max_lock_wait_seconds >= 0.0

    release.set()
    await asyncio.wait_for(holder_task, timeout=2)
    await contender.close()
    await holder.close()


@pytest.mark.asyncio
async def test_nested_transaction_is_rejected_without_deadlock():
    store = SQLiteStateStore(":memory:")
    await store.connect()
    with pytest.raises(PersistenceError) as error:
        async with store.transaction():
            async with store.transaction():
                pass
    assert error.value.code is PersistenceErrorCode.NESTED_TRANSACTION
    await store.close()


def test_database_parent_must_exist_before_backend_creates_state(tmp_path: Path):
    with pytest.raises(ValueError, match="parent directory"):
        SQLiteStateStore(tmp_path / "missing" / "state.sqlite3")
