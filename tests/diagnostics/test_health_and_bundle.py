"""Truth-table, redaction, reproducibility, and no-replace coverage."""

from __future__ import annotations

import asyncio
import errno
import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

from atlas.core.job_store import JobRecord
from atlas.diagnostics import DiagnosticBundleBuilder, DiagnosticBundleError, verify_diagnostic_bundle
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.status.health import HealthEvaluator, HealthStatus


def _clock() -> datetime:
    return datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


async def _store_with_job() -> tuple[SQLiteStateStore, JobRecord]:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    job = JobRecord.create(
        "/private/password=not-for-export/source.bin",
        metadata={"secret": "do-not-export", "raw": "raw-content"},
    )
    async with store.transaction() as transaction:
        await store.jobs.create(job, transaction=transaction)
    return store, job


@pytest.mark.asyncio
async def test_health_truth_table_is_stable_and_reports_each_required_dependency():
    store, _ = await _store_with_job()
    try:
        first = await HealthEvaluator(store, clock=_clock).evaluate()
        second = await HealthEvaluator(store, clock=_clock).evaluate()
        assert first.liveness is True
        assert first.readiness is True
        assert first.report_digest == second.report_digest
        assert {item.name for item in first.checks} >= {
            "process",
            "store",
            "migrations",
            "recovery",
            "claims",
            "workspace",
            "outbox",
            "integrity",
        }
        assert all(item.status is HealthStatus.HEALTHY for item in first.checks)
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_health_dependency_outage_is_failed_and_does_not_write_state(monkeypatch: pytest.MonkeyPatch):
    store, job = await _store_with_job()
    try:
        before = await store.jobs.get(job.job_id)

        async def unavailable(*, limit: int = 1):
            raise RuntimeError("secret database diagnostic text")

        monkeypatch.setattr(store.recovery_decisions, "list", unavailable)
        report = await HealthEvaluator(store, clock=_clock).evaluate()
        recovery = next(item for item in report.checks if item.name == "recovery")
        assert report.liveness is True
        assert report.readiness is False
        assert recovery.status is HealthStatus.FAILED
        assert recovery.reason_code == "dependency.recovery_probe_failed"
        assert "secret database diagnostic text" not in json.dumps(report.to_dict(), sort_keys=True)
        after = await store.jobs.get(job.job_id)
        assert before is not None and after is not None
        assert before.to_dict() == after.to_dict()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_optional_dependency_secret_is_redacted_and_does_not_block_readiness():
    store, _ = await _store_with_job()
    try:
        async def optional_probe():
            return {
                "healthy": False,
                "secret": "super-secret",
                "path": "/private/source.bin",
                "message": "password=super-secret",
            }

        report = await HealthEvaluator(
            store,
            dependency_probes={"remote": optional_probe},
            clock=_clock,
        ).evaluate()
        encoded = json.dumps(report.to_dict(), sort_keys=True)
        assert report.readiness is True
        assert next(item for item in report.checks if item.name == "optional.remote").status is HealthStatus.DEGRADED
        assert "super-secret" not in encoded
        assert "/private/source.bin" not in encoded
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_bundle_is_reproducible_verified_redacted_and_no_replace(tmp_path: Path):
    store, job = await _store_with_job()
    first_path = tmp_path / "first.zip"
    second_path = tmp_path / "second.zip"
    try:
        builder = DiagnosticBundleBuilder(store, clock=_clock)
        first = await builder.build(first_path, job_id=job.job_id)
        second = await builder.build(second_path, job_id=job.job_id)
        assert first.verification.valid is True
        assert verify_diagnostic_bundle(first_path).valid is True
        assert first.manifest_digest == second.manifest_digest
        assert first_path.read_bytes() == second_path.read_bytes()

        with zipfile.ZipFile(first_path) as archive:
            names = set(archive.namelist())
            assert "manifest.json" in names
            assert "health.json" in names
            assert "omissions.json" in names
            content = b"".join(archive.read(name) for name in sorted(names))
            assert b"not-for-export" not in content
            assert b"raw-content" not in content
            assert b"password=not-for-export" not in content

        original = first_path.read_bytes()
        with pytest.raises(DiagnosticBundleError) as exc_info:
            await builder.build(first_path, job_id=job.job_id)
        assert exc_info.value.code == "destination_exists"
        assert first_path.read_bytes() == original
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_bundle_records_degraded_collector_and_rejects_symlink_destination(tmp_path: Path):
    store, _ = await _store_with_job()
    try:
        class FailingHealth:
            async def evaluate(self):
                raise RuntimeError("secret collector failure")

        output = tmp_path / "partial.zip"
        result = await DiagnosticBundleBuilder(store, health_evaluator=FailingHealth(), clock=_clock).build(output)
        assert result.verification.valid is True
        assert "health" in result.degraded_collectors
        assert "health" in result.omissions
        with zipfile.ZipFile(output) as archive:
            manifest = json.loads(archive.read("manifest.json"))
        assert manifest["raw_artifacts_included"] is False
        assert manifest["degraded_collectors"] == ["health"]

        target = tmp_path / "existing.zip"
        target.write_bytes(b"keep")
        link = tmp_path / "link.zip"
        link.symlink_to(target)
        with pytest.raises(DiagnosticBundleError) as exc_info:
            await DiagnosticBundleBuilder(store, clock=_clock).build(link)
        assert exc_info.value.code == "symlinked_output_path"
        assert target.read_bytes() == b"keep"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_bundle_times_out_a_collector_and_records_the_omission(tmp_path: Path):
    store, _ = await _store_with_job()
    try:
        class SlowHealth:
            async def evaluate(self):
                await asyncio.sleep(0.05)
                raise AssertionError("collector should have been cancelled")

        output = tmp_path / "timeout.zip"
        result = await DiagnosticBundleBuilder(
            store,
            health_evaluator=SlowHealth(),
            clock=_clock,
            collector_timeout_seconds=0.01,
        ).build(output)
        assert result.verification.valid is True
        assert "health" in result.degraded_collectors
        with zipfile.ZipFile(output) as archive:
            manifest = json.loads(archive.read("manifest.json"))
        assert manifest["omissions"][0]["reason_code"] == "collector_timeout"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_bundle_disk_full_failure_leaves_no_destination_and_no_state_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    store, job = await _store_with_job()
    try:
        before = await store.jobs.get(job.job_id)
        original_writestr = zipfile.ZipFile.writestr

        def disk_full(self, *args, **kwargs):
            if args and getattr(args[0], "filename", "") == "manifest.json":
                return original_writestr(self, *args, **kwargs)
            raise OSError(errno.ENOSPC, "synthetic disk full")

        monkeypatch.setattr(zipfile.ZipFile, "writestr", disk_full)
        output = tmp_path / "disk-full.zip"
        with pytest.raises(DiagnosticBundleError) as exc_info:
            await DiagnosticBundleBuilder(store, clock=_clock).build(output)
        assert exc_info.value.code == "bundle_write_failed"
        assert not output.exists()
        after = await store.jobs.get(job.job_id)
        assert before is not None and after is not None
        assert before.to_dict() == after.to_dict()
    finally:
        await store.close()
