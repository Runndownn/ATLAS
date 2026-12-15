"""Immutable materialization lineage and bounded adversarial-corpus tests."""

from __future__ import annotations

import hashlib
import json
import tarfile
import zipfile
from dataclasses import replace
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import pytest

from atlas.artifacts import (
    ContentIdentity,
    ContentIntegrityStatus,
    DerivationDisposition,
    DerivationIntegrityError,
    DerivationRecord,
    SourceAccessPolicy,
    SourceProvider,
    SourceRoot,
)
from atlas.artifacts.identity import ContentIdentityService
from atlas.artifacts.workspace import WorkspaceManager
from atlas.core.job_store import JobRecord
from atlas.intake import accept_generation, build_intake_generation
from atlas.models.attempts import AttemptRecord, PhaseRunRecord
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.safety.archive_safety import ArchiveBudgetLimits, ArchiveSafetyService


CORPUS_MANIFEST = Path(__file__).parent / "fixtures/archives/adversarial/manifest.json"


async def _seed_lineage(tmp_path: Path) -> dict[str, object]:
    source = tmp_path / "source"
    source.mkdir()
    (source / "input.zip").write_bytes(b"parent archive bytes")
    store = SQLiteStateStore(":memory:")
    await store.connect()
    root = SourceRoot(
        source_root_id=f"root-{uuid4().hex}",
        provider_type=SourceProvider.LOCAL_FILESYSTEM,
        normalized_locator=str(source),
        allowed_root_policy=SourceAccessPolicy(max_entries=32),
    )
    built = await build_intake_generation(store, root, generation_id=f"generation-{uuid4().hex}")
    accepted = await accept_generation(store, built.generation.generation_id)
    occurrence = next(
        item
        for item in await store.intake.list_occurrences(accepted.generation_id)
        if item.relative_path == "input.zip"
    )
    parent_outcome = await ContentIdentityService(store).hash_occurrence(
        root,
        occurrence,
        attempt_id=f"fingerprint-{uuid4().hex}",
        config_digest="fingerprint-config-v1",
    )
    assert parent_outcome.identity is not None

    job = JobRecord.create(str(source))
    async with store.transaction() as transaction:
        await store.jobs.create(job, transaction=transaction)
    phase = PhaseRunRecord(
        phase_run_id=f"phase-run-{uuid4().hex}",
        job_id=job.job_id,
        phase="controlled_extraction",
        ordinal=0,
        input_digest="a" * 64,
        config_digest="b" * 64,
        policy_digest="c" * 64,
    )
    async with store.transaction() as transaction:
        await store.phase_runs.create(phase, transaction=transaction)
    attempt = AttemptRecord(
        attempt_id=f"attempt-{uuid4().hex}",
        phase_run_id=phase.phase_run_id,
        job_id=job.job_id,
        ordinal=1,
        backend_id="builtin",
        fencing_token=f"fence-{uuid4().hex}",
        input_digest="a" * 64,
        config_digest="b" * 64,
        policy_digest="c" * 64,
    )
    async with store.transaction() as transaction:
        await store.attempts.create(attempt, transaction=transaction)
    workspace = await WorkspaceManager(tmp_path / "workspaces", store=store).create_for_attempt(
        job.job_id,
        "controlled_extraction",
        attempt.attempt_id,
        phase_run_id=phase.phase_run_id,
        source_root=source,
    )
    return {
        "store": store,
        "root": root,
        "occurrence": occurrence,
        "parent": parent_outcome.identity,
        "job": job,
        "phase": phase,
        "attempt": attempt,
        "workspace": workspace,
    }


def _child_identity(payload: bytes) -> ContentIdentity:
    digest = hashlib.sha256(payload).hexdigest()
    stamp = datetime.now(UTC)
    return ContentIdentity(
        content_id=f"sha256:{digest}",
        algorithm="sha256",
        digest=digest,
        size_bytes=len(payload),
        first_verified_at=stamp,
        last_verified_at=stamp,
    )


def _derivation(seed: dict[str, object], *, child: ContentIdentity | None, disposition: str = "verified") -> DerivationRecord:
    attempt = seed["attempt"]
    phase = seed["phase"]
    job = seed["job"]
    workspace = seed["workspace"]
    parent = seed["parent"]
    return DerivationRecord(
        derivation_id=f"derivation-{uuid4().hex}",
        parent_content_id=parent.content_id,
        structural_report_id="report-lineage-1",
        occurrence_id=seed["occurrence"].occurrence_id,
        attempt_id=attempt.attempt_id,
        phase_run_id=phase.phase_run_id,
        job_id=job.job_id,
        workspace_id=workspace.record.workspace_id,
        size_bytes=0 if child is None else child.size_bytes,
        disposition=disposition,
        member_decision_id="decision-member-1",
        member_path="payload.bin",
        output_relative_path="archives/000000/payload.bin",
        child_content_id=None if child is None else child.content_id,
        error_reason=None if disposition == "verified" else "member write was not completed",
    )


@pytest.mark.asyncio
async def test_child_identity_must_be_verified_before_derivation_commit(tmp_path: Path) -> None:
    seed = await _seed_lineage(tmp_path)
    store = seed["store"]
    try:
        missing_child = _child_identity(b"not persisted")
        record = _derivation(seed, child=missing_child)
        with pytest.raises(DerivationIntegrityError, match="child identity"):
            async with store.transaction() as transaction:
                await store.derivations.append(record, transaction=transaction)
        assert await store.derivations.get(record.derivation_id) is None
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_verified_lineage_is_idempotent_and_queryable_in_both_directions(tmp_path: Path) -> None:
    seed = await _seed_lineage(tmp_path)
    store = seed["store"]
    try:
        child = _child_identity(b"verified child bytes")
        record = _derivation(seed, child=child)
        async with store.transaction() as transaction:
            await store.content.create_or_get_identity(child, transaction=transaction)
            await store.derivations.append(record, transaction=transaction)

        async with store.transaction() as transaction:
            await store.derivations.append(record, transaction=transaction)
        assert await store.derivations.verify_lineage() == 1
        assert await store.derivations.list_by_parent(record.parent_content_id) == [record]
        assert await store.derivations.list_by_child(record.child_content_id) == [record]
        assert await store.derivations.list_by_attempt(record.attempt_id) == [record]
        assert DerivationRecord.from_dict(record.to_dict()) == record

        conflicting = replace(record, output_relative_path="archives/000000/other.bin", record_digest="")
        with pytest.raises(DerivationIntegrityError, match="conflicting evidence"):
            async with store.transaction() as transaction:
                await store.derivations.append(conflicting, transaction=transaction)
        assert await store.derivations.verify_lineage() == 1
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_nonverified_member_attempt_is_retained_without_child_identity(tmp_path: Path) -> None:
    seed = await _seed_lineage(tmp_path)
    store = seed["store"]
    try:
        record = _derivation(seed, child=None, disposition=DerivationDisposition.PARTIAL.value)
        async with store.transaction() as transaction:
            await store.derivations.append(record, transaction=transaction)
        assert await store.derivations.verify_lineage() == 1
        retained = await store.derivations.list_by_attempt(record.attempt_id)
        assert retained == [record]
        assert retained[0].child_content_id is None
        assert retained[0].error_reason == "member write was not completed"
    finally:
        await store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("orphan_side", ("parent", "child"))
async def test_bidirectional_queries_reject_invalidated_lineage(tmp_path: Path, orphan_side: str) -> None:
    seed = await _seed_lineage(tmp_path)
    store = seed["store"]
    try:
        child = _child_identity(b"lineage audit child")
        record = _derivation(seed, child=child)
        async with store.transaction() as transaction:
            await store.content.create_or_get_identity(child, transaction=transaction)
            await store.derivations.append(record, transaction=transaction)
        identity_id = record.parent_content_id if orphan_side == "parent" else record.child_content_id
        with store._read_connection():
            store._read_connection().execute(
                "UPDATE atlas_content_identities SET integrity_status = ? WHERE content_id = ?",
                (ContentIntegrityStatus.INVALIDATED.value, identity_id),
            )
        with pytest.raises(DerivationIntegrityError, match="orphan"):
            await store.derivations.verify_lineage()
        with pytest.raises(DerivationIntegrityError, match="orphan"):
            await store.derivations.list_by_child(record.child_content_id)
    finally:
        await store.close()


def _zip_bytes(*members: tuple[str, bytes]) -> bytes:
    output = BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, payload in members:
            archive.writestr(name, payload)
    return output.getvalue()


def _nested_chain(depth: int) -> bytes:
    payload = _zip_bytes(("leaf.txt", b"leaf"))
    for index in range(depth):
        payload = _zip_bytes((f"nested-{index}.zip", payload))
    return payload


def _write_corpus_case(path: Path, construct: str) -> None:
    if construct == "path_traversal":
        path.write_bytes(_zip_bytes(("../escape.txt", b"inert")))
    elif construct == "duplicate_member":
        path.write_bytes(_zip_bytes(("same.txt", b"first"), ("same.txt", b"second")))
    elif construct == "symlink_member":
        with tarfile.open(path, "w") as archive:
            member = tarfile.TarInfo("link")
            member.type = tarfile.SYMTYPE
            member.linkname = "../../escape"
            archive.addfile(member)
    elif construct == "nested_depth":
        path.write_bytes(_nested_chain(6))
    else:
        raise AssertionError(f"unsupported corpus constructor: {construct}")


def test_versioned_adversarial_corpus_honors_policy_and_resource_ceiling(tmp_path: Path) -> None:
    manifest = json.loads(CORPUS_MANIFEST.read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == "1.0"
    assert manifest["payload_policy"].startswith("inert synthetic bytes")
    ceiling = manifest["resource_ceiling"]
    limits = ArchiveBudgetLimits(**ceiling)
    service = ArchiveSafetyService()

    for case in manifest["cases"]:
        path = tmp_path / f"{case['case_id']}.{case['format']}"
        _write_corpus_case(path, case["construct"])
        report = service.inspect_archive(path, limits=limits)
        reasons = {decision.reason for decision in report.decisions}
        assert report.safe is case["expected_safe"], case["case_id"]
        assert set(case["expected_reasons"]).issubset(reasons), case["case_id"]
        assert report.budget.members <= limits.max_members + 1
        assert report.budget.declared_bytes <= limits.max_declared_bytes + 1
        assert report.budget.compressed_bytes <= limits.max_compressed_bytes + 1
        assert report.budget.actual_bytes <= limits.max_actual_bytes
        assert report.budget.temp_bytes_peak <= limits.max_temp_bytes
        assert report.budget.queue_peak <= limits.max_queue
        assert report.budget.elapsed_seconds < limits.max_elapsed_seconds + 1
        assert report.budget.cpu_seconds < limits.max_cpu_seconds + 1
