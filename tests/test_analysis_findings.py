"""Durable normalized analysis-finding and relationship contracts."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from atlas.core.job_store import JobRecord
from atlas.models.attempts import AttemptRecord, PhaseRunRecord
from atlas.models.findings import (
    AnalysisFinding,
    FindingIntegrityError,
    FindingRelationship,
)
from atlas.phases.analysis import AnalysisPhase
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.plugins.contracts import AnalysisFinding as PluginFinding
from atlas.plugins.contracts import FindingRelationship as PluginFindingRelationship


CONTENT_ID = "sha256:" + "a" * 64
CONFIG_DIGEST = "b" * 64
POLICY_DIGEST = "c" * 64
REGISTRY_DIGEST = "d" * 64
NOW = datetime(2026, 11, 10, tzinfo=UTC)


def _plugin_finding(*, legacy: bool = False) -> PluginFinding:
    return PluginFinding(
        plugin_id="legacy.test" if legacy else "test.analyzer",
        plugin_version="0.1.0" if legacy else "1.0.0",
        output_schema_version="1.0",
        category="classification.document",
        observation="observed token=hidden",
        source_ref="source-observation",
        relationships=(
            PluginFindingRelationship("supports", "finding-target"),
        ),
        observed_at=NOW,
        structured_data={"value": 7},
    )


def _durable_finding(*, legacy: bool = False, supersedes: str | None = None) -> AnalysisFinding:
    finding = AnalysisFinding.from_plugin_finding(
        _plugin_finding(legacy=legacy),
        job_id="job-findings",
        phase_run_id="phase-findings",
        attempt_id="attempt-findings",
        input_content_ref=CONTENT_ID,
        config_digest=CONFIG_DIGEST,
        policy_digest=POLICY_DIGEST,
        registry_digest=REGISTRY_DIGEST,
        source_occurrence_id="occurrence-findings",
    )
    return replace(finding, supersedes_finding_id=supersedes, finding_id=None) if supersedes is not None else finding


async def _seed_store() -> SQLiteStateStore:
    store = SQLiteStateStore(":memory:")
    await store.connect()
    job = JobRecord(
        job_id="job-findings",
        root_id="root-findings",
        source_path="/tmp/findings",
    )
    phase_run = PhaseRunRecord(
        phase_run_id="phase-findings",
        job_id=job.job_id,
        phase="deep_understanding",
        ordinal=0,
        input_digest="e" * 64,
        config_digest=CONFIG_DIGEST,
        policy_digest=POLICY_DIGEST,
    )
    attempt = AttemptRecord(
        attempt_id="attempt-findings",
        phase_run_id=phase_run.phase_run_id,
        job_id=job.job_id,
        ordinal=1,
        backend_id="orchestrator",
        fencing_token="fence-findings",
        input_digest=phase_run.input_digest,
        config_digest=CONFIG_DIGEST,
        policy_digest=POLICY_DIGEST,
    )
    async with store.transaction() as transaction:
        await store.jobs.create(job, transaction=transaction)
        await store.phase_runs.create(phase_run, transaction=transaction)
        await store.attempts.create(attempt, transaction=transaction)
        connection = transaction._connection  # bounded fixture setup only
        connection.execute(
            """
            INSERT INTO atlas_source_roots (
                source_root_id, provider_type, normalized_locator,
                allowed_root_policy, policy_digest, registered_at, schema_version
            ) VALUES (?, 'local_filesystem', ?, ?, ?, ?, '1.0')
            """,
            ("root-findings", "/tmp/findings", '{"case_sensitive":true}', "f" * 64, NOW.isoformat()),
        )
        connection.execute(
            """
            INSERT INTO atlas_intake_generations (
                generation_id, source_root_id, state, traversal_policy_digest,
                manifest_digest, created_at, completed_at, observed_entry_count,
                included_entry_count, schema_version
            ) VALUES (?, ?, 'building', ?, NULL, ?, NULL, 1, 1, '1.0')
            """,
            (
                "generation-findings",
                "root-findings",
                "1" * 64,
                NOW.isoformat(),
            ),
        )
        connection.execute(
            """
            INSERT INTO atlas_artifact_occurrences (
                occurrence_id, generation_id, source_root_id, relative_path,
                path_key, entry_type, observation_sequence, decision, size_bytes,
                observed_at, link_status, schema_version
            ) VALUES (?, ?, ?, 'input.txt', 'input.txt', 'file', 1, 'included', 7, ?, 'none', '1.0')
            """,
            ("occurrence-findings", "generation-findings", "root-findings", NOW.isoformat()),
        )
        connection.execute(
            """
            UPDATE atlas_intake_generations
            SET state = 'accepted', manifest_digest = ?, completed_at = ?
            WHERE generation_id = ?
            """,
            ("2" * 64, NOW.isoformat(), "generation-findings"),
        )
        connection.execute(
            """
            INSERT INTO atlas_content_identities (
                content_id, algorithm, digest, size_bytes, first_verified_at,
                last_verified_at, verification_count, integrity_status,
                blob_retained, replayable, schema_version
            ) VALUES (?, 'sha256', ?, 7, ?, ?, 1, 'verified', 0, 0, '1.0')
            """,
            (CONTENT_ID, "a" * 64, NOW.isoformat(), NOW.isoformat()),
        )
        connection.execute(
            """
            INSERT INTO atlas_occurrence_content_links (
                link_id, occurrence_id, content_id, attempt_id, read_started_at,
                read_completed_at, start_size_bytes, end_size_bytes,
                mutation_result, capture_status, algorithm_version, config_digest,
                created_at, schema_version
            ) VALUES (?, ?, ?, ?, ?, ?, 7, 7, 'unchanged', 'verified', 'hash-v1', ?, ?, '1.0')
            """,
            (
                "link-findings",
                "occurrence-findings",
                CONTENT_ID,
                "attempt-findings",
                NOW.isoformat(),
                NOW.isoformat(),
                CONFIG_DIGEST,
                NOW.isoformat(),
            ),
        )
    return store


def test_finding_contract_is_typed_tamper_evident_and_versioned() -> None:
    finding = _durable_finding()
    assert finding.authority == "none"
    assert finding.input_content_ref == CONTENT_ID
    assert finding.relationships[0].relation == "supports"
    assert AnalysisFinding.from_dict(finding.to_dict()) == finding

    tampered = finding.to_dict()
    tampered["authority"] = "approved"
    with pytest.raises(ValueError, match="record_digest"):
        AnalysisFinding.from_dict(tampered)

    with pytest.raises(FindingIntegrityError, match="versioned initial vocabulary"):
        FindingRelationship("unknown_relation", "finding-target")
    assert FindingRelationship("ext.vendor.v1.related", "finding-target").relation == "ext.vendor.v1.related"


@pytest.mark.asyncio
async def test_repository_enforces_binding_idempotency_and_deterministic_supersession() -> None:
    store = await _seed_store()
    try:
        first = _durable_finding()
        async with store.transaction() as transaction:
            assert await store.findings.append(first, transaction=transaction) == first
        async with store.transaction() as transaction:
            assert await store.findings.append(first, transaction=transaction) == first

        page = await store.findings.list_by_attempt("attempt-findings")
        assert page.total == 1
        assert page.findings == (first,)
        assert page.next_offset is None

        successor = _durable_finding(supersedes=first.finding_id)
        async with store.transaction() as transaction:
            await store.findings.append(successor, transaction=transaction)
        current = await store.findings.list_by_content(CONTENT_ID)
        assert current.total == 1
        assert current.findings == (successor,)
        history = await store.findings.list_by_content(CONTENT_ID, include_superseded=True)
        assert history.total == 2
        assert [item.finding_id for item in history.findings] == sorted(
            [first.finding_id, successor.finding_id],
            key=lambda item: (first.observed_at, item),
        )

    finally:
        await store.close()


@pytest.mark.asyncio
async def test_legacy_finding_is_readable_but_never_approval_authority() -> None:
    store = await _seed_store()
    try:
        finding = _durable_finding(legacy=True)
        async with store.transaction() as transaction:
            await store.findings.append(finding, transaction=transaction)
        restored = await store.findings.verify(finding.finding_id)
        assert restored.legacy is True
        assert restored.status == "unverified"
        assert restored.authority == "none"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_analysis_phase_persists_findings_and_event_atomically() -> None:
    store = await _seed_store()
    try:
        job = await store.jobs.get("job-findings")
        assert job is not None
        finding = _durable_finding()
        phase = AnalysisPhase(intake_store=store)
        persisted_ids = await phase._persist_findings(job, [finding])

        assert persisted_ids == (finding.finding_id,)
        assert (await store.findings.get(finding.finding_id)) == finding
        events = await store.events.list(job.job_id, limit=10)
        assert any(event["routing_key"] == "analysis.findings.persisted" for event in events)
        stored_job = await store.jobs.get(job.job_id)
        assert stored_job is not None
        assert stored_job.metadata["analysis_finding_ids"] == [finding.finding_id]
        assert stored_job.metadata["analysis_finding_persistence"]["publication_authority"] == "none"
    finally:
        await store.close()
