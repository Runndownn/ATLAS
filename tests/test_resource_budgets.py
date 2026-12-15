"""Concurrency, hierarchy, restart-reconciliation, and projection tests for T16.1.4."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from zipfile import ZipFile

import pytest

from atlas.core.context import PhaseServices
from atlas.core.event_bus import BudgetedEventBus, EventEnvelope, InMemoryEventBus
from atlas.persistence.errors import PersistenceError
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.resources import (
    BudgetDecision,
    BudgetEnforcement,
    BudgetLimit,
    BudgetPolicy,
    BudgetScope,
    BudgetScopeStatus,
    ResourceBudgetManager,
)
from atlas.status import project_resource_budget
from atlas.safety.archive_safety import ArchiveSafetyService, BudgetedArchiveSafetyService


NOW = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)


async def _manager(db_path: str = ":memory:", *, clock=None) -> tuple[SQLiteStateStore, ResourceBudgetManager]:
    store = SQLiteStateStore(db_path)
    await store.connect()
    return store, ResourceBudgetManager(store, clock=clock or (lambda: NOW))


async def _register_job_chain(manager: ResourceBudgetManager, *, root_limit: float = 100.0, child_limit: float = 100.0) -> tuple[BudgetScope, BudgetScope]:
    root = BudgetScope("workspace", "workspace-1")
    job = BudgetScope("job", "job-1")
    await manager.register_policy(
        BudgetPolicy(
            root,
            (
                BudgetLimit("temp_bytes", hard_limit=root_limit),
                BudgetLimit("concurrency", hard_limit=1),
            ),
        )
    )
    await manager.register_policy(
        BudgetPolicy(
            job,
            (
                BudgetLimit("temp_bytes", hard_limit=child_limit),
                BudgetLimit("concurrency", hard_limit=1),
            ),
            parent_scope=root,
        )
    )
    return root, job


@pytest.mark.asyncio
async def test_hierarchical_shared_limits_are_atomic_under_concurrency() -> None:
    store, manager = await _manager()
    root, job = await _register_job_chain(manager, root_limit=100, child_limit=100)
    left = manager.handle((root, job), owner_id="owner-left", operation_id="phase-left")
    right = manager.handle((root, job), owner_id="owner-right", operation_id="phase-right")

    decisions = await asyncio.gather(
        left.reserve({"temp_bytes": 60}, idempotency_key="reserve-left"),
        right.reserve({"temp_bytes": 60}, idempotency_key="reserve-right"),
    )

    assert sorted(item.allowed for item in decisions) == [False, True]
    rejected = next(item for item in decisions if not item.allowed)
    assert rejected.code == "hard_limit_exceeded"
    statuses = await manager.status((root, job))
    root_temp = next(item for item in statuses if item.scope == root and item.dimension == "temp_bytes")
    assert root_temp.reserved == 60
    assert root_temp.reservation_count == 1
    await store.close()


@pytest.mark.asyncio
async def test_sibling_handles_share_root_budget_and_capacity_releases_on_commit() -> None:
    store, manager = await _manager()
    root = BudgetScope("workspace", "workspace-1")
    first_job = BudgetScope("job", "job-1")
    second_job = BudgetScope("job", "job-2")
    await manager.register_policy(BudgetPolicy(root, (BudgetLimit("temp_bytes", hard_limit=100),)))
    await manager.register_policy(BudgetPolicy(first_job, (BudgetLimit("temp_bytes", hard_limit=100),), parent_scope=root))
    await manager.register_policy(BudgetPolicy(second_job, (BudgetLimit("temp_bytes", hard_limit=100),), parent_scope=root))
    first = manager.handle((root, first_job), owner_id="owner-1", operation_id="op-1")
    second = manager.handle((root, second_job), owner_id="owner-2", operation_id="op-2")

    first_decision = await first.reserve({"temp_bytes": 60}, idempotency_key="shared-1")
    second_decision = await second.reserve({"temp_bytes": 60}, idempotency_key="shared-2")
    assert first_decision.allowed is True
    assert second_decision.allowed is False
    assert (await first.commit(first_decision.reservation_id, {"temp_bytes": 60})).status == "committed"
    capacity_decision = await second.reserve({"temp_bytes": 40}, idempotency_key="shared-3")
    assert capacity_decision.allowed is True
    await store.close()


@pytest.mark.asyncio
async def test_idempotency_and_fail_closed_enforcement_states() -> None:
    store, manager = await _manager()
    scope = BudgetScope("job", "job-1")
    await manager.register_policy(
        BudgetPolicy(
            scope,
            (
                BudgetLimit("memory_bytes", hard_limit=1, enforcement=BudgetEnforcement.UNAVAILABLE),
                BudgetLimit("bytes_read", soft_limit=5, hard_limit=10, enforcement=BudgetEnforcement.ADVISORY),
            ),
        )
    )
    handle = manager.handle((scope,), owner_id="owner-1", operation_id="op-1")
    first = await handle.reserve({"memory_bytes": 10}, idempotency_key="same-key")
    replay = await handle.reserve({"memory_bytes": 10}, idempotency_key="same-key")
    assert first.allowed is True and first.status == "unenforceable"
    assert replay.code == "already_reserved"
    with pytest.raises(PersistenceError, match="conflicting identity"):
        await manager.handle((scope,), owner_id="other-owner", operation_id="op-1").reserve(
            {"memory_bytes": 10}, idempotency_key="same-key"
        )
    warning = await handle.reserve({"bytes_read": 6}, idempotency_key="advisory-key")
    assert warning.allowed is True and warning.status == "soft_warning"
    await store.close()


@pytest.mark.asyncio
async def test_commit_reports_usage_exceeded_and_restart_reconciliation(tmp_path) -> None:
    db_path = tmp_path / "resource-budgets.sqlite3"
    store, manager = await _manager(str(db_path))
    scope = BudgetScope("job", "job-1")
    await manager.register_policy(BudgetPolicy(scope, (BudgetLimit("bytes_read", hard_limit=10),)))
    live = manager.handle((scope,), owner_id="owner-live", operation_id="op-live")
    abandoned = manager.handle((scope,), owner_id="owner-abandoned", operation_id="op-abandoned")
    orphan = manager.handle((scope,), owner_id="owner-orphan", operation_id="op-orphan")
    live_reservation = await live.reserve({"bytes_read": 3}, idempotency_key="live")
    abandoned_reservation = await abandoned.reserve({"bytes_read": 3}, idempotency_key="abandoned", ttl_seconds=30)
    orphan_reservation = await orphan.reserve({"bytes_read": 3}, idempotency_key="orphan", ttl_seconds=300)
    assert live_reservation.allowed and abandoned_reservation.allowed and orphan_reservation.allowed
    await store.close()

    reopened, restarted = await _manager(str(db_path), clock=lambda: NOW + timedelta(seconds=31))
    reconciliation = await restarted.reconcile(live_owner_ids={"owner-live"})
    assert reconciliation.expired == 1
    assert reconciliation.abandoned == 1
    active = await restarted.status((scope,))
    assert next(item for item in active if item.dimension == "bytes_read").reserved == 3
    live_handle = restarted.handle((scope,), owner_id="owner-live", operation_id="op-live")
    exceeded = await live_handle.commit(live_reservation.reservation_id, {"bytes_read": 15})
    assert exceeded.allowed is False
    assert exceeded.status == "usage_exceeded"
    assert next(item for item in await restarted.status((scope,)) if item.dimension == "bytes_read").exceeded
    await reopened.close()


def test_resource_budget_projection_exposes_requested_reserved_used_and_flags() -> None:
    scope = BudgetScope("job", "job-1")
    status = BudgetScopeStatus(
        scope=scope,
        dimension="bytes_read",
        soft_limit=5,
        hard_limit=10,
        reserved=2,
        used=11,
        enforcement=BudgetEnforcement.ENFORCED,
        reservation_count=1,
    )
    decision = BudgetDecision(
        allowed=True,
        status="reserved",
        code="reserved",
        requested=4,
        reservation_id="a" * 64,
    )
    projection = project_resource_budget([status], decisions=[decision])
    assert projection.requested_total == 4
    assert projection.reserved_total == 2
    assert projection.used_total == 11
    assert projection.exceeded_count == 1
    assert projection.unenforceable_count == 0
    assert projection.to_dict()["projection_digest"] == projection.projection_digest


@pytest.mark.asyncio
async def test_phase_services_budget_handle_fails_closed_when_unwired() -> None:
    with pytest.raises(RuntimeError, match="resource budget service is not wired"):
        await PhaseServices.unavailable().budget.reserve({"concurrency": 1}, idempotency_key="test")


@pytest.mark.asyncio
async def test_event_transport_budget_adapter_shares_authoritative_event_limit() -> None:
    store, manager = await _manager()
    scope = BudgetScope("job", "job-events")
    await manager.register_policy(BudgetPolicy(scope, (BudgetLimit("events", hard_limit=1),)))
    handle = manager.handle((scope,), owner_id="event-owner", operation_id="event-publisher")
    bus = BudgetedEventBus(InMemoryEventBus(), handle)
    envelope = EventEnvelope(routing_key="atlas.test", queue="atlas.test", payload={"value": "bounded"})
    await bus.publish(envelope)
    envelope2 = EventEnvelope(routing_key="atlas.test", queue="atlas.test", payload={"value": "bounded-2"})
    with pytest.raises(RuntimeError, match="event resource budget rejected"):
        await bus.publish(envelope2)
    await store.close()


@pytest.mark.asyncio
async def test_archive_adapter_accounts_nested_inspection_through_scoped_handle(tmp_path) -> None:
    archive_path = tmp_path / "sample.zip"
    with ZipFile(archive_path, "w") as archive:
        archive.writestr("member.txt", "bounded archive payload")
    store, manager = await _manager()
    scope = BudgetScope("job", "job-archive")
    await manager.register_policy(
        BudgetPolicy(
            scope,
            (
                BudgetLimit("bytes_read", hard_limit=4 * 1024 * 1024),
                BudgetLimit("cpu_seconds", hard_limit=30),
                BudgetLimit("wall_seconds", hard_limit=30),
                BudgetLimit("temp_bytes", hard_limit=1024 * 1024),
                BudgetLimit("files", hard_limit=100),
            ),
        )
    )
    adapter = BudgetedArchiveSafetyService(
        ArchiveSafetyService(
            max_uncompressed_bytes=1024 * 1024,
            max_compressed_bytes=1024 * 1024,
            max_actual_bytes=1024 * 1024,
            max_temp_bytes=1024 * 1024,
            max_members=100,
            max_inspection_seconds=30,
            max_cpu_seconds=30,
        ),
        manager.handle((scope,), owner_id="archive-owner", operation_id="archive-op"),
    )
    report = await adapter.inspect_archive(archive_path)
    assert report.member_count == 1
    statuses = await manager.status((scope,))
    assert next(item for item in statuses if item.dimension == "files").used == 1
    await store.close()
