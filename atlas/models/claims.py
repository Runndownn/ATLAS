"""Durable execution-claim contracts.

Claims are internal authority records.  A claim identifier is safe to put in
diagnostics, but the opaque claim fencing token is deliberately omitted from
the default serialization used by operators, plugins, and API responses.
Attempt fencing remains a separate immutable boundary owned by the lifecycle
coordinator.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any

from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    document_digest,
    nonnegative_integer,
    positive_integer,
)

CLAIM_SCHEMA_VERSION = "1.0"
MAX_CLAIM_TOKEN_LENGTH = 256


def _default_claim_expiry() -> datetime:
    return datetime.now(UTC) + timedelta(minutes=5)


def _opaque(value: object, *, field_name: str, maximum: int = 256) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=maximum)
    if any(character.isspace() for character in normalized):
        raise ValueError(f"{field_name} must not contain whitespace")
    return normalized


class ClaimState(str, Enum):
    """Durable claim states; terminal states are retained for audit."""

    ACTIVE = "active"
    RELEASED = "released"
    EXPIRED = "expired"
    FENCED = "fenced"
    COMPLETED = "completed"


class ClaimHeartbeatOutcome(str, Enum):
    """Bounded heartbeat/audit outcomes."""

    ACQUIRED = "acquired"
    RENEWED = "renewed"
    RENEWAL_REJECTED = "renewal_rejected"
    RELEASED = "released"
    EXPIRED = "expired"
    FENCED = "fenced"
    STALE_RESULT = "stale_result"
    RECOVERY_REQUIRED = "recovery_required"


@dataclass(frozen=True)
class ClaimAuthority:
    """Internal authority context passed between core-owned components.

    ``fencing_token`` is intentionally available only to core code.  The
    default ``to_dict`` never returns it; it returns a digest instead.
    """

    claim_id: str
    attempt_id: str
    job_id: str
    phase_run_id: str
    owner_id: str
    fencing_generation: int
    fencing_token: str
    state_version: int
    attempt_fencing_epoch: int

    def __post_init__(self) -> None:
        for field_name in ("claim_id", "attempt_id", "job_id", "phase_run_id"):
            object.__setattr__(self, field_name, _opaque(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "owner_id", _opaque(self.owner_id, field_name="owner_id"))
        object.__setattr__(self, "fencing_token", _opaque(self.fencing_token, field_name="fencing_token", maximum=MAX_CLAIM_TOKEN_LENGTH))
        object.__setattr__(self, "fencing_generation", positive_integer(self.fencing_generation, field_name="fencing_generation"))
        object.__setattr__(self, "state_version", nonnegative_integer(self.state_version, field_name="state_version"))
        object.__setattr__(self, "attempt_fencing_epoch", nonnegative_integer(self.attempt_fencing_epoch, field_name="attempt_fencing_epoch"))

    def to_dict(self, *, include_token: bool = False) -> dict[str, Any]:
        result: dict[str, Any] = {
            "claim_id": self.claim_id,
            "attempt_id": self.attempt_id,
            "job_id": self.job_id,
            "phase_run_id": self.phase_run_id,
            "owner_id": self.owner_id,
            "fencing_generation": self.fencing_generation,
            "fencing_token_digest": document_digest({"fencing_token": self.fencing_token}),
            "state_version": self.state_version,
            "attempt_fencing_epoch": self.attempt_fencing_epoch,
        }
        if include_token:
            result["fencing_token"] = self.fencing_token
        return result


@dataclass(frozen=True)
class JobClaim:
    """One durable lease for one immutable attempt."""

    claim_id: str
    job_id: str
    phase_run_id: str
    attempt_id: str
    owner_id: str
    fencing_generation: int
    fencing_token: str
    state_version: int
    attempt_fencing_epoch: int
    state: ClaimState | str = ClaimState.ACTIVE
    acquired_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    lease_expires_at: datetime = field(default_factory=_default_claim_expiry)
    last_heartbeat_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    released_at: datetime | None = None
    release_reason: str | None = None
    schema_version: str = CLAIM_SCHEMA_VERSION
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        for field_name in ("claim_id", "job_id", "phase_run_id", "attempt_id"):
            object.__setattr__(self, field_name, _opaque(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "owner_id", _opaque(self.owner_id, field_name="owner_id"))
        object.__setattr__(self, "fencing_token", _opaque(self.fencing_token, field_name="fencing_token", maximum=MAX_CLAIM_TOKEN_LENGTH))
        object.__setattr__(self, "fencing_generation", positive_integer(self.fencing_generation, field_name="fencing_generation"))
        object.__setattr__(self, "state_version", nonnegative_integer(self.state_version, field_name="state_version"))
        object.__setattr__(self, "attempt_fencing_epoch", nonnegative_integer(self.attempt_fencing_epoch, field_name="attempt_fencing_epoch"))
        normalized_state = getattr(self.state, "value", self.state)
        if normalized_state not in {item.value for item in ClaimState}:
            raise ValueError("claim state is not supported")
        object.__setattr__(self, "state", normalized_state)
        acquired = aware_utc(self.acquired_at, field_name="acquired_at")
        expires = aware_utc(self.lease_expires_at, field_name="lease_expires_at")
        heartbeat = aware_utc(self.last_heartbeat_at, field_name="last_heartbeat_at")
        if expires <= acquired or expires <= heartbeat:
            raise ValueError("claim lease expiry must be after acquisition and heartbeat")
        object.__setattr__(self, "acquired_at", acquired)
        object.__setattr__(self, "lease_expires_at", expires)
        object.__setattr__(self, "last_heartbeat_at", heartbeat)
        if self.released_at is not None:
            object.__setattr__(self, "released_at", aware_utc(self.released_at, field_name="released_at"))
        if self.release_reason is not None:
            object.__setattr__(self, "release_reason", bounded_text(self.release_reason, field_name="release_reason", maximum=2048))
        if self.schema_version != CLAIM_SCHEMA_VERSION:
            raise ValueError("unsupported claim schema version")
        if normalized_state == ClaimState.ACTIVE.value and (self.released_at is not None or self.release_reason is not None):
            raise ValueError("active claims cannot carry release metadata")
        if normalized_state != ClaimState.ACTIVE.value and self.released_at is None:
            raise ValueError("terminal claims require released_at")
        object.__setattr__(self, "record_digest", document_digest(self._unsigned_dict(include_token=True)))

    def _unsigned_dict(self, *, include_token: bool) -> dict[str, Any]:
        result: dict[str, Any] = {
            "claim_id": self.claim_id,
            "job_id": self.job_id,
            "phase_run_id": self.phase_run_id,
            "attempt_id": self.attempt_id,
            "owner_id": self.owner_id,
            "fencing_generation": self.fencing_generation,
            "state_version": self.state_version,
            "attempt_fencing_epoch": self.attempt_fencing_epoch,
            "state": self.state,
            "acquired_at": self.acquired_at.isoformat(),
            "lease_expires_at": self.lease_expires_at.isoformat(),
            "last_heartbeat_at": self.last_heartbeat_at.isoformat(),
            "released_at": self.released_at.isoformat() if self.released_at is not None else None,
            "release_reason": self.release_reason,
            "schema_version": self.schema_version,
        }
        if include_token:
            result["fencing_token"] = self.fencing_token
        return result

    def to_dict(self, *, include_token: bool = False) -> dict[str, Any]:
        result = self._unsigned_dict(include_token=include_token)
        if not include_token:
            result.pop("fencing_token", None)
            result["fencing_token_digest"] = document_digest({"fencing_token": self.fencing_token})
        result["record_digest"] = self.record_digest
        return result

    def authority(self) -> ClaimAuthority:
        return ClaimAuthority(
            claim_id=self.claim_id,
            attempt_id=self.attempt_id,
            job_id=self.job_id,
            phase_run_id=self.phase_run_id,
            owner_id=self.owner_id,
            fencing_generation=self.fencing_generation,
            fencing_token=self.fencing_token,
            state_version=self.state_version,
            attempt_fencing_epoch=self.attempt_fencing_epoch,
        )


@dataclass(frozen=True)
class ClaimHeartbeatRecord:
    """Append-only claim lease and authority observation."""

    heartbeat_id: str
    claim_id: str
    job_id: str
    phase_run_id: str
    attempt_id: str
    owner_id: str
    fencing_generation: int
    sequence: int
    observed_at: datetime
    lease_expires_at: datetime
    state_version: int
    outcome: ClaimHeartbeatOutcome | str
    reason: str | None = None
    schema_version: str = CLAIM_SCHEMA_VERSION
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        for field_name in ("heartbeat_id", "claim_id", "job_id", "phase_run_id", "attempt_id", "owner_id"):
            object.__setattr__(self, field_name, _opaque(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "fencing_generation", positive_integer(self.fencing_generation, field_name="fencing_generation"))
        object.__setattr__(self, "sequence", positive_integer(self.sequence, field_name="sequence"))
        object.__setattr__(self, "state_version", nonnegative_integer(self.state_version, field_name="state_version"))
        normalized_outcome = getattr(self.outcome, "value", self.outcome)
        if normalized_outcome not in {item.value for item in ClaimHeartbeatOutcome}:
            raise ValueError("claim heartbeat outcome is not supported")
        object.__setattr__(self, "outcome", normalized_outcome)
        observed = aware_utc(self.observed_at, field_name="observed_at")
        expiry = aware_utc(self.lease_expires_at, field_name="lease_expires_at")
        if normalized_outcome in {
            ClaimHeartbeatOutcome.ACQUIRED.value,
            ClaimHeartbeatOutcome.RENEWED.value,
        } and expiry <= observed:
            raise ValueError("active heartbeat lease expiry must be after observation")
        object.__setattr__(self, "observed_at", observed)
        object.__setattr__(self, "lease_expires_at", expiry)
        if self.reason is not None:
            object.__setattr__(self, "reason", bounded_text(self.reason, field_name="reason", maximum=2048))
        if self.schema_version != CLAIM_SCHEMA_VERSION:
            raise ValueError("unsupported claim heartbeat schema version")
        object.__setattr__(self, "record_digest", document_digest(self.to_dict(include_digest=False)))

    def to_dict(self, *, include_digest: bool = True) -> dict[str, Any]:
        result: dict[str, Any] = {
            "heartbeat_id": self.heartbeat_id,
            "claim_id": self.claim_id,
            "job_id": self.job_id,
            "phase_run_id": self.phase_run_id,
            "attempt_id": self.attempt_id,
            "owner_id": self.owner_id,
            "fencing_generation": self.fencing_generation,
            "sequence": self.sequence,
            "observed_at": self.observed_at.isoformat(),
            "lease_expires_at": self.lease_expires_at.isoformat(),
            "state_version": self.state_version,
            "outcome": self.outcome,
            "reason": self.reason,
            "schema_version": self.schema_version,
        }
        if include_digest:
            result["record_digest"] = self.record_digest
        return result


@dataclass(frozen=True)
class ClaimAuthorization:
    """Fail-closed result of checking one internal claim authority."""

    accepted: bool
    code: str
    claim: JobClaim | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "code": self.code,
            "claim": None if self.claim is None else self.claim.to_dict(),
        }


__all__ = [
    "CLAIM_SCHEMA_VERSION",
    "ClaimAuthorization",
    "ClaimAuthority",
    "ClaimHeartbeatOutcome",
    "ClaimHeartbeatRecord",
    "ClaimState",
    "JobClaim",
]
