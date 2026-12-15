"""Reference-safe retention planning, execution, and reconciliation tests."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from atlas.persistence.sqlite import SQLiteStateStore
from atlas.persistence.errors import PersistenceError
from atlas.retention import (
    RetentionDeletionReceipt,
    RetentionObject,
    RetentionObjectStatus,
    RetentionExecutionError,
    RetentionPlanItemStatus,
    RetentionPolicy,
    RetentionPolicyError,
    RetentionManager,
    SafeManagedPathDeleter,
)


NOW = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)


def _object(
    object_id: str,
    *,
    key: str | None = None,
    retention_class: str = "cache",
    age_days: int = 8,
    size_bytes: int = 1,
    reference_count: int = 0,
    lease_count: int = 0,
    lifecycle_state: str = "terminal",
    ownership_state: str = "managed",
    backup_state: str = "not_required",
    provider: str = "managed_filesystem",
    managed_root_id: str = "root",
) -> RetentionObject:
    return RetentionObject(
        object_id=object_id,
        object_kind="file",
        provider=provider,
        provider_key=key or f"{object_id}.bin",
        retention_class=retention_class,
        size_bytes=size_bytes,
        created_at=NOW - timedelta(days=age_days),
        reference_count=reference_count,
        lease_count=lease_count,
        lifecycle_state=lifecycle_state,
        ownership_state=ownership_state,
        backup_state=backup_state,
        managed_root_id=managed_root_id,
    )


@pytest.mark.asyncio
async def test_policy_is_explicit_and_unknown_class_is_preserved() -> None:
    policy = RetentionPolicy.default(deletion_enabled=True)
    assert {rule.retention_class for rule in policy.rules} == {
        "authoritative_history",
        "replay_critical",
        "publication",
        "workspace",
        "cache",
        "plugin_output",
        "diagnostic",
        "telemetry",
        "unknown",
    }
    assert policy.rule_for("unknown").preserve_required is True
    with pytest.raises(RetentionPolicyError):
        RetentionObject(
            object_id="unsafe",
            object_kind="file",
            provider="managed_filesystem",
            provider_key="../outside",
            retention_class="cache",
            size_bytes=1,
            created_at=NOW,
        )


@pytest.mark.asyncio
async def test_plan_blocks_reference_hold_lifecycle_ownership_and_preservation(tmp_path: Path) -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    manager = RetentionManager(store)
    targets = [
        _object("old", age_days=8),
        _object("clean", age_days=8),
        _object("referenced", reference_count=1),
        _object("leased", lease_count=1),
        _object("active", lifecycle_state="running"),
        _object("foreign", ownership_state="external"),
        _object("history", retention_class="authoritative_history", backup_state="verified"),
        _object("young", age_days=1),
    ]
    for target in targets:
        await manager.register_object(target)
    await manager.add_hold(object_id="old", hold_id="hold-old", kind="incident", reason="incident review", actor="operator", created_at=NOW)

    policy = RetentionPolicy.default(deletion_enabled=True)
    plan = await manager.create_plan(policy, actor="operator", reason="bounded dry run", now=NOW)
    items = {item.object_id: item for item in await store.retention.list_plan_items(plan.plan_id)}
    assert items["old"].reason_code == "active_hold"
    assert items["old"].execution_status == RetentionPlanItemStatus.BLOCKED.value
    assert items["referenced"].reason_code == "referenced"
    assert items["leased"].reason_code == "leased"
    assert items["active"].reason_code == "active_or_nonterminal"
    assert items["foreign"].reason_code == "unknown_ownership"
    assert items["history"].reason_code == "preserved_class"
    assert items["young"].reason_code == "too_young"
    assert plan.eligible_count == 1
    await store.close()


@pytest.mark.asyncio
async def test_disabled_policy_is_a_dry_run_and_cannot_be_confirmed() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    manager = RetentionManager(store)
    await manager.register_object(_object("dry-run"))
    plan = await manager.create_plan(RetentionPolicy.default(), actor="operator", reason="observe", now=NOW)
    item = (await store.retention.list_plan_items(plan.plan_id))[0]
    assert item.decision == "retain"
    assert item.reason_code == "deletion_disabled"
    with pytest.raises(Exception, match="does not enable deletion"):
        await manager.confirm_plan(plan.plan_id, actor="operator", confirmed_at=NOW)
    await store.close()


@pytest.mark.asyncio
async def test_execution_revalidates_new_hold_and_does_not_delete(tmp_path: Path) -> None:
    root = tmp_path / "managed"
    root.mkdir()
    file_path = root / "held.bin"
    file_path.write_bytes(b"held")
    target = _object("held", key="held.bin", size_bytes=4)
    store = SQLiteStateStore(":memory:")
    await store.connect()
    manager = RetentionManager(store, providers={"managed_filesystem": SafeManagedPathDeleter(root, root_id="root")})
    await manager.register_object(target)
    policy = RetentionPolicy.default(deletion_enabled=True)
    plan = await manager.create_plan(policy, actor="operator", reason="execute", now=NOW)
    await manager.confirm_plan(plan.plan_id, actor="operator", confirmed_at=NOW)
    await manager.add_hold(object_id="held", hold_id="hold-after-plan", kind="legal", reason="new hold", actor="operator", created_at=NOW)
    result = await manager.execute_plan(plan.plan_id, actor="operator", now=NOW)
    assert result.status == "blocked"
    assert result.blocked == 1
    assert file_path.exists()
    assert (await store.retention.list_attempts(item_id=plan.plan_id + ":held"))[0].status == "blocked"
    await store.close()


@pytest.mark.asyncio
async def test_execution_is_idempotent_and_records_tombstone(tmp_path: Path) -> None:
    root = tmp_path / "managed"
    root.mkdir()
    file_path = root / "cache.bin"
    file_path.write_bytes(b"cache")
    store = SQLiteStateStore(":memory:")
    await store.connect()
    manager = RetentionManager(store, providers={"managed_filesystem": SafeManagedPathDeleter(root, root_id="root")})
    await manager.register_object(_object("cache", key="cache.bin", size_bytes=5))
    plan = await manager.create_plan(RetentionPolicy.default(deletion_enabled=True), actor="operator", reason="execute", now=NOW)
    await manager.confirm_plan(plan.plan_id, actor="operator", confirmed_at=NOW)
    first = await manager.execute_plan(plan.plan_id, actor="operator", now=NOW)
    second = await manager.execute_plan(plan.plan_id, actor="operator", now=NOW)
    assert first.status == second.status == "completed"
    assert first.deleted == second.deleted == 1
    assert not file_path.exists()
    assert len(await store.retention.list_attempts()) == 1
    assert len(store._read_connection().execute("SELECT * FROM atlas_retention_tombstones").fetchall()) == 1
    deleted = await store.retention.get_object("cache")
    assert deleted is not None and deleted.status == RetentionObjectStatus.DELETED.value
    await store.close()


@pytest.mark.asyncio
async def test_safe_deleter_rejects_symlink_and_missing_provider(tmp_path: Path) -> None:
    root = tmp_path / "managed"
    root.mkdir()
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"outside")
    (root / "link.bin").symlink_to(outside)
    store = SQLiteStateStore(":memory:")
    await store.connect()
    manager = RetentionManager(store, providers={"managed_filesystem": SafeManagedPathDeleter(root, root_id="root")})
    await manager.register_object(_object("link", key="link.bin", size_bytes=7))
    plan = await manager.create_plan(RetentionPolicy.default(deletion_enabled=True), actor="operator", reason="symlink", now=NOW)
    await manager.confirm_plan(plan.plan_id, actor="operator", confirmed_at=NOW)
    result = await manager.execute_plan(plan.plan_id, actor="operator", now=NOW)
    assert result.status == "blocked"
    assert outside.exists()

    await manager.register_object(_object("unavailable", provider="unregistered", key="unavailable.bin"))
    unavailable_plan = await manager.create_plan(RetentionPolicy.default(deletion_enabled=True), actor="operator", reason="missing provider", now=NOW)
    await manager.confirm_plan(unavailable_plan.plan_id, actor="operator", confirmed_at=NOW)
    unavailable_result = await manager.execute_plan(unavailable_plan.plan_id, actor="operator", now=NOW)
    assert unavailable_result.blocked == 2
    await store.close()


@pytest.mark.asyncio
async def test_interrupted_attempt_remains_unresolved_without_reconcile_provider(tmp_path: Path) -> None:
    root = tmp_path / "managed"
    root.mkdir()
    (root / "pending.bin").write_bytes(b"pending")
    store = SQLiteStateStore(":memory:")
    await store.connect()
    manager = RetentionManager(store, providers={"managed_filesystem": SafeManagedPathDeleter(root, root_id="root")})
    await manager.register_object(_object("pending", key="pending.bin", size_bytes=7))
    plan = await manager.create_plan(RetentionPolicy.default(deletion_enabled=True), actor="operator", reason="interrupt", now=NOW)
    await manager.confirm_plan(plan.plan_id, actor="operator", confirmed_at=NOW)
    item = (await store.retention.list_plan_items(plan.plan_id))[0]
    target = await store.retention.get_object("pending")
    assert target is not None
    await manager._begin_attempt(plan, item, target, now=NOW)
    with pytest.raises(RetentionExecutionError, match="cleanup has begun"):
        await manager.add_hold(object_id="pending", hold_id="late-hold", kind="incident", reason="late", actor="operator", created_at=NOW)
    result = await RetentionManager(store, providers={}).reconcile_plan(plan.plan_id, now=NOW)
    assert result.status == "interrupted"
    assert result.remaining == 1
    assert (await store.retention.list_attempts(item_id=item.item_id))[0].status == "in_flight"
    assert (await store.retention.get_object("pending")).status == RetentionObjectStatus.DELETING.value
    await store.close()


@pytest.mark.asyncio
async def test_hold_and_reference_updates_are_fenced_during_provider_call() -> None:
    class BlockingProvider:
        provider = "blocking"

        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def delete(self, target: RetentionObject, *, reason: str) -> RetentionDeletionReceipt:
            del reason
            self.started.set()
            await self.release.wait()
            return RetentionDeletionReceipt("deleted", bytes_deleted=target.size_bytes, reason="test_provider_confirmed")

    store = SQLiteStateStore(":memory:")
    await store.connect()
    provider = BlockingProvider()
    manager = RetentionManager(store, providers={"blocking": provider})
    target = _object("race", provider="blocking", key="race-object")
    await manager.register_object(target)
    plan = await manager.create_plan(RetentionPolicy.default(deletion_enabled=True), actor="operator", reason="race", now=NOW)
    await manager.confirm_plan(plan.plan_id, actor="operator", confirmed_at=NOW)

    execution = asyncio.create_task(manager.execute_plan(plan.plan_id, actor="operator", now=NOW))
    await provider.started.wait()
    with pytest.raises(RetentionExecutionError, match="cleanup has begun"):
        await manager.add_hold(object_id="race", hold_id="late-race-hold", kind="incident", reason="late", actor="operator", created_at=NOW)
    with pytest.raises(PersistenceError, match="fenced"):
        await manager.register_object(replace(target, reference_count=1, record_digest=""))
    provider.release.set()
    result = await execution
    assert result.deleted == 1
    assert result.status == "completed"
    await store.close()


@pytest.mark.asyncio
async def test_provider_delete_then_database_failure_reconciles_as_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "managed"
    root.mkdir()
    file_path = root / "fault.bin"
    file_path.write_bytes(b"fault")
    store = SQLiteStateStore(":memory:")
    await store.connect()
    manager = RetentionManager(store, providers={"managed_filesystem": SafeManagedPathDeleter(root, root_id="root")})
    target = _object("fault", key="fault.bin", size_bytes=5)
    await manager.register_object(target)
    plan = await manager.create_plan(RetentionPolicy.default(deletion_enabled=True), actor="operator", reason="fault", now=NOW)
    await manager.confirm_plan(plan.plan_id, actor="operator", confirmed_at=NOW)

    original_update = store.retention.update_object_status
    calls = 0

    async def fail_finalization(object_id: str, *, status: str, transaction: object):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("injected finalization fault")
        return await original_update(object_id, status=status, transaction=transaction)

    monkeypatch.setattr(store.retention, "update_object_status", fail_finalization)
    with pytest.raises(RuntimeError, match="injected finalization fault"):
        await manager.execute_plan(plan.plan_id, actor="operator", now=NOW)
    assert not file_path.exists()
    assert (await store.retention.list_attempts())[0].status == "in_flight"
    monkeypatch.setattr(store.retention, "update_object_status", original_update)

    result = await manager.reconcile_plan(plan.plan_id, now=NOW)
    assert result.status == "completed"
    assert result.already_absent == 1
    assert len(store._read_connection().execute("SELECT * FROM atlas_retention_tombstones").fetchall()) == 1
    await store.close()


@pytest.mark.asyncio
async def test_plan_and_execution_are_bounded_batches() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    class ImmediateProvider:
        provider = "batch_provider"

        async def delete(self, target: RetentionObject, *, reason: str) -> RetentionDeletionReceipt:
            del reason
            return RetentionDeletionReceipt("deleted", bytes_deleted=target.size_bytes, reason="batch_provider_confirmed")

    manager = RetentionManager(store, providers={"batch_provider": ImmediateProvider()})
    for index in range(5):
        await manager.register_object(_object(f"batch-{index}", provider="batch_provider"))
    policy = RetentionPolicy.default(deletion_enabled=True)
    plan = await manager.create_plan(policy, actor="operator", reason="bounded", now=NOW, limit=3)
    assert plan.item_count == 3
    await manager.confirm_plan(plan.plan_id, actor="operator", confirmed_at=NOW)
    first = await manager.execute_plan(plan.plan_id, actor="operator", now=NOW, limit=2)
    assert first.status == "partial"
    assert first.remaining == 1
    second = await manager.execute_plan(plan.plan_id, actor="operator", now=NOW, limit=2)
    assert second.status == "completed"
    assert second.deleted == 3
    await store.close()
