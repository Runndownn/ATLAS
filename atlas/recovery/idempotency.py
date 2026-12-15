"""Operation-scoped idempotency identity and durable reservation service."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any, TYPE_CHECKING

from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    document_digest,
    json_safe,
    sha256_digest,
    verify_record_digest,
)

if TYPE_CHECKING:
    from atlas.persistence.base import StateStore, Transaction


IDEMPOTENCY_SCHEMA_VERSION = "1.0"
_KEY_RE = re.compile(r"^atlas-idem-v1-[0-9a-f]{64}$")
_VERSION_RE = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){1,2}$")


class IdempotencyStatus(str, Enum):
    """Durable operation reservation states."""

    RESERVED = "reserved"
    COMPLETED = "completed"


class ReservationDisposition(str, Enum):
    """Result of attempting to reserve one operation identity."""

    RESERVED = "reserved"
    IN_PROGRESS = "in_progress"
    REPLAY = "replay"
    CONFLICT = "conflict"


def _version(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=32)
    if _VERSION_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} must be a numeric version")
    return normalized


def validate_idempotency_key(value: object) -> str:
    normalized = bounded_text(value, field_name="idempotency_key", maximum=128)
    if _KEY_RE.fullmatch(normalized) is None:
        raise ValueError("idempotency_key must be an ATLAS v1 derived key")
    return normalized


def _timestamp(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _parse_timestamp(value: object, *, field_name: str, required: bool = True) -> datetime | None:
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be an ISO-8601 timestamp")
    return aware_utc(datetime.fromisoformat(value), field_name=field_name)


@dataclass(frozen=True)
class IdempotencyIdentity:
    """Canonical operation identity used before an effect is attempted."""

    operation_id: str
    operation_version: str
    job_id: str
    phase_run_id: str
    input_digest: str
    config_digest: str
    immutable_inputs: Mapping[str, Any] = field(default_factory=dict)
    semantics_id: str | None = None
    semantics_version: str | None = None
    semantics_digest: str | None = None
    deployment_scope: str | None = None
    identity_digest: str = field(init=False)
    key: str = field(init=False)

    def __post_init__(self) -> None:
        for field_name in ("operation_id", "job_id", "phase_run_id"):
            object.__setattr__(self, field_name, bounded_text(getattr(self, field_name), field_name=field_name, maximum=256))
        object.__setattr__(self, "operation_version", _version(self.operation_version, field_name="operation_version"))
        object.__setattr__(self, "input_digest", bounded_text(self.input_digest, field_name="input_digest", maximum=128))
        object.__setattr__(self, "config_digest", bounded_text(self.config_digest, field_name="config_digest", maximum=128))
        normalized_inputs = json_safe(self.immutable_inputs, path="immutable_inputs")
        if not isinstance(normalized_inputs, dict):  # pragma: no cover - Mapping input is guarded by the annotation
            raise ValueError("immutable_inputs must be a JSON object")
        object.__setattr__(self, "immutable_inputs", normalized_inputs)
        for field_name in ("semantics_id", "semantics_version", "semantics_digest", "deployment_scope"):
            value = getattr(self, field_name)
            if value is not None:
                maximum = 64 if field_name == "semantics_digest" else 256
                object.__setattr__(self, field_name, bounded_text(value, field_name=field_name, maximum=maximum))
        if self.semantics_digest is not None:
            object.__setattr__(self, "semantics_digest", sha256_digest(self.semantics_digest, field_name="semantics_digest"))
        object.__setattr__(self, "identity_digest", document_digest(self._unsigned_dict()))
        object.__setattr__(self, "key", f"atlas-idem-v1-{self.identity_digest}")

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": IDEMPOTENCY_SCHEMA_VERSION,
            "operation_id": self.operation_id,
            "operation_version": self.operation_version,
            "job_id": self.job_id,
            "phase_run_id": self.phase_run_id,
            "input_digest": self.input_digest,
            "config_digest": self.config_digest,
            "immutable_inputs": self.immutable_inputs,
            "semantics_id": self.semantics_id,
            "semantics_version": self.semantics_version,
            "semantics_digest": self.semantics_digest,
            "deployment_scope": self.deployment_scope,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "identity_digest": self.identity_digest, "key": self.key}


def derive_idempotency_key(
    *,
    operation_id: str,
    operation_version: str,
    job_id: str,
    phase_run_id: str,
    input_digest: str,
    config_digest: str,
    immutable_inputs: Mapping[str, Any] | None = None,
    semantics_id: str | None = None,
    semantics_version: str | None = None,
    semantics_digest: str | None = None,
    deployment_scope: str | None = None,
) -> str:
    """Derive an opaque key from stable identity, never from mutable attempt state."""

    return IdempotencyIdentity(
        operation_id=operation_id,
        operation_version=operation_version,
        job_id=job_id,
        phase_run_id=phase_run_id,
        input_digest=input_digest,
        config_digest=config_digest,
        immutable_inputs=immutable_inputs or {},
        semantics_id=semantics_id,
        semantics_version=semantics_version,
        semantics_digest=semantics_digest,
        deployment_scope=deployment_scope,
    ).key


@dataclass(frozen=True)
class IdempotencyRecord:
    """Reservation/result row with a tamper-evident canonical representation."""

    idempotency_key: str
    operation_id: str
    operation_version: str
    identity_digest: str
    owner_id: str
    status: IdempotencyStatus | str = IdempotencyStatus.RESERVED
    result_digest: str | None = None
    result_payload: Mapping[str, Any] | None = None
    semantics_id: str | None = None
    semantics_version: str | None = None
    semantics_digest: str | None = None
    policy_id: str | None = None
    policy_version: str | None = None
    policy_digest: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    lease_expires_at: datetime | None = None
    schema_version: str = IDEMPOTENCY_SCHEMA_VERSION
    record_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "idempotency_key", validate_idempotency_key(self.idempotency_key))
        for field_name in ("operation_id", "owner_id"):
            object.__setattr__(self, field_name, bounded_text(getattr(self, field_name), field_name=field_name, maximum=256))
        object.__setattr__(self, "operation_version", _version(self.operation_version, field_name="operation_version"))
        object.__setattr__(self, "identity_digest", sha256_digest(self.identity_digest, field_name="identity_digest"))
        if self.idempotency_key.removeprefix("atlas-idem-v1-") != self.identity_digest:
            raise ValueError("idempotency_key does not match identity_digest")
        status = getattr(self.status, "value", self.status)
        if status not in {item.value for item in IdempotencyStatus}:
            raise ValueError("unsupported idempotency status")
        object.__setattr__(self, "status", str(status))
        if self.result_digest is not None:
            object.__setattr__(self, "result_digest", sha256_digest(self.result_digest, field_name="result_digest"))
        if self.result_payload is not None:
            normalized = json_safe(self.result_payload, path="result_payload")
            if not isinstance(normalized, dict):  # pragma: no cover - Mapping input is guarded by the annotation
                raise ValueError("result_payload must be a JSON object")
            object.__setattr__(self, "result_payload", normalized)
        if self.status == IdempotencyStatus.COMPLETED.value and self.result_digest is None:
            raise ValueError("completed idempotency records require result_digest")
        for field_name in ("semantics_id", "semantics_version", "policy_id", "policy_version"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, bounded_text(value, field_name=field_name, maximum=256))
        for field_name in ("semantics_digest", "policy_digest"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, sha256_digest(value, field_name=field_name))
        object.__setattr__(self, "created_at", aware_utc(self.created_at, field_name="created_at"))
        object.__setattr__(self, "updated_at", aware_utc(self.updated_at, field_name="updated_at"))
        if self.lease_expires_at is not None:
            object.__setattr__(self, "lease_expires_at", aware_utc(self.lease_expires_at, field_name="lease_expires_at"))
        if self.schema_version != IDEMPOTENCY_SCHEMA_VERSION:
            raise ValueError(f"unsupported idempotency schema {self.schema_version!r}")
        object.__setattr__(self, "record_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "idempotency_key": self.idempotency_key,
            "operation_id": self.operation_id,
            "operation_version": self.operation_version,
            "identity_digest": self.identity_digest,
            "owner_id": self.owner_id,
            "status": self.status,
            "result_digest": self.result_digest,
            "result_payload": self.result_payload,
            "semantics_id": self.semantics_id,
            "semantics_version": self.semantics_version,
            "semantics_digest": self.semantics_digest,
            "policy_id": self.policy_id,
            "policy_version": self.policy_version,
            "policy_digest": self.policy_digest,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "lease_expires_at": _timestamp(self.lease_expires_at),
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "IdempotencyRecord":
        if not isinstance(payload, Mapping):
            raise ValueError("idempotency record must be an object")
        verify_record_digest(payload)
        result = cls(
            idempotency_key=payload["idempotency_key"],
            operation_id=payload["operation_id"],
            operation_version=payload["operation_version"],
            identity_digest=payload["identity_digest"],
            owner_id=payload["owner_id"],
            status=payload.get("status", IdempotencyStatus.RESERVED.value),
            result_digest=payload.get("result_digest"),
            result_payload=payload.get("result_payload"),
            semantics_id=payload.get("semantics_id"),
            semantics_version=payload.get("semantics_version"),
            semantics_digest=payload.get("semantics_digest"),
            policy_id=payload.get("policy_id"),
            policy_version=payload.get("policy_version"),
            policy_digest=payload.get("policy_digest"),
            created_at=_parse_timestamp(payload["created_at"], field_name="created_at"),  # type: ignore[arg-type]
            updated_at=_parse_timestamp(payload["updated_at"], field_name="updated_at"),  # type: ignore[arg-type]
            lease_expires_at=_parse_timestamp(payload.get("lease_expires_at"), field_name="lease_expires_at", required=False),
            schema_version=payload.get("schema_version", IDEMPOTENCY_SCHEMA_VERSION),
        )
        if result.record_digest != payload.get("record_digest"):
            raise ValueError("idempotency record_digest does not match its canonical content")
        return result


@dataclass(frozen=True)
class IdempotencyReservation:
    """Admission result; only ``RESERVED`` grants authority to perform an effect."""

    disposition: ReservationDisposition | str
    record: IdempotencyRecord
    reason_code: str

    def __post_init__(self) -> None:
        disposition = getattr(self.disposition, "value", self.disposition)
        if disposition not in {item.value for item in ReservationDisposition}:
            raise ValueError("unsupported idempotency reservation disposition")
        object.__setattr__(self, "disposition", str(disposition))
        object.__setattr__(self, "reason_code", bounded_text(self.reason_code, field_name="reason_code", maximum=128))

    @property
    def reserved(self) -> bool:
        return self.disposition == ReservationDisposition.RESERVED.value

    @property
    def replayed(self) -> bool:
        return self.disposition == ReservationDisposition.REPLAY.value

    @property
    def conflict(self) -> bool:
        return self.disposition == ReservationDisposition.CONFLICT.value


class IdempotencyService:
    """Core service that delegates atomic reservation/finalization to StateStore."""

    def __init__(self, state_store: "StateStore") -> None:
        self._state_store = state_store

    @staticmethod
    def derive_key(**identity: Any) -> str:
        return derive_idempotency_key(**identity)

    key_for = derive_key

    async def reserve(
        self,
        *,
        idempotency_key: str,
        operation_id: str,
        operation_version: str,
        identity_digest: str,
        owner_id: str,
        transaction: "Transaction",
        now: datetime | None = None,
        lease_expires_at: datetime | None = None,
        semantics_id: str | None = None,
        semantics_version: str | None = None,
        semantics_digest: str | None = None,
        policy_id: str | None = None,
        policy_version: str | None = None,
        policy_digest: str | None = None,
    ) -> IdempotencyReservation:
        current = aware_utc(now or datetime.now(UTC), field_name="now")
        lease = lease_expires_at or current + timedelta(minutes=5)
        return await self._state_store.idempotency.reserve(
            IdempotencyRecord(
                idempotency_key=idempotency_key,
                operation_id=operation_id,
                operation_version=operation_version,
                identity_digest=identity_digest,
                owner_id=owner_id,
                semantics_id=semantics_id,
                semantics_version=semantics_version,
                semantics_digest=semantics_digest,
                policy_id=policy_id,
                policy_version=policy_version,
                policy_digest=policy_digest,
                created_at=current,
                updated_at=current,
                lease_expires_at=lease,
            ),
            transaction=transaction,
            now=current,
        )

    async def finalize(
        self,
        *,
        idempotency_key: str,
        identity_digest: str,
        owner_id: str,
        result_digest: str,
        result_payload: Mapping[str, Any] | None,
        transaction: "Transaction",
        now: datetime | None = None,
    ) -> IdempotencyRecord:
        current = aware_utc(now or datetime.now(UTC), field_name="now")
        return await self._state_store.idempotency.finalize(
            idempotency_key=idempotency_key,
            identity_digest=identity_digest,
            owner_id=owner_id,
            result_digest=result_digest,
            result_payload=result_payload,
            transaction=transaction,
            now=current,
        )

    async def get(self, idempotency_key: str) -> IdempotencyRecord | None:
        return await self._state_store.idempotency.get(idempotency_key)


__all__ = [
    "IDEMPOTENCY_SCHEMA_VERSION",
    "IdempotencyIdentity",
    "IdempotencyRecord",
    "IdempotencyReservation",
    "IdempotencyService",
    "IdempotencyStatus",
    "ReservationDisposition",
    "derive_idempotency_key",
    "validate_idempotency_key",
]
