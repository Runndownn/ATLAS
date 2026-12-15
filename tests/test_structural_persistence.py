"""Durable structural-report contracts and bounded manifest queries."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from atlas.artifacts import (
    ContentIdentity,
    StructuralAcceptance,
    StructuralReport,
    StructuralReportIntegrityError,
)
from atlas.artifacts.structural_inspection import BudgetSnapshot, MemberDecision, StructuralDecision
from atlas.persistence.sqlite import SQLiteStateStore


def _budget(member_count: int) -> BudgetSnapshot:
    return BudgetSnapshot(
        max_depth=5,
        max_members=max(1, member_count + 10),
        max_declared_bytes=1 << 20,
        max_actual_bytes=1 << 20,
        max_compressed_bytes=1 << 20,
        max_compression_ratio=100.0,
        max_elapsed_seconds=10.0,
        max_cpu_seconds=10.0,
        max_temp_bytes=1 << 20,
        max_queue=1024,
        members=member_count,
    )


def _members(count: int) -> tuple[MemberDecision, ...]:
    result: list[MemberDecision] = []
    for index in range(count):
        parent = result[-1].decision_id if index and index % 10 == 0 else None
        result.append(
            MemberDecision(
                decision_id=f"member-{index}",
                parent_decision_id=parent,
                depth=1 if parent else 0,
                raw_name=f"folder-{index}/payload.txt" if parent else f"payload-{index}.txt",
                canonical_name=f"folder-{index}/payload.txt" if parent else f"payload-{index}.txt",
                decision=StructuralDecision.ACCEPTED,
                reason="regular_member",
                declared_bytes=index,
                compressed_bytes=index,
                content_type="file",
            )
        )
    return tuple(result)


def _report(
    *,
    content_id: str,
    count: int = 3,
    policy_digest: str = "c" * 64,
    supersedes_report_id: str | None = None,
    deterministic: bool = True,
) -> StructuralReport:
    members = _members(count)
    return StructuralReport.build(
        parent_content_id=content_id,
        root_name="bundle.zip",
        safe=True,
        complete=True,
        unknown=False,
        partial=False,
        decisions=members,
        budget=_budget(count),
        inspector_name="atlas.archive_safety",
        inspector_version="1.0",
        operation_version="structural-discovery.v1",
        config_digest="b" * 64,
        policy_digest=policy_digest,
        supersedes_report_id=supersedes_report_id,
        deterministic=deterministic,
    )


def _identity(content_id: str) -> ContentIdentity:
    now = datetime.now(UTC)
    return ContentIdentity(
        content_id=content_id,
        algorithm="sha256",
        digest=content_id[7:],
        size_bytes=4096,
        first_verified_at=now,
        last_verified_at=now,
    )


def test_report_bindings_and_reuse_key_are_deterministic() -> None:
    content_id = "sha256:" + "a" * 64
    first = _report(content_id=content_id)
    second = _report(content_id=content_id)

    assert first.report_id == second.report_id
    assert first.reuse_key == second.reuse_key
    assert first.acceptance_decision == StructuralAcceptance.ACCEPTED.value
    assert first.cacheable is True
    assert StructuralReport.from_dict(first.to_dict()) == first

    with pytest.raises(StructuralReportIntegrityError, match="reuse_key"):
        replace(first, config_digest="d" * 64)

    partial = StructuralReport.build(
        parent_content_id=content_id,
        root_name="bundle.zip",
        safe=False,
        complete=False,
        unknown=True,
        partial=True,
        decisions=(),
        budget=_budget(0),
        inspector_name="atlas.archive_safety",
        inspector_version="1.0",
        operation_version="structural-discovery.v1",
        config_digest="b" * 64,
        policy_digest="c" * 64,
        warnings=("content_type_unknown",),
        error="content_type_unknown",
    )
    assert partial.acceptance_decision == StructuralAcceptance.UNKNOWN.value
    assert partial.cacheable is False

    nondeterministic = _report(content_id=content_id, deterministic=False)
    assert nondeterministic.deterministic is False
    assert nondeterministic.cacheable is False


@pytest.mark.asyncio
async def test_repository_persists_immutable_reports_and_pages_members() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        content_id = "sha256:" + "a" * 64
        report = _report(content_id=content_id, count=37)
        async with store.transaction() as transaction:
            await store.content.create_or_get_identity(_identity(content_id), transaction=transaction)
            await store.structures.append(report, transaction=transaction)

        header = await store.structures.get(report.report_id)
        assert header is not None
        assert header.members_loaded is False
        assert header.member_count == 37
        assert header.member_manifest_digest == report.member_manifest_digest

        page_one = await store.structures.list_members(report.report_id, limit=11)
        page_two = await store.structures.list_members(report.report_id, limit=11, offset=11)
        page_three = await store.structures.list_members(report.report_id, limit=11, offset=22)
        assert page_one.total == page_two.total == page_three.total == 37
        assert page_one.next_offset == 11
        assert page_three.next_offset == 33
        assert [member.decision_id for member in (*page_one.members, *page_two.members, *page_three.members)] == [
            f"member-{index}" for index in range(33)
        ]
        assert (await store.structures.get(report.report_id, include_members=True)) == report

        async with store.transaction() as transaction:
            assert await store.structures.append(report, transaction=transaction) == report

        with pytest.raises(Exception, match="immutable"):
            store._read_connection().execute(
                "UPDATE atlas_structural_reports SET root_name = 'tampered.zip' WHERE report_id = ?",
                (report.report_id,),
            )
        store._read_connection().rollback()

        superseding = _report(
            content_id=content_id,
            policy_digest="d" * 64,
            supersedes_report_id=report.report_id,
        )
        async with store.transaction() as transaction:
            await store.structures.append(superseding, transaction=transaction)
        assert await store.structures.get(report.report_id) is not None
        assert (await store.structures.get(superseding.report_id)).supersedes_report_id == report.report_id
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_repository_rejects_unverified_parent_bytes() -> None:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    try:
        report = _report(content_id="sha256:" + "e" * 64)
        with pytest.raises(StructuralReportIntegrityError, match="parent content identity"):
            async with store.transaction() as transaction:
                await store.structures.append(report, transaction=transaction)
    finally:
        await store.close()
