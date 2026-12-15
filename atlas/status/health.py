"""Deterministic liveness, readiness, and dependency health contracts.

Health is an operator projection, not a lifecycle authority.  The evaluator
only performs bounded reads through the :class:`StateStore` boundary and
never repairs, claims, migrates, or otherwise mutates durable state.
"""

from __future__ import annotations

import hashlib
import inspect
import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from atlas.models.contracts import aware_utc, bounded_text, document_digest, json_safe
from atlas.persistence.base import StateStore
from atlas.persistence.migrations import DEFAULT_MIGRATION_RUNNER
from atlas.telemetry.redaction import Redactor


HEALTH_SCHEMA_VERSION = "atlas-health/v1"
HEALTH_REASON_CATALOG_VERSION = "1.0"
_MAX_CHECKS = 64
_MAX_OBSERVED_ITEMS = 32
_HEALTH_PROBE_OWNER = "atlas.health.probe"


class HealthStatus(str, Enum):
    """Stable status values used by health and readiness consumers."""

    HEALTHY = "healthy"
    DEGRADED = "degraded"
    FAILED = "failed"
    UNKNOWN = "unknown"


def _single_line(value: object, *, field_name: str, maximum: int = 256) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=maximum)
    if any(character in normalized for character in "\r\n"):
        raise ValueError(f"{field_name} must be single-line text")
    return normalized


def _exception_facts(exc: BaseException) -> dict[str, str]:
    """Return bounded exception identity without retaining exception text."""

    type_name = f"{type(exc).__module__}.{type(exc).__qualname__}"
    return {
        "exception_type": _single_line(type_name, field_name="exception_type", maximum=160),
        "exception_digest": hashlib.sha256(
            (str(exc) or type_name).encode("utf-8", errors="replace")
        ).hexdigest(),
    }


def _redacted_observed(value: Mapping[str, Any], redactor: Redactor) -> dict[str, Any]:
    """Keep health observations JSON-shaped and safe for operator export."""

    redacted = redactor.redact_value(value, field_name="health_observed")
    if not isinstance(redacted, dict):
        return {"observation": "unavailable"}
    bounded = dict(list(redacted.items())[:_MAX_OBSERVED_ITEMS])
    try:
        safe = json_safe(bounded, path="health.observed")
    except ValueError:
        return {"observation": "unavailable"}
    return safe if isinstance(safe, dict) else {"observation": "unavailable"}


@dataclass(frozen=True)
class HealthCheck:
    """One bounded health observation with a stable failure contract."""

    name: str
    status: HealthStatus | str
    required: bool
    reason_code: str
    recovery_action: str
    observed: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _single_line(self.name, field_name="health check name"))
        object.__setattr__(self, "status", HealthStatus(self.status))
        if not isinstance(self.required, bool):
            raise TypeError("health check required must be a boolean")
        object.__setattr__(self, "reason_code", _single_line(self.reason_code, field_name="health reason code"))
        object.__setattr__(self, "recovery_action", _single_line(self.recovery_action, field_name="health recovery action", maximum=512))
        if not isinstance(self.observed, Mapping):
            raise TypeError("health observations must be a mapping")
        object.__setattr__(self, "observed", dict(self.observed))

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status.value,
            "required": self.required,
            "reason_code": self.reason_code,
            "recovery_action": self.recovery_action,
            "observed": dict(self.observed),
        }


@dataclass(frozen=True)
class HealthReport:
    """Versioned service health report.

    ``report_digest`` intentionally excludes ``evaluated_at``.  Two reports
    over the same authoritative state therefore have the same semantic
    digest even though their observation timestamps differ.
    """

    liveness: bool
    readiness: bool
    checks: tuple[HealthCheck, ...]
    evaluated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: str = HEALTH_SCHEMA_VERSION
    reason_catalog_version: str = HEALTH_REASON_CATALOG_VERSION
    report_digest: str = field(init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.liveness, bool) or not isinstance(self.readiness, bool):
            raise TypeError("health liveness and readiness must be booleans")
        if not isinstance(self.checks, (tuple, list)) or len(self.checks) > _MAX_CHECKS:
            raise ValueError("health report contains too many checks")
        if any(not isinstance(item, HealthCheck) for item in self.checks):
            raise TypeError("health report checks must be HealthCheck records")
        ordered = tuple(sorted(self.checks, key=lambda item: item.name))
        object.__setattr__(self, "checks", ordered)
        object.__setattr__(self, "evaluated_at", aware_utc(self.evaluated_at, field_name="health.evaluated_at"))
        if self.schema_version != HEALTH_SCHEMA_VERSION:
            raise ValueError(f"unsupported health schema {self.schema_version!r}")
        if self.reason_catalog_version != HEALTH_REASON_CATALOG_VERSION:
            raise ValueError(f"unsupported health reason catalog {self.reason_catalog_version!r}")
        object.__setattr__(self, "report_digest", document_digest(self._semantic_dict()))

    def _semantic_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "reason_catalog_version": self.reason_catalog_version,
            "liveness": self.liveness,
            "readiness": self.readiness,
            "checks": [item.to_dict() for item in self.checks],
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            **self._semantic_dict(),
            "evaluated_at": self.evaluated_at.isoformat(),
            "report_digest": self.report_digest,
        }

    @property
    def failed_checks(self) -> tuple[HealthCheck, ...]:
        return tuple(item for item in self.checks if item.status is HealthStatus.FAILED)

    @property
    def degraded_checks(self) -> tuple[HealthCheck, ...]:
        return tuple(
            item for item in self.checks if item.status in {HealthStatus.DEGRADED, HealthStatus.UNKNOWN}
        )


DependencyProbe = Callable[[], Awaitable[Mapping[str, Any]] | Mapping[str, Any]]


class HealthEvaluator:
    """Evaluate local health using read-only, bounded dependency probes."""

    def __init__(
        self,
        state_store: StateStore,
        *,
        dependency_probes: Mapping[str, DependencyProbe] | None = None,
        clock: Callable[[], datetime] | None = None,
        redactor: Redactor | None = None,
    ) -> None:
        self._state_store = state_store
        self._dependency_probes = dict(dependency_probes or {})
        self._clock = clock or (lambda: datetime.now(UTC))
        self._redactor = redactor or Redactor()
        for name, probe in self._dependency_probes.items():
            _single_line(name, field_name="dependency name")
            if not callable(probe):
                raise TypeError(f"dependency probe {name!r} must be callable")

    async def evaluate(self) -> HealthReport:
        """Return liveness/readiness without changing durable state."""

        checks: list[HealthCheck] = [self._process_check()]
        store_check, store_health = await self._store_check()
        checks.append(store_check)
        checks.append(self._migration_check(store_health))

        if store_check.status is HealthStatus.HEALTHY:
            checks.extend(await self._repository_checks())
            integrity = await self._integrity_check()
            if integrity is not None:
                checks.append(integrity)
        else:
            for name, action in (
                ("recovery", "restore StateStore connectivity, then re-run readiness"),
                ("claims", "restore StateStore connectivity, then re-run readiness"),
                ("workspace", "restore StateStore connectivity, then re-run readiness"),
                ("outbox", "restore StateStore connectivity, then re-run readiness"),
            ):
                checks.append(
                    HealthCheck(
                        name=name,
                        status=HealthStatus.FAILED,
                        required=True,
                        reason_code="dependency.store_unavailable",
                        recovery_action=action,
                        observed={"blocked_by": "store"},
                    )
                )

        checks.extend(await self._optional_dependency_checks())
        liveness = all(
            item.status is HealthStatus.HEALTHY for item in checks if item.name == "process"
        )
        readiness = liveness and all(
            item.status is HealthStatus.HEALTHY for item in checks if item.required
        )
        return HealthReport(
            liveness=liveness,
            readiness=readiness,
            checks=tuple(checks),
            evaluated_at=self._clock(),
        )

    def _process_check(self) -> HealthCheck:
        return HealthCheck(
            name="process",
            status=HealthStatus.HEALTHY if os.getpid() > 0 else HealthStatus.FAILED,
            required=True,
            reason_code="process.alive" if os.getpid() > 0 else "process.invalid_identity",
            recovery_action="restart the ATLAS process if the process identity is invalid",
            observed={"alive": os.getpid() > 0},
        )

    async def _store_check(self) -> tuple[HealthCheck, Any | None]:
        try:
            health_method = getattr(self._state_store, "health", None)
            store_health = None
            if callable(health_method):
                store_health = health_method()
                if inspect.isawaitable(store_health):
                    store_health = await store_health
                connected = bool(getattr(store_health, "connected", False))
                writable = bool(getattr(store_health, "writable", False))
                capabilities = getattr(store_health, "capabilities", None)
                observed = {
                    "backend": getattr(capabilities, "backend", "unknown"),
                    "connected": connected,
                    "writable": writable,
                    "supports_transactions": bool(getattr(capabilities, "supports_transactions", False)),
                }
                if not connected:
                    return self._failed("store", "store.unavailable", "restore the StateStore connection before admitting work", observed), store_health
                if not writable:
                    return self._failed("store", "store.read_only", "restore writable database and state-directory access", observed), store_health
                return HealthCheck(
                    name="store",
                    status=HealthStatus.HEALTHY,
                    required=True,
                    reason_code="store.connected",
                    recovery_action="no action required",
                    observed=_redacted_observed(observed, self._redactor),
                ), store_health

            async with self._state_store.transaction():
                pass
            return HealthCheck(
                name="store",
                status=HealthStatus.HEALTHY,
                required=True,
                reason_code="store.transaction_probe_succeeded",
                recovery_action="no action required",
                observed={"connected": True, "writable": True},
            ), store_health
        except Exception as exc:
            return self._failed(
                "store",
                "store.probe_failed",
                "preserve state, inspect the database, and restore StateStore connectivity",
                _exception_facts(exc),
            ), None

    def _migration_check(self, store_health: Any | None) -> HealthCheck:
        try:
            capabilities = getattr(store_health, "capabilities", None) or self._state_store.capabilities
            schema_version = str(getattr(capabilities, "schema_version", "unknown"))
            fingerprint = str(getattr(capabilities, "schema_fingerprint", "unknown"))
            expected = str(DEFAULT_MIGRATION_RUNNER.current_version)
            observed = {
                "schema_version": schema_version,
                "expected_schema_version": expected,
                "schema_fingerprint_present": fingerprint not in {"", "unknown"},
            }
            if schema_version == "unknown" or fingerprint in {"", "unknown"}:
                return self._failed("migrations", "migration.state_unknown", "inspect and reconcile the database schema before readiness", observed)
            if schema_version != expected:
                return self._failed("migrations", "migration.version_mismatch", "run the approved forward migration workflow, then re-check readiness", observed)
            return HealthCheck(
                name="migrations",
                status=HealthStatus.HEALTHY,
                required=True,
                reason_code="migration.current",
                recovery_action="no action required",
                observed=_redacted_observed(observed, self._redactor),
            )
        except Exception as exc:
            return self._failed("migrations", "migration.probe_failed", "inspect the database schema with the matching ATLAS binary", _exception_facts(exc))

    async def _repository_checks(self) -> list[HealthCheck]:
        probes: tuple[tuple[str, bool, str, Callable[[Any], Awaitable[Any]]], ...] = (
            (
                "recovery",
                True,
                "preserve recovery rows and restore read access before startup reconciliation",
                lambda repository: repository.list(limit=1),
            ),
            (
                "claims",
                True,
                "restore claim-table access before admitting workers",
                lambda repository: repository.list_for_owner(_HEALTH_PROBE_OWNER, limit=1),
            ),
            (
                "workspace",
                True,
                "restore workspace-table access before creating attempt workspaces",
                lambda repository: repository.list(limit=1),
            ),
            (
                "outbox",
                True,
                "restore durable-event/outbox access before accepting externally visible work",
                lambda repository: repository.list_outbox(limit=1),
            ),
        )
        results: list[HealthCheck] = []
        try:
            async with self._state_store.transaction():
                for name, required, action, probe in probes:
                    repository = {
                        "recovery": self._state_store.recovery_decisions,
                        "claims": self._state_store.claims,
                        "workspace": self._state_store.workspaces,
                        "outbox": self._state_store.durable_events,
                    }[name]
                    try:
                        await probe(repository)
                    except Exception as exc:
                        results.append(
                            self._failed(
                                name,
                                f"dependency.{name}_probe_failed",
                                action,
                                _exception_facts(exc),
                                required=required,
                            )
                        )
                    else:
                        results.append(
                            HealthCheck(
                                name=name,
                                status=HealthStatus.HEALTHY,
                                required=required,
                                reason_code=f"dependency.{name}_available",
                                recovery_action="no action required",
                                observed={"read_only_probe": True},
                            )
                        )
        except Exception as exc:
            facts = _exception_facts(exc)
            missing = {item[0] for item in probes} - {item.name for item in results}
            results.extend(
                self._failed(name, "dependency.read_boundary_failed", action, facts, required=required)
                for name, required, action, _ in probes
                if name in missing
            )
        return results

    async def _integrity_check(self) -> HealthCheck | None:
        probe = getattr(self._state_store, "diagnostic_snapshot", None)
        if not callable(probe):
            return HealthCheck(
                name="integrity",
                status=HealthStatus.DEGRADED,
                required=False,
                reason_code="integrity.probe_unavailable",
                recovery_action="use a backend that exposes bounded integrity diagnostics before relying on this check",
                observed={"checked": False},
            )
        try:
            snapshot = probe()
            if inspect.isawaitable(snapshot):
                snapshot = await snapshot
            if not isinstance(snapshot, Mapping):
                raise TypeError("integrity snapshot is not a mapping")
            integrity_ok = bool(snapshot.get("integrity_ok", False))
            foreign_key_ok = not bool(snapshot.get("foreign_key_violation_present", False))
            observed = {
                "integrity_checked": True,
                "integrity_ok": integrity_ok,
                "foreign_key_check_ok": foreign_key_ok,
                "schema_version": snapshot.get("schema_version", "unknown"),
            }
            if not integrity_ok or not foreign_key_ok:
                return self._failed("integrity", "integrity.failed", "preserve the database and follow the verified recovery workflow", observed)
            return HealthCheck(
                name="integrity",
                status=HealthStatus.HEALTHY,
                required=True,
                reason_code="integrity.verified",
                recovery_action="no action required",
                observed=_redacted_observed(observed, self._redactor),
            )
        except Exception as exc:
            return self._failed("integrity", "integrity.probe_failed", "preserve the database and run read-only database inspection", _exception_facts(exc))

    async def _optional_dependency_checks(self) -> list[HealthCheck]:
        results: list[HealthCheck] = []
        for name in sorted(self._dependency_probes):
            probe = self._dependency_probes[name]
            try:
                value = probe()
                if inspect.isawaitable(value):
                    value = await value
                if not isinstance(value, Mapping):
                    raise TypeError("dependency probe result is not a mapping")
                healthy = bool(value.get("healthy", value.get("status") == HealthStatus.HEALTHY.value))
                results.append(
                    HealthCheck(
                        name=f"optional.{name}",
                        status=HealthStatus.HEALTHY if healthy else HealthStatus.DEGRADED,
                        required=False,
                        reason_code=f"optional.{name}.available" if healthy else f"optional.{name}.degraded",
                        recovery_action="restore the optional dependency or continue with the documented degraded mode",
                        observed=_redacted_observed(value, self._redactor),
                    )
                )
            except Exception as exc:
                results.append(
                    self._failed(
                        f"optional.{name}",
                        f"optional.{name}.probe_failed",
                        "inspect the optional dependency and continue only if degraded mode is approved",
                        _exception_facts(exc),
                        required=False,
                        status=HealthStatus.DEGRADED,
                    )
                )
        return results

    def _failed(
        self,
        name: str,
        reason_code: str,
        recovery_action: str,
        observed: Mapping[str, Any],
        *,
        required: bool = True,
        status: HealthStatus = HealthStatus.FAILED,
    ) -> HealthCheck:
        return HealthCheck(
            name=name,
            status=status,
            required=required,
            reason_code=reason_code,
            recovery_action=recovery_action,
            observed=_redacted_observed(observed, self._redactor),
        )


__all__ = [
    "DependencyProbe",
    "HEALTH_REASON_CATALOG_VERSION",
    "HEALTH_SCHEMA_VERSION",
    "HealthCheck",
    "HealthEvaluator",
    "HealthReport",
    "HealthStatus",
]
