"""Durable hierarchical resource-budget authority.

The manager is intentionally independent from lifecycle transitions.  It owns
reservation/accounting state and returns typed decisions; callers remain
responsible for translating a rejected or exceeded budget into the
appropriate lifecycle command.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from types import MappingProxyType
from typing import Any

from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    document_digest,
    finite_number,
    nonnegative_integer,
    sha256_digest,
)


BUDGET_SCHEMA_VERSION = "1.0"
MAX_BUDGET_DIMENSIONS = 32
MAX_BUDGET_SCOPES = 16
MAX_BUDGET_SCOPE_DEPTH = 16
MAX_BUDGET_RESERVATION_SECONDS = 7 * 24 * 60 * 60


class BudgetDimension(str, Enum):
    WALL_SECONDS = "wall_seconds"
    CPU_SECONDS = "cpu_seconds"
    MEMORY_BYTES = "memory_bytes"
    BYTES_READ = "bytes_read"
    BYTES_WRITTEN = "bytes_written"
    TEMP_BYTES = "temp_bytes"
    FILES = "files"
    PROCESSES = "processes"
    EVENTS = "events"
    CONCURRENCY = "concurrency"


class BudgetEnforcement(str, Enum):
    """Whether a limit can be enforced by the current platform/backend."""

    ENFORCED = "enforced"
    ADVISORY = "advisory"
    UNAVAILABLE = "unavailable"


class BudgetReservationState(str, Enum):
    ACTIVE = "active"
    COMMITTED = "committed"
    RELEASED = "released"
    EXPIRED = "expired"
    ABANDONED = "abandoned"
    EXCEEDED = "exceeded"


def _opaque(value: object, *, field_name: str, maximum: int = 256) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=maximum)
    if any(character.isspace() for character in normalized):
        raise ValueError(f"{field_name} must not contain whitespace")
    return normalized


def _token(value: object, *, field_name: str, maximum: int = 128) -> str:
    normalized = _opaque(value, field_name=field_name, maximum=maximum)
    if any(character not in "abcdefghijklmnopqrstuvwxyz0123456789._:-" for character in normalized):
        raise ValueError(f"{field_name} must be a lowercase budget token")
    return normalized


def _amounts(value: Mapping[str, Any], *, field_name: str) -> MappingProxyType:
    if not isinstance(value, Mapping):
        raise TypeError(f"{field_name} must be an object")
    if len(value) > MAX_BUDGET_DIMENSIONS:
        raise ValueError(f"{field_name} exceeds its dimension bound")
    normalized: dict[str, float] = {}
    allowed = {item.value for item in BudgetDimension}
    for key, amount in value.items():
        dimension = _token(key, field_name=f"{field_name}.dimension")
        if dimension not in allowed:
            raise ValueError(f"unsupported budget dimension {dimension!r}")
        normalized[dimension] = finite_number(amount, field_name=f"{field_name}.{dimension}", minimum=0.0)
    return MappingProxyType(dict(sorted(normalized.items())))


@dataclass(frozen=True)
class BudgetScope:
    """Opaque hierarchical scope identity; paths are never accepted."""

    scope_kind: str
    scope_id: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "scope_kind", _token(self.scope_kind, field_name="scope_kind"))
        object.__setattr__(self, "scope_id", _opaque(self.scope_id, field_name="scope_id"))

    def key(self) -> str:
        return f"{self.scope_kind}:{self.scope_id}"

    def to_dict(self) -> dict[str, str]:
        return {"scope_kind": self.scope_kind, "scope_id": self.scope_id}


@dataclass(frozen=True)
class BudgetLimit:
    """Soft/hard ceiling and platform enforceability for one dimension."""

    dimension: str
    soft_limit: float | None = None
    hard_limit: float | None = None
    enforcement: BudgetEnforcement | str = BudgetEnforcement.ENFORCED

    def __post_init__(self) -> None:
        object.__setattr__(self, "dimension", _token(self.dimension, field_name="dimension"))
        allowed = {item.value for item in BudgetDimension}
        if self.dimension not in allowed:
            raise ValueError(f"unsupported budget dimension {self.dimension!r}")
        for field_name in ("soft_limit", "hard_limit"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, finite_number(value, field_name=field_name, minimum=0.0))
        if self.soft_limit is not None and self.hard_limit is not None and self.soft_limit > self.hard_limit:
            raise ValueError("soft_limit cannot exceed hard_limit")
        enforcement = getattr(self.enforcement, "value", self.enforcement)
        if enforcement not in {item.value for item in BudgetEnforcement}:
            raise ValueError("unsupported budget enforcement")
        object.__setattr__(self, "enforcement", enforcement)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dimension": self.dimension,
            "soft_limit": self.soft_limit,
            "hard_limit": self.hard_limit,
            "enforcement": self.enforcement,
        }


@dataclass(frozen=True)
class BudgetPolicy:
    """One scope's configured limits and optional parent relationship."""

    scope: BudgetScope
    limits: tuple[BudgetLimit, ...]
    parent_scope: BudgetScope | None = None
    schema_version: str = BUDGET_SCHEMA_VERSION
    policy_digest: str = field(init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.scope, BudgetScope):
            raise TypeError("scope must be a BudgetScope")
        if self.parent_scope is not None and not isinstance(self.parent_scope, BudgetScope):
            raise TypeError("parent_scope must be a BudgetScope or None")
        if not isinstance(self.limits, (tuple, list)) or len(self.limits) > MAX_BUDGET_DIMENSIONS:
            raise ValueError("limits must contain a bounded tuple of BudgetLimit records")
        if any(not isinstance(item, BudgetLimit) for item in self.limits):
            raise TypeError("limits must contain BudgetLimit records")
        normalized = tuple(sorted(self.limits, key=lambda item: item.dimension))
        if len({item.dimension for item in normalized}) != len(normalized):
            raise ValueError("a policy cannot define duplicate dimension limits")
        object.__setattr__(self, "limits", normalized)
        if self.parent_scope == self.scope:
            raise ValueError("a budget scope cannot be its own parent")
        if self.schema_version != BUDGET_SCHEMA_VERSION:
            raise ValueError(f"unsupported budget policy schema {self.schema_version!r}")
        object.__setattr__(self, "policy_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "scope": self.scope.to_dict(),
            "parent_scope": self.parent_scope.to_dict() if self.parent_scope is not None else None,
            "limits": [item.to_dict() for item in self.limits],
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "policy_digest": self.policy_digest}

    def limit_for(self, dimension: str) -> BudgetLimit | None:
        return next((item for item in self.limits if item.dimension == dimension), None)


@dataclass(frozen=True)
class BudgetReservation:
    """Durable reservation and accounting record."""

    reservation_id: str
    idempotency_key: str
    owner_id: str
    operation_id: str
    scopes: tuple[BudgetScope, ...]
    requested: Mapping[str, float]
    state: BudgetReservationState | str
    reserved_at: datetime
    expires_at: datetime
    used: Mapping[str, float] = field(default_factory=dict)
    violation_code: str | None = None
    updated_at: datetime | None = None
    schema_version: str = BUDGET_SCHEMA_VERSION
    record_digest: str = ""

    def __post_init__(self) -> None:
        for field_name in ("reservation_id", "idempotency_key", "owner_id", "operation_id"):
            object.__setattr__(self, field_name, _opaque(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "reservation_id", sha256_digest(self.reservation_id, field_name="reservation_id"))
        if isinstance(self.scopes, (str, bytes)) or not isinstance(self.scopes, (tuple, list)):
            raise TypeError("scopes must be a tuple or list")
        if not self.scopes or len(self.scopes) > MAX_BUDGET_SCOPES:
            raise ValueError("scopes must contain a bounded non-empty hierarchy")
        if any(not isinstance(item, BudgetScope) for item in self.scopes):
            raise TypeError("scopes must contain BudgetScope records")
        keys = [item.key() for item in self.scopes]
        if len(set(keys)) != len(keys):
            raise ValueError("scopes must not repeat identities")
        object.__setattr__(self, "scopes", tuple(self.scopes))
        object.__setattr__(self, "requested", _amounts(self.requested, field_name="requested"))
        object.__setattr__(self, "used", _amounts(self.used, field_name="used"))
        state = getattr(self.state, "value", self.state)
        if state not in {item.value for item in BudgetReservationState}:
            raise ValueError("unsupported reservation state")
        object.__setattr__(self, "state", state)
        object.__setattr__(self, "reserved_at", aware_utc(self.reserved_at, field_name="reserved_at"))
        object.__setattr__(self, "expires_at", aware_utc(self.expires_at, field_name="expires_at"))
        if self.expires_at <= self.reserved_at:
            raise ValueError("expires_at must be after reserved_at")
        updated = self.updated_at or self.reserved_at
        object.__setattr__(self, "updated_at", aware_utc(updated, field_name="updated_at"))
        if self.updated_at < self.reserved_at:
            raise ValueError("updated_at cannot precede reserved_at")
        if self.violation_code is not None:
            object.__setattr__(self, "violation_code", _token(self.violation_code, field_name="violation_code"))
        if self.schema_version != BUDGET_SCHEMA_VERSION:
            raise ValueError(f"unsupported reservation schema {self.schema_version!r}")
        expected = document_digest(self._unsigned_dict())
        if self.record_digest:
            if sha256_digest(self.record_digest, field_name="record_digest") != expected:
                raise ValueError("reservation record_digest does not match evidence")
        else:
            object.__setattr__(self, "record_digest", expected)

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "reservation_id": self.reservation_id,
            "idempotency_key": self.idempotency_key,
            "owner_id": self.owner_id,
            "operation_id": self.operation_id,
            "scopes": [item.to_dict() for item in self.scopes],
            "requested": dict(self.requested),
            "state": self.state,
            "reserved_at": self.reserved_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "used": dict(self.used),
            "violation_code": self.violation_code,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}


@dataclass(frozen=True)
class BudgetDecision:
    """Typed admission/accounting result with explicit enforcement status."""

    allowed: bool
    status: str
    code: str
    reservation_id: str | None = None
    scope: BudgetScope | None = None
    dimension: str | None = None
    requested: float = 0.0
    reserved: float = 0.0
    used: float = 0.0
    soft_limit: float | None = None
    hard_limit: float | None = None
    enforcement: BudgetEnforcement | str = BudgetEnforcement.ENFORCED
    message: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.allowed, bool):
            raise TypeError("allowed must be boolean")
        object.__setattr__(self, "status", _token(self.status, field_name="budget_status"))
        object.__setattr__(self, "code", _token(self.code, field_name="budget_code"))
        if self.reservation_id is not None:
            object.__setattr__(self, "reservation_id", sha256_digest(self.reservation_id, field_name="reservation_id"))
        if self.dimension is not None:
            object.__setattr__(self, "dimension", _token(self.dimension, field_name="dimension"))
        for field_name in ("requested", "reserved", "used"):
            object.__setattr__(self, field_name, finite_number(getattr(self, field_name), field_name=field_name, minimum=0.0))
        for field_name in ("soft_limit", "hard_limit"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, finite_number(value, field_name=field_name, minimum=0.0))
        enforcement = getattr(self.enforcement, "value", self.enforcement)
        if enforcement not in {item.value for item in BudgetEnforcement}:
            raise ValueError("unsupported budget enforcement")
        object.__setattr__(self, "enforcement", enforcement)
        object.__setattr__(self, "message", bounded_text(self.message or "unspecified", field_name="budget_message", maximum=512))

    @property
    def exceeded(self) -> bool:
        return self.status in {"hard_exceeded", "usage_exceeded"}

    @property
    def unenforceable(self) -> bool:
        return self.enforcement == BudgetEnforcement.UNAVAILABLE.value

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "status": self.status,
            "code": self.code,
            "reservation_id": self.reservation_id,
            "scope": self.scope.to_dict() if self.scope else None,
            "dimension": self.dimension,
            "requested": self.requested,
            "reserved": self.reserved,
            "used": self.used,
            "soft_limit": self.soft_limit,
            "hard_limit": self.hard_limit,
            "enforcement": self.enforcement,
            "message": self.message,
        }


@dataclass(frozen=True)
class BudgetScopeStatus:
    """Current counters and limits for one scoped dimension."""

    scope: BudgetScope
    dimension: str
    soft_limit: float | None
    hard_limit: float | None
    reserved: float
    used: float
    enforcement: BudgetEnforcement | str
    reservation_count: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "dimension", _token(self.dimension, field_name="dimension"))
        for field_name in ("reserved", "used"):
            object.__setattr__(self, field_name, finite_number(getattr(self, field_name), field_name=field_name, minimum=0.0))
        object.__setattr__(self, "reservation_count", nonnegative_integer(self.reservation_count, field_name="reservation_count"))
        enforcement = getattr(self.enforcement, "value", self.enforcement)
        if enforcement not in {item.value for item in BudgetEnforcement}:
            raise ValueError("unsupported budget enforcement")
        object.__setattr__(self, "enforcement", enforcement)

    @property
    def exceeded(self) -> bool:
        return self.hard_limit is not None and self.used > self.hard_limit

    @property
    def unenforceable(self) -> bool:
        return self.enforcement == BudgetEnforcement.UNAVAILABLE.value

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope.to_dict(),
            "dimension": self.dimension,
            "soft_limit": self.soft_limit,
            "hard_limit": self.hard_limit,
            "reserved": self.reserved,
            "used": self.used,
            "enforcement": self.enforcement,
            "reservation_count": self.reservation_count,
            "exceeded": self.exceeded,
            "unenforceable": self.unenforceable,
        }


@dataclass(frozen=True)
class BudgetReconciliation:
    """Restart reconciliation evidence."""

    expired: int
    abandoned: int
    still_active: int
    reconciled_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        for field_name in ("expired", "abandoned", "still_active"):
            object.__setattr__(self, field_name, nonnegative_integer(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "reconciled_at", aware_utc(self.reconciled_at, field_name="reconciled_at"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "expired": self.expired,
            "abandoned": self.abandoned,
            "still_active": self.still_active,
            "reconciled_at": self.reconciled_at.isoformat(),
        }


class ResourceBudgetHandle:
    """Least-authority reservation/accounting handle for one scope chain."""

    def __init__(self, manager: "ResourceBudgetManager", scopes: tuple[BudgetScope, ...], owner_id: str, operation_id: str) -> None:
        self._manager = manager
        self._scopes = scopes
        self._owner_id = owner_id
        self._operation_id = operation_id

    @property
    def scopes(self) -> tuple[BudgetScope, ...]:
        return self._scopes

    @property
    def owner_id(self) -> str:
        return self._owner_id

    @property
    def operation_id(self) -> str:
        return self._operation_id

    async def reserve(
        self,
        requested: Mapping[str, float],
        *,
        idempotency_key: str,
        ttl_seconds: int = 300,
    ) -> BudgetDecision:
        return await self._manager.reserve(
            self._scopes,
            owner_id=self._owner_id,
            operation_id=self._operation_id,
            requested=requested,
            idempotency_key=idempotency_key,
            ttl_seconds=ttl_seconds,
        )

    async def commit(self, reservation_id: str, used: Mapping[str, float]) -> BudgetDecision:
        return await self._manager.commit(reservation_id, owner_id=self._owner_id, used=used)

    async def release(self, reservation_id: str) -> BudgetDecision:
        return await self._manager.release(reservation_id, owner_id=self._owner_id)


class ResourceBudgetManager:
    """One durable authority for hierarchical reservations and usage."""

    def __init__(self, state_store: Any, *, clock: Callable[[], datetime] | None = None) -> None:
        self._store = state_store
        self._clock = clock or (lambda: datetime.now(UTC))
        self._policies: dict[str, BudgetPolicy] = {}

    async def register_policy(self, policy: BudgetPolicy) -> BudgetPolicy:
        if not isinstance(policy, BudgetPolicy):
            raise TypeError("policy must be a BudgetPolicy")
        async with self._store.transaction() as transaction:
            persisted = await self._store.resource_budgets.upsert_policy(policy, transaction=transaction)
        self._policies[policy.scope.key()] = persisted
        return persisted

    async def load_policies(self) -> tuple[BudgetPolicy, ...]:
        policies = tuple(await self._store.resource_budgets.list_policies())
        self._policies = {item.scope.key(): item for item in policies}
        return policies

    def handle(
        self,
        scopes: tuple[BudgetScope, ...] | list[BudgetScope],
        *,
        owner_id: str,
        operation_id: str,
    ) -> ResourceBudgetHandle:
        normalized = self._validate_scopes(scopes)
        return ResourceBudgetHandle(
            self,
            normalized,
            _opaque(owner_id, field_name="owner_id"),
            _opaque(operation_id, field_name="operation_id"),
        )

    async def reserve(
        self,
        scopes: tuple[BudgetScope, ...] | list[BudgetScope],
        *,
        owner_id: str,
        operation_id: str,
        requested: Mapping[str, float],
        idempotency_key: str,
        ttl_seconds: int = 300,
    ) -> BudgetDecision:
        normalized_scopes = self._validate_scopes(scopes)
        owner_id = _opaque(owner_id, field_name="owner_id")
        operation_id = _opaque(operation_id, field_name="operation_id")
        idempotency_key = _opaque(idempotency_key, field_name="idempotency_key")
        normalized_requested = dict(_amounts(requested, field_name="requested"))
        if not normalized_requested:
            raise ValueError("requested budget must contain at least one dimension")
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not 0 < ttl_seconds <= MAX_BUDGET_RESERVATION_SECONDS:
            raise ValueError("ttl_seconds exceeds the reservation bound")
        policies = await self._resolve_policies(normalized_scopes)
        reservation_id = document_digest({"schema_version": BUDGET_SCHEMA_VERSION, "idempotency_key": idempotency_key})
        reserved_at = self._now()
        reservation = BudgetReservation(
            reservation_id=reservation_id,
            idempotency_key=idempotency_key,
            owner_id=owner_id,
            operation_id=operation_id,
            scopes=normalized_scopes,
            requested=normalized_requested,
            state=BudgetReservationState.ACTIVE,
            reserved_at=reserved_at,
            expires_at=reserved_at + timedelta(seconds=ttl_seconds),
        )
        async with self._store.transaction() as transaction:
            return await self._store.resource_budgets.reserve(
                reservation,
                policies=policies,
                transaction=transaction,
            )

    async def commit(self, reservation_id: str, *, owner_id: str, used: Mapping[str, float]) -> BudgetDecision:
        reservation_id = sha256_digest(reservation_id, field_name="reservation_id")
        owner_id = _opaque(owner_id, field_name="owner_id")
        normalized_used = dict(_amounts(used, field_name="used"))
        async with self._store.transaction() as transaction:
            return await self._store.resource_budgets.commit(
                reservation_id,
                owner_id=owner_id,
                used=normalized_used,
                now=self._now(),
                transaction=transaction,
            )

    async def release(self, reservation_id: str, *, owner_id: str) -> BudgetDecision:
        reservation_id = sha256_digest(reservation_id, field_name="reservation_id")
        owner_id = _opaque(owner_id, field_name="owner_id")
        async with self._store.transaction() as transaction:
            return await self._store.resource_budgets.release(
                reservation_id,
                owner_id=owner_id,
                now=self._now(),
                transaction=transaction,
            )

    async def reconcile(self, *, live_owner_ids: set[str] | frozenset[str] = frozenset(), now: datetime | None = None) -> BudgetReconciliation:
        if not isinstance(live_owner_ids, (set, frozenset)):
            raise TypeError("live_owner_ids must be a set or frozenset")
        owners = frozenset(_opaque(item, field_name="live_owner_id") for item in live_owner_ids)
        async with self._store.transaction() as transaction:
            result = await self._store.resource_budgets.reconcile(
                live_owner_ids=owners,
                now=now or self._now(),
                transaction=transaction,
            )
        return result

    async def status(self, scopes: tuple[BudgetScope, ...] | list[BudgetScope], *, limit: int = 1000) -> tuple[BudgetScopeStatus, ...]:
        normalized = self._validate_scopes(scopes)
        return tuple(await self._store.resource_budgets.status(normalized, limit=limit))

    async def _resolve_policies(self, scopes: tuple[BudgetScope, ...]) -> tuple[BudgetPolicy, ...]:
        policies: list[BudgetPolicy] = []
        for scope in scopes:
            policy = self._policies.get(scope.key())
            if policy is None:
                policy = await self._store.resource_budgets.get_policy(scope)
                if policy is not None:
                    self._policies[scope.key()] = policy
            if policy is None:
                raise ValueError(f"no budget policy is registered for {scope.key()}")
            policies.append(policy)
        for index, policy in enumerate(policies):
            expected_parent = policies[index - 1] if index else None
            if policy.parent_scope != (expected_parent.scope if expected_parent else None):
                raise ValueError("budget scope chain does not match persisted parent hierarchy")
        return tuple(policies)

    @staticmethod
    def _validate_scopes(scopes: tuple[BudgetScope, ...] | list[BudgetScope]) -> tuple[BudgetScope, ...]:
        if isinstance(scopes, (str, bytes)) or not isinstance(scopes, (tuple, list)):
            raise TypeError("scopes must be a tuple or list")
        normalized = tuple(scopes)
        if not normalized or len(normalized) > MAX_BUDGET_SCOPE_DEPTH:
            raise ValueError("scopes exceed the hierarchy bound")
        if any(not isinstance(item, BudgetScope) for item in normalized):
            raise TypeError("scopes must contain BudgetScope records")
        if len({item.key() for item in normalized}) != len(normalized):
            raise ValueError("scopes must not repeat identities")
        return normalized

    def _now(self) -> datetime:
        return aware_utc(self._clock(), field_name="clock")


__all__ = [
    "BUDGET_SCHEMA_VERSION",
    "MAX_BUDGET_DIMENSIONS",
    "MAX_BUDGET_SCOPE_DEPTH",
    "MAX_BUDGET_SCOPES",
    "BudgetDecision",
    "BudgetDimension",
    "BudgetEnforcement",
    "BudgetLimit",
    "BudgetPolicy",
    "BudgetReconciliation",
    "BudgetReservation",
    "BudgetScope",
    "BudgetScopeStatus",
    "ResourceBudgetHandle",
    "ResourceBudgetManager",
]
