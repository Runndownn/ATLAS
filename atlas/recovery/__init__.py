"""Recovery contracts and conservative operation semantics."""

from .registry import OperationSemanticsRegistry, SemanticsRegistryError
from .semantics import (
    BUILTIN_OPERATION_IDS,
    DEFAULT_OPERATION_SEMANTICS_DIGEST,
    DEFAULT_OPERATION_SEMANTICS_ID,
    DEFAULT_OPERATION_SEMANTICS_VERSION,
    OperationSemantics,
    OperationSemanticsClass,
    RecoveryDisposition,
    SemanticsDecision,
)
from .idempotency import (
    IDEMPOTENCY_SCHEMA_VERSION,
    IdempotencyIdentity,
    IdempotencyRecord,
    IdempotencyReservation,
    IdempotencyService,
    IdempotencyStatus,
    ReservationDisposition,
    derive_idempotency_key,
    validate_idempotency_key,
)
from .policy import (
    RETRY_POLICY_SCHEMA_VERSION,
    RetryDecision,
    RetryDisposition,
    RetryPolicy,
    RetryPolicyResolver,
    RetrySchedule,
    RetryScheduleState,
)
from .models import (
    RECOVERY_DECISION_SCHEMA_VERSION,
    RecoveryDecision,
    RecoveryDisposition as StartupRecoveryDisposition,
    RecoveryEffectBoundary,
)

__all__ = [
    "BUILTIN_OPERATION_IDS",
    "DEFAULT_OPERATION_SEMANTICS_DIGEST",
    "DEFAULT_OPERATION_SEMANTICS_ID",
    "DEFAULT_OPERATION_SEMANTICS_VERSION",
    "OperationSemantics",
    "OperationSemanticsClass",
    "OperationSemanticsRegistry",
    "RecoveryDisposition",
    "SemanticsDecision",
    "SemanticsRegistryError",
    "IDEMPOTENCY_SCHEMA_VERSION",
    "IdempotencyIdentity",
    "IdempotencyRecord",
    "IdempotencyReservation",
    "IdempotencyService",
    "IdempotencyStatus",
    "ReservationDisposition",
    "derive_idempotency_key",
    "validate_idempotency_key",
    "RETRY_POLICY_SCHEMA_VERSION",
    "RetryDecision",
    "RetryDisposition",
    "RetryPolicy",
    "RetryPolicyResolver",
    "RetrySchedule",
    "RetryScheduleState",
    "RECOVERY_DECISION_SCHEMA_VERSION",
    "RecoveryDecision",
    "StartupRecoveryDisposition",
    "RecoveryEffectBoundary",
    "RecoveryService",
    "RecoverySummary",
]


def __getattr__(name: str):
    """Load the service lazily so model imports remain cycle-free."""

    if name in {"RecoveryService", "RecoverySummary"}:
        from .service import RecoveryService, RecoverySummary

        return {"RecoveryService": RecoveryService, "RecoverySummary": RecoverySummary}[name]
    raise AttributeError(name)
