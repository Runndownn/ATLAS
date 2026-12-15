"""Golden, degradation, consistency, redaction, and pagination coverage."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from atlas.core.job_store import JobRecord, PhaseRecord
from atlas.models.attempts import AttemptRecord, PhaseRunRecord
from atlas.models.progress import ProgressUpdate
from atlas.models.states import AttemptState, PhaseState
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.status.models import JobStatusV1, StatusAvailability
from atlas.status.projection import StatusProjection
from atlas.status.service import StatusService


_DIGEST = "a" * 64


async def _store_with_job(*, source_path: str = "/private/source.bin") -> tuple[SQLiteStateStore, JobRecord]:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    job = JobRecord.create(source_path)
    async with store.transaction() as transaction:
        await store.jobs.create(job, transaction=transaction)
    return store, job


@pytest.mark.asyncio
async def test_status_golden_is_versioned_digest_bound_and_compatibly_redacted():
    store, job = await _store_with_job()
    job.phase = "reconnaissance"
    job.lifecycle_state = "running"
    job.status = "running"
    async with store.transaction() as transaction:
        await store.jobs.update(job, transaction=transaction)
        phase_run = PhaseRunRecord(
            phase_run_id="phase-run-1",
            job_id=job.job_id,
            phase="reconnaissance",
            ordinal=0,
            input_digest=_DIGEST,
            config_digest=_DIGEST,
            policy_digest=_DIGEST,
            state=PhaseState.RUNNING,
        )
        await store.phase_runs.create(phase_run, transaction=transaction)
        attempt = AttemptRecord(
            attempt_id="attempt-1",
            phase_run_id=phase_run.phase_run_id,
            job_id=job.job_id,
            ordinal=1,
            backend_id="inprocess",
            fencing_token="secret-fence-token",
            input_digest=_DIGEST,
            config_digest=_DIGEST,
            policy_digest=_DIGEST,
            state=AttemptState.RUNNING,
        )
        await store.attempts.create(attempt, transaction=transaction)
        await store.progress.record(
            job_id=job.job_id,
            phase_run_id=phase_run.phase_run_id,
            attempt_id=attempt.attempt_id,
            update=ProgressUpdate(percent=37, processed=37, total=100, message="password=not-exported", message_code="scan.progress"),
            transaction=transaction,
        )

    status = await StatusService(store).get_job(job.job_id)
    assert status is not None
    assert status.availability == StatusAvailability.COMPLETE.value
    assert status.phase == "reconnaissance"
    assert status.progress_percent == 37.0
    assert status.current_attempt_id == "attempt-1"
    exported = status.to_dict()
    assert exported["source"]["value"] == {"available": True, "redacted": True}
    assert "secret-fence-token" not in json.dumps(exported, sort_keys=True)
    assert "not-exported" not in json.dumps(exported, sort_keys=True)
    assert JobStatusV1.from_dict(exported).projection_digest == status.projection_digest
    assert exported["schema_version"] == "1.0"
    external = status.to_external_dict()
    external_text = json.dumps(external, sort_keys=True)
    assert external["external_schema_version"] == "atlas-status-public/v1"
    assert "fencing_epoch" not in external_text
    assert "/private/source.bin" not in external_text
    assert "secret-fence-token" not in external_text
    await store.close()


@pytest.mark.asyncio
async def test_legacy_phase_rows_are_explicitly_legacy_and_never_complete():
    store, job = await _store_with_job()
    async with store.transaction() as transaction:
        await store.phases.add(
            PhaseRecord("legacy-phase-1", job.job_id, "reconnaissance", status="completed", progress_percent=100),
            transaction=transaction,
        )
    status = await StatusService(store).get_job(job.job_id)
    assert status is not None
    assert status.availability == StatusAvailability.LEGACY.value
    assert status.phases[0].availability == StatusAvailability.LEGACY.value
    assert status.current_attempt.state == StatusAvailability.LEGACY.value
    assert status.progress.state == StatusAvailability.LEGACY.value
    await store.close()


@pytest.mark.asyncio
async def test_corrupt_section_is_explicit_and_is_a_blocker(monkeypatch: pytest.MonkeyPatch):
    store, job = await _store_with_job()
    original = store.progress.list

    async def corrupt(_job_id: str):
        raise ValueError("malformed persisted progress")

    monkeypatch.setattr(store.progress, "list", corrupt)
    status = await StatusService(store).get_job(job.job_id)
    assert status is not None
    assert status.progress.state == StatusAvailability.CORRUPT.value
    assert "progress_corrupt" in status.degradations
    assert any(item["code"] == "status_data_degraded" for item in status.blockers.value["items"])
    monkeypatch.setattr(store.progress, "list", original)
    await store.close()


class _FakeTransaction:
    def __init__(self, owner: "_SnapshotStore") -> None:
        self.owner = owner

    async def __aenter__(self):
        self.owner.transaction_entries += 1
        self.owner.in_transaction = True
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        self.owner.in_transaction = False
        return False


class _SnapshotStore:
    """Tiny backend proving the projection enters one consistent read scope."""

    def __init__(self, job: JobRecord):
        self.job = job
        self.version = 1
        self.transaction_entries = 0
        self.in_transaction = False
        self.jobs = SimpleNamespace(get=self._get_job, list_page=self._list_page)
        self.phase_runs = SimpleNamespace(list=self._empty)
        self.phases = SimpleNamespace(list=self._empty)
        self.progress = SimpleNamespace(list=self._empty)
        self.attempts = SimpleNamespace(list=self._empty)
        self.checkpoints = SimpleNamespace(list=self._empty)
        self.claims = SimpleNamespace(list_for_attempt=self._empty)
        self.retry_schedules = SimpleNamespace(list_for_attempt=self._empty)
        self.recovery_decisions = SimpleNamespace(get_for_attempt=self._none)
        self.work_items = SimpleNamespace(list_phase=self._empty)
        self.controls = SimpleNamespace(list_pending=self._empty)
        self.commands = SimpleNamespace(list=self._empty, get=self._none)
        self.resource_budgets = SimpleNamespace(status=self._empty)
        self.durable_events = SimpleNamespace(backlog=self._backlog, list=self._empty)
        self.events = SimpleNamespace(list=self._empty)
        self.evidence = SimpleNamespace(list=self._empty)
        self.publications = SimpleNamespace(list_requests=self._empty, list_attempts=self._empty)

    def transaction(self):
        return _FakeTransaction(self)

    async def _get_job(self, _job_id):
        # A mutation between calls would be visible only outside the read
        # scope; projection reads must retain the first version.
        if not self.in_transaction:
            self.version += 1
        return self.job

    async def _list_page(self, **_kwargs):
        return [self.job]

    async def _empty(self, *args, **kwargs):
        return []

    async def _none(self, *args, **kwargs):
        return None

    async def _backlog(self, *args, **kwargs):
        return {"size": 0, "ready": 0, "retry": 0, "leased": 0, "oldest_age_seconds": 0.0}


@pytest.mark.asyncio
async def test_projection_uses_one_transaction_boundary():
    job = JobRecord.create("/source")
    store = _SnapshotStore(job)
    status = await StatusProjection(store).project_job(job.job_id)
    assert status is not None
    assert store.transaction_entries == 1
    assert store.in_transaction is False


@pytest.mark.asyncio
async def test_keyset_pagination_is_stable_and_bounded():
    store = SQLiteStateStore(":memory:")
    await store.connect()
    jobs: list[JobRecord] = []
    base = datetime(2026, 1, 1, tzinfo=UTC)
    async with store.transaction() as transaction:
        for index in range(125):
            job = JobRecord.create(f"/source/{index}")
            job.created_at = base + timedelta(seconds=index)
            job.updated_at = job.created_at
            await store.jobs.create(job, transaction=transaction)
            jobs.append(job)
    service = StatusService(store)
    seen: list[str] = []
    cursor = None
    started = time.perf_counter()
    pages = 0
    while True:
        page = await service.list_jobs_page(limit=17, cursor=cursor)
        pages += 1
        assert len(page.items) <= 17
        seen.extend(item.job_id for item in page.items)
        if page.next_cursor is None:
            break
        cursor = page.next_cursor
    elapsed = time.perf_counter() - started
    assert len(seen) == 125
    assert len(set(seen)) == 125
    assert pages == 8
    assert elapsed < 10.0
    await store.close()


def test_status_schema_declares_versioned_projection_shape():
    schema_path = Path(__file__).parents[2] / "atlas" / "schema" / "job-status-v1.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    assert schema["$id"].endswith("job-status-v1.schema.json")
    assert "projection_digest" in schema["required"]
    assert schema["$defs"]["availability"]["enum"] == [
        "complete", "empty", "partial", "unavailable", "corrupt", "legacy"
    ]
