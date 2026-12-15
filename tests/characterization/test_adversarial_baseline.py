"""Adversarial and faulted current-behavior characterization for ATLAS."""

from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import tarfile
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest

from atlas.core.event_bus import EventEnvelope, InMemoryEventBus
from atlas.core.job_store import JobRecord, JobStore, PhaseRecord
from atlas.core.orchestrator import (
    PipelineConfig,
    PipelineOrchestrator,
    PipelinePhase,
    PipelineStatus,
)
from atlas.phases.analysis import AnalysisPhase
from atlas.phases.extraction import ExtractionPhase
from atlas.safety.archive_safety import ArchiveSafetyService, extract_manifest
from atlas.safety.filesystem_discovery import FilesystemDiscovery
from atlas.safety.path_safety import PathSafetyService
from atlas.storage.hash_store import HashStore

from .faults import (
    AsyncMethodFault,
    ControlledBlockingHandler,
    SyntheticProcessInterruption,
)

ADV_ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "v0_1" / "adversarial"


def _write_zip(path: Path, members: dict[str, bytes], *, compression=zipfile.ZIP_STORED) -> Path:
    with zipfile.ZipFile(path, "w", compression=compression) as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return path


def _write_tar(path: Path, members: list[tarfile.TarInfo], payloads: dict[str, bytes] | None = None) -> Path:
    payloads = payloads or {}
    with tarfile.open(path, "w") as archive:
        for member in members:
            payload = payloads.get(member.name)
            archive.addfile(member, io.BytesIO(payload) if payload is not None else None)
    return path


def _fixture_case_ids() -> set[str]:
    return {entry["case_id"] for entry in json.loads((ADV_ROOT / "manifest.json").read_text(encoding="utf-8"))["cases"]}


def test_adversarial_fixture_manifest_is_bounded_and_complete():
    manifest = json.loads((ADV_ROOT / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["safety_policy"]["network"] == "disabled"
    assert manifest["safety_policy"]["max_bytes"] <= 1 << 20
    assert manifest["safety_policy"]["max_members"] <= 128
    assert manifest["safety_policy"]["max_runtime_seconds"] <= 30
    assert len(manifest["cases"]) == 21
    assert all(entry["case_id"] for entry in manifest["cases"])


def test_runner_limited_cases_are_explicit_investigations():
    manifest = json.loads((ADV_ROOT / "manifest.json").read_text(encoding="utf-8"))
    outcomes = {entry["case_id"]: entry["outcome"] for entry in manifest["cases"]}
    assert outcomes["archive-declared-actual-mismatch"] == "capability-limited-investigation"
    assert outcomes["source-symlink-swap"] == "capability-limited-investigation"


def test_archive_traversal_and_absolute_names_are_rejected(tmp_path: Path):
    archive_path = _write_zip(
        tmp_path / "path-hostile.zip",
        {"../../../escape.txt": b"inert", "/etc/atlas.txt": b"inert", "safe.txt": b"safe"},
    )
    report = ArchiveSafetyService(max_members=8).assess_archive(archive_path)
    assert report.safe is False
    assert "member:.." in report.suspicious_patterns
    assert "member:/etc/" in report.suspicious_patterns


def test_tar_link_and_device_entries_are_recorded_without_materialization(tmp_path: Path):
    link = tarfile.TarInfo("link.txt")
    link.type = tarfile.SYMTYPE
    link.linkname = "../outside.txt"
    device = tarfile.TarInfo("device")
    device.type = tarfile.CHRTYPE
    device.devmajor = 1
    device.devminor = 7
    archive_path = _write_tar(tmp_path / "link-device.tar", [link, device])

    members = extract_manifest(archive_path, safe_only=False)
    assert {member.filename for member in members} == {"link.txt", "device"}
    assert members[0].is_symlink is True
    report = ArchiveSafetyService().assess_archive(archive_path)
    assert report.member_count == 2
    assert not (tmp_path / "outside.txt").exists()


def test_nested_depth_and_compression_ratio_are_explicit_current_outcomes(tmp_path: Path):
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as archive:
        archive.writestr("inner.txt", b"bounded")
    nested_path = _write_zip(tmp_path / "nested.zip", {"level-1.zip": inner.getvalue()})
    report = ArchiveSafetyService(max_nested_depth=0).assess_archive(nested_path)
    assert report.nested_archive_count == 1
    # Current service counts nested members but does not recursively enforce
    # max_nested_depth; this assertion preserves that defect as evidence.
    assert report.safe is True

    bomb_path = _write_zip(
        tmp_path / "ratio.zip",
        {"repeat.txt": b"A" * 32_000},
        compression=zipfile.ZIP_DEFLATED,
    )
    bomb_report = ArchiveSafetyService(max_compression_ratio=2.0).assess_archive(bomb_path)
    assert bomb_report.safe is False
    assert bomb_report.max_compression_ratio > 2.0


@pytest.mark.asyncio
async def test_partial_archive_extraction_is_bounded_to_destination(tmp_path: Path):
    archive_path = _write_zip(
        tmp_path / "partial.zip",
        {"safe/item.txt": b"safe", "../../escaped.txt": b"must not materialize"},
    )
    destination = tmp_path / "destination"
    destination.mkdir()
    phase = ExtractionPhase()
    members = extract_manifest(archive_path, safe_only=False)
    extracted = await phase._safe_extract(str(archive_path), destination, members)
    assert extracted == 1
    assert (destination / "safe/item.txt").read_text(encoding="utf-8") == "safe"
    assert not (tmp_path / "escaped.txt").exists()


def test_source_mutation_boundaries_are_recorded(tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir()
    item = source / "item.txt"
    item.write_text("original-content\n", encoding="utf-8")
    discovery = FilesystemDiscovery()
    before = discovery.discover(source)
    before_size = before.files[0].size

    item.write_text("replacement-content-with-different-size\n", encoding="utf-8")
    replaced = HashStore().hash_file(item)
    assert before.files[0].path == str(item)
    assert before.files[0].size != replaced.size_bytes

    renamed = source / "renamed.txt"
    item.rename(renamed)
    with pytest.raises(FileNotFoundError):
        HashStore().hash_file(item)

    renamed.write_text("x", encoding="utf-8")
    truncated = HashStore().hash_file(renamed)
    assert truncated.size_bytes == 1
    assert before_size != truncated.size_bytes


def test_symlink_swap_has_capability_limited_evidence(tmp_path: Path):
    cases = _fixture_case_ids()
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    link = root / "swap.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        assert "source-symlink-swap" in cases
        return

    report = PathSafetyService(root).assess_path(link)
    assert report.is_within_root is False
    assert report.safe is False
    link.unlink()
    link.write_text("replacement", encoding="utf-8")
    replacement_report = PathSafetyService(root).assess_path(link)
    assert replacement_report.is_within_root is True


class _SyntheticAnalyzer:
    name = "synthetic-analyzer-v0"

    def __init__(self, result: Any):
        self.result = result

    async def analyze(self, file_path: str, job: JobRecord) -> Any:
        return self.result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [[], [{"id": "one"}], {"severity": "high", "severity_conflict": "low"}, "malformed", {"payload": "A" * 5000}],
    ids=["zero", "one", "conflicting", "malformed", "oversized"],
)
async def test_analyzer_output_shapes_are_retained_without_validation(tmp_path: Path, result: Any):
    source = tmp_path / "secret-input.txt"
    source.write_text("synthetic analyzer input", encoding="utf-8")
    job = JobRecord.create(str(source), metadata={"discovery": {"risky_files": [str(source)], "total_files": 1}})
    phase_record = PhaseRecord(phase_id="phase", job_id=job.job_id, phase=PipelinePhase.DEEP_UNDERSTANDING.value)
    phase = AnalysisPhase(plugins=[_SyntheticAnalyzer(result)])
    await phase.execute(job, PipelineConfig.default(str(source)), phase_record)
    stored = job.metadata["analysis"]["findings"][0]["analyzers"][0]["result"]
    assert stored == result


@pytest.mark.asyncio
async def test_fifty_one_file_analysis_is_truncated_in_current_metadata(tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir()
    paths = []
    for index in range(51):
        path = source / f"secret-{index:03d}.txt"
        path.write_text(f"finding {index}", encoding="utf-8")
        paths.append(str(path))
    job = JobRecord.create(str(source), metadata={"discovery": {"risky_files": paths, "total_files": 51}})
    phase_record = PhaseRecord(phase_id="phase", job_id=job.job_id, phase=PipelinePhase.DEEP_UNDERSTANDING.value)
    await AnalysisPhase().execute(job, PipelineConfig.default(str(source)), phase_record)
    assert job.metadata["analysis"]["total_files"] == 51
    assert len(job.metadata["analysis"]["findings"]) == 50


@pytest.mark.asyncio
async def test_same_process_controls_and_process_interruption_are_recorded(tmp_path: Path):
    db_path = tmp_path / "controls.sqlite3"
    marker = tmp_path / "started"
    store = JobStore(str(db_path))
    bus = InMemoryEventBus()
    orchestrator = PipelineOrchestrator(store, bus)
    handler = ControlledBlockingHandler(marker, duration=0.4)
    await store.connect()
    await orchestrator.register_phase_handler(PipelinePhase.RECONNAISSANCE, handler)
    job = await orchestrator.start_pipeline(
        PipelineConfig(
            pipeline_id="same-process-control",
            name="same-process-control",
            phases=[PipelinePhase.RECONNAISSANCE],
            source_path=str(tmp_path),
        )
    )
    await asyncio.wait_for(handler.started.wait(), timeout=5)
    assert await orchestrator.pause_pipeline(job.job_id) is True
    assert await orchestrator.cancel_pipeline(job.job_id) is True
    await asyncio.sleep(0.5)
    updated = await orchestrator.get_job(job.job_id)
    assert updated is not None
    assert getattr(updated.status, "value", updated.status) == PipelineStatus.CANCELLED.value
    await store.close()
    await bus.close()

    interrupted_store = JobStore(":memory:")
    interrupted_bus = InMemoryEventBus()
    interrupted = PipelineOrchestrator(interrupted_store, interrupted_bus)
    await interrupted_store.connect()

    class InterruptedHandler:
        async def execute(self, job, config, phase_record):
            raise SyntheticProcessInterruption("synthetic child interruption")

    await interrupted.register_phase_handler(PipelinePhase.RECONNAISSANCE, InterruptedHandler())
    interrupted_job = await interrupted.start_pipeline(
        PipelineConfig(
            pipeline_id="interrupted-job",
            name="interrupted-job",
            phases=[PipelinePhase.RECONNAISSANCE],
            source_path=str(tmp_path),
        )
    )
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        current = await interrupted.get_job(interrupted_job.job_id)
        if current and getattr(current.status, "value", current.status) in {"error", "completed"}:
            break
        await asyncio.sleep(0.01)
    current = await interrupted.get_job(interrupted_job.job_id)
    assert current is not None
    assert getattr(current.status, "value", current.status) == PipelineStatus.ERROR.value
    await interrupted_store.close()
    await interrupted_bus.close()


@pytest.mark.asyncio
async def test_same_process_pause_and_resume_are_observed(tmp_path: Path):
    store = JobStore(":memory:")
    bus = InMemoryEventBus()
    orchestrator = PipelineOrchestrator(store, bus)
    handler = ControlledBlockingHandler(tmp_path / "resume-marker", duration=0.05)
    await store.connect()
    await orchestrator.register_phase_handler(PipelinePhase.RECONNAISSANCE, handler)
    job = await orchestrator.start_pipeline(
        PipelineConfig(
            pipeline_id="same-process-resume",
            name="same-process-resume",
            phases=[PipelinePhase.RECONNAISSANCE],
            source_path=str(tmp_path),
        )
    )
    await asyncio.wait_for(handler.started.wait(), timeout=5)
    assert await orchestrator.pause_pipeline(job.job_id) is True
    await asyncio.sleep(0.1)
    assert await orchestrator.resume_pipeline(job.job_id) is True
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        current = await orchestrator.get_job(job.job_id)
        if current and getattr(current.status, "value", current.status) in {"completed", "error", "cancelled"}:
            break
        await asyncio.sleep(0.01)
    current = await orchestrator.get_job(job.job_id)
    assert current is not None
    # Target behavior: resume uses the persisted configured phase set rather
    # than the global enum and therefore does not invent an unregistered phase.
    assert getattr(current.status, "value", current.status) == PipelineStatus.COMPLETED.value
    assert current.last_error is None
    events = await store.list_events(job.job_id)
    routing_keys = {event["routing_key"] for event in events}
    assert "atlas.pipeline.pipeline.paused" in routing_keys
    assert "atlas.pipeline.pipeline.resumed" in routing_keys
    await store.close()
    await bus.close()


@pytest.mark.asyncio
async def test_event_store_failure_and_queue_overflow_are_bounded(tmp_path: Path):
    store = JobStore(":memory:")
    bus = InMemoryEventBus(queue_maxsize=1, overflow_policy="drop_newest")
    queue = bus.subscribe()
    await store.connect()
    orchestrator = PipelineOrchestrator(store, bus)
    await orchestrator.register_phase_handler(
        PipelinePhase.RECONNAISSANCE,
        ControlledBlockingHandler(tmp_path / "marker", duration=0.01),
    )
    with AsyncMethodFault(
        store,
        "store_event",
        lambda: OSError("synthetic event-store fault"),
        fail_always=True,
    ):
        job = await orchestrator.start_pipeline(
            PipelineConfig(
                pipeline_id="event-store-fault",
                name="event-store-fault",
                phases=[PipelinePhase.RECONNAISSANCE],
                source_path=str(tmp_path),
            )
        )
        await asyncio.sleep(0.2)
    persisted = await store.list_events(job.job_id)
    assert persisted == []
    assert queue.qsize() > 0
    await bus.publish(EventEnvelope(routing_key="overflow.one", queue="test", payload={"n": 1}))
    await bus.publish(EventEnvelope(routing_key="overflow.two", queue="test", payload={"n": 2}))
    assert bus._queues["test"].qsize() <= 1  # bounded transport queue under test
    await store.close()
    await bus.close()


def test_archive_member_bound_prevents_unbounded_fixture(tmp_path: Path):
    archive_path = _write_zip(
        tmp_path / "many.zip",
        {f"member-{index}.txt": b"bounded" for index in range(3)},
    )
    report = ArchiveSafetyService(max_members=2).assess_archive(archive_path)
    assert report.safe is False
    assert "too_many_members" in report.suspicious_patterns
    assert not (tmp_path / "many_extracted").exists()


@pytest.mark.asyncio
async def test_second_process_control_is_durable_and_safe_point_bound(tmp_path: Path):
    db_path = tmp_path / "second-process.sqlite3"
    marker = tmp_path / "running.marker"
    script = r'''
import asyncio
import sys
from pathlib import Path
from atlas.core.orchestrator import PipelineConfig, PipelinePhase
from atlas.core.runtime import AtlasRuntime

async def main():
    db_path, marker_path = sys.argv[1:3]
    print("owner-start", flush=True)
    runtime = AtlasRuntime(db_path=db_path)
    await runtime.connect()
    print("owner-connected", flush=True)
    class Blocking:
        async def execute(self, job, config, phase_record):
            print("owner-handler", flush=True)
            Path(marker_path).write_text(job.job_id, encoding="utf-8")
            await asyncio.sleep(2.0)
    await runtime.orchestrator.register_phase_handler(PipelinePhase.RECONNAISSANCE, Blocking())
    print("owner-handler-registered", flush=True)
    job = await runtime.orchestrator.start_pipeline(PipelineConfig(
        pipeline_id="second-process-job",
        name="second-process-job",
        phases=[PipelinePhase.RECONNAISSANCE],
        source_path=str(Path(marker_path).parent),
    ))
    print("owner-job-started", flush=True)
    while True:
        current = await runtime.orchestrator.get_job(job.job_id)
        status = getattr(current.status, "value", current.status)
        if status in {"completed", "error", "cancelled", "paused"}:
            break
        await asyncio.sleep(0.02)
    await runtime.close()

asyncio.run(main())
'''
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2]) + os.pathsep + env.get("PYTHONPATH", "")
    async def communicate_bounded(process: asyncio.subprocess.Process, timeout: float) -> tuple[str, str]:
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            stdout, stderr = await process.communicate()
        return (
            stdout.decode(errors="replace") if stdout else "",
            stderr.decode(errors="replace") if stderr else "",
        )

    owner = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        str(db_path),
        str(marker),
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    deadline = time.monotonic() + 10
    while not marker.exists() and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    if not marker.exists():
        owner_stdout, owner_stderr = await communicate_bounded(owner, 5)
        raise AssertionError(
            "owner process did not establish controlled running state; "
            f"returncode={owner.returncode}; stdout={owner_stdout!r}; "
            f"stderr={owner_stderr!r}"
        )
    job_id = marker.read_text(encoding="utf-8")
    controller = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "from atlas.cli import app; app()",
        "job",
        job_id,
        "pause",
        str(db_path),
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    await communicate_bounded(controller, 10)
    owner_stdout, owner_stderr = await communicate_bounded(owner, 15)
    assert controller.returncode == 0
    assert owner.returncode == 0, owner_stderr or owner_stdout

    store = JobStore(str(db_path))
    await store.connect()
    final = await store.get_job(job_id)
    events = await store.list_events(job_id)
    assert final is not None
    assert final.status == PipelineStatus.PAUSED.value
    assert any(event["routing_key"].endswith("pipeline.paused") for event in events)
    await store.close()
