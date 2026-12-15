"""Source-to-derived lineage queries and graph corruption gates."""

from __future__ import annotations

import asyncio
import zipfile
from pathlib import Path

import pytest

from atlas.artifacts import (
    LineageEdge,
    LineageGraph,
    LineageIntegrityError,
    LineageNode,
    LineageService,
)
from atlas.core.orchestrator import PipelineConfig, PipelinePhase
from atlas.core.runtime import AtlasRuntime


async def _run_complete_pipeline(runtime: AtlasRuntime, source: Path, pipeline_id: str):
    job = await runtime.orchestrator.start_pipeline(
        PipelineConfig(
            pipeline_id=pipeline_id,
            name="lineage-contract",
            phases=list(PipelinePhase),
            source_path=str(source),
        )
    )
    deadline = asyncio.get_running_loop().time() + 10.0
    while job.status not in {"completed", "error", "cancelled"}:
        await asyncio.sleep(0.05)
        refreshed = await runtime.orchestrator.get_job(job.job_id)
        assert refreshed is not None
        job = refreshed
        if asyncio.get_running_loop().time() > deadline:
            pytest.fail("pipeline timed out")
    return job


@pytest.mark.asyncio
async def test_complete_output_lineage_traverses_to_source_root_and_exact_bytes(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    with zipfile.ZipFile(source / "bundle.zip", "w") as archive:
        archive.writestr("payload.txt", b"lineage payload")

    runtime = AtlasRuntime(db_path=":memory:")
    await runtime.connect()
    try:
        job = await _run_complete_pipeline(runtime, source, "lineage-contract")
        assert job.status == "completed"

        extraction_id = job.metadata["extraction"]["extraction_record_ids"][0]
        service = LineageService(runtime.job_store.state_store)
        graph = await service.verify_graph(extraction_id=extraction_id)
        assert graph.complete is True
        assert len(graph.paths) == 1
        path = graph.paths[0]
        assert path.extraction_id == extraction_id
        assert path.source_root_id == job.metadata["intake_generation"]["source_root_id"]
        assert path.parent_content_id.startswith("sha256:")
        assert path.child_content_id.startswith("sha256:")
        assert {node.kind for node in graph.nodes} >= {
            "source_root",
            "intake_generation",
            "occurrence",
            "content_identity",
            "structural_report",
            "extraction",
            "derivation",
        }
        assert all(edge.source and edge.target for edge in graph.edges)
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_lineage_verification_rejects_orphaned_occurrence_read_evidence(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    with zipfile.ZipFile(source / "bundle.zip", "w") as archive:
        archive.writestr("payload.txt", b"orphan evidence")

    runtime = AtlasRuntime(db_path=":memory:")
    await runtime.connect()
    try:
        job = await _run_complete_pipeline(runtime, source, "lineage-orphan")
        extraction_id = job.metadata["extraction"]["extraction_record_ids"][0]
        record = await runtime.job_store.state_store.extractions.get(extraction_id)
        assert record is not None and record.parent_content_id is not None
        connection = runtime.job_store.state_store._read_connection()
        connection.execute("DROP TRIGGER atlas_occurrence_content_links_immutable_delete")
        connection.execute(
            "DELETE FROM atlas_occurrence_content_links WHERE occurrence_id = ? AND content_id = ?",
            (record.occurrence_id, record.parent_content_id),
        )
        with pytest.raises(LineageIntegrityError, match="orphaned"):
            await LineageService(runtime.job_store.state_store).verify_graph(extraction_id=extraction_id)
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_lineage_verification_rejects_cross_job_derivation_binding(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    with zipfile.ZipFile(source / "bundle.zip", "w") as archive:
        archive.writestr("payload.txt", b"cross job evidence")

    runtime = AtlasRuntime(db_path=":memory:")
    await runtime.connect()
    try:
        first = await _run_complete_pipeline(runtime, source, "lineage-cross-job-1")
        second = await _run_complete_pipeline(runtime, source, "lineage-cross-job-2")
        first_extraction_id = first.metadata["extraction"]["extraction_record_ids"][0]
        second_extraction_id = second.metadata["extraction"]["extraction_record_ids"][0]
        store = runtime.job_store.state_store
        first_record = await store.extractions.get(first_extraction_id)
        second_record = await store.extractions.get(second_extraction_id)
        assert first_record is not None and second_record is not None
        first_outputs = await store.extractions.list_outputs(first_extraction_id)
        assert first_outputs.outputs and first_outputs.outputs[0].derivation_id
        second_attempt = await store.attempts.get(second_record.attempt_id)
        second_workspace = await store.workspaces.get_for_attempt(second_record.attempt_id)
        assert second_attempt is not None and second_workspace is not None
        connection = store._read_connection()
        connection.execute("DROP TRIGGER atlas_derivation_records_immutable_update")
        connection.execute(
            """
            UPDATE atlas_derivation_records
            SET attempt_id = ?, phase_run_id = ?, job_id = ?, workspace_id = ?,
                output_relative_path = ?
            WHERE derivation_id = ?
            """,
            (
                second_attempt.attempt_id,
                second_attempt.phase_run_id,
                second_attempt.job_id,
                second_workspace.workspace_id,
                "archives/999999/cross-job.bin",
                first_outputs.outputs[0].derivation_id,
            ),
        )
        with pytest.raises(LineageIntegrityError, match="cross-job"):
            await LineageService(store).verify_graph(extraction_id=first_extraction_id)
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_lineage_extraction_queries_are_bounded_and_paginated(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    with zipfile.ZipFile(source / "bundle.zip", "w") as archive:
        for index in range(3):
            archive.writestr(f"payload-{index}.txt", f"payload-{index}".encode())

    runtime = AtlasRuntime(db_path=":memory:")
    await runtime.connect()
    try:
        job = await _run_complete_pipeline(runtime, source, "lineage-pagination")
        extraction_id = job.metadata["extraction"]["extraction_record_ids"][0]
        service = LineageService(runtime.job_store.state_store)
        first_page = await service.lineage_for_extraction(extraction_id, limit=1)
        second_page = await service.lineage_for_extraction(
            extraction_id,
            limit=1,
            offset=first_page.next_offset or 0,
        )
        assert first_page.complete is False
        assert first_page.next_offset == 1
        assert len(first_page.paths) == 1
        assert second_page.complete is False
        assert second_page.next_offset == 2
        assert len(second_page.paths) == 1
    finally:
        await runtime.close()


def test_lineage_graph_rejects_cycles_before_publication() -> None:
    first = LineageNode(kind="content_identity", node_id="sha256:a")
    second = LineageNode(kind="derivation", node_id="derivation-a")
    with pytest.raises(LineageIntegrityError, match="cycle"):
        LineageGraph(
            paths=(),
            nodes=(first, second),
            edges=(
                LineageEdge(source=first.key, target=second.key, relation="forward"),
                LineageEdge(source=second.key, target=first.key, relation="backward"),
            ),
        )
