"""Typed evidence, source resolution, canonical sets, and supersession."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from atlas.models.evidence import (
    EvidenceCitation,
    EvidenceIntegrityError,
    EvidenceRecord,
    EvidenceSet,
    EvidenceSourceKind,
    EvidenceType,
    evidence_set_digest,
)
from atlas.review.evidence import EvidenceService
from tests.test_analysis_findings import _durable_finding, _seed_store


NOW = datetime(2026, 11, 10, tzinfo=UTC)
EXTERNAL_DIGEST = "e" * 64
CONFIG_DIGEST = "b" * 64
POLICY_DIGEST = "c" * 64


def _external_citation(*, digest: str = EXTERNAL_DIGEST) -> EvidenceCitation:
    return EvidenceCitation(
        source_kind=EvidenceSourceKind.EXTERNAL_AUTHORITY,
        source_ref="external-report-1",
        source_record_digest=digest,
        source_schema_version="1.0",
        authority_id="authority.registry",
        authority_label="Independent Registry",
        authority_observed_at=NOW,
    )


def _evidence(*, citation: EvidenceCitation | None = None, evidence_type: str = EvidenceType.EXTERNAL_VERIFICATION.value) -> EvidenceRecord:
    return EvidenceRecord(
        subject_kind="content",
        subject_ref="sha256:" + "a" * 64,
        evidence_type=evidence_type,
        summary="independent verification result",
        assertion={"verified": True, "score": 7},
        confidence="high",
        citations=(citation or _external_citation(),),
        verifier_id="atlas.evidence",
        verifier_version="1.0.0",
        config_digest=CONFIG_DIGEST,
        policy_digest=POLICY_DIGEST,
        observed_at=NOW,
    )


def test_evidence_contract_and_set_digest_are_typed_and_tamper_evident() -> None:
    first = _evidence()
    second = replace(
        _evidence(citation=_external_citation(digest="f" * 64)),
        assertion={"verified": False},
        evidence_id=None,
    )
    assert EvidenceRecord.from_dict(first.to_dict()) == first
    tampered = first.to_dict()
    tampered["assertion"] = {"verified": False}
    with pytest.raises(ValueError, match="record_digest"):
        EvidenceRecord.from_dict(tampered)

    assert evidence_set_digest((first, second)) == evidence_set_digest((second, first))
    changed = replace(first, assertion={"verified": True, "score": 8}, evidence_id=None)
    assert evidence_set_digest((first, second)) != evidence_set_digest((changed, second))
    assert EvidenceSet((second, first)).digest == evidence_set_digest((first, second))

    with pytest.raises(EvidenceIntegrityError, match="external authority"):
        EvidenceCitation(
            source_kind=EvidenceSourceKind.EXTERNAL_AUTHORITY,
            source_ref="external-report-1",
            source_record_digest=EXTERNAL_DIGEST,
            source_schema_version="1.0",
        )


@pytest.mark.asyncio
async def test_repository_resolves_immutable_finding_sources_and_rejects_legacy_findings() -> None:
    store = await _seed_store()
    try:
        finding = _durable_finding()
        async with store.transaction() as transaction:
            await store.findings.append(finding, transaction=transaction)
        cited = EvidenceRecord(
            subject_kind="content",
            subject_ref="sha256:" + "a" * 64,
            evidence_type=EvidenceType.ANALYZER_CORROBORATION,
            summary="analyzer observation corroborated by an immutable finding",
            assertion={"category": "classification.document"},
            confidence="medium",
            citations=(
                EvidenceCitation(
                    source_kind=EvidenceSourceKind.FINDING,
                    source_ref=finding.finding_id,
                    source_record_digest=finding.record_digest,
                    source_schema_version="1.0",
                ),
            ),
            verifier_id="atlas.evidence",
            verifier_version="1.0.0",
            config_digest=CONFIG_DIGEST,
            policy_digest=POLICY_DIGEST,
            observed_at=NOW,
        )
        async with store.transaction() as transaction:
            assert await store.evidence.append(cited, transaction=transaction) == cited
        assert await store.evidence.get(cited.evidence_id) == cited
        assert await store.evidence.list_by_subject("content", cited.subject_ref) == (cited,)

        deterministic = replace(
            cited,
            evidence_type=EvidenceType.DETERMINISTIC_OBSERVATION,
            evidence_id=None,
        )
        with pytest.raises(EvidenceIntegrityError, match="only support analyzer-corroboration"):
            async with store.transaction() as transaction:
                await store.evidence.append(deterministic, transaction=transaction)

        legacy = _durable_finding(legacy=True)
        async with store.transaction() as transaction:
            await store.findings.append(legacy, transaction=transaction)
        legacy_evidence = replace(
            cited,
            citations=(
                EvidenceCitation(
                    source_kind=EvidenceSourceKind.FINDING,
                    source_ref=legacy.finding_id,
                    source_record_digest=legacy.record_digest,
                    source_schema_version="1.0",
                ),
            ),
            evidence_id=None,
        )
        with pytest.raises(EvidenceIntegrityError, match="unverified or legacy"):
            async with store.transaction() as transaction:
                await store.evidence.append(legacy_evidence, transaction=transaction)
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_superseded_evidence_is_retained_but_current_assembly_fails_closed() -> None:
    store = await _seed_store()
    try:
        first = _evidence()
        async with store.transaction() as transaction:
            await store.evidence.append(first, transaction=transaction)
        successor = replace(
            first,
            summary="newer independent verification result",
            observed_at=NOW + timedelta(seconds=1),
            recorded_at=NOW + timedelta(seconds=1),
            supersedes_evidence_id=first.evidence_id,
            evidence_id=None,
        )
        async with store.transaction() as transaction:
            await store.evidence.append(successor, transaction=transaction)
        assert await store.evidence.list_by_subject("content", first.subject_ref) == (successor,)
        assert len(await store.evidence.list_by_subject("content", first.subject_ref, include_superseded=True)) == 2

        service = EvidenceService(store)
        with pytest.raises(EvidenceIntegrityError, match="superseded evidence"):
            await service.assemble((first.evidence_id,))
        historical = await service.assemble((first.evidence_id,), allow_superseded=True)
        assert historical.evidence_ids == (first.evidence_id,)
        current = await service.assemble((successor.evidence_id,))
        assert current.digest == evidence_set_digest((successor,))
    finally:
        await store.close()
