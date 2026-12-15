"""Dependency composition for the optional ATLAS REST adapter.

The REST layer receives services from this module and never reaches into raw
repositories.  ``from_state_store`` and ``from_runtime`` are composition
helpers only; importing :mod:`atlas.api` remains independent of any HTTP
framework.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from atlas.artifacts.lineage import LineageService
from atlas.events.queries import DurableEventQueryService
from atlas.models.contracts import bounded_text, json_safe
from atlas.persistence.base import StateStore
from atlas.review.evidence import EvidenceService
from atlas.service.commands import CommandService
from atlas.status.health import HealthEvaluator
from atlas.status.service import StatusService


@dataclass(frozen=True)
class AuthenticatedPrincipal:
    """Deployment-supplied identity; transport headers are never authority."""

    subject: str
    claims: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "subject", bounded_text(self.subject, field_name="principal.subject", maximum=256))
        normalized = json_safe(self.claims, path="principal.claims")
        if not isinstance(normalized, dict):
            raise ValueError("principal claims must be a JSON object")
        object.__setattr__(self, "claims", normalized)


Authenticator = Callable[
    [Mapping[str, str]],
    AuthenticatedPrincipal | None | Awaitable[AuthenticatedPrincipal | None],
]
Authorizer = Callable[
    [AuthenticatedPrincipal | None, str, Any],
    bool | Awaitable[bool],
]
RateLimiter = Callable[[str, str], bool | Awaitable[bool]]
DaemonStatusProvider = Callable[[], Mapping[str, Any] | Awaitable[Mapping[str, Any]]]
AuditRecorder = Callable[[Mapping[str, Any]], Any | Awaitable[Any]]


@dataclass(frozen=True)
class RestDependencies:
    """Canonical service dependencies and optional deployment controls."""

    command_service: CommandService
    status_service: StatusService
    health_evaluator: HealthEvaluator
    event_queries: DurableEventQueryService | None = None
    evidence_service: EvidenceService | None = None
    lineage_service: LineageService | None = None
    authenticator: Authenticator | None = None
    authorizer: Authorizer | None = None
    rate_limiter: RateLimiter | None = None
    daemon_status_provider: DaemonStatusProvider | None = None
    audit_recorder: AuditRecorder | None = None

    @classmethod
    def from_state_store(
        cls,
        state_store: StateStore,
        *,
        authenticator: Authenticator | None = None,
        authorizer: Authorizer | None = None,
        rate_limiter: RateLimiter | None = None,
        daemon_status_provider: DaemonStatusProvider | None = None,
        audit_recorder: AuditRecorder | None = None,
    ) -> "RestDependencies":
        """Compose adapters over one canonical StateStore."""

        command_service = CommandService(state_store)
        return cls(
            command_service=command_service,
            status_service=StatusService(state_store),
            health_evaluator=HealthEvaluator(state_store),
            event_queries=DurableEventQueryService(state_store),
            evidence_service=EvidenceService(state_store),
            lineage_service=LineageService(state_store),
            authenticator=authenticator,
            authorizer=authorizer,
            rate_limiter=rate_limiter,
            daemon_status_provider=daemon_status_provider,
            audit_recorder=audit_recorder,
        )

    @classmethod
    def from_runtime(
        cls,
        runtime: Any,
        *,
        authenticator: Authenticator | None = None,
        authorizer: Authorizer | None = None,
        rate_limiter: RateLimiter | None = None,
        daemon_status_provider: DaemonStatusProvider | None = None,
        audit_recorder: AuditRecorder | None = None,
    ) -> "RestDependencies":
        """Bind the adapter to the runtime's existing service instances."""

        job_store = getattr(runtime, "job_store", None)
        state_store = getattr(job_store, "state_store", None)
        if state_store is None:
            raise TypeError("runtime must expose job_store.state_store")
        command_service = getattr(runtime, "command_service", None) or CommandService(state_store)
        return cls(
            command_service=command_service,
            status_service=StatusService(state_store),
            health_evaluator=HealthEvaluator(state_store),
            event_queries=DurableEventQueryService(state_store),
            evidence_service=EvidenceService(state_store),
            lineage_service=LineageService(state_store),
            authenticator=authenticator,
            authorizer=authorizer,
            rate_limiter=rate_limiter,
            daemon_status_provider=daemon_status_provider,
            audit_recorder=audit_recorder,
        )


__all__ = [
    "AuthenticatedPrincipal",
    "Authenticator",
    "Authorizer",
    "DaemonStatusProvider",
    "AuditRecorder",
    "RateLimiter",
    "RestDependencies",
]
