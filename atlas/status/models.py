"""Versioned, source-attributed status read models.

The records in this module are read models only.  They deliberately carry an
availability state for every bounded subsection so that a missing or damaged
authority cannot be serialized as an optimistic default.  The model is also
safe to export: values are JSON-shaped, bounded, and contain no fencing
tokens or destination paths unless the caller explicitly requested sensitive
source details.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    document_digest,
    finite_number,
    json_safe,
    nonnegative_integer,
    optional_bounded_text,
    redact_text,
    verify_record_digest,
)


STATUS_SCHEMA_VERSION = "1.0"
STATUS_PAGE_SCHEMA_VERSION = "1.0"
STATUS_EXTERNAL_SCHEMA_VERSION = "atlas-status-public/v1"
MAX_STATUS_SECTIONS = 64
MAX_STATUS_DEGRADATIONS = 128
MAX_STATUS_PHASES = 4096


class StatusAvailability(str, Enum):
    """Truth state for one status subsection or complete projection."""

    COMPLETE = "complete"
    EMPTY = "empty"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"
    CORRUPT = "corrupt"
    LEGACY = "legacy"


_AVAILABILITIES = frozenset(item.value for item in StatusAvailability)
_EXTERNAL_OMIT_FIELDS = frozenset(
    {
        "api_key",
        "claim_token",
        "credentials",
        "destination_path",
        "fencing_epoch",
        "fencing_token",
        "password",
        "path",
        "private_key",
        "result_ref",
        "secret",
        "source_path",
        "target_path",
        "token",
    }
)


def _external_value(value: Any) -> Any:
    """Recursively remove path and fencing material from public status."""

    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, nested in value.items():
            normalized_key = str(key).casefold().replace("-", "_")
            if normalized_key in _EXTERNAL_OMIT_FIELDS:
                continue
            result[str(key)] = _external_value(nested)
        return result
    if isinstance(value, (list, tuple)):
        return [_external_value(item) for item in value]
    return value


def _state(value: StatusAvailability | str, *, field_name: str = "state") -> str:
    normalized = getattr(value, "value", value)
    if normalized not in _AVAILABILITIES:
        raise ValueError(f"unsupported {field_name} {normalized!r}")
    return str(normalized)


def _bounded_reason(value: object | None) -> str | None:
    if value is None:
        return None
    # Reasons are stable diagnostic codes, not backend messages.  Redaction
    # still prevents accidental secret assignments from crossing the surface.
    return redact_text(value, field_name="status_reason", maximum=256)


def _bounded_strings(values: object, *, field_name: str, maximum: int) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, (tuple, list)):
        raise ValueError(f"{field_name} must be a sequence")
    if len(values) > maximum:
        raise ValueError(f"{field_name} exceeds its bound")
    normalized = tuple(
        bounded_text(item, field_name=f"{field_name}[]", maximum=256)
        for item in values
    )
    if len(set(normalized)) != len(normalized):
        raise ValueError(f"{field_name} must not contain duplicates")
    return normalized


@dataclass(frozen=True)
class StatusSection:
    """One bounded status value with its authoritative source and quality."""

    state: StatusAvailability | str
    authority: str
    value: Mapping[str, Any] = field(default_factory=dict)
    reason: str | None = None
    schema_version: str = STATUS_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "state", _state(self.state))
        object.__setattr__(self, "authority", bounded_text(self.authority, field_name="authority", maximum=256))
        normalized = json_safe(self.value, path="status.value")
        if not isinstance(normalized, dict):
            raise ValueError("status section value must be a JSON object")
        object.__setattr__(self, "value", normalized)
        object.__setattr__(self, "reason", _bounded_reason(self.reason))
        if self.schema_version != STATUS_SCHEMA_VERSION:
            raise ValueError(f"unsupported status section schema {self.schema_version!r}")

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "StatusSection":
        if not isinstance(payload, Mapping):
            raise ValueError("status section must be an object")
        allowed = {"state", "authority", "value", "reason", "schema_version"}
        if set(payload) - allowed:
            raise ValueError("status section contains unknown fields")
        return cls(
            state=payload["state"],
            authority=payload["authority"],
            value=payload.get("value", {}),
            reason=payload.get("reason"),
            schema_version=payload.get("schema_version", STATUS_SCHEMA_VERSION),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "authority": self.authority,
            "value": dict(self.value),
            "reason": self.reason,
            "schema_version": self.schema_version,
        }


@dataclass(frozen=True)
class PhaseStatusV1:
    """Canonical status for one phase-run identity."""

    phase_run_id: str
    phase: str
    ordinal: int
    state: str
    state_version: int
    fencing_epoch: int
    availability: StatusAvailability | str
    progress: StatusSection
    attempt: StatusSection
    checkpoint: StatusSection
    claim: StatusSection
    retry: StatusSection
    work: StatusSection
    degradations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "phase_run_id", bounded_text(self.phase_run_id, field_name="phase_run_id"))
        object.__setattr__(self, "phase", bounded_text(self.phase, field_name="phase"))
        object.__setattr__(self, "ordinal", nonnegative_integer(self.ordinal, field_name="ordinal"))
        object.__setattr__(self, "state", bounded_text(self.state, field_name="phase_state"))
        object.__setattr__(self, "state_version", nonnegative_integer(self.state_version, field_name="state_state_version"))
        object.__setattr__(self, "fencing_epoch", nonnegative_integer(self.fencing_epoch, field_name="phase_fencing_epoch"))
        object.__setattr__(self, "availability", _state(self.availability, field_name="phase availability"))
        for field_name in ("progress", "attempt", "checkpoint", "claim", "retry", "work"):
            if not isinstance(getattr(self, field_name), StatusSection):
                raise TypeError(f"{field_name} must be a StatusSection")
        object.__setattr__(self, "degradations", _bounded_strings(self.degradations, field_name="degradations", maximum=MAX_STATUS_DEGRADATIONS))

    @property
    def progress_percent(self) -> float:
        value = self.progress.value.get("percent", 0.0)
        try:
            return finite_number(value, field_name="progress.percent", minimum=0.0)
        except ValueError:
            return 0.0

    @property
    def retry_generation(self) -> int:
        value = self.progress.value.get("retry_generation", 0)
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0

    @property
    def attempt_id(self) -> str | None:
        value = self.attempt.value.get("attempt_id")
        return value if isinstance(value, str) else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "phase_run_id": self.phase_run_id,
            "phase": self.phase,
            "ordinal": self.ordinal,
            "state": self.state,
            "state_version": self.state_version,
            "fencing_epoch": self.fencing_epoch,
            "availability": self.availability,
            "progress": self.progress.to_dict(),
            "attempt": self.attempt.to_dict(),
            "checkpoint": self.checkpoint.to_dict(),
            "claim": self.claim.to_dict(),
            "retry": self.retry.to_dict(),
            "work": self.work.to_dict(),
            "degradations": list(self.degradations),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "PhaseStatusV1":
        if not isinstance(payload, Mapping):
            raise ValueError("phase status must be an object")
        allowed = {
            "phase_run_id", "phase", "ordinal", "state", "state_version", "fencing_epoch",
            "availability", "progress", "attempt", "checkpoint", "claim", "retry", "work", "degradations",
        }
        if set(payload) - allowed:
            raise ValueError("phase status contains unknown fields")
        return cls(
            phase_run_id=payload["phase_run_id"],
            phase=payload["phase"],
            ordinal=payload["ordinal"],
            state=payload["state"],
            state_version=payload["state_version"],
            fencing_epoch=payload["fencing_epoch"],
            availability=payload["availability"],
            progress=StatusSection.from_dict(payload["progress"]),
            attempt=StatusSection.from_dict(payload["attempt"]),
            checkpoint=StatusSection.from_dict(payload["checkpoint"]),
            claim=StatusSection.from_dict(payload["claim"]),
            retry=StatusSection.from_dict(payload["retry"]),
            work=StatusSection.from_dict(payload["work"]),
            degradations=payload.get("degradations", ()),
        )


@dataclass(frozen=True)
class JobStatusV1:
    """Canonical, rebuildable operator status for one job."""

    job_id: str
    root_id: str
    lifecycle_state: str
    status: str
    current_phase: str
    state_version: int
    fencing_epoch: int
    availability: StatusAvailability | str
    source: StatusSection
    progress: StatusSection
    phases: tuple[PhaseStatusV1, ...]
    current_attempt: StatusSection
    current_checkpoint: StatusSection
    pending_control: StatusSection
    blockers: StatusSection
    retry: StatusSection
    claim: StatusSection
    work_items: StatusSection
    budget: StatusSection
    outbox: StatusSection
    provenance: StatusSection
    publication: StatusSection
    events: StatusSection
    degradations: tuple[str, ...] = ()
    projected_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = STATUS_SCHEMA_VERSION
    projection_digest: str = field(init=False)

    def __post_init__(self) -> None:
        for field_name in ("job_id", "root_id", "lifecycle_state", "status", "current_phase"):
            object.__setattr__(self, field_name, bounded_text(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "state_version", nonnegative_integer(self.state_version, field_name="state_version"))
        object.__setattr__(self, "fencing_epoch", nonnegative_integer(self.fencing_epoch, field_name="fencing_epoch"))
        object.__setattr__(self, "availability", _state(self.availability, field_name="job availability"))
        section_names = (
            "source", "progress", "current_attempt", "current_checkpoint", "pending_control", "blockers",
            "retry", "claim", "work_items", "budget", "outbox", "provenance", "publication", "events",
        )
        for field_name in section_names:
            if not isinstance(getattr(self, field_name), StatusSection):
                raise TypeError(f"{field_name} must be a StatusSection")
        if not isinstance(self.phases, (tuple, list)) or len(self.phases) > MAX_STATUS_PHASES:
            raise ValueError("phases exceed the status bound")
        if any(not isinstance(item, PhaseStatusV1) for item in self.phases):
            raise TypeError("phases must contain PhaseStatusV1 records")
        object.__setattr__(self, "phases", tuple(self.phases))
        object.__setattr__(self, "degradations", _bounded_strings(self.degradations, field_name="degradations", maximum=MAX_STATUS_DEGRADATIONS))
        object.__setattr__(self, "projected_at", aware_utc(self.projected_at, field_name="projected_at"))
        if self.schema_version != STATUS_SCHEMA_VERSION:
            raise ValueError(f"unsupported job status schema {self.schema_version!r}")
        object.__setattr__(self, "projection_digest", document_digest(self._unsigned_dict()))

    # Compatibility properties retained for the pre-v1 CLI/runtime surface.
    @property
    def phase(self) -> str:
        return self.current_phase

    @property
    def progress_percent(self) -> float:
        value = self.progress.value.get("percent", 0.0)
        try:
            return finite_number(value, field_name="progress.percent", minimum=0.0)
        except ValueError:
            return 0.0

    @property
    def source_available(self) -> bool:
        return bool(self.source.value.get("available", False))

    @property
    def source_path(self) -> str | None:
        value = self.source.value.get("path")
        return value if isinstance(value, str) else None

    @property
    def pending_command_ids(self) -> tuple[str, ...]:
        values = self.pending_control.value.get("command_ids", ())
        return tuple(value for value in values if isinstance(value, str)) if isinstance(values, list) else ()

    @property
    def current_attempt_id(self) -> str | None:
        value = self.current_attempt.value.get("attempt_id")
        return value if isinstance(value, str) else None

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "root_id": self.root_id,
            "lifecycle_state": self.lifecycle_state,
            "status": self.status,
            "current_phase": self.current_phase,
            "state_version": self.state_version,
            "fencing_epoch": self.fencing_epoch,
            "availability": self.availability,
            "source": self.source.to_dict(),
            "progress": self.progress.to_dict(),
            "phases": [item.to_dict() for item in self.phases],
            "current_attempt": self.current_attempt.to_dict(),
            "current_checkpoint": self.current_checkpoint.to_dict(),
            "pending_control": self.pending_control.to_dict(),
            "blockers": self.blockers.to_dict(),
            "retry": self.retry.to_dict(),
            "claim": self.claim.to_dict(),
            "work_items": self.work_items.to_dict(),
            "budget": self.budget.to_dict(),
            "outbox": self.outbox.to_dict(),
            "provenance": self.provenance.to_dict(),
            "publication": self.publication.to_dict(),
            "events": self.events.to_dict(),
            "degradations": list(self.degradations),
            "projected_at": self.projected_at.isoformat(),
            "schema_version": self.schema_version,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "projection_digest": self.projection_digest}

    def to_external_dict(self) -> dict[str, Any]:
        """Return a stable public projection without paths or fencing state."""

        payload = _external_value(self.to_dict())
        if not isinstance(payload, dict):  # pragma: no cover - guarded by to_dict
            raise TypeError("external status must be an object")
        payload.pop("fencing_epoch", None)
        payload["external_schema_version"] = STATUS_EXTERNAL_SCHEMA_VERSION
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "JobStatusV1":
        if not isinstance(payload, Mapping):
            raise ValueError("job status must be an object")
        verify_record_digest(payload, field_name="projection_digest")
        allowed = set(cls.__dataclass_fields__) - {"projection_digest"}  # type: ignore[attr-defined]
        allowed.add("projection_digest")
        if set(payload) - allowed:
            raise ValueError("job status contains unknown fields")
        result = cls(
            job_id=payload["job_id"],
            root_id=payload["root_id"],
            lifecycle_state=payload["lifecycle_state"],
            status=payload["status"],
            current_phase=payload["current_phase"],
            state_version=payload["state_version"],
            fencing_epoch=payload["fencing_epoch"],
            availability=payload["availability"],
            source=StatusSection.from_dict(payload["source"]),
            progress=StatusSection.from_dict(payload["progress"]),
            phases=tuple(PhaseStatusV1.from_dict(item) for item in payload.get("phases", ())),
            current_attempt=StatusSection.from_dict(payload["current_attempt"]),
            current_checkpoint=StatusSection.from_dict(payload["current_checkpoint"]),
            pending_control=StatusSection.from_dict(payload["pending_control"]),
            blockers=StatusSection.from_dict(payload["blockers"]),
            retry=StatusSection.from_dict(payload["retry"]),
            claim=StatusSection.from_dict(payload["claim"]),
            work_items=StatusSection.from_dict(payload["work_items"]),
            budget=StatusSection.from_dict(payload["budget"]),
            outbox=StatusSection.from_dict(payload["outbox"]),
            provenance=StatusSection.from_dict(payload["provenance"]),
            publication=StatusSection.from_dict(payload["publication"]),
            events=StatusSection.from_dict(payload["events"]),
            degradations=payload.get("degradations", ()),
            projected_at=datetime.fromisoformat(payload["projected_at"]),
            schema_version=payload.get("schema_version", STATUS_SCHEMA_VERSION),
        )
        if result.projection_digest != payload["projection_digest"]:
            raise ValueError("projection_digest does not match job status")
        return result


@dataclass(frozen=True)
class JobStatusPage:
    """Stable keyset-paginated page of canonical job status records."""

    items: tuple[JobStatusV1, ...]
    next_cursor: str | None
    limit: int
    cursor: str | None = None
    filters: Mapping[str, str | None] = field(default_factory=dict)
    snapshot_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = STATUS_PAGE_SCHEMA_VERSION
    page_digest: str = field(init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.items, (tuple, list)) or len(self.items) > 1000:
            raise ValueError("status page contains too many items")
        if any(not isinstance(item, JobStatusV1) for item in self.items):
            raise TypeError("status page items must be JobStatusV1 records")
        object.__setattr__(self, "items", tuple(self.items))
        object.__setattr__(self, "next_cursor", optional_bounded_text(self.next_cursor, field_name="next_cursor", maximum=2048))
        object.__setattr__(self, "cursor", optional_bounded_text(self.cursor, field_name="cursor", maximum=2048))
        object.__setattr__(self, "limit", nonnegative_integer(self.limit, field_name="limit"))
        normalized_filters = json_safe(self.filters, path="status_page.filters")
        if not isinstance(normalized_filters, dict):
            raise ValueError("status page filters must be an object")
        object.__setattr__(self, "filters", normalized_filters)
        object.__setattr__(self, "snapshot_at", aware_utc(self.snapshot_at, field_name="snapshot_at"))
        if self.schema_version != STATUS_PAGE_SCHEMA_VERSION:
            raise ValueError(f"unsupported status page schema {self.schema_version!r}")
        object.__setattr__(self, "page_digest", document_digest(self._unsigned_dict()))

    @property
    def jobs(self) -> tuple[JobStatusV1, ...]:
        """Compatibility alias for callers that call page members jobs."""

        return self.items

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "items": [item.to_dict() for item in self.items],
            "next_cursor": self.next_cursor,
            "limit": self.limit,
            "cursor": self.cursor,
            "filters": dict(self.filters),
            "snapshot_at": self.snapshot_at.isoformat(),
            "schema_version": self.schema_version,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "page_digest": self.page_digest}

    def to_external_dict(self) -> dict[str, Any]:
        """Return a transport-neutral public page without internal page digest."""

        return {
            "schema_version": STATUS_EXTERNAL_SCHEMA_VERSION,
            "items": [item.to_external_dict() for item in self.items],
            "next_cursor": self.next_cursor,
            "limit": self.limit,
            "cursor": self.cursor,
            "filters": dict(self.filters),
            "snapshot_at": self.snapshot_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "JobStatusPage":
        if not isinstance(payload, Mapping):
            raise ValueError("status page must be an object")
        verify_record_digest(payload, field_name="page_digest")
        allowed = set(cls.__dataclass_fields__) - {"page_digest"}  # type: ignore[attr-defined]
        allowed.add("page_digest")
        if set(payload) - allowed:
            raise ValueError("status page contains unknown fields")
        result = cls(
            items=tuple(JobStatusV1.from_dict(item) for item in payload.get("items", ())),
            next_cursor=payload.get("next_cursor"),
            limit=payload["limit"],
            cursor=payload.get("cursor"),
            filters=payload.get("filters", {}),
            snapshot_at=datetime.fromisoformat(payload["snapshot_at"]),
            schema_version=payload.get("schema_version", STATUS_PAGE_SCHEMA_VERSION),
        )
        if result.page_digest != payload["page_digest"]:
            raise ValueError("page_digest does not match status page")
        return result


__all__ = [
    "JobStatusPage",
    "JobStatusV1",
    "MAX_STATUS_DEGRADATIONS",
    "MAX_STATUS_PHASES",
    "PhaseStatusV1",
    "STATUS_PAGE_SCHEMA_VERSION",
    "STATUS_SCHEMA_VERSION",
    "STATUS_EXTERNAL_SCHEMA_VERSION",
    "StatusAvailability",
    "StatusSection",
]
