"""Runtime characterization through ATLAS's current public entry points."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from atlas.core.event_bus import InMemoryEventBus
from atlas.core.job_store import JobStore
from atlas.core.orchestrator import (
    PipelineConfig,
    PipelineOrchestrator,
    PipelinePhase,
    PipelineStatus,
)
from atlas.core.runtime import AtlasRuntime

from .evidence_capture import authoritative_projection, capture_evidence


REPO_ROOT = Path(__file__).resolve().parents[2]
TERMINAL_STATUSES = {
    PipelineStatus.COMPLETED.value,
    PipelineStatus.ERROR.value,
    PipelineStatus.CANCELLED.value,
}


def _status_value(value: Any) -> str:
    return value.value if isinstance(value, PipelineStatus) else str(value)


def _stable_scenario_id(value: str) -> str:
    """Strip only the test iteration suffix used to isolate temp roots."""

    return re.sub(r"-\d+$", "", value)


def _drain_event_queue(queue) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    while not queue.empty():
        envelope = queue.get_nowait()
        events.append(
            {
                "routing_key": envelope.routing_key,
                "queue": envelope.queue,
                "payload": envelope.payload,
                "attempt": envelope.attempt,
                "published_at": envelope.published_at.isoformat(),
            }
        )
    return events


async def _wait_for_terminal(orchestrator: PipelineOrchestrator, job_id: str) -> Any:
    deadline = asyncio.get_running_loop().time() + 15
    while True:
        job = await orchestrator.get_job(job_id)
        if job is not None and _status_value(job.status) in TERMINAL_STATUSES:
            return job
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"job {job_id} did not reach a terminal state")
        await asyncio.sleep(0.01)


def _prepare_source(run_root: Path, source_kind: str) -> tuple[Path, Path | None]:
    source = run_root / "source"
    permission_path: Path | None = None
    if source_kind == "missing":
        return source, permission_path
    if source_kind == "not_directory":
        source.write_text("not a directory\n", encoding="utf-8")
        return source, permission_path
    source.mkdir()
    if source_kind == "empty":
        return source, permission_path
    if source_kind == "unreadable":
        (source / "restricted.txt").write_text("permission fixture\n", encoding="utf-8")
        permission_path = source
        try:
            source.chmod(0)
        except OSError:
            # The evidence bundle still records the platform capability; the
            # scenario remains useful on platforms without POSIX mode bits.
            pass
        return source, permission_path
    raise ValueError(f"unknown source kind: {source_kind}")


async def _run_api_case(
    tmp_path: Path,
    scenario_id: str,
    *,
    source_kind: str = "empty",
    phases: list[PipelinePhase] | None = None,
    metadata: dict[str, Any] | None = None,
    runtime_factory=AtlasRuntime,
) -> dict[str, Any]:
    run_root = tmp_path / scenario_id
    run_root.mkdir()
    source, permission_path = _prepare_source(run_root, source_kind)
    db_path = run_root / "jobs.sqlite3"
    runtime = runtime_factory(db_path=str(db_path))
    event_queue = runtime.event_bus.subscribe()
    job = None
    emitted_events: list[dict[str, Any]] = []
    stable_id = _stable_scenario_id(scenario_id)
    try:
        await runtime.connect()
        config = PipelineConfig(
            pipeline_id=f"{stable_id}-job",
            name=stable_id,
            phases=phases or list(PipelinePhase),
            source_path=str(source),
            metadata=metadata or {},
        )
        job = await runtime.orchestrator.start_pipeline(config)
        finished = await _wait_for_terminal(runtime.orchestrator, job.job_id)
        assert _status_value(finished.status) in TERMINAL_STATUSES
        emitted_events = _drain_event_queue(event_queue)
    finally:
        await runtime.close()
        if permission_path is not None:
            try:
                permission_path.chmod(0o755)
            except OSError:
                pass
    return capture_evidence(
        scenario_id=stable_id,
        db_path=db_path,
        source_roots=[source],
        temp_root=run_root,
        job_id=job.job_id if job is not None else None,
        invocation={
            "surface": "python_api",
            "source_kind": source_kind,
            "phases": [phase.value for phase in (phases or list(PipelinePhase))],
            "metadata": metadata or {},
        },
        emitted_events=emitted_events,
    )


async def _run_bare_orchestrator_case(
    tmp_path: Path,
    scenario_id: str,
    *,
    abort_on_error: bool,
    phases: list[PipelinePhase],
) -> dict[str, Any]:
    run_root = tmp_path / scenario_id
    run_root.mkdir()
    source = run_root / "source"
    source.mkdir()
    (source / "item.txt").write_text("bare orchestrator fixture\n", encoding="utf-8")
    db_path = run_root / "jobs.sqlite3"
    store = JobStore(str(db_path))
    bus = InMemoryEventBus()
    event_queue = bus.subscribe()
    orchestrator = PipelineOrchestrator(store, bus)
    job = None
    emitted_events: list[dict[str, Any]] = []
    stable_id = _stable_scenario_id(scenario_id)
    try:
        await store.connect()
        config = PipelineConfig(
            pipeline_id=f"{stable_id}-job",
            name=stable_id,
            phases=phases,
            source_path=str(source),
            metadata={"abort_on_error": abort_on_error, "continue_on_phase_error": not abort_on_error},
        )
        job = await orchestrator.start_pipeline(config)
        finished = await _wait_for_terminal(orchestrator, job.job_id)
        assert _status_value(finished.status) in TERMINAL_STATUSES
        emitted_events = _drain_event_queue(event_queue)
    finally:
        await store.close()
        await bus.close()
    return capture_evidence(
        scenario_id=stable_id,
        db_path=db_path,
        source_roots=[source],
        temp_root=run_root,
        job_id=job.job_id if job is not None else None,
        invocation={
            "surface": "python_api",
            "orchestrator": "bare-no-handlers",
            "abort_on_error": abort_on_error,
            "phases": [phase.value for phase in phases],
        },
        emitted_events=emitted_events,
    )


async def _run_event_persistence_failure_case(tmp_path: Path, iteration: int) -> dict[str, Any]:
    run_root = tmp_path / f"event-persistence-failure-{iteration}"
    run_root.mkdir()
    source = run_root / "source"
    source.mkdir()
    (source / "item.txt").write_text("event fault fixture\n", encoding="utf-8")
    db_path = run_root / "jobs.sqlite3"
    runtime = AtlasRuntime(db_path=str(db_path))
    event_queue = runtime.event_bus.subscribe()
    event_repository = None
    original_store_event = None
    job = None
    emitted_events: list[dict[str, Any]] = []
    try:
        await runtime.connect()
        event_repository = runtime.job_store.state_store.events
        original_store_event = event_repository.store

        async def fail_store_event(job_id: str, routing_key: str, payload: dict[str, Any], **kwargs: Any) -> str:
            if routing_key.startswith("atlas.pipeline"):
                raise OSError("synthetic event persistence fault")
            return await original_store_event(job_id, routing_key, payload, **kwargs)

        event_repository.store = fail_store_event  # type: ignore[method-assign]
        config = PipelineConfig(
            pipeline_id="event-persistence-failure-job",
            name="event-persistence-failure",
            phases=[PipelinePhase.RECONNAISSANCE],
            source_path=str(source),
        )
        job = await runtime.orchestrator.start_pipeline(config)
        finished = await _wait_for_terminal(runtime.orchestrator, job.job_id)
        assert _status_value(finished.status) == PipelineStatus.COMPLETED.value
        emitted_events = _drain_event_queue(event_queue)
    finally:
        if event_repository is not None and original_store_event is not None:
            event_repository.store = original_store_event  # type: ignore[method-assign]
        await runtime.close()
    return capture_evidence(
        scenario_id="GAP-009-event-persistence-failure",
        db_path=db_path,
        source_roots=[source],
        temp_root=run_root,
        job_id=job.job_id if job is not None else None,
        invocation={"surface": "python_api", "fault": "job_store.store_event raises OSError"},
        emitted_events=emitted_events,
    )


def _run_cli_case(
    tmp_path: Path,
    scenario_id: str,
    *,
    source_kind: str = "empty",
    phases: list[PipelinePhase] | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    run_root = tmp_path / scenario_id
    run_root.mkdir()
    source, permission_path = _prepare_source(run_root, source_kind)
    db_path = run_root / "jobs.sqlite3"
    pipeline_path = run_root / "pipeline.json"
    definition: dict[str, Any] = {
        "pipeline_id": f"{_stable_scenario_id(scenario_id)}-job",
        "name": _stable_scenario_id(scenario_id),
        "source_path": str(source),
        "phases": [phase.value for phase in (phases or list(PipelinePhase))],
        "metadata": metadata or {},
    }
    if metadata:
        definition.update(metadata)
    pipeline_path.write_text(json.dumps(definition, sort_keys=True), encoding="utf-8")
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    try:
        completed = subprocess.run(
            [sys.executable, "-c", "from atlas.cli import app; app()", "run", str(pipeline_path), str(db_path)],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    finally:
        if permission_path is not None:
            try:
                permission_path.chmod(0o755)
            except OSError:
                pass
    return capture_evidence(
        scenario_id=_stable_scenario_id(scenario_id),
        db_path=db_path,
        source_roots=[source],
        temp_root=run_root,
        returncode=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
        invocation={
            "surface": "cli",
            "source_kind": source_kind,
            "phases": [phase.value for phase in (phases or list(PipelinePhase))],
            "metadata": metadata or {},
        },
    )


def _assert_three_run_determinism(bundles: list[dict[str, Any]]) -> None:
    assert len(bundles) == 3
    assert len({bundle["evidence_sha256"] for bundle in bundles}) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("source_kind", ["missing", "not_directory", "unreadable", "empty"])
async def test_public_python_api_source_cases_are_repeatable(tmp_path: Path, source_kind: str):
    bundles = [
        await _run_api_case(
            tmp_path,
            f"source-{source_kind}-{index}",
            source_kind=source_kind,
            phases=[PipelinePhase.RECONNAISSANCE],
        )
        for index in range(3)
    ]
    _assert_three_run_determinism(bundles)
    for bundle in bundles:
        assert bundle["database"]["exists"] is True
        assert len(bundle["database"]["tables"]["atlas_jobs"]) == 1
        assert bundle["database"]["tables"]["atlas_jobs"][0]["status"] == PipelineStatus.COMPLETED.value


@pytest.mark.asyncio
async def test_reordered_phases_are_captured_as_current_behavior(tmp_path: Path):
    phases = [PipelinePhase.CONTROLLED_EXTRACTION, PipelinePhase.STRUCTURAL_DISCOVERY]
    bundles = [
        await _run_api_case(tmp_path, f"reordered-{index}", phases=phases)
        for index in range(3)
    ]
    _assert_three_run_determinism(bundles)
    assert [row["phase"] for row in bundles[0]["database"]["tables"]["atlas_phases"]] == [
        PipelinePhase.CONTROLLED_EXTRACTION.value,
        PipelinePhase.STRUCTURAL_DISCOVERY.value,
    ]


@pytest.mark.asyncio
async def test_contradictory_error_flags_are_retained_in_current_metadata(tmp_path: Path):
    metadata = {"continue_on_phase_error": True, "abort_on_error": True}
    bundles = [
        await _run_api_case(
            tmp_path,
            f"contradictory-flags-{index}",
            phases=[PipelinePhase.RECONNAISSANCE],
            metadata=metadata,
        )
        for index in range(3)
    ]
    _assert_three_run_determinism(bundles)
    stored = bundles[0]["database"]["tables"]["atlas_jobs"][0]["metadata"]
    assert stored["continue_on_phase_error"] is True
    assert stored["abort_on_error"] is True


@pytest.mark.asyncio
async def test_missing_handler_fails_closed_and_is_repeatable(tmp_path: Path):
    bundles = [
        await _run_bare_orchestrator_case(
            tmp_path,
            f"missing-handler-{index}",
            abort_on_error=True,
            phases=[PipelinePhase.RECONNAISSANCE],
        )
        for index in range(3)
    ]
    _assert_three_run_determinism(bundles)
    job = bundles[0]["database"]["tables"]["atlas_jobs"][0]
    assert job["status"] == PipelineStatus.ERROR.value
    assert "No handler registered" in job["last_error"]


@pytest.mark.asyncio
async def test_failed_phase_under_non_abort_policy_is_preserved(tmp_path: Path):
    bundles = [
        await _run_bare_orchestrator_case(
            tmp_path,
            f"non-abort-failure-{index}",
            abort_on_error=False,
            phases=[PipelinePhase.RECONNAISSANCE, PipelinePhase.FINGERPRINTING],
        )
        for index in range(3)
    ]
    _assert_three_run_determinism(bundles)
    assert bundles[0]["database"]["tables"]["atlas_jobs"][0]["status"] == PipelineStatus.COMPLETED.value
    assert [row["status"] for row in bundles[0]["database"]["tables"]["atlas_phases"]] == [
        PipelineStatus.ERROR.value,
        PipelineStatus.ERROR.value,
    ]


@pytest.mark.asyncio
async def test_event_persistence_failure_retains_partial_evidence(tmp_path: Path):
    bundles = [await _run_event_persistence_failure_case(tmp_path, index) for index in range(3)]
    _assert_three_run_determinism(bundles)
    assert bundles[0]["database"]["tables"]["atlas_jobs"][0]["status"] == PipelineStatus.COMPLETED.value
    assert bundles[0]["emitted_events"]
    assert [event["routing_key"] for event in bundles[0]["database"]["tables"]["atlas_events"]] == [
        "atlas.intake.accepted"
    ]


def test_cli_empty_source_is_repeatable_and_returns_success(tmp_path: Path):
    bundles = [
        _run_cli_case(
            tmp_path,
            f"cli-empty-{index}",
            source_kind="empty",
            phases=[PipelinePhase.RECONNAISSANCE],
        )
        for index in range(3)
    ]
    _assert_three_run_determinism(bundles)
    assert [bundle["returncode"] for bundle in bundles] == [0, 0, 0]
    assert bundles[0]["database"]["tables"]["atlas_jobs"][0]["status"] == PipelineStatus.COMPLETED.value


@pytest.mark.asyncio
async def test_cli_and_python_paths_have_equivalent_authoritative_outcomes(tmp_path: Path):
    phases = [PipelinePhase.RECONNAISSANCE]
    api_bundle = await _run_api_case(tmp_path, "equivalence-api", source_kind="empty", phases=phases)
    cli_bundle = _run_cli_case(tmp_path, "equivalence-cli", source_kind="empty", phases=phases)
    assert cli_bundle["returncode"] == 0
    assert authoritative_projection(api_bundle) == authoritative_projection(cli_bundle)
