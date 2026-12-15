"""Evidence validation, persistence orchestration, and set binding."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Iterable

from atlas.models.evidence import EvidenceIntegrityError, EvidenceRecord, EvidenceSet, evidence_set_digest
from atlas.persistence.base import StateStore, Transaction


class EvidenceService:
    """Coordinate evidence writes and exact evidence-set assembly.

    The service intentionally has no decision or publication method.  A set
    assembled without ``allow_superseded`` contains only current, active,
    non-expired records with current source observations.  Historical
    superseded records may be assembled only by an explicit caller choice and
    remain marked as historical by the returned record history.
    """

    def __init__(self, store: StateStore) -> None:
        self._store = store

    async def persist(self, record: EvidenceRecord, *, transaction: Transaction) -> EvidenceRecord:
        """Persist one provenance-complete evidence record transactionally."""

        return await self._store.evidence.append(record, transaction=transaction)

    async def persist_many(
        self,
        records: tuple[EvidenceRecord, ...] | list[EvidenceRecord],
        *,
        transaction: Transaction,
    ) -> tuple[EvidenceRecord, ...]:
        return await self._store.evidence.append_many(records, transaction=transaction)

    async def assemble(
        self,
        evidence_ids: Iterable[str],
        *,
        allow_superseded: bool = False,
    ) -> EvidenceSet:
        """Resolve a same-subject evidence set with an explicit history policy."""

        if not isinstance(allow_superseded, bool):
            raise ValueError("allow_superseded must be a boolean")
        ids = tuple(evidence_ids)
        if not ids:
            raise EvidenceIntegrityError("evidence set requires at least one evidence identity")
        if len(set(ids)) != len(ids):
            raise EvidenceIntegrityError("evidence set cannot contain duplicate evidence identities")
        records: list[EvidenceRecord] = []
        for evidence_id in ids:
            record = await self._store.evidence.verify(
                evidence_id,
                require_current_sources=not allow_superseded,
            )
            if record.status != "active" or record.is_expired(datetime.now(UTC)):
                raise EvidenceIntegrityError("revoked or expired evidence cannot satisfy an evidence set")
            if not allow_superseded and not await self._store.evidence.is_current(evidence_id):
                raise EvidenceIntegrityError("superseded evidence cannot satisfy current policy")
            records.append(record)
        return EvidenceSet(tuple(records))

    async def current_for_subject(
        self,
        subject_kind: str,
        subject_ref: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[EvidenceRecord, ...]:
        """Return only current evidence rows for one exact subject."""

        return await self._store.evidence.list_by_subject(
            subject_kind,
            subject_ref,
            include_superseded=False,
            limit=limit,
            offset=offset,
        )

    @staticmethod
    def evidence_set_digest(records: tuple[EvidenceRecord, ...] | list[EvidenceRecord]) -> str:
        """Expose the canonical digest algorithm for review binding."""

        return evidence_set_digest(records)


__all__ = ["EvidenceService"]
