"""SQLite persistence for the hierarchical resource-budget authority."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

from atlas.models.contracts import aware_utc, bounded_text, sha256_digest
from atlas.persistence.base import Transaction
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.persistence.sqlite_repositories import _connection_for_write
from atlas.resources import (
    BudgetDecision,
    BudgetEnforcement,
    BudgetLimit,
    BudgetPolicy,
    BudgetReconciliation,
    BudgetReservation,
    BudgetReservationState,
    BudgetScope,
    BudgetScopeStatus,
)


MAX_BUDGET_REPOSITORY_PAGE = 4096


def _timestamp(value: datetime) -> str:
    return aware_utc(value, field_name="timestamp").isoformat()


def _opaque(value: object, *, field_name: str, maximum: int = 512) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=maximum)
    if any(character.isspace() for character in normalized):
        raise ValueError(f"{field_name} must not contain whitespace")
    return normalized


def _page(value: object, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= MAX_BUDGET_REPOSITORY_PAGE:
        raise ValueError(f"{field_name} must be between 1 and {MAX_BUDGET_REPOSITORY_PAGE}")
    return value


def _policy_json(policy: BudgetPolicy) -> str:
    return json.dumps(
        [item.to_dict() for item in policy.limits],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _scope_json(scopes: tuple[BudgetScope, ...]) -> str:
    return json.dumps(
        [item.to_dict() for item in scopes],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _amounts_json(amounts: dict[str, float]) -> str:
    return json.dumps(amounts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _policy_from_row(row: sqlite3.Row) -> BudgetPolicy:
    try:
        parent = (
            BudgetScope(row["parent_scope_kind"], row["parent_scope_id"])
            if row["parent_scope_kind"] is not None
            else None
        )
        policy = BudgetPolicy(
            scope=BudgetScope(row["scope_kind"], row["scope_id"]),
            parent_scope=parent,
            limits=tuple(BudgetLimit(**item) for item in json.loads(row["limits_json"])),
            schema_version=row["schema_version"],
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise PersistenceError(
            PersistenceErrorCode.SCHEMA_MISMATCH,
            operation="resource_budget.policy_read",
            retryable=False,
            reason="persisted resource budget policy is malformed",
        ) from exc
    if policy.policy_digest != row["policy_digest"]:
        raise PersistenceError(
            PersistenceErrorCode.SCHEMA_MISMATCH,
            operation="resource_budget.policy_read",
            retryable=False,
            reason="persisted resource budget policy digest does not match its content",
        )
    return policy


def _reservation_from_row(row: sqlite3.Row) -> BudgetReservation:
    try:
        return BudgetReservation(
            reservation_id=row["reservation_id"],
            idempotency_key=row["idempotency_key"],
            owner_id=row["owner_id"],
            operation_id=row["operation_id"],
            scopes=tuple(BudgetScope(item["scope_kind"], item["scope_id"]) for item in json.loads(row["scopes_json"])),
            requested=json.loads(row["requested_json"]),
            state=row["state"],
            reserved_at=datetime.fromisoformat(row["reserved_at"]),
            expires_at=datetime.fromisoformat(row["expires_at"]),
            used=json.loads(row["used_json"]),
            violation_code=row["violation_code"],
            updated_at=datetime.fromisoformat(row["updated_at"]),
            schema_version=row["schema_version"],
            record_digest=row["record_digest"],
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise PersistenceError(
            PersistenceErrorCode.SCHEMA_MISMATCH,
            operation="resource_budget.reservation_read",
            retryable=False,
            reason="persisted resource budget reservation is malformed",
        ) from exc


class SQLiteResourceBudgetRepository:
    """Own atomic reservation accounting and retained reservation evidence."""

    def __init__(self, store: Any) -> None:
        self._store = store

    async def upsert_policy(self, policy: BudgetPolicy, *, transaction: Transaction) -> BudgetPolicy:
        if not isinstance(policy, BudgetPolicy):
            raise TypeError("policy must be a BudgetPolicy")
        connection = _connection_for_write(transaction)
        existing = connection.execute(
            "SELECT * FROM atlas_resource_budget_policies WHERE scope_kind = ? AND scope_id = ?",
            (policy.scope.scope_kind, policy.scope.scope_id),
        ).fetchone()
        if existing is not None:
            current = _policy_from_row(existing)
            if current != policy:
                raise PersistenceError(
                    PersistenceErrorCode.CONSTRAINT,
                    operation="resource_budget.policy_upsert",
                    retryable=False,
                    reason="budget policy identity already has conflicting configuration",
                )
            self._ensure_policy_state(connection, policy, updated_at=datetime.now(UTC))
            return current
        now = _timestamp(datetime.now(UTC))
        try:
            connection.execute(
                """
                INSERT INTO atlas_resource_budget_policies
                    (scope_kind, scope_id, parent_scope_kind, parent_scope_id,
                     limits_json, schema_version, policy_digest, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    policy.scope.scope_kind,
                    policy.scope.scope_id,
                    policy.parent_scope.scope_kind if policy.parent_scope else None,
                    policy.parent_scope.scope_id if policy.parent_scope else None,
                    _policy_json(policy),
                    policy.schema_version,
                    policy.policy_digest,
                    now,
                ),
            )
            self._ensure_policy_state(connection, policy, updated_at=datetime.fromisoformat(now))
        except sqlite3.IntegrityError as exc:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="resource_budget.policy_upsert",
                retryable=False,
                reason="budget policy parent or identity conflicts with retained state",
            ) from exc
        return policy

    async def get_policy(self, scope: BudgetScope) -> BudgetPolicy | None:
        if not isinstance(scope, BudgetScope):
            raise TypeError("scope must be a BudgetScope")
        row = self._store._read_connection().execute(
            "SELECT * FROM atlas_resource_budget_policies WHERE scope_kind = ? AND scope_id = ?",
            (scope.scope_kind, scope.scope_id),
        ).fetchone()
        return None if row is None else _policy_from_row(row)

    async def list_policies(self) -> list[BudgetPolicy]:
        rows = self._store._read_connection().execute(
            "SELECT * FROM atlas_resource_budget_policies ORDER BY scope_kind, scope_id"
        ).fetchall()
        return [_policy_from_row(row) for row in rows]

    async def reserve(
        self,
        reservation: BudgetReservation,
        *,
        policies: tuple[BudgetPolicy, ...],
        transaction: Transaction,
    ) -> BudgetDecision:
        if not isinstance(reservation, BudgetReservation):
            raise TypeError("reservation must be a BudgetReservation")
        connection = _connection_for_write(transaction)
        existing = connection.execute(
            "SELECT * FROM atlas_resource_budget_reservations WHERE idempotency_key = ?",
            (reservation.idempotency_key,),
        ).fetchone()
        if existing is not None:
            current = _reservation_from_row(existing)
            if not self._same_reservation_identity(current, reservation):
                raise PersistenceError(
                    PersistenceErrorCode.CONSTRAINT,
                    operation="resource_budget.reserve",
                    retryable=False,
                    reason="reservation idempotency key has conflicting identity",
                )
            return self._existing_decision(current)
        self._validate_policy_chain(reservation.scopes, policies)
        observations: list[tuple[BudgetScope, str, sqlite3.Row | None, BudgetLimit | None, float]] = []
        hard_failure: tuple[BudgetScope, str, sqlite3.Row | None, BudgetLimit | None, float] | None = None
        warning: tuple[str, str, BudgetScope | None, str | None, BudgetLimit | None, float, float] | None = None
        for policy in policies:
            for dimension, amount in reservation.requested.items():
                limit = policy.limit_for(dimension)
                row = self._state_row(connection, policy.scope, dimension)
                current_reserved = 0.0 if row is None else float(row["reserved"])
                current_used = 0.0 if row is None else float(row["used"])
                projected = current_reserved + amount
                if not self._is_capacity_dimension(dimension):
                    projected += current_used
                observation = (policy.scope, dimension, row, limit, projected)
                observations.append(observation)
                if limit is None:
                    warning = warning or (
                        "unenforceable",
                        "dimension_not_configured",
                        policy.scope,
                        dimension,
                        None,
                        amount,
                        current_reserved,
                    )
                    continue
                if limit.hard_limit is not None and projected > limit.hard_limit:
                    if limit.enforcement == BudgetEnforcement.ENFORCED.value:
                        hard_failure = observation
                        break
                    warning = warning or (
                        "unenforceable" if limit.enforcement == BudgetEnforcement.UNAVAILABLE.value else "soft_warning",
                        "hard_limit_not_enforced" if limit.enforcement != BudgetEnforcement.ENFORCED.value else "hard_limit_exceeded",
                        policy.scope,
                        dimension,
                        limit,
                        amount,
                        current_reserved,
                    )
                elif limit.soft_limit is not None and projected > limit.soft_limit:
                    warning = warning or (
                        "unenforceable" if limit.enforcement == BudgetEnforcement.UNAVAILABLE.value else "soft_warning",
                        "soft_limit_exceeded",
                        policy.scope,
                        dimension,
                        limit,
                        amount,
                        current_reserved,
                    )
            if hard_failure is not None:
                break
        if hard_failure is not None:
            scope, dimension, row, limit, projected = hard_failure
            return BudgetDecision(
                allowed=False,
                status="rejected",
                code="hard_limit_exceeded",
                reservation_id=reservation.reservation_id,
                scope=scope,
                dimension=dimension,
                requested=reservation.requested[dimension],
                reserved=0.0 if row is None else float(row["reserved"]),
                used=0.0 if row is None else float(row["used"]),
                soft_limit=limit.soft_limit if limit else None,
                hard_limit=limit.hard_limit if limit else None,
                enforcement=limit.enforcement if limit else BudgetEnforcement.UNAVAILABLE,
                message="reservation would exceed an enforced hard limit",
            )
        now = reservation.reserved_at
        try:
            for scope, dimension, row, limit, _ in observations:
                self._ensure_state_row(connection, scope, dimension, limit=limit, updated_at=now)
                connection.execute(
                    """
                    UPDATE atlas_resource_budget_state
                    SET reserved = reserved + ?, reservation_count = reservation_count + 1,
                        updated_at = ?, version = version + 1
                    WHERE scope_kind = ? AND scope_id = ? AND dimension = ?
                    """,
                    (reservation.requested[dimension], _timestamp(now), scope.scope_kind, scope.scope_id, dimension),
                )
            connection.execute(
                """
                INSERT INTO atlas_resource_budget_reservations
                    (reservation_id, idempotency_key, owner_id, operation_id, scopes_json,
                     requested_json, state, reserved_at, expires_at, used_json,
                     violation_code, updated_at, schema_version, record_digest)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    reservation.reservation_id,
                    reservation.idempotency_key,
                    reservation.owner_id,
                    reservation.operation_id,
                    _scope_json(reservation.scopes),
                    _amounts_json(dict(reservation.requested)),
                    reservation.state,
                    _timestamp(reservation.reserved_at),
                    _timestamp(reservation.expires_at),
                    _amounts_json(dict(reservation.used)),
                    reservation.violation_code,
                    _timestamp(reservation.updated_at),
                    reservation.schema_version,
                    reservation.record_digest,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise PersistenceError(
                PersistenceErrorCode.CONSTRAINT,
                operation="resource_budget.reserve",
                retryable=False,
                reason="resource reservation could not be persisted",
            ) from exc
        if warning is None:
            return BudgetDecision(
                allowed=True,
                status="reserved",
                code="reserved",
                reservation_id=reservation.reservation_id,
                message="resource reservation accepted",
            )
        status, code, scope, dimension, limit, amount, current_reserved = warning
        return BudgetDecision(
            allowed=True,
            status=status,
            code=code,
            reservation_id=reservation.reservation_id,
            scope=scope,
            dimension=dimension,
            requested=amount,
            reserved=current_reserved,
            soft_limit=limit.soft_limit if limit else None,
            hard_limit=limit.hard_limit if limit else None,
            enforcement=limit.enforcement if limit else BudgetEnforcement.UNAVAILABLE,
            message="reservation accepted with a budget enforcement warning",
        )

    async def commit(
        self,
        reservation_id: str,
        *,
        owner_id: str,
        used: dict[str, float],
        now: datetime,
        transaction: Transaction,
    ) -> BudgetDecision:
        reservation_id = sha256_digest(reservation_id, field_name="reservation_id")
        owner_id = _opaque(owner_id, field_name="owner_id", maximum=256)
        now = aware_utc(now, field_name="now")
        connection = _connection_for_write(transaction)
        row = connection.execute(
            "SELECT * FROM atlas_resource_budget_reservations WHERE reservation_id = ?",
            (reservation_id,),
        ).fetchone()
        if row is None:
            return BudgetDecision(allowed=False, status="rejected", code="reservation_not_found", message="reservation was not found")
        reservation = _reservation_from_row(row)
        self._assert_owner(reservation, owner_id)
        if reservation.state != BudgetReservationState.ACTIVE.value:
            return self._existing_decision(reservation)
        if reservation.expires_at <= now:
            self._decrement_reserved(connection, reservation, now=now)
            self._replace_reservation(connection, reservation, state=BudgetReservationState.EXPIRED.value, updated_at=now)
            return BudgetDecision(
                allowed=False,
                status="rejected",
                code="reservation_expired",
                reservation_id=reservation.reservation_id,
                message="reservation expired before usage was committed",
            )
        if any(dimension not in reservation.requested for dimension in used):
            return BudgetDecision(
                allowed=False,
                status="rejected",
                code="usage_dimension_not_reserved",
                reservation_id=reservation.reservation_id,
                message="usage contains a dimension that was not reserved",
            )
        normalized_used = {dimension: float(amount) for dimension, amount in used.items()}
        self._decrement_reserved(connection, reservation, now=now)
        selected: tuple[str, str, BudgetScope, str, BudgetLimit | None, float, float] | None = None
        exceeded = False
        for scope in reservation.scopes:
            policy = await self._policy_for_scope(connection, scope)
            for dimension, requested in reservation.requested.items():
                amount = normalized_used.get(dimension, 0.0)
                accounted_amount = 0.0 if self._is_capacity_dimension(dimension) else amount
                self._increment_used(connection, scope, dimension, amount=accounted_amount, now=now)
                limit = policy.limit_for(dimension)
                state_row = self._state_row(connection, scope, dimension)
                current_used = 0.0 if state_row is None else float(state_row["used"])
                if limit is not None and limit.hard_limit is not None and current_used > limit.hard_limit:
                    if limit.enforcement == BudgetEnforcement.ENFORCED.value:
                        exceeded = True
                        selected = selected or ("usage_exceeded", "usage_exceeded", scope, dimension, limit, amount, current_used)
                    elif limit.enforcement == BudgetEnforcement.UNAVAILABLE.value:
                        selected = selected or ("unenforceable", "usage_not_enforced", scope, dimension, limit, amount, current_used)
                elif limit is not None and limit.soft_limit is not None and current_used > limit.soft_limit:
                    selected = selected or ("soft_warning", "soft_limit_exceeded", scope, dimension, limit, amount, current_used)
        final_state = BudgetReservationState.EXCEEDED.value if exceeded else BudgetReservationState.COMMITTED.value
        violation_code = selected[1] if selected else None
        self._replace_reservation(
            connection,
            reservation,
            state=final_state,
            used=normalized_used,
            violation_code=violation_code,
            updated_at=now,
        )
        if selected is None:
            return BudgetDecision(
                allowed=True,
                status="committed",
                code="committed",
                reservation_id=reservation.reservation_id,
                message="resource usage committed",
            )
        status, code, scope, dimension, limit, amount, current_used = selected
        return BudgetDecision(
            allowed=not exceeded,
            status=status,
            code=code,
            reservation_id=reservation.reservation_id,
            scope=scope,
            dimension=dimension,
            requested=reservation.requested[dimension],
            reserved=0.0,
            used=current_used,
            soft_limit=limit.soft_limit if limit else None,
            hard_limit=limit.hard_limit if limit else None,
            enforcement=limit.enforcement if limit else BudgetEnforcement.UNAVAILABLE,
            message="resource usage committed with an enforcement warning" if not exceeded else "resource usage exceeded an enforced hard limit",
        )

    async def release(self, reservation_id: str, *, owner_id: str, now: datetime, transaction: Transaction) -> BudgetDecision:
        reservation_id = sha256_digest(reservation_id, field_name="reservation_id")
        owner_id = _opaque(owner_id, field_name="owner_id", maximum=256)
        now = aware_utc(now, field_name="now")
        connection = _connection_for_write(transaction)
        row = connection.execute(
            "SELECT * FROM atlas_resource_budget_reservations WHERE reservation_id = ?",
            (reservation_id,),
        ).fetchone()
        if row is None:
            return BudgetDecision(allowed=False, status="rejected", code="reservation_not_found", message="reservation was not found")
        reservation = _reservation_from_row(row)
        self._assert_owner(reservation, owner_id)
        if reservation.state != BudgetReservationState.ACTIVE.value:
            return self._existing_decision(reservation)
        self._decrement_reserved(connection, reservation, now=now)
        self._replace_reservation(connection, reservation, state=BudgetReservationState.RELEASED.value, updated_at=now)
        return BudgetDecision(
            allowed=True,
            status="released",
            code="released",
            reservation_id=reservation.reservation_id,
            message="resource reservation released",
        )

    async def reconcile(
        self,
        *,
        live_owner_ids: frozenset[str],
        now: datetime,
        transaction: Transaction,
    ) -> BudgetReconciliation:
        now = aware_utc(now, field_name="now")
        connection = _connection_for_write(transaction)
        rows = connection.execute(
            "SELECT * FROM atlas_resource_budget_reservations WHERE state = 'active' ORDER BY reserved_at, reservation_id"
        ).fetchall()
        expired = 0
        abandoned = 0
        still_active = 0
        for row in rows:
            reservation = _reservation_from_row(row)
            if reservation.expires_at <= now:
                self._decrement_reserved(connection, reservation, now=now)
                self._replace_reservation(connection, reservation, state=BudgetReservationState.EXPIRED.value, updated_at=now)
                expired += 1
            elif reservation.owner_id not in live_owner_ids:
                self._decrement_reserved(connection, reservation, now=now)
                self._replace_reservation(connection, reservation, state=BudgetReservationState.ABANDONED.value, updated_at=now)
                abandoned += 1
            else:
                still_active += 1
        return BudgetReconciliation(expired=expired, abandoned=abandoned, still_active=still_active, reconciled_at=now)

    async def status(self, scopes: tuple[BudgetScope, ...], *, limit: int = 1000) -> list[BudgetScopeStatus]:
        page_size = _page(limit, field_name="limit")
        if not scopes:
            raise ValueError("status requires at least one scope")
        connection = self._store._read_connection()
        statuses: list[BudgetScopeStatus] = []
        for scope in scopes:
            rows = connection.execute(
                """
                SELECT dimension, soft_limit, hard_limit, reserved, used, enforcement, reservation_count
                FROM atlas_resource_budget_state
                WHERE scope_kind = ? AND scope_id = ?
                ORDER BY dimension
                LIMIT ?
                """,
                (scope.scope_kind, scope.scope_id, page_size),
            ).fetchall()
            statuses.extend(
                BudgetScopeStatus(
                    scope=scope,
                    dimension=row["dimension"],
                    soft_limit=row["soft_limit"],
                    hard_limit=row["hard_limit"],
                    reserved=row["reserved"],
                    used=row["used"],
                    enforcement=row["enforcement"],
                    reservation_count=row["reservation_count"],
                )
                for row in rows
            )
        return statuses

    @staticmethod
    def _same_reservation_identity(left: BudgetReservation, right: BudgetReservation) -> bool:
        return (
            left.reservation_id == right.reservation_id
            and left.owner_id == right.owner_id
            and left.operation_id == right.operation_id
            and left.scopes == right.scopes
            and dict(left.requested) == dict(right.requested)
        )

    @staticmethod
    def _validate_policy_chain(scopes: tuple[BudgetScope, ...], policies: tuple[BudgetPolicy, ...]) -> None:
        if len(scopes) != len(policies) or any(scope != policy.scope for scope, policy in zip(scopes, policies, strict=True)):
            raise ValueError("budget policy chain does not match reservation scopes")
        for index, policy in enumerate(policies):
            expected_parent = policies[index - 1].scope if index else None
            if policy.parent_scope != expected_parent:
                raise ValueError("budget policy chain does not match persisted parent hierarchy")

    @staticmethod
    def _assert_owner(reservation: BudgetReservation, owner_id: str) -> None:
        if reservation.owner_id != owner_id:
            raise PermissionError("resource budget reservation is owned by another actor")

    @staticmethod
    def _is_capacity_dimension(dimension: str) -> bool:
        """Capacity dimensions are released at completion, unlike consumables."""

        return dimension in {"memory_bytes", "temp_bytes", "processes", "concurrency"}

    @staticmethod
    def _existing_decision(reservation: BudgetReservation) -> BudgetDecision:
        statuses = {
            BudgetReservationState.ACTIVE.value: (True, "reserved", "already_reserved"),
            BudgetReservationState.COMMITTED.value: (True, "committed", "already_committed"),
            BudgetReservationState.EXCEEDED.value: (False, "usage_exceeded", "already_exceeded"),
            BudgetReservationState.RELEASED.value: (False, "released", "already_released"),
            BudgetReservationState.EXPIRED.value: (False, "expired", "already_expired"),
            BudgetReservationState.ABANDONED.value: (False, "abandoned", "already_abandoned"),
        }
        allowed, status, code = statuses[reservation.state]
        return BudgetDecision(
            allowed=allowed,
            status=status,
            code=code,
            reservation_id=reservation.reservation_id,
            message="idempotent reservation replay",
        )

    @staticmethod
    def _state_row(connection: sqlite3.Connection, scope: BudgetScope, dimension: str) -> sqlite3.Row | None:
        return connection.execute(
            "SELECT * FROM atlas_resource_budget_state WHERE scope_kind = ? AND scope_id = ? AND dimension = ?",
            (scope.scope_kind, scope.scope_id, dimension),
        ).fetchone()

    @staticmethod
    def _ensure_state_row(
        connection: sqlite3.Connection,
        scope: BudgetScope,
        dimension: str,
        *,
        limit: BudgetLimit | None,
        updated_at: datetime,
    ) -> None:
        connection.execute(
            """
            INSERT INTO atlas_resource_budget_state
                (scope_kind, scope_id, dimension, soft_limit, hard_limit, enforcement,
                 reserved, used, reservation_count, updated_at, version)
            VALUES (?, ?, ?, ?, ?, ?, 0, 0, 0, ?, 0)
            ON CONFLICT(scope_kind, scope_id, dimension) DO NOTHING
            """,
            (
                scope.scope_kind,
                scope.scope_id,
                dimension,
                limit.soft_limit if limit else None,
                limit.hard_limit if limit else None,
                limit.enforcement if limit else BudgetEnforcement.UNAVAILABLE.value,
                _timestamp(updated_at),
            ),
        )

    def _ensure_policy_state(self, connection: sqlite3.Connection, policy: BudgetPolicy, *, updated_at: datetime) -> None:
        for limit in policy.limits:
            self._ensure_state_row(connection, policy.scope, limit.dimension, limit=limit, updated_at=updated_at)

    async def _policy_for_scope(self, connection: sqlite3.Connection, scope: BudgetScope) -> BudgetPolicy:
        row = connection.execute(
            "SELECT * FROM atlas_resource_budget_policies WHERE scope_kind = ? AND scope_id = ?",
            (scope.scope_kind, scope.scope_id),
        ).fetchone()
        if row is None:
            raise PersistenceError(
                PersistenceErrorCode.SCHEMA_MISMATCH,
                operation="resource_budget.commit",
                retryable=False,
                reason="reservation references a missing budget policy",
            )
        return _policy_from_row(row)

    @staticmethod
    def _increment_used(connection: sqlite3.Connection, scope: BudgetScope, dimension: str, *, amount: float, now: datetime) -> None:
        connection.execute(
            """
            UPDATE atlas_resource_budget_state
            SET used = used + ?, updated_at = ?, version = version + 1
            WHERE scope_kind = ? AND scope_id = ? AND dimension = ?
            """,
            (amount, _timestamp(now), scope.scope_kind, scope.scope_id, dimension),
        )

    def _decrement_reserved(self, connection: sqlite3.Connection, reservation: BudgetReservation, *, now: datetime) -> None:
        for scope in reservation.scopes:
            for dimension, amount in reservation.requested.items():
                row = self._state_row(connection, scope, dimension)
                if row is None or float(row["reserved"]) + 1e-9 < amount:
                    raise PersistenceError(
                        PersistenceErrorCode.SCHEMA_MISMATCH,
                        operation="resource_budget.accounting",
                        retryable=False,
                        reason="resource reservation counters are inconsistent",
                    )
                connection.execute(
                    """
                    UPDATE atlas_resource_budget_state
                    SET reserved = reserved - ?, reservation_count = reservation_count - 1,
                        updated_at = ?, version = version + 1
                    WHERE scope_kind = ? AND scope_id = ? AND dimension = ?
                    """,
                    (amount, _timestamp(now), scope.scope_kind, scope.scope_id, dimension),
                )

    @staticmethod
    def _replace_reservation(
        connection: sqlite3.Connection,
        reservation: BudgetReservation,
        *,
        state: str,
        updated_at: datetime,
        used: dict[str, float] | None = None,
        violation_code: str | None = None,
    ) -> BudgetReservation:
        updated = BudgetReservation(
            reservation_id=reservation.reservation_id,
            idempotency_key=reservation.idempotency_key,
            owner_id=reservation.owner_id,
            operation_id=reservation.operation_id,
            scopes=reservation.scopes,
            requested=reservation.requested,
            state=state,
            reserved_at=reservation.reserved_at,
            expires_at=reservation.expires_at,
            used=reservation.used if used is None else used,
            violation_code=violation_code,
            updated_at=updated_at,
            schema_version=reservation.schema_version,
            record_digest="",
        )
        connection.execute(
            """
            UPDATE atlas_resource_budget_reservations
            SET state = ?, used_json = ?, violation_code = ?, updated_at = ?, record_digest = ?
            WHERE reservation_id = ? AND state = 'active'
            """,
            (
                updated.state,
                _amounts_json(dict(updated.used)),
                updated.violation_code,
                _timestamp(updated.updated_at),
                updated.record_digest,
                updated.reservation_id,
            ),
        )
        return updated


__all__ = ["SQLiteResourceBudgetRepository"]
