"""Bounded CAS reconciliation, repair safety, resume, and CLI tests."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from atlas.artifacts import (
    BlobPutRequest,
    BlobStatus,
    ContentCaptureService,
    ContentIdentity,
    ContentStoreError,
    ContentStoreReconciler,
    LocalContentStore,
    ReconciliationAction,
    ReconciliationClass,
    RetentionMode,
)
from atlas.config.phases import ContentRetentionPolicy
from atlas.persistence.sqlite import SQLiteStateStore


ROOT = Path(__file__).resolve().parents[1]


def _identity(data: bytes) -> ContentIdentity:
    digest = hashlib.sha256(data).hexdigest()
    observed_at = datetime.now(UTC)
    return ContentIdentity(
        content_id=f"sha256:{digest}",
        algorithm="sha256",
        digest=digest,
        size_bytes=len(data),
        first_verified_at=observed_at,
        last_verified_at=observed_at,
    )


async def _persist(state: SQLiteStateStore, identity: ContentIdentity) -> None:
    async with state.transaction() as transaction:
        await state.content.create_or_get_identity(identity, transaction=transaction)


async def _capture(
    state: SQLiteStateStore,
    provider: LocalContentStore,
    data: bytes,
    *,
    attempt: str,
) -> ContentIdentity:
    identity = _identity(data)
    await _persist(state, identity)
    result = await ContentCaptureService(state, provider).capture_verified(
        identity,
        io.BytesIO(data),
        retention_policy=ContentRetentionPolicy(mode=RetentionMode.PREFERRED),
        source_occurrence_id=f"occurrence-{attempt}",
        capture_attempt_id=attempt,
    )
    assert result.successful is True
    return identity


async def _put(provider: LocalContentStore, data: bytes, *, attempt: str):
    identity = _identity(data)
    stage = await provider.stage_put(
        BlobPutRequest(
            content_id=identity.content_id,
            expected_size=len(data),
            retention_mode=RetentionMode.PREFERRED,
            source_occurrence_id=f"occurrence-{attempt}",
            capture_attempt_id=attempt,
        )
    )
    receipt = await provider.write_stage(stage, io.BytesIO(data))
    return await provider.commit_stage(receipt), identity


@pytest.mark.asyncio
async def test_reconciliation_is_bounded_resumable_and_preserves_unreferenced_objects(tmp_path: Path) -> None:
    state = SQLiteStateStore(tmp_path / "state.sqlite3")
    await state.connect()
    provider = LocalContentStore(tmp_path / "cas")
    first = await _capture(state, provider, b"first reconciliation object", attempt="first")
    second = await _capture(state, provider, b"second reconciliation object", attempt="second")
    reconciler = ContentStoreReconciler(state, provider)

    cursor = None
    pages = []
    for _ in range(4):
        report = await reconciler.reconcile(cursor=cursor, limit=1)
        pages.append(report)
        if report.complete:
            break
        assert report.next_cursor is not None
        cursor = report.next_cursor
    assert pages[-1].complete is True
    assert all(report.scanned <= 1 for report in pages)
    entries = [entry for report in pages for entry in report.entries]
    assert {entry.content_id for entry in entries} >= {first.content_id, second.content_id}
    assert all(entry.classification == ReconciliationClass.UNREFERENCED.value for entry in entries if entry.content_id in {first.content_id, second.content_id})
    assert all(entry.action == ReconciliationAction.PRESERVE.value for entry in entries if entry.content_id in {first.content_id, second.content_id})
    assert "provider_key" not in json.dumps(pages[-1].to_dict(), sort_keys=True)
    assert str(provider.paths.root) not in json.dumps(pages[-1].to_dict(), sort_keys=True)
    await state.close()


@pytest.mark.asyncio
async def test_missing_and_corrupt_repairs_are_idempotent_and_disable_replayability(tmp_path: Path) -> None:
    state = SQLiteStateStore(tmp_path / "state.sqlite3")
    await state.connect()
    provider = LocalContentStore(tmp_path / "cas")
    identity = await _capture(state, provider, b"reconcile me", attempt="repair")
    reconciler = ContentStoreReconciler(state, provider)
    target = provider.paths.blob_path(identity.content_id)

    target.unlink()
    dry_run = await reconciler.reconcile(limit=100)
    assert dry_run.complete is True
    assert dry_run.repaired == 0
    assert dry_run.entries[0].classification == ReconciliationClass.MISSING.value
    still_replayable = await state.content.get_identity(identity.content_id)
    assert still_replayable is not None and still_replayable.replayable is True

    applied = await reconciler.reconcile(limit=100, apply_repairs=True)
    assert applied.repaired == 1
    assert applied.entries[0].repaired is True
    missing = await state.blobs.get(identity.content_id, provider="local")
    assert missing is not None and missing.status == BlobStatus.MISSING.value
    disabled = await state.content.get_identity(identity.content_id)
    assert disabled is not None and disabled.replayable is False

    repeated = await reconciler.reconcile(limit=100, apply_repairs=True)
    assert repeated.entries[0].classification == ReconciliationClass.MISSING.value
    assert repeated.entries[0].repaired is True

    recreated = await ContentCaptureService(state, provider).capture_verified(
        identity,
        io.BytesIO(b"reconcile me"),
        retention_policy=ContentRetentionPolicy(mode=RetentionMode.PREFERRED),
        source_occurrence_id="occurrence-repair-2",
        capture_attempt_id="repair-2",
    )
    assert recreated.successful is True
    target.write_bytes(b"tampered")
    corrupt = await reconciler.reconcile(limit=100, apply_repairs=True)
    assert corrupt.entries[0].classification == ReconciliationClass.CORRUPT.value
    assert corrupt.entries[0].action == ReconciliationAction.MARK_CORRUPT.value
    marked = await state.blobs.get(identity.content_id, provider="local")
    assert marked is not None and marked.status == BlobStatus.CORRUPT.value
    disabled_again = await state.content.get_identity(identity.content_id)
    assert disabled_again is not None and disabled_again.replayable is False
    await state.close()


@pytest.mark.asyncio
async def test_orphans_and_abandoned_staging_are_preserved_or_imported_only_when_bound(tmp_path: Path) -> None:
    state = SQLiteStateStore(tmp_path / "state.sqlite3")
    await state.connect()
    provider = LocalContentStore(tmp_path / "cas")
    bound_record, bound_identity = await _put(provider, b"bound orphan", attempt="bound-orphan")
    await _persist(state, bound_identity)
    _unbound_record, unbound_identity = await _put(provider, b"unbound orphan", attempt="unbound-orphan")
    staging_identity = _identity(b"abandoned stage")
    stage = await provider.stage_put(
        BlobPutRequest(
            content_id=staging_identity.content_id,
            expected_size=staging_identity.size_bytes,
            retention_mode=RetentionMode.PREFERRED,
            capture_attempt_id="abandoned-stage",
        )
    )
    reconciler = ContentStoreReconciler(state, provider)

    report = await reconciler.reconcile(limit=100)
    by_id = {entry.content_id: entry for entry in report.entries}
    assert by_id[bound_identity.content_id].classification == ReconciliationClass.ORPHANED_PROVIDER.value
    assert by_id[bound_identity.content_id].action == ReconciliationAction.IMPORT_RECORD.value
    assert by_id[unbound_identity.content_id].classification == ReconciliationClass.ORPHANED_UNBOUND.value
    assert by_id[unbound_identity.content_id].action == ReconciliationAction.QUARANTINE.value
    assert by_id[staging_identity.content_id].classification == ReconciliationClass.ABANDONED_STAGING.value
    assert by_id[staging_identity.content_id].action == ReconciliationAction.PRESERVE.value
    assert provider.paths.staging_path(stage.stage_id).exists()

    applied = await reconciler.reconcile(limit=100, apply_repairs=True)
    assert applied.repaired == 1
    imported = await state.blobs.get(bound_identity.content_id, provider="local")
    assert imported is not None and imported.blob_id == bound_record.blob_id
    assert await state.blobs.get(unbound_identity.content_id, provider="local") is None
    assert provider.paths.staging_path(stage.stage_id).exists()
    await state.close()


@pytest.mark.asyncio
async def test_provider_outage_is_a_bounded_non_mutating_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = SQLiteStateStore(tmp_path / "state.sqlite3")
    await state.connect()
    provider = LocalContentStore(tmp_path / "cas")
    identity = await _capture(state, provider, b"provider outage", attempt="outage")

    async def unavailable(*, cursor: str | None, limit: int):
        raise ContentStoreError("simulated provider outage")

    monkeypatch.setattr(provider, "reconcile", unavailable)
    report = await ContentStoreReconciler(state, provider).reconcile(limit=10)
    assert report.complete is False
    assert report.error is not None and "provider operation failed" in report.error
    persisted = await state.content.get_identity(identity.content_id)
    assert persisted is not None and persisted.replayable is True
    await state.close()


@pytest.mark.asyncio
async def test_content_reconciliation_cli_emits_redacted_manifest(tmp_path: Path) -> None:
    database = tmp_path / "state.sqlite3"
    cas = tmp_path / "cas"
    manifest = tmp_path / "reconciliation.json"
    state = SQLiteStateStore(database)
    await state.connect()
    provider = LocalContentStore(cas)
    identity = await _capture(state, provider, b"cli reconciliation", attempt="cli")
    await state.close()

    command = [
        sys.executable,
        "-c",
        "from atlas.cli import app; app()",
        "content",
        "reconcile",
        str(database),
        str(cas),
        "--limit",
        "100",
        "--manifest",
        str(manifest),
    ]
    completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False, timeout=15)
    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    assert report["complete"] is True
    assert report["manifest_path"] == str(manifest)
    assert report["entries"][0]["content_id"] == identity.content_id
    assert "provider_key" not in completed.stdout
    manifest_payload = json.loads(manifest.read_text(encoding="utf-8"))
    assert manifest_payload["report_digest"] == report["report_digest"]
    assert "provider_key" not in manifest.read_text(encoding="utf-8")
