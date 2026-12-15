"""Strict transport-neutral v1 command, status, pagination, and error contracts.

These records are deliberately independent of HTTP, RabbitMQ, and webhook
libraries.  A transport parses one envelope, validates it here, and delegates
the resulting typed request to :class:`CommandService` or :class:`StatusService`.
No request field is accepted as lifecycle state, fencing, policy outcome, or
publication success.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from atlas.models.commands import CommandAction, CommandRequest, CommandTarget, CommandTargetScope
from atlas.models.contracts import (
    bounded_text,
    document_digest,
    json_safe,
    nonnegative_integer,
    optional_bounded_text,
    redact_text,
    sha256_digest,
)
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.service.commands import (
    CommandConflictError,
    CommandPreconditionError,
    CommandService,
    CommandTargetError,
)
from atlas.status.models import JobStatusPage, JobStatusV1
from atlas.status.service import StatusReadError, StatusService


API_SCHEMA_VERSION = "atlas-api/v1"
API_STATUS_SCHEMA_VERSION = "atlas-api/status/v1"
API_PAGINATION_SCHEMA_VERSION = "atlas-api/pagination/v1"
API_ERROR_SCHEMA_VERSION = "atlas-api/problem/v1"
MAX_API_DOCUMENT_BYTES = 256 * 1024
MAX_COMMAND_PAYLOAD_BYTES = 64 * 1024
MAX_COMMAND_PAYLOAD_DEPTH = 8
MAX_COMMAND_PAYLOAD_ITEMS = 128
MAX_PAGE_LIMIT = 1000

_FORBIDDEN_PAYLOAD_FIELDS = frozenset(
    {
        "actor",
        "attempt_state",
        "claim",
        "claim_token",
        "command_id",
        "completion",
        "expected_state",
        "expected_version",
        "fencing",
        "fencing_epoch",
        "fencing_token",
        "lifecycle_state",
        "phase_state",
        "policy_result",
        "publication_success",
        "record_digest",
        "request_digest",
        "result",
        "result_ref",
        "state",
        "target_digest",
    }
)

_PROBLEM_MESSAGES = {
    "invalid_request": "request validation failed",
    "duplicate_field": "request contains a duplicate field",
    "unsupported_version": "request schema version is unsupported",
    "invalid_target": "command target is invalid or unavailable",
    "not_found": "the requested status record was not found",
    "stale_version": "command expected state/version is stale",
    "idempotency_conflict": "idempotency key conflicts with a prior request",
    "policy_rejected": "request was rejected by lifecycle policy",
    "unsupported_media_type": "request content type is unsupported",
    "request_too_large": "request body exceeds the configured bound",
    "not_acceptable": "the requested response representation is unsupported",
    "authentication_required": "authentication is required for this endpoint",
    "forbidden": "the authenticated principal is not authorized for this request",
    "rate_limited": "request rate limit exceeded",
    "unavailable": "canonical lifecycle service is unavailable",
    "internal": "canonical lifecycle service could not complete the request",
}


class ApiContractError(ValueError):
    """Safe machine-readable contract validation failure."""

    def __init__(self, code: str, *, field: str | None = None) -> None:
        self.code = bounded_text(code, field_name="api error code", maximum=128)
        self.field = optional_bounded_text(field, field_name="api error field", maximum=128)
        super().__init__(self.code)


class ApiUnsupportedVersionError(ApiContractError):
    """Raised when a transport asks for an unknown major contract."""

    def __init__(self, version: object) -> None:
        self.requested_version = str(version)[:128]
        super().__init__("unsupported_version", field="schema_version")


def _single_line(value: object, *, field_name: str, maximum: int = 256) -> str:
    try:
        normalized = bounded_text(value, field_name=field_name, maximum=maximum)
    except ValueError as exc:
        raise ApiContractError("invalid_request", field=field_name) from exc
    if any(character in normalized for character in "\r\n"):
        raise ApiContractError("invalid_request", field=field_name)
    return normalized


def _reason(value: object) -> str:
    try:
        normalized = redact_text(value, field_name="reason", maximum=1024)
    except ValueError as exc:
        raise ApiContractError("invalid_request", field="reason") from exc
    if any(character in normalized for character in "\r\n"):
        raise ApiContractError("invalid_request", field="reason")
    return normalized


def _mapping(value: object, *, field_name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ApiContractError("invalid_request", field=field_name)
    return value


def _exact_fields(payload: Mapping[str, Any], *, required: set[str], optional: set[str], field_name: str) -> None:
    keys = set(payload)
    missing = required - keys
    if missing:
        raise ApiContractError("invalid_request", field=f"{field_name}.{sorted(missing)[0]}")
    unknown = keys - required - optional
    if unknown:
        raise ApiContractError("invalid_request", field=f"{field_name}.{sorted(unknown)[0]}")


def _validate_payload(value: object, *, depth: int = 0, field_name: str = "payload") -> Any:
    if depth > MAX_COMMAND_PAYLOAD_DEPTH:
        raise ApiContractError("invalid_request", field=field_name)
    if isinstance(value, Mapping):
        if len(value) > MAX_COMMAND_PAYLOAD_ITEMS:
            raise ApiContractError("invalid_request", field=field_name)
        result: dict[str, Any] = {}
        for raw_key, nested in value.items():
            key = _single_line(raw_key, field_name=f"{field_name}.key", maximum=128)
            if key.lower().replace("-", "_") in _FORBIDDEN_PAYLOAD_FIELDS:
                raise ApiContractError("invalid_request", field=f"{field_name}.{key}")
            result[key] = _validate_payload(nested, depth=depth + 1, field_name=f"{field_name}.{key}")
        return result
    if isinstance(value, (list, tuple)):
        if len(value) > MAX_COMMAND_PAYLOAD_ITEMS:
            raise ApiContractError("invalid_request", field=field_name)
        return [_validate_payload(item, depth=depth + 1, field_name=field_name) for item in value]
    try:
        return json_safe(value, path=field_name)
    except ValueError as exc:
        raise ApiContractError("invalid_request", field=field_name) from exc


def _payload_digest(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(encoded) > MAX_COMMAND_PAYLOAD_BYTES:
        raise ApiContractError("invalid_request", field="payload")
    return hashlib.sha256(encoded).hexdigest()


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ApiContractError("duplicate_field", field=key)
        result[key] = value
    return result


class CommandOutcome(str, Enum):
    ACCEPTED = "accepted"
    SUCCEEDED = "succeeded"
    REJECTED = "rejected"
    CONFLICT = "conflict"


@dataclass(frozen=True)
class ApiCommandTarget:
    """Strict external target wrapper around the canonical target model."""

    target: CommandTarget

    @classmethod
    def from_mapping(cls, value: object) -> "ApiCommandTarget":
        payload = _mapping(value, field_name="target")
        _exact_fields(
            payload,
            required={"scope"},
            optional={"job_id", "phase_run_id", "attempt_id"},
            field_name="target",
        )
        try:
            target = CommandTarget(
                job_id=payload.get("job_id"),
                scope=payload["scope"],
                phase_run_id=payload.get("phase_run_id"),
                attempt_id=payload.get("attempt_id"),
            )
        except (TypeError, ValueError) as exc:
            raise ApiContractError("invalid_request", field="target") from exc
        return cls(target)

    def to_dict(self) -> dict[str, Any]:
        target = self.target
        result: dict[str, Any] = {"scope": target.scope}
        if target.job_id is not None:
            result["job_id"] = target.job_id
        if target.phase_run_id is not None:
            result["phase_run_id"] = target.phase_run_id
        if target.attempt_id is not None:
            result["attempt_id"] = target.attempt_id
        return result


@dataclass(frozen=True)
class ApiExpectedVersion:
    state: str
    version: int

    @classmethod
    def from_mapping(cls, value: object) -> "ApiExpectedVersion":
        payload = _mapping(value, field_name="expected")
        _exact_fields(payload, required={"state", "version"}, optional=set(), field_name="expected")
        try:
            state = _single_line(payload["state"], field_name="expected.state")
            version = nonnegative_integer(payload["version"], field_name="expected.version")
        except (TypeError, ValueError) as exc:
            raise ApiContractError("invalid_request", field="expected") from exc
        return cls(state=state, version=version)

    def to_dict(self) -> dict[str, Any]:
        return {"state": self.state, "version": self.version}


@dataclass(frozen=True)
class ApiCommandRequest:
    """Versioned command request with no mass-assignment fields."""

    request_id: str
    action: str
    target: ApiCommandTarget
    idempotency_key: str
    actor: str
    reason: str
    expected: ApiExpectedVersion | None
    payload: Mapping[str, Any]
    correlation_id: str | None = None
    schema_version: str = API_SCHEMA_VERSION
    request_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "request_id", _single_line(self.request_id, field_name="request_id"))
        object.__setattr__(self, "action", _single_line(self.action, field_name="action"))
        if self.action not in {item.value for item in CommandAction}:
            raise ApiContractError("invalid_request", field="action")
        if not isinstance(self.target, ApiCommandTarget):
            raise TypeError("target must be ApiCommandTarget")
        if self.expected is not None and not isinstance(self.expected, ApiExpectedVersion):
            raise TypeError("expected must be ApiExpectedVersion or None")
        object.__setattr__(self, "idempotency_key", _single_line(self.idempotency_key, field_name="idempotency_key"))
        object.__setattr__(self, "actor", _single_line(self.actor, field_name="actor"))
        object.__setattr__(self, "reason", _reason(self.reason))
        if self.target.target.scope == CommandTargetScope.SUBMISSION.value:
            if self.expected is not None:
                raise ApiContractError("invalid_request", field="expected")
        elif self.expected is None:
            raise ApiContractError("invalid_request", field="expected")
        normalized_payload = _validate_payload(self.payload)
        if not isinstance(normalized_payload, dict):
            raise ApiContractError("invalid_request", field="payload")
        object.__setattr__(self, "payload", normalized_payload)
        object.__setattr__(self, "correlation_id", optional_bounded_text(self.correlation_id, field_name="correlation_id"))
        if self.schema_version != API_SCHEMA_VERSION:
            raise ApiUnsupportedVersionError(self.schema_version)
        object.__setattr__(self, "request_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "request_id": self.request_id,
            "action": self.action,
            "target": self.target.to_dict(),
            "idempotency_key": self.idempotency_key,
            "actor": self.actor,
            "reason": self.reason,
            "expected": None if self.expected is None else self.expected.to_dict(),
            "payload": dict(self.payload),
            "correlation_id": self.correlation_id,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "request_digest": self.request_digest}

    @classmethod
    def from_mapping(cls, value: object) -> "ApiCommandRequest":
        payload = _mapping(value, field_name="request")
        _exact_fields(
            payload,
            required={"schema_version", "request_id", "action", "target", "idempotency_key", "actor", "reason", "expected", "payload"},
            optional={"correlation_id", "request_digest"},
            field_name="request",
        )
        result = cls(
            request_id=payload["request_id"],
            action=payload["action"],
            target=ApiCommandTarget.from_mapping(payload["target"]),
            idempotency_key=payload["idempotency_key"],
            actor=payload["actor"],
            reason=payload["reason"],
            expected=None if payload["expected"] is None else ApiExpectedVersion.from_mapping(payload["expected"]),
            payload=payload["payload"],
            correlation_id=payload.get("correlation_id"),
            schema_version=payload["schema_version"],
        )
        if "request_digest" in payload:
            try:
                supplied_digest = sha256_digest(payload["request_digest"], field_name="request_digest")
            except ValueError as exc:
                raise ApiContractError("invalid_request", field="request_digest") from exc
            if supplied_digest != result.request_digest:
                raise ApiContractError("invalid_request", field="request_digest")
        return result

    @classmethod
    def from_json(cls, value: str | bytes) -> "ApiCommandRequest":
        if isinstance(value, bytes):
            if len(value) > MAX_API_DOCUMENT_BYTES:
                raise ApiContractError("invalid_request")
            try:
                raw = value.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ApiContractError("invalid_request") from exc
        elif isinstance(value, str):
            if len(value.encode("utf-8")) > MAX_API_DOCUMENT_BYTES:
                raise ApiContractError("invalid_request")
            raw = value
        else:
            raise ApiContractError("invalid_request")
        try:
            document = json.loads(raw, object_pairs_hook=_reject_duplicate_pairs)
        except ApiContractError:
            raise
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiContractError("invalid_request") from exc
        return cls.from_mapping(document)

    def command_kwargs(self) -> dict[str, Any]:
        expected = self.expected
        return {
            "action": self.action,
            "actor": self.actor,
            "reason": self.reason,
            "target": self.target.target,
            "correlation_id": self.correlation_id,
            "idempotency_key": self.idempotency_key,
            "payload_digest": _payload_digest(self.payload),
            "command_id": self.request_id,
            "expected_state": None if expected is None else expected.state,
            "expected_version": None if expected is None else expected.version,
        }


@dataclass(frozen=True)
class ApiCommandResponse:
    """Safe machine-readable command outcome."""

    request_id: str
    command_id: str
    outcome: CommandOutcome
    state: str
    command: Mapping[str, Any]
    http_status: int
    schema_version: str = API_SCHEMA_VERSION

    @classmethod
    def from_command(cls, request_id: str, command: CommandRequest) -> "ApiCommandResponse":
        state = str(command.state)
        outcome = {
            "pending": CommandOutcome.ACCEPTED,
            "applied": CommandOutcome.SUCCEEDED,
            "rejected": CommandOutcome.REJECTED,
            "conflict": CommandOutcome.CONFLICT,
        }.get(state, CommandOutcome.CONFLICT)
        http_status = 202 if outcome is CommandOutcome.ACCEPTED else 200 if outcome is CommandOutcome.SUCCEEDED else 409
        projection: dict[str, Any] = {
            "command_id": command.command_id,
            "action": command.action,
            "target": command.target.to_dict(),
            "actor": command.actor,
            "correlation_id": command.correlation_id,
            "idempotency_key": command.idempotency_key,
            "expected_state": command.expected_state,
            "expected_version": command.expected_version,
            "state": state,
            "result_code": command.result_code,
            "result_digest": command.result_digest,
            "result_ref_present": command.result_ref is not None,
            "request_digest": command.request_digest,
            "record_digest": command.record_digest,
            "schema_version": command.schema_version,
        }
        if command.result_ref is not None and "/" not in command.result_ref and "\\" not in command.result_ref:
            projection["result_ref"] = command.result_ref
        elif command.result_ref is not None:
            projection["result_ref_digest"] = hashlib.sha256(command.result_ref.encode("utf-8")).hexdigest()
        return cls(
            request_id=_single_line(request_id, field_name="request_id"),
            command_id=command.command_id,
            outcome=outcome,
            state=state,
            command=projection,
            http_status=http_status,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "request_id": self.request_id,
            "command_id": self.command_id,
            "outcome": self.outcome.value,
            "state": self.state,
            "http_status": self.http_status,
            "command": dict(self.command),
        }


@dataclass(frozen=True)
class ApiProblem:
    """Stable problem envelope that never exposes backend exception text."""

    code: str
    http_status: int
    retryable: bool
    request_id: str | None = None
    field: str | None = None
    schema_version: str = API_ERROR_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "code", _single_line(self.code, field_name="problem.code"))
        if isinstance(self.http_status, bool) or not isinstance(self.http_status, int) or not 400 <= self.http_status <= 599:
            raise ValueError("problem.http_status must be a 4xx or 5xx integer")
        if not isinstance(self.retryable, bool):
            raise TypeError("problem.retryable must be a boolean")
        object.__setattr__(self, "request_id", optional_bounded_text(self.request_id, field_name="request_id"))
        object.__setattr__(self, "field", optional_bounded_text(self.field, field_name="problem.field"))
        if self.schema_version != API_ERROR_SCHEMA_VERSION:
            raise ApiUnsupportedVersionError(self.schema_version)

    @property
    def message(self) -> str:
        return _PROBLEM_MESSAGES.get(self.code, _PROBLEM_MESSAGES["internal"])

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "code": self.code,
            "message": self.message,
            "http_status": self.http_status,
            "retryable": self.retryable,
            "request_id": self.request_id,
            "field": self.field,
        }


@dataclass(frozen=True)
class ApiCommandResult:
    """Either one successful canonical command response or one problem."""

    response: ApiCommandResponse | None = None
    problem: ApiProblem | None = None

    def __post_init__(self) -> None:
        if (self.response is None) == (self.problem is None):
            raise ValueError("command result must contain exactly one response or problem")

    @property
    def ok(self) -> bool:
        return self.response is not None

    def to_dict(self) -> dict[str, Any]:
        return self.response.to_dict() if self.response is not None else self.problem.to_dict()  # type: ignore[union-attr]


@dataclass(frozen=True)
class ApiStatusResult:
    """Either one read-only status response or one stable problem."""

    response: ApiStatusResponse | None = None
    problem: ApiProblem | None = None

    def __post_init__(self) -> None:
        if (self.response is None) == (self.problem is None):
            raise ValueError("status result must contain exactly one response or problem")

    @property
    def ok(self) -> bool:
        return self.response is not None

    def to_dict(self) -> dict[str, Any]:
        return self.response.to_dict() if self.response is not None else self.problem.to_dict()  # type: ignore[union-attr]


@dataclass(frozen=True)
class ApiPaginationRequest:
    limit: int = 100
    cursor: str | None = None
    state: str | None = None
    phase: str | None = None
    schema_version: str = API_PAGINATION_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if isinstance(self.limit, bool) or not isinstance(self.limit, int) or not 0 < self.limit <= MAX_PAGE_LIMIT:
            raise ApiContractError("invalid_request", field="pagination.limit")
        object.__setattr__(self, "cursor", optional_bounded_text(self.cursor, field_name="pagination.cursor", maximum=2048))
        object.__setattr__(self, "state", optional_bounded_text(self.state, field_name="pagination.state"))
        object.__setattr__(self, "phase", optional_bounded_text(self.phase, field_name="pagination.phase"))
        if self.schema_version != API_PAGINATION_SCHEMA_VERSION:
            raise ApiUnsupportedVersionError(self.schema_version)

    @classmethod
    def from_mapping(cls, value: object) -> "ApiPaginationRequest":
        payload = _mapping(value, field_name="pagination")
        _exact_fields(
            payload,
            required={"schema_version"},
            optional={"limit", "cursor", "state", "phase"},
            field_name="pagination",
        )
        return cls(
            limit=payload.get("limit", 100),
            cursor=payload.get("cursor"),
            state=payload.get("state"),
            phase=payload.get("phase"),
            schema_version=payload["schema_version"],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "limit": self.limit,
            "cursor": self.cursor,
            "state": self.state,
            "phase": self.phase,
        }


@dataclass(frozen=True)
class ApiStatusResponse:
    """Transport-neutral status envelope over the canonical status model."""

    payload: Mapping[str, Any]
    request_id: str | None = None
    schema_version: str = API_STATUS_SCHEMA_VERSION

    @classmethod
    def from_status(cls, status: JobStatusV1, *, request_id: str | None = None) -> "ApiStatusResponse":
        return cls(payload=status.to_external_dict(), request_id=request_id)

    @classmethod
    def from_page(cls, page: JobStatusPage, *, request_id: str | None = None) -> "ApiStatusResponse":
        return cls(payload=page.to_external_dict(), request_id=request_id)

    def __post_init__(self) -> None:
        if not isinstance(self.payload, Mapping):
            raise TypeError("status payload must be a mapping")
        object.__setattr__(self, "request_id", optional_bounded_text(self.request_id, field_name="request_id"))
        if self.schema_version != API_STATUS_SCHEMA_VERSION:
            raise ApiUnsupportedVersionError(self.schema_version)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "request_id": self.request_id,
            "payload": dict(self.payload),
        }


@dataclass(frozen=True)
class ApiEnvelope:
    """Compatibility envelope for additive transport adapters."""

    payload: Mapping[str, Any]
    request_id: str | None = None
    warnings: tuple[str, ...] = ()
    schema_version: str = API_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if not isinstance(self.payload, Mapping):
            raise TypeError("envelope payload must be a mapping")
        object.__setattr__(self, "request_id", optional_bounded_text(self.request_id, field_name="request_id"))
        if not isinstance(self.warnings, (tuple, list)) or len(self.warnings) > 16:
            raise ValueError("envelope warnings exceed the bound")
        object.__setattr__(self, "warnings", tuple(_single_line(item, field_name="warning", maximum=256) for item in self.warnings))
        if self.schema_version != API_SCHEMA_VERSION:
            raise ApiUnsupportedVersionError(self.schema_version)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "request_id": self.request_id,
            "warnings": list(self.warnings),
            "payload": dict(self.payload),
        }


class CommandContractAdapter:
    """Map validated external requests to the canonical command service."""

    def __init__(self, command_service: CommandService) -> None:
        self._command_service = command_service

    async def execute(self, request: ApiCommandRequest | Mapping[str, Any] | str | bytes) -> ApiCommandResult:
        request_id: str | None = None
        try:
            if isinstance(request, ApiCommandRequest):
                typed = request
            elif isinstance(request, (str, bytes)):
                typed = ApiCommandRequest.from_json(request)
            else:
                typed = ApiCommandRequest.from_mapping(request)
            request_id = typed.request_id
            command = await self._command_service.submit(**typed.command_kwargs())
            return ApiCommandResult(response=ApiCommandResponse.from_command(typed.request_id, command))
        except ApiUnsupportedVersionError as exc:
            return ApiCommandResult(problem=ApiProblem("unsupported_version", 400, False, request_id, exc.field))
        except ApiContractError as exc:
            return ApiCommandResult(problem=ApiProblem(exc.code, 400, False, request_id, exc.field))
        except CommandPreconditionError:
            return ApiCommandResult(problem=ApiProblem("stale_version", 409, False, request_id, "expected"))
        except CommandConflictError:
            return ApiCommandResult(problem=ApiProblem("idempotency_conflict", 409, False, request_id, "idempotency_key"))
        except CommandTargetError:
            return ApiCommandResult(problem=ApiProblem("invalid_target", 422, False, request_id, "target"))
        except PersistenceError as exc:
            if exc.code in {PersistenceErrorCode.CONNECTION, PersistenceErrorCode.CONTENTION}:
                return ApiCommandResult(problem=ApiProblem("unavailable", 503, True, request_id))
            return ApiCommandResult(problem=ApiProblem("internal", 500, False, request_id))
        except (TypeError, ValueError):
            return ApiCommandResult(problem=ApiProblem("invalid_request", 400, False, request_id))
        except Exception:
            return ApiCommandResult(problem=ApiProblem("internal", 500, False, request_id))


CommandContractService = CommandContractAdapter


class StatusContractAdapter:
    """Map versioned read requests to the canonical read-only status service."""

    def __init__(self, status_service: StatusService) -> None:
        self._status_service = status_service

    @staticmethod
    def _request_id(value: str | None) -> str | None:
        try:
            return optional_bounded_text(value, field_name="request_id")
        except ValueError:
            return None

    async def get_job(self, job_id: str, *, request_id: str | None = None) -> ApiStatusResult:
        safe_request_id = self._request_id(request_id)
        try:
            normalized_job_id = _single_line(job_id, field_name="job_id")
            status = await self._status_service.get_job(normalized_job_id, include_sensitive=False)
            if status is None:
                return ApiStatusResult(problem=ApiProblem("not_found", 404, False, safe_request_id, "job_id"))
            return ApiStatusResult(
                response=ApiStatusResponse.from_status(status, request_id=safe_request_id)
            )
        except ApiContractError as exc:
            return ApiStatusResult(problem=ApiProblem(exc.code, 400, False, safe_request_id, exc.field))
        except StatusReadError:
            return ApiStatusResult(problem=ApiProblem("unavailable", 503, True, safe_request_id))
        except (TypeError, ValueError):
            return ApiStatusResult(problem=ApiProblem("invalid_request", 400, False, safe_request_id))
        except Exception:
            return ApiStatusResult(problem=ApiProblem("internal", 500, False, safe_request_id))

    async def list_jobs(
        self,
        pagination: ApiPaginationRequest | Mapping[str, Any],
        *,
        request_id: str | None = None,
    ) -> ApiStatusResult:
        safe_request_id = self._request_id(request_id)
        try:
            typed = pagination if isinstance(pagination, ApiPaginationRequest) else ApiPaginationRequest.from_mapping(pagination)
            page = await self._status_service.list_jobs_page(
                limit=typed.limit,
                cursor=typed.cursor,
                state=typed.state,
                phase=typed.phase,
                include_sensitive=False,
            )
            return ApiStatusResult(response=ApiStatusResponse.from_page(page, request_id=safe_request_id))
        except ApiUnsupportedVersionError as exc:
            return ApiStatusResult(problem=ApiProblem("unsupported_version", 400, False, safe_request_id, exc.field))
        except ApiContractError as exc:
            return ApiStatusResult(problem=ApiProblem(exc.code, 400, False, safe_request_id, exc.field))
        except StatusReadError:
            return ApiStatusResult(problem=ApiProblem("unavailable", 503, True, safe_request_id))
        except (TypeError, ValueError):
            return ApiStatusResult(problem=ApiProblem("invalid_request", 400, False, safe_request_id))
        except Exception:
            return ApiStatusResult(problem=ApiProblem("internal", 500, False, safe_request_id))


__all__ = [
    "API_ERROR_SCHEMA_VERSION",
    "API_PAGINATION_SCHEMA_VERSION",
    "API_SCHEMA_VERSION",
    "API_STATUS_SCHEMA_VERSION",
    "ApiCommandRequest",
    "ApiCommandResponse",
    "ApiCommandResult",
    "ApiCommandTarget",
    "ApiContractError",
    "ApiEnvelope",
    "ApiExpectedVersion",
    "ApiPaginationRequest",
    "ApiProblem",
    "ApiStatusResponse",
    "ApiStatusResult",
    "CommandContractAdapter",
    "CommandContractService",
    "CommandOutcome",
    "StatusContractAdapter",
]
