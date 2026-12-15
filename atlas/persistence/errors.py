"""Stable, backend-neutral persistence error taxonomy."""

from __future__ import annotations

import asyncio
import errno
import sqlite3
from enum import Enum
from typing import Any


class PersistenceErrorCode(str, Enum):
    """Stable categories used by lifecycle code and operator diagnostics."""

    CONTENTION = "E_PERSISTENCE_CONTENTION"
    CORRUPTION = "E_PERSISTENCE_CORRUPTION"
    SCHEMA_MISMATCH = "E_PERSISTENCE_SCHEMA_MISMATCH"
    CONSTRAINT = "E_PERSISTENCE_CONSTRAINT"
    CANCELLED = "E_PERSISTENCE_CANCELLED"
    STORAGE_EXHAUSTED = "E_PERSISTENCE_STORAGE_EXHAUSTED"
    CONNECTION = "E_PERSISTENCE_CONNECTION"
    TRANSACTION_REQUIRED = "E_PERSISTENCE_TRANSACTION_REQUIRED"
    NESTED_TRANSACTION = "E_PERSISTENCE_NESTED_TRANSACTION"
    BACKUP = "E_PERSISTENCE_BACKUP"
    VERIFICATION = "E_PERSISTENCE_VERIFICATION"
    RECOVERY = "E_PERSISTENCE_RECOVERY"
    UNKNOWN = "E_PERSISTENCE_UNKNOWN"


_RETRYABLE = {
    PersistenceErrorCode.CONTENTION,
    PersistenceErrorCode.CONNECTION,
}


class PersistenceError(RuntimeError):
    """Backend-independent error with no raw SQL or sensitive payload."""

    def __init__(
        self,
        code: PersistenceErrorCode,
        *,
        operation: str,
        retryable: bool | None = None,
        reason: str | None = None,
    ) -> None:
        self.code = code
        self.operation = operation
        self.retryable = code in _RETRYABLE if retryable is None else retryable
        self.reason = reason or "persistence operation failed"
        super().__init__(self.__str__())

    def __str__(self) -> str:
        return f"{self.code.value} operation={self.operation} retryable={str(self.retryable).lower()}: {self.reason}"


def classify_persistence_error(exc: BaseException, *, operation: str) -> PersistenceError:
    """Classify a backend exception without deciding whether to retry it."""

    if isinstance(exc, PersistenceError):
        return exc
    if isinstance(exc, asyncio.CancelledError):
        return PersistenceError(PersistenceErrorCode.CANCELLED, operation=operation, retryable=False, reason="operation cancelled")
    if isinstance(exc, sqlite3.IntegrityError):
        return PersistenceError(PersistenceErrorCode.CONSTRAINT, operation=operation, retryable=False, reason="integrity constraint rejected the write")
    if isinstance(exc, sqlite3.OperationalError):
        message = str(exc).lower()
        if "locked" in message or "busy" in message:
            return PersistenceError(PersistenceErrorCode.CONTENTION, operation=operation, reason="backend reported lock contention")
        if "no such table" in message or "schema" in message:
            return PersistenceError(PersistenceErrorCode.SCHEMA_MISMATCH, operation=operation, retryable=False, reason="backend schema is unavailable or incompatible")
        if "unable to open" in message or "closed" in message:
            return PersistenceError(PersistenceErrorCode.CONNECTION, operation=operation, reason="backend connection is unavailable")
    if isinstance(exc, sqlite3.DatabaseError):
        message = str(exc).lower()
        if "malformed" in message or "corrupt" in message or "disk image" in message:
            return PersistenceError(PersistenceErrorCode.CORRUPTION, operation=operation, retryable=False, reason="backend reported corruption")
    if isinstance(exc, OSError):
        if exc.errno in {errno.ENOSPC, errno.EDQUOT, errno.EFBIG}:
            return PersistenceError(PersistenceErrorCode.STORAGE_EXHAUSTED, operation=operation, retryable=False, reason="storage capacity or quota was exhausted")
        if exc.errno in {errno.EACCES, errno.EPERM}:
            return PersistenceError(PersistenceErrorCode.CONNECTION, operation=operation, retryable=False, reason="backend path is inaccessible")
    return PersistenceError(PersistenceErrorCode.UNKNOWN, operation=operation, retryable=False, reason="backend returned an unclassified error")


def safe_error_context(values: dict[str, Any]) -> dict[str, str]:
    """Keep optional operator context scalar and free of backend payloads."""

    return {str(key): str(value) for key, value in values.items() if key in {"backend", "operation", "schema_version"}}


__all__ = ["PersistenceError", "PersistenceErrorCode", "classify_persistence_error", "safe_error_context"]
