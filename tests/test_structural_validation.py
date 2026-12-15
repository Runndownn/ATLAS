"""Pre-workspace structural binding and lifecycle-block evidence tests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
import zipfile

import pytest

from atlas.core.orchestrator import PipelineConfig, PipelinePhase
from atlas.core.runtime import AtlasRuntime
from atlas.models.states import AttemptState, PhaseState


class _CorruptStructuralMetadata:
    """Delegate a real structural phase, then simulate stale queued metadata."""

    def __init__(self, delegate, mutate: Callable[[object], None]) -> None:
        self._delegate = delegate
        self._mutate = mutate
        self.control_policy = delegate.control_policy
        self.checkpoint_policy = delegate.checkpoint_policy

    def _bind(self, job, phase_record, *, context=None) -> None:
        self._delegate._bind(job, phase_record, context=context)

    async def execute(self, job, config, phase_record) -> None:
        await self._delegate.execute(job, config, phase_record)
        self._mutate(job)


@pytest.mark.asyncio
async def test_missing_report_blocks_before_workspace_creation_and_retains_state(tmp_path: Path) -> None:
    archive = tmp_path / "input.zip"
    with zipfile.ZipFile(archive, "w") as writer:
        writer.writestr("member.txt", b"preflight-boundary")

    runtime = AtlasRuntime(db_path=":memory:")
    await runtime.connect()
    create_calls = 0
    original_create = runtime.workspace_manager.create_for_attempt

    async def counted_create(*args, **kwargs):
        nonlocal create_calls
        create_calls += 1
        return await original_create(*args, **kwargs)

    runtime.workspace_manager.create_for_attempt = counted_create
    original_structural = runtime.orchestrator._phase_handlers[PipelinePhase.STRUCTURAL_DISCOVERY]
    await runtime.orchestrator.register_phase_handler(
        PipelinePhase.STRUCTURAL_DISCOVERY,
        _CorruptStructuralMetadata(
            original_structural,
            lambda job: job.metadata["structural_discovery"]["reports"][0].pop("report_id", None),
        ),
    )
    try:
        job = await runtime.orchestrator.start_pipeline(
            PipelineConfig(
                pipeline_id="preflight-missing-report",
                name="preflight-missing-report",
                phases=list(PipelinePhase),
                source_path=str(tmp_path),
            )
        )
        deadline = asyncio.get_event_loop().time() + 10.0
        while True:
            await asyncio.sleep(0.05)
            current = await runtime.orchestrator.get_job(job.job_id)
            assert current is not None
            if current.status in {"completed", "error", "cancelled"}:
                break
            if asyncio.get_event_loop().time() > deadline:
                pytest.fail("pipeline timed out")

        assert current.status == "error"
        assert create_calls == 0
        extraction = current.metadata["extraction"]
        assert extraction["status"] == "blocked"
        assert extraction["workspace_created"] is False
        assert extraction["blocked_occurrence_ids"]
        record = await runtime.job_store.state_store.extractions.get(extraction["extraction_record_ids"][0])
        assert record is not None
        assert record.status == "blocked"
        assert record.workspace_id is None
        assert record.cleanup_status == "not_required"
        assert record.error_code == "materialization.report_mismatch"

        phase_runs = await runtime.job_store.list_phase_runs(current.job_id)
        extraction_run = next(item for item in phase_runs if item.phase == PipelinePhase.CONTROLLED_EXTRACTION.value)
        assert extraction_run.state == PhaseState.BLOCKED.value
        assert await runtime.job_store.state_store.phase_runs.legacy_status(extraction_run.phase_run_id) == "blocked"
        attempts = await runtime.job_store.list_attempts(extraction_run.phase_run_id)
        assert attempts[-1].state == AttemptState.FAILED.value
        events = await runtime.job_store.list_events(current.job_id)
        assert any(item["routing_key"] == "atlas.pipeline.phase.controlled_extraction.blocked" for item in events)
    finally:
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field_name", "replacement", "expected_code"),
    (
        ("config_digest", "0" * 64, "materialization.config_mismatch"),
        ("policy_digest", "0" * 64, "materialization.policy_mismatch"),
        ("job_id", "foreign-job", "materialization.report_mismatch"),
    ),
)
async def test_binding_key_mismatches_are_blocked_without_workspace(
    tmp_path: Path,
    field_name: str,
    replacement: str,
    expected_code: str,
) -> None:
    archive = tmp_path / "input.zip"
    with zipfile.ZipFile(archive, "w") as writer:
        writer.writestr("member.txt", b"exact-binding")

    runtime = AtlasRuntime(db_path=":memory:")
    await runtime.connect()
    create_calls = 0
    original_create = runtime.workspace_manager.create_for_attempt

    async def counted_create(*args, **kwargs):
        nonlocal create_calls
        create_calls += 1
        return await original_create(*args, **kwargs)

    runtime.workspace_manager.create_for_attempt = counted_create
    original_structural = runtime.orchestrator._phase_handlers[PipelinePhase.STRUCTURAL_DISCOVERY]

    def mutate(job) -> None:
        job.metadata["structural_discovery"]["reports"][0][field_name] = replacement

    await runtime.orchestrator.register_phase_handler(
        PipelinePhase.STRUCTURAL_DISCOVERY,
        _CorruptStructuralMetadata(original_structural, mutate),
    )
    try:
        job = await runtime.orchestrator.start_pipeline(
            PipelineConfig(
                pipeline_id=f"preflight-{field_name}",
                name=f"preflight-{field_name}",
                phases=list(PipelinePhase),
                source_path=str(tmp_path),
            )
        )
        deadline = asyncio.get_event_loop().time() + 10.0
        while True:
            await asyncio.sleep(0.05)
            current = await runtime.orchestrator.get_job(job.job_id)
            assert current is not None
            if current.status in {"completed", "error", "cancelled"}:
                break
            if asyncio.get_event_loop().time() > deadline:
                pytest.fail("pipeline timed out")

        assert current.status == "error"
        assert create_calls == 0
        extraction = current.metadata["extraction"]
        record = await runtime.job_store.state_store.extractions.get(extraction["extraction_record_ids"][0])
        assert record is not None
        assert record.status == "blocked"
        assert record.error_code == expected_code
        assert record.workspace_id is None
    finally:
        await runtime.close()
