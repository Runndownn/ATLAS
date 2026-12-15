"""Bounded bidirectional lineage queries and graph-integrity checks."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

from atlas.artifacts.models import (
    ContentIntegrityStatus,
    ExtractionStatus,
    StructuralAcceptance,
)


LINEAGE_SCHEMA_VERSION = "1.0"
MAX_LINEAGE_NODES = 10_000


class LineageIntegrityError(ValueError):
    """A retained lineage graph is orphaned, cross-bound, or cyclic."""


class LineageNodeKind(str, Enum):
    SOURCE_ROOT = "source_root"
    INTAKE_GENERATION = "intake_generation"
    OCCURRENCE = "occurrence"
    CONTENT_IDENTITY = "content_identity"
    STRUCTURAL_REPORT = "structural_report"
    PHASE_RUN = "phase_run"
    ATTEMPT = "attempt"
    JOB = "job"
    EXTRACTION = "extraction"
    OUTPUT = "output"
    DERIVATION = "derivation"


@dataclass(frozen=True)
class LineageNode:
    """One redaction-safe node in the canonical source-to-derived graph."""

    kind: LineageNodeKind | str
    node_id: str
    content_id: str | None = None
    digest: str | None = None
    size_bytes: int | None = None

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.node_id}"


@dataclass(frozen=True)
class LineageEdge:
    """A directed relationship between two typed lineage nodes."""

    source: str
    target: str
    relation: str


@dataclass(frozen=True)
class LineagePath:
    """One verified output path back to its registered source and exact bytes."""

    source_root_id: str
    generation_id: str
    occurrence_id: str
    parent_content_id: str
    report_id: str
    phase_run_id: str
    attempt_id: str
    job_id: str
    extraction_id: str
    output_id: str
    derivation_id: str
    child_content_id: str
    nodes: tuple[LineageNode, ...]
    edges: tuple[LineageEdge, ...]


@dataclass(frozen=True)
class LineageGraph:
    """Bounded verified graph returned to callers and publication gates."""

    paths: tuple[LineagePath, ...]
    nodes: tuple[LineageNode, ...]
    edges: tuple[LineageEdge, ...]
    complete: bool = True
    next_offset: int | None = None
    schema_version: str = LINEAGE_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != LINEAGE_SCHEMA_VERSION:
            raise LineageIntegrityError(f"unsupported lineage schema {self.schema_version!r}")
        if len(self.nodes) > MAX_LINEAGE_NODES:
            raise LineageIntegrityError("lineage graph exceeds the bounded node limit")
        node_keys = {node.key for node in self.nodes}
        if any(edge.source not in node_keys or edge.target not in node_keys for edge in self.edges):
            raise LineageIntegrityError("lineage edge references an absent node")
        if self.next_offset is not None and (
            isinstance(self.next_offset, bool) or not isinstance(self.next_offset, int) or self.next_offset < 0
        ):
            raise LineageIntegrityError("lineage next_offset must be a non-negative integer")
        if self.complete and self.next_offset is not None:
            raise LineageIntegrityError("complete lineage graphs cannot have a next page")
        _ensure_acyclic(self.edges)


def _ensure_acyclic(edges: tuple[LineageEdge, ...] | list[LineageEdge]) -> None:
    adjacency: dict[str, list[str]] = {}
    for edge in edges:
        adjacency.setdefault(edge.source, []).append(edge.target)
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(node: str) -> None:
        if node in visiting:
            raise LineageIntegrityError("lineage graph contains a cycle")
        if node in visited:
            return
        visiting.add(node)
        for child in adjacency.get(node, ()):
            visit(child)
        visiting.remove(node)
        visited.add(node)

    for node in adjacency:
        visit(node)


def _node(kind: LineageNodeKind, node_id: str, *, content_id: str | None = None, digest: str | None = None, size_bytes: int | None = None) -> LineageNode:
    return LineageNode(kind=kind.value, node_id=node_id, content_id=content_id, digest=digest, size_bytes=size_bytes)


def _edge(source: LineageNode, target: LineageNode, relation: str) -> LineageEdge:
    return LineageEdge(source=source.key, target=target.key, relation=relation)


class LineageService:
    """Read-only source-to-derived lineage service over the canonical store."""

    def __init__(self, state_store: Any) -> None:
        self._store = state_store

    async def _path_for_output(self, output_id: str, *, verify_record: bool = True) -> LineagePath:
        output = await self._store.extractions.get_output(output_id)
        if output is None:
            raise LineageIntegrityError("lineage output is absent")
        if output.status != "verified":
            raise LineageIntegrityError("publication lineage requires a verified output")
        record = await self._store.extractions.get(output.extraction_id)
        if record is None or record.status != ExtractionStatus.COMPLETE.value:
            raise LineageIntegrityError("publication lineage requires a complete extraction record")
        if verify_record:
            try:
                await self._store.extractions.verify(record.extraction_id)
            except Exception as exc:
                raise LineageIntegrityError("extraction manifest is not internally verifiable") from exc
        derivation = await self._store.derivations.get(output.derivation_id or "")
        if derivation is None or derivation.disposition != "verified":
            raise LineageIntegrityError("verified output has no verified derivation")
        report = await self._store.structures.get(record.structural_report_id or "", include_members=True)
        occurrence = await self._store.intake.get_occurrence(record.occurrence_id or "")
        attempt = await self._store.attempts.get(record.attempt_id)
        phase_run = await self._store.phase_runs.get(record.phase_run_id)
        if report is None or occurrence is None or attempt is None or phase_run is None:
            raise LineageIntegrityError("lineage contains an orphaned report, occurrence, attempt, or phase run")
        generation = await self._store.intake.get_generation(occurrence.generation_id)
        source_root = await self._store.intake.get_source_root(occurrence.source_root_id)
        parent = await self._store.content.get_identity(record.parent_content_id or "")
        child = await self._store.content.get_identity(output.child_content_id or "")
        if generation is None or source_root is None or parent is None or child is None:
            raise LineageIntegrityError("lineage contains an orphaned source or content identity")

        if (
            report.parent_content_id != record.parent_content_id
            or derivation.parent_content_id != record.parent_content_id
            or derivation.structural_report_id != record.structural_report_id
            or derivation.occurrence_id != record.occurrence_id
            or derivation.attempt_id != record.attempt_id
            or derivation.phase_run_id != record.phase_run_id
            or derivation.job_id != record.job_id
            or derivation.workspace_id != record.workspace_id
            or output.derivation_id != derivation.derivation_id
            or output.child_content_id != derivation.child_content_id
            or attempt.phase_run_id != record.phase_run_id
            or attempt.job_id != record.job_id
            or phase_run.job_id != record.job_id
            or occurrence.generation_id != generation.generation_id
            or occurrence.source_root_id != generation.source_root_id
            or generation.source_root_id != source_root.source_root_id
            or parent.integrity_status != ContentIntegrityStatus.VERIFIED.value
            or child.integrity_status != ContentIntegrityStatus.VERIFIED.value
            or child.size_bytes != output.size_bytes
            or child.digest != output.sha256
            or occurrence.size_bytes != parent.size_bytes
            or generation.state != "accepted"
            or occurrence.decision != "included"
            or report.acceptance_decision != StructuralAcceptance.ACCEPTED.value
            or not report.safe
            or not report.complete
            or report.unknown
            or report.partial
            or await self._store.structures.has_superseding(report.report_id)
            or await self._store.intake.has_superseding_generation(generation.source_root_id, generation.generation_id)
        ):
            raise LineageIntegrityError("lineage contains a cross-bound or stale relationship")
        if not any(
            link.content_id == record.parent_content_id and link.capture_status == "verified"
            for link in await self._store.content.list_occurrence_links(occurrence.occurrence_id)
        ):
            raise LineageIntegrityError("lineage parent content has no verified occurrence-read evidence")
        if not any(member.decision_id == output.member_decision_id for member in report.decisions):
            raise LineageIntegrityError("output member is absent from its structural report")

        source_node = _node(LineageNodeKind.SOURCE_ROOT, source_root.source_root_id)
        generation_node = _node(LineageNodeKind.INTAKE_GENERATION, generation.generation_id)
        occurrence_node = _node(LineageNodeKind.OCCURRENCE, occurrence.occurrence_id)
        parent_node = _node(
            LineageNodeKind.CONTENT_IDENTITY,
            parent.content_id,
            content_id=parent.content_id,
            digest=parent.digest,
            size_bytes=parent.size_bytes,
        )
        report_node = _node(LineageNodeKind.STRUCTURAL_REPORT, report.report_id)
        phase_node = _node(LineageNodeKind.PHASE_RUN, phase_run.phase_run_id)
        attempt_node = _node(LineageNodeKind.ATTEMPT, attempt.attempt_id)
        job_node = _node(LineageNodeKind.JOB, record.job_id)
        extraction_node = _node(LineageNodeKind.EXTRACTION, record.extraction_id)
        output_node = _node(LineageNodeKind.OUTPUT, output.output_id)
        derivation_node = _node(LineageNodeKind.DERIVATION, derivation.derivation_id)
        child_node = _node(
            LineageNodeKind.CONTENT_IDENTITY,
            child.content_id,
            content_id=child.content_id,
            digest=child.digest,
            size_bytes=child.size_bytes,
        )
        nodes = (
            source_node,
            generation_node,
            occurrence_node,
            parent_node,
            report_node,
            phase_node,
            attempt_node,
            job_node,
            extraction_node,
            output_node,
            derivation_node,
            child_node,
        )
        edges = (
            _edge(source_node, generation_node, "owns_generation"),
            _edge(generation_node, occurrence_node, "observed_occurrence"),
            _edge(occurrence_node, parent_node, "verified_content_read"),
            _edge(parent_node, report_node, "inspected_by"),
            _edge(report_node, extraction_node, "authorizes_extraction"),
            _edge(phase_node, attempt_node, "owns_attempt"),
            _edge(attempt_node, extraction_node, "executes_extraction"),
            _edge(job_node, phase_node, "owns_phase_run"),
            _edge(extraction_node, output_node, "publishes_output"),
            _edge(output_node, derivation_node, "retains_derivation"),
            _edge(derivation_node, child_node, "materializes_child"),
        )
        _ensure_acyclic(edges)
        return LineagePath(
            source_root_id=source_root.source_root_id,
            generation_id=generation.generation_id,
            occurrence_id=occurrence.occurrence_id,
            parent_content_id=parent.content_id,
            report_id=report.report_id,
            phase_run_id=phase_run.phase_run_id,
            attempt_id=attempt.attempt_id,
            job_id=record.job_id,
            extraction_id=record.extraction_id,
            output_id=output.output_id,
            derivation_id=derivation.derivation_id,
            child_content_id=child.content_id,
            nodes=nodes,
            edges=edges,
        )

    @staticmethod
    def _merge(paths: tuple[LineagePath, ...]) -> LineageGraph:
        nodes: dict[str, LineageNode] = {}
        edges: dict[tuple[str, str, str], LineageEdge] = {}
        for path in paths:
            for node in path.nodes:
                nodes[node.key] = node
            for edge in path.edges:
                edges[(edge.source, edge.target, edge.relation)] = edge
        return LineageGraph(paths=paths, nodes=tuple(nodes.values()), edges=tuple(edges.values()))

    async def lineage_for_output(self, output_id: str) -> LineageGraph:
        return self._merge((await self._path_for_output(output_id),))

    async def lineage_for_extraction(self, extraction_id: str, *, limit: int = 1000, offset: int = 0) -> LineageGraph:
        page_limit = min(limit, 1000)
        page = await self._store.extractions.list_outputs(extraction_id, limit=page_limit, offset=offset)
        paths: list[LineagePath] = []
        for output in page.outputs:
            paths.append(await self._path_for_output(output.output_id))
        graph = self._merge(tuple(paths))
        return LineageGraph(
            paths=graph.paths,
            nodes=graph.nodes,
            edges=graph.edges,
            complete=page.next_offset is None,
            next_offset=page.next_offset,
        )

    async def _verify_global_graph(self, *, max_nodes: int) -> None:
        connection = self._store._read_connection()
        reports = connection.execute(
            "SELECT report_id, supersedes_report_id FROM atlas_structural_reports LIMIT ?",
            (max_nodes + 1,),
        ).fetchall()
        if len(reports) > max_nodes:
            raise LineageIntegrityError("lineage verification requires a bounded report page")
        predecessor = {row[0]: row[1] for row in reports}
        for report_id in predecessor:
            seen: set[str] = set()
            cursor: str | None = report_id
            while cursor is not None:
                if cursor in seen:
                    raise LineageIntegrityError("lineage graph contains a structural supersession cycle")
                seen.add(cursor)
                cursor = predecessor.get(cursor)
                if cursor is not None and cursor not in predecessor:
                    raise LineageIntegrityError("lineage graph contains an orphaned structural predecessor")

        derivations = connection.execute(
            "SELECT parent_content_id, child_content_id FROM atlas_derivation_records WHERE disposition = 'verified' LIMIT ?",
            (max_nodes + 1,),
        ).fetchall()
        if len(derivations) > max_nodes:
            raise LineageIntegrityError("lineage verification requires a bounded derivation page")
        adjacency: dict[str, list[str]] = {}
        for row in derivations:
            if row[1] is None:
                raise LineageIntegrityError("lineage graph contains a verified derivation without a child")
            adjacency.setdefault(row[0], []).append(row[1])
        _ensure_acyclic(
            tuple(LineageEdge(source=source, target=target, relation="content_derivation") for source, targets in adjacency.items() for target in targets)
        )

        orphan = connection.execute(
            """
            SELECT e.extraction_id
            FROM atlas_extraction_records AS e
            LEFT JOIN atlas_attempts AS a
              ON a.attempt_id = e.attempt_id AND a.phase_run_id = e.phase_run_id AND a.job_id = e.job_id
            LEFT JOIN atlas_phase_runs AS p
              ON p.phase_run_id = e.phase_run_id AND p.job_id = e.job_id
            LEFT JOIN atlas_structural_reports AS r ON r.report_id = e.structural_report_id
            LEFT JOIN atlas_content_identities AS c ON c.content_id = e.parent_content_id
            LEFT JOIN atlas_artifact_occurrences AS o ON o.occurrence_id = e.occurrence_id
            LEFT JOIN atlas_intake_generations AS g ON g.generation_id = o.generation_id
            LEFT JOIN atlas_source_roots AS s ON s.source_root_id = o.source_root_id
            LEFT JOIN atlas_workspaces AS w ON w.workspace_id = e.workspace_id AND w.attempt_id = e.attempt_id
            WHERE e.status = 'complete' AND (
                a.attempt_id IS NULL OR p.phase_run_id IS NULL OR r.report_id IS NULL
                OR c.integrity_status != 'verified' OR o.occurrence_id IS NULL
                OR g.state != 'accepted' OR s.source_root_id IS NULL OR w.workspace_id IS NULL
                OR r.parent_content_id != e.parent_content_id
                OR o.generation_id != g.generation_id OR o.source_root_id != g.source_root_id
                OR NOT EXISTS (
                    SELECT 1 FROM atlas_occurrence_content_links AS l
                    WHERE l.occurrence_id = e.occurrence_id
                      AND l.content_id = e.parent_content_id
                      AND l.capture_status = 'verified'
                )
            )
            LIMIT 1
            """,
        ).fetchone()
        if orphan is not None:
            raise LineageIntegrityError("lineage graph contains an orphaned complete extraction")

        cross_bound = connection.execute(
            """
            SELECT o.output_id
            FROM atlas_extraction_outputs AS o
            JOIN atlas_extraction_records AS e ON e.extraction_id = o.extraction_id
            LEFT JOIN atlas_derivation_records AS d ON d.derivation_id = o.derivation_id
            LEFT JOIN atlas_content_identities AS c ON c.content_id = o.child_content_id
            WHERE o.status = 'verified' AND (
                d.derivation_id IS NULL OR d.parent_content_id != e.parent_content_id
                OR d.structural_report_id != e.structural_report_id
                OR d.occurrence_id != e.occurrence_id OR d.attempt_id != e.attempt_id
                OR d.phase_run_id != e.phase_run_id OR d.job_id != e.job_id
                OR d.workspace_id != e.workspace_id OR d.child_content_id != o.child_content_id
                OR c.integrity_status != 'verified' OR c.size_bytes != o.size_bytes
                OR c.digest != o.sha256
            )
            LIMIT 1
            """,
        ).fetchone()
        if cross_bound is not None:
            raise LineageIntegrityError("lineage graph contains a cross-job or orphaned output edge")

    async def verify_graph(self, *, extraction_id: str | None = None, max_nodes: int = MAX_LINEAGE_NODES) -> LineageGraph:
        if isinstance(max_nodes, bool) or not isinstance(max_nodes, int) or not 0 < max_nodes <= MAX_LINEAGE_NODES:
            raise ValueError("max_nodes must be between 1 and 10000")
        try:
            await self._store.derivations.verify_lineage()
        except Exception as exc:
            raise LineageIntegrityError("derivation lineage is orphaned or unverifiable") from exc
        await self._verify_global_graph(max_nodes=max_nodes)
        if extraction_id is not None:
            return await self.lineage_for_extraction(extraction_id, limit=max_nodes)
        rows = self._store._read_connection().execute(
            "SELECT extraction_id FROM atlas_extraction_records WHERE status = 'complete' ORDER BY created_at, extraction_id LIMIT ?",
            (max_nodes + 1,),
        ).fetchall()
        if len(rows) > max_nodes:
            raise LineageIntegrityError("lineage verification requires a bounded extraction page")
        paths: list[LineagePath] = []
        for row in rows:
            graph = await self.lineage_for_extraction(row[0], limit=max_nodes)
            paths.extend(graph.paths)
        return self._merge(tuple(paths))

    async def verify(self, *, extraction_id: str | None = None, max_nodes: int = MAX_LINEAGE_NODES) -> LineageGraph:
        """Compatibility alias for the publication-gate verification call."""

        return await self.verify_graph(extraction_id=extraction_id, max_nodes=max_nodes)


async def verify_lineage_graph(store: Any, *, extraction_id: str | None = None, max_nodes: int = MAX_LINEAGE_NODES) -> LineageGraph:
    """Verify one store through the canonical read-only lineage service."""

    return await LineageService(store).verify_graph(extraction_id=extraction_id, max_nodes=max_nodes)


__all__ = [
    "LINEAGE_SCHEMA_VERSION",
    "LineageEdge",
    "LineageGraph",
    "LineageIntegrityError",
    "LineageNode",
    "LineageNodeKind",
    "LineagePath",
    "LineageService",
    "verify_lineage_graph",
]
