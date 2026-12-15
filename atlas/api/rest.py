"""Optional REST v1 adapter over canonical ATLAS services.

The module deliberately imports Starlette only when :func:`create_app` is
called.  The ATLAS core, CLI, and Python contracts therefore remain usable when
the optional ``rest`` extra is not installed.  This adapter owns HTTP parsing,
limits, content negotiation, and response mapping; it never owns lifecycle
state or calls raw repositories.
"""

from __future__ import annotations

import asyncio
import copy
import ipaddress
import inspect
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

from atlas.api.contracts import (
    API_PAGINATION_SCHEMA_VERSION,
    MAX_API_DOCUMENT_BYTES,
    ApiCommandRequest,
    ApiContractError,
    ApiProblem,
    ApiStatusResult,
    ApiUnsupportedVersionError,
    CommandContractAdapter,
    StatusContractAdapter,
)
from atlas.api.dependencies import AuthenticatedPrincipal, RestDependencies
from atlas.artifacts.lineage import LineageIntegrityError
from atlas.events.queries import ReplayPage
from atlas.models.contracts import bounded_text, document_digest
from atlas.status.health import HealthReport
from atlas.telemetry.redaction import Redactor


REST_SCHEMA_VERSION = "atlas-rest/v1"
REST_CONTENT_TYPE = "application/json"
DEFAULT_MAX_BODY_BYTES = MAX_API_DOCUMENT_BYTES
DEFAULT_REQUEST_TIMEOUT_SECONDS = 30.0
_MAX_EVENT_QUERY_LIMIT = 1000
_MAX_EVIDENCE_QUERY_LIMIT = 100
_MAX_QUERY_OFFSET = 100_000


class RestConfigurationError(ValueError):
    """Raised when an unsafe HTTP deployment configuration is requested."""


class RestDependencyError(RuntimeError):
    """Raised when the optional REST framework is not installed."""


@dataclass(frozen=True)
class RestConfig:
    """Bounded REST settings; no listener is created by this module."""

    bind_host: str = "127.0.0.1"
    tls_enabled: bool = False
    require_auth: bool = False
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
    request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        if not isinstance(self.bind_host, str) or not self.bind_host or len(self.bind_host) > 255:
            raise RestConfigurationError("bind_host must be bounded text")
        if any(character in self.bind_host for character in "\x00\r\n"):
            raise RestConfigurationError("bind_host contains a control character")
        if not isinstance(self.tls_enabled, bool) or not isinstance(self.require_auth, bool):
            raise RestConfigurationError("tls_enabled and require_auth must be booleans")
        if isinstance(self.max_body_bytes, bool) or not isinstance(self.max_body_bytes, int) or not 1024 <= self.max_body_bytes <= 16 * 1024 * 1024:
            raise RestConfigurationError("max_body_bytes is outside its bound")
        if isinstance(self.request_timeout_seconds, bool) or not isinstance(self.request_timeout_seconds, (int, float)) or not 0.1 <= float(self.request_timeout_seconds) <= 300.0:
            raise RestConfigurationError("request_timeout_seconds is outside its bound")

    @property
    def loopback_only(self) -> bool:
        host = self.bind_host.casefold()
        if host == "localhost":
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False


def _is_awaitable(value: Any) -> bool:
    return inspect.isawaitable(value)


async def _maybe_await(value: Any) -> Any:
    return await value if _is_awaitable(value) else value


def _request_id(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return bounded_text(value, field_name="request_id", maximum=256)
    except ValueError:
        return None


def _response(
    content: Mapping[str, Any],
    status_code: int,
    *,
    request_id: str | None = None,
    extra_headers: Mapping[str, str] | None = None,
) -> Any:
    from starlette.responses import JSONResponse, Response

    response_headers = {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if request_id is not None:
        response_headers["X-Request-ID"] = request_id
    if extra_headers:
        response_headers.update(extra_headers)
    if status_code == 304:
        return Response(status_code=status_code, headers=response_headers)
    return JSONResponse(dict(content), status_code=status_code, headers=response_headers, media_type=REST_CONTENT_TYPE)


def _problem_response(problem: ApiProblem, *, request_id: str | None = None) -> Any:
    return _response(problem.to_dict(), problem.http_status, request_id=request_id or problem.request_id)


def _problem(code: str, status_code: int, *, request_id: str | None = None, field: str | None = None, retryable: bool = False) -> ApiProblem:
    return ApiProblem(code, status_code, retryable, request_id, field)


def _contract_problem(exc: ApiContractError, *, request_id: str | None = None) -> ApiProblem:
    return _problem(exc.code, 400, request_id=request_id, field=exc.field)


def _etag(payload: Mapping[str, Any]) -> str:
    """Return a strong, quoted validator for one public JSON projection."""

    # Projection timestamps are observation metadata, not lifecycle state. A
    # stable validator lets a client retain a semantically unchanged status
    # document while the server performs another read.
    volatile_keys = {"projected_at", "projection_digest", "oldest_age_seconds"}

    def _semantic(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {key: _semantic(nested) for key, nested in value.items() if str(key) not in volatile_keys}
        if isinstance(value, (list, tuple)):
            return [_semantic(item) for item in value]
        return value

    semantic = _semantic(payload)
    assert isinstance(semantic, dict)
    return f'"{document_digest(semantic)}"'


def _if_none_match_matches(value: str | None, etag: str) -> bool:
    if value is None:
        return False
    try:
        normalized = bounded_text(value, field_name="If-None-Match", maximum=256)
    except ValueError:
        return False
    return "*" in normalized or etag in {item.strip() for item in normalized.split(",")}


async def _record_audit(dependencies: RestDependencies, event: Mapping[str, Any]) -> bool:
    """Record a bounded consequential-command audit event when configured."""

    if dependencies.audit_recorder is None:
        return True
    try:
        result = await _maybe_await(dependencies.audit_recorder(dict(event)))
    except Exception:
        return False
    return result is not False


def _command_audit_event(
    request: ApiCommandRequest,
    principal: AuthenticatedPrincipal | None,
    *,
    outcome: str,
    policy: str,
    command_id: str | None = None,
    result_code: str | None = None,
) -> dict[str, Any]:
    """Build an audit record without copying arbitrary command payload data."""

    return {
        "schema_version": "atlas-rest/audit/v1",
        "operation": "command",
        "outcome": outcome,
        "policy": policy,
        "subject": principal.subject if principal is not None else "anonymous",
        "actor": request.actor,
        "request_id": request.request_id,
        "correlation_id": request.correlation_id,
        "idempotency_key": request.idempotency_key,
        "request_digest": request.request_digest,
        "action": request.action,
        "target": request.target.to_dict(),
        "command_id": command_id,
        "result_id": command_id,
        "result_code": result_code,
    }


def _path_id(value: str, *, field_name: str) -> str:
    try:
        return bounded_text(value, field_name=field_name, maximum=256)
    except ValueError as exc:
        raise ApiContractError("invalid_request", field=field_name) from exc


def _accepts_json(request: Any) -> bool:
    value = request.headers.get("accept")
    if not value or value == "*/*":
        return True
    return any(
        item.strip().split(";", 1)[0].casefold() in {REST_CONTENT_TYPE, "application/*", "*/*"}
        for item in value.split(",")
    )


def _is_json_content_type(request: Any) -> bool:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().casefold()
    return content_type in {REST_CONTENT_TYPE, "application/*+json"} or content_type.endswith("+json")


async def _bounded_body(request: Any, *, maximum: int) -> tuple[bytes | None, ApiProblem | None]:
    raw_length = request.headers.get("content-length")
    if raw_length is not None:
        try:
            declared = int(raw_length)
        except ValueError:
            return None, _problem("invalid_request", 400, field="content-length")
        if declared < 0:
            return None, _problem("invalid_request", 400, field="content-length")
        if declared > maximum:
            return None, _problem("request_too_large", 413, field="content-length")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not isinstance(chunk, bytes):
            return None, _problem("invalid_request", 400, field="body")
        total += len(chunk)
        if total > maximum:
            return None, _problem("request_too_large", 413, field="body")
        chunks.append(chunk)
    return b"".join(chunks), None


def _query_mapping(request: Any, *, allowed: frozenset[str]) -> dict[str, Any]:
    query = request.query_params
    unknown = set(query) - allowed
    if unknown:
        raise ApiContractError("invalid_request", field=f"query.{sorted(unknown)[0]}")
    result: dict[str, Any] = {}
    for key in query:
        values = query.getlist(key)
        if len(values) != 1:
            raise ApiContractError("duplicate_field", field=f"query.{key}")
        result[key] = values[0]
    return result


def _query_integer(value: object | None, *, field_name: str, minimum: int, maximum: int) -> int:
    if value is None:
        return minimum
    if not isinstance(value, str) or not value.isdecimal():
        raise ApiContractError("invalid_request", field=field_name)
    parsed = int(value)
    if not minimum <= parsed <= maximum:
        raise ApiContractError("invalid_request", field=field_name)
    return parsed


def _normalize_lineage(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _normalize_lineage(nested) for key, nested in value.items()}
    if isinstance(value, (tuple, list)):
        return [_normalize_lineage(item) for item in value]
    if hasattr(value, "value") and not isinstance(value, (str, int, float, bool)):
        return _normalize_lineage(value.value)
    return value


def _lineage_document(graph: Any, redactor: Redactor) -> dict[str, Any]:
    document = _normalize_lineage(asdict(graph))
    if not isinstance(document, dict):  # pragma: no cover - dataclass contract
        raise ValueError("lineage graph is not an object")
    safe = redactor.redact_value(document, field_name="lineage")
    if not isinstance(safe, dict):
        raise ValueError("lineage graph could not be serialized")
    return {"schema_version": "atlas-lineage-read/v1", **safe}


def _event_document(page: ReplayPage, redactor: Redactor) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    for raw_event in page.events:
        event = dict(raw_event)
        payload = event.pop("payload", None)
        event["data"] = redactor.redact_value(payload or {}, field_name="event_data")
        safe = redactor.redact_value(event, field_name="event")
        if isinstance(safe, dict):
            events.append(safe)
    return {
        "schema_version": "atlas-event-read/v1",
        "stream_key": page.stream_key,
        "events": events,
        "next_sequence": page.next_sequence,
        "has_more": page.has_more,
        "gap_detected": page.gap_detected,
        "gap_reason": page.gap_reason,
        "retention_watermark": page.retention_watermark,
        "incompatible_schema_versions": list(page.incompatible_schema_versions),
    }


OPENAPI_DOCUMENT: dict[str, Any] = {
    "openapi": "3.1.0",
    "info": {
        "title": "ATLAS REST API",
        "version": "v1",
        "description": "Optional adapter over canonical ATLAS command, status, evidence, lineage, health, and event services.",
    },
    "servers": [{"url": "/", "description": "Deployment-provided origin"}],
    "paths": {
        "/api/v1/openapi.json": {"get": {"operationId": "getOpenApi", "parameters": [{"$ref": "#/components/parameters/RequestId"}], "responses": {"200": {"description": "OpenAPI document", "content": {REST_CONTENT_TYPE: {"schema": {"type": "object"}}}}, "406": {"$ref": "#/components/responses/Problem"}}}},
        "/api/v1/schema": {"get": {"operationId": "getSchema", "parameters": [{"$ref": "#/components/parameters/RequestId"}], "responses": {"200": {"description": "OpenAPI document", "content": {REST_CONTENT_TYPE: {"schema": {"type": "object"}}}}, "406": {"$ref": "#/components/responses/Problem"}}}},
        "/api/v1/health": {"get": {"operationId": "getHealth", "parameters": [{"$ref": "#/components/parameters/RequestId"}], "responses": {"200": {"description": "Health report", "content": {REST_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/HealthReport"}}}}, "401": {"$ref": "#/components/responses/Problem"}, "503": {"$ref": "#/components/responses/Problem"}}}},
        "/api/v1/readiness": {"get": {"operationId": "getReadiness", "parameters": [{"$ref": "#/components/parameters/RequestId"}], "responses": {"200": {"description": "Ready", "content": {REST_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/HealthReport"}}}}, "401": {"$ref": "#/components/responses/Problem"}, "503": {"$ref": "#/components/responses/Problem"}}}},
        "/api/v1/commands": {"post": {"operationId": "submitCommand", "parameters": [{"$ref": "#/components/parameters/RequestId"}], "requestBody": {"required": True, "content": {REST_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/CommandRequest"}}}}, "responses": {"202": {"description": "Accepted", "content": {REST_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/CommandResponse"}}}}, "200": {"description": "Settled", "content": {REST_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/CommandResponse"}}}}, "400": {"$ref": "#/components/responses/Problem"}, "401": {"$ref": "#/components/responses/Problem"}, "403": {"$ref": "#/components/responses/Problem"}, "409": {"$ref": "#/components/responses/Problem"}, "413": {"$ref": "#/components/responses/Problem"}, "415": {"$ref": "#/components/responses/Problem"}, "422": {"$ref": "#/components/responses/Problem"}, "429": {"$ref": "#/components/responses/Problem"}, "503": {"$ref": "#/components/responses/Problem"}}}},
        "/api/v1/jobs": {"get": {"operationId": "listJobs", "parameters": [{"$ref": "#/components/parameters/RequestId"}, {"$ref": "#/components/parameters/Limit"}, {"$ref": "#/components/parameters/Cursor"}, {"$ref": "#/components/parameters/State"}, {"$ref": "#/components/parameters/Phase"}], "responses": {"200": {"description": "Status page", "content": {REST_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/StatusResponse"}}}}, "400": {"$ref": "#/components/responses/Problem"}, "401": {"$ref": "#/components/responses/Problem"}, "503": {"$ref": "#/components/responses/Problem"}}}},
        "/api/v1/jobs/{job_id}": {"get": {"operationId": "getJobStatus", "parameters": [{"$ref": "#/components/parameters/RequestId"}, {"$ref": "#/components/parameters/JobId"}, {"$ref": "#/components/parameters/IfNoneMatch"}], "responses": {"200": {"description": "Job status", "headers": {"ETag": {"$ref": "#/components/headers/ETag"}}, "content": {REST_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/StatusResponse"}}}}, "304": {"description": "Status has not changed"}, "400": {"$ref": "#/components/responses/Problem"}, "401": {"$ref": "#/components/responses/Problem"}, "404": {"$ref": "#/components/responses/Problem"}, "503": {"$ref": "#/components/responses/Problem"}}}},
        "/api/v1/jobs/{job_id}/events": {"get": {"operationId": "listJobEvents", "parameters": [{"$ref": "#/components/parameters/RequestId"}, {"$ref": "#/components/parameters/JobId"}, {"$ref": "#/components/parameters/Limit"}, {"$ref": "#/components/parameters/AfterSequence"}], "responses": {"200": {"description": "Event page", "content": {REST_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/EventPage"}}}}, "400": {"$ref": "#/components/responses/Problem"}, "401": {"$ref": "#/components/responses/Problem"}, "503": {"$ref": "#/components/responses/Problem"}}}},
        "/api/v1/jobs/{job_id}/evidence": {"get": {"operationId": "listJobEvidence", "parameters": [{"$ref": "#/components/parameters/RequestId"}, {"$ref": "#/components/parameters/JobId"}, {"$ref": "#/components/parameters/Limit"}, {"$ref": "#/components/parameters/Offset"}], "responses": {"200": {"description": "Evidence page", "content": {REST_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/EvidencePage"}}}}, "400": {"$ref": "#/components/responses/Problem"}, "401": {"$ref": "#/components/responses/Problem"}, "503": {"$ref": "#/components/responses/Problem"}}}},
        "/api/v1/lineage/outputs/{output_id}": {"get": {"operationId": "getOutputLineage", "parameters": [{"$ref": "#/components/parameters/RequestId"}, {"$ref": "#/components/parameters/OutputId"}], "responses": {"200": {"description": "Verified lineage graph", "content": {REST_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/LineageGraph"}}}}, "401": {"$ref": "#/components/responses/Problem"}, "422": {"$ref": "#/components/responses/Problem"}, "503": {"$ref": "#/components/responses/Problem"}}}},
        "/api/v1/lineage/extractions/{extraction_id}": {"get": {"operationId": "getExtractionLineage", "parameters": [{"$ref": "#/components/parameters/RequestId"}, {"$ref": "#/components/parameters/ExtractionId"}, {"$ref": "#/components/parameters/Limit"}, {"$ref": "#/components/parameters/Offset"}], "responses": {"200": {"description": "Verified lineage graph", "content": {REST_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/LineageGraph"}}}}, "400": {"$ref": "#/components/responses/Problem"}, "401": {"$ref": "#/components/responses/Problem"}, "422": {"$ref": "#/components/responses/Problem"}, "503": {"$ref": "#/components/responses/Problem"}}}},
    },
    "components": {
        "parameters": {
            "RequestId": {"name": "X-Request-ID", "in": "header", "required": False, "schema": {"type": "string", "minLength": 1, "maxLength": 256}},
            "IfNoneMatch": {"name": "If-None-Match", "in": "header", "required": False, "schema": {"type": "string", "maxLength": 256}},
            "JobId": {"name": "job_id", "in": "path", "required": True, "schema": {"type": "string", "minLength": 1, "maxLength": 256}},
            "OutputId": {"name": "output_id", "in": "path", "required": True, "schema": {"type": "string", "minLength": 1, "maxLength": 256}},
            "ExtractionId": {"name": "extraction_id", "in": "path", "required": True, "schema": {"type": "string", "minLength": 1, "maxLength": 256}},
            "Limit": {"name": "limit", "in": "query", "required": False, "schema": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 100}},
            "Offset": {"name": "offset", "in": "query", "schema": {"type": "integer", "minimum": 0, "maximum": _MAX_QUERY_OFFSET}},
            "AfterSequence": {"name": "after_sequence", "in": "query", "schema": {"type": "integer", "minimum": 0, "maximum": _MAX_QUERY_OFFSET}},
            "Cursor": {"name": "cursor", "in": "query", "schema": {"type": "string", "maxLength": 2048}},
            "State": {"name": "state", "in": "query", "schema": {"type": "string", "maxLength": 256}},
            "Phase": {"name": "phase", "in": "query", "schema": {"type": "string", "maxLength": 256}},
        },
        "schemas": {
            "CommandTarget": {"type": "object", "additionalProperties": False, "required": ["scope"], "properties": {"scope": {"type": "string", "enum": ["submission", "job", "phase", "attempt"]}, "job_id": {"type": ["string", "null"], "maxLength": 256}, "phase_run_id": {"type": ["string", "null"], "maxLength": 256}, "attempt_id": {"type": ["string", "null"], "maxLength": 256}}},
            "ExpectedVersion": {"type": "object", "additionalProperties": False, "required": ["state", "version"], "properties": {"state": {"type": "string", "minLength": 1, "maxLength": 256}, "version": {"type": "integer", "minimum": 0}}},
            "CommandRequest": {"type": "object", "additionalProperties": False, "required": ["schema_version", "request_id", "action", "target", "idempotency_key", "actor", "reason", "expected", "payload"], "properties": {"schema_version": {"const": "atlas-api/v1"}, "request_id": {"type": "string", "minLength": 1, "maxLength": 256}, "action": {"type": "string", "enum": ["submit", "pause", "resume", "cancel", "retry", "reconcile", "review"]}, "target": {"$ref": "#/components/schemas/CommandTarget"}, "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 256}, "actor": {"type": "string", "minLength": 1, "maxLength": 256}, "reason": {"type": "string", "minLength": 1, "maxLength": 1024}, "expected": {"oneOf": [{"$ref": "#/components/schemas/ExpectedVersion"}, {"type": "null"}]}, "payload": {"type": "object", "additionalProperties": True}, "correlation_id": {"type": ["string", "null"], "maxLength": 256}, "request_digest": {"type": "string", "pattern": "^[0-9a-f]{64}$"}}},
            "CommandResponse": {"type": "object", "additionalProperties": False, "required": ["schema_version", "request_id", "command_id", "outcome", "state", "http_status", "command"], "properties": {"schema_version": {"const": "atlas-api/v1"}, "request_id": {"type": "string"}, "command_id": {"type": "string"}, "outcome": {"type": "string", "enum": ["accepted", "succeeded", "rejected", "conflict"]}, "state": {"type": "string", "enum": ["pending", "applied", "rejected", "conflict"]}, "http_status": {"type": "integer", "minimum": 200, "maximum": 599}, "command": {"type": "object", "additionalProperties": False}}},
            "Problem": {"type": "object", "additionalProperties": False, "required": ["schema_version", "code", "message", "http_status", "retryable", "request_id", "field"], "properties": {"schema_version": {"const": "atlas-api/problem/v1"}, "code": {"type": "string"}, "message": {"type": "string"}, "http_status": {"type": "integer", "minimum": 400, "maximum": 599}, "retryable": {"type": "boolean"}, "request_id": {"type": ["string", "null"]}, "field": {"type": ["string", "null"]}}},
            "StatusResponse": {"type": "object", "required": ["schema_version", "request_id", "payload"], "properties": {"schema_version": {"const": "atlas-api/status/v1"}, "request_id": {"type": ["string", "null"]}, "payload": {"type": "object", "additionalProperties": True}}},
            "HealthReport": {"type": "object", "required": ["schema_version", "reason_catalog_version", "liveness", "readiness", "checks", "evaluated_at", "report_digest"], "properties": {"schema_version": {"const": "atlas-health/v1"}, "reason_catalog_version": {"type": "string"}, "liveness": {"type": "boolean"}, "readiness": {"type": "boolean"}, "checks": {"type": "array", "maxItems": 64, "items": {"type": "object", "additionalProperties": True}}, "evaluated_at": {"type": "string", "format": "date-time"}, "report_digest": {"type": "string", "pattern": "^[0-9a-f]{64}$"}}},
            "EventPage": {"type": "object", "required": ["schema_version", "stream_key", "events", "next_sequence", "has_more", "gap_detected"], "properties": {"schema_version": {"const": "atlas-event-read/v1"}, "stream_key": {"type": "string"}, "events": {"type": "array", "maxItems": 1000, "items": {"type": "object", "additionalProperties": True}}, "next_sequence": {"type": ["integer", "null"]}, "has_more": {"type": "boolean"}, "gap_detected": {"type": "boolean"}, "gap_reason": {"type": ["string", "null"]}, "retention_watermark": {"type": ["integer", "null"]}, "incompatible_schema_versions": {"type": "array", "items": {"type": "string"}}}},
            "EvidencePage": {"type": "object", "required": ["schema_version", "subject_kind", "subject_ref", "records", "limit", "offset", "next_offset"], "properties": {"schema_version": {"const": "atlas-evidence-read/v1"}, "subject_kind": {"const": "job"}, "subject_ref": {"type": "string"}, "records": {"type": "array", "maxItems": 100, "items": {"type": "object", "additionalProperties": True}}, "limit": {"type": "integer"}, "offset": {"type": "integer"}, "next_offset": {"type": ["integer", "null"]}}},
            "LineageGraph": {"type": "object", "required": ["schema_version"], "properties": {"schema_version": {"const": "atlas-lineage-read/v1"}, "paths": {"type": "array", "items": {"type": "object", "additionalProperties": True}}, "nodes": {"type": "array", "items": {"type": "object", "additionalProperties": True}}, "edges": {"type": "array", "items": {"type": "object", "additionalProperties": True}}}},
        },
        "headers": {"ETag": {"description": "Strong validator for the public status projection", "schema": {"type": "string", "minLength": 3, "maxLength": 256}}},
        "securitySchemes": {"BearerAuth": {"type": "http", "scheme": "bearer", "description": "Deployment-provided authentication; optional for loopback-only use."}},
        "responses": {"Problem": {"description": "Stable machine-readable problem", "content": {REST_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}}}},
    },
}


async def _guard(request: Any, dependencies: RestDependencies, config: RestConfig, *, operation: str, resource: Any = None, authorize: bool = True) -> tuple[AuthenticatedPrincipal | None, ApiProblem | None]:
    request_id = _request_id(request.headers.get("x-request-id"))
    if request.headers.get("x-request-id") is not None and request_id is None:
        return None, _problem("invalid_request", 400, field="X-Request-ID")
    if not _accepts_json(request):
        return None, _problem("not_acceptable", 406, request_id=request_id)
    principal: AuthenticatedPrincipal | None = None
    if dependencies.authenticator is not None:
        try:
            candidate = await _maybe_await(dependencies.authenticator(dict(request.headers.items())))
            if candidate is not None and not isinstance(candidate, AuthenticatedPrincipal):
                return None, _problem("authentication_required", 401, request_id=request_id)
            principal = candidate
        except Exception:
            return None, _problem("unavailable", 503, request_id=request_id, retryable=True)
    if config.require_auth and principal is None:
        return None, _problem("authentication_required", 401, request_id=request_id)
    if dependencies.rate_limiter is not None:
        try:
            allowed = await _maybe_await(dependencies.rate_limiter(principal.subject if principal else "anonymous", request.url.path))
        except Exception:
            return None, _problem("unavailable", 503, request_id=request_id, retryable=True)
        if not allowed:
            return None, _problem("rate_limited", 429, request_id=request_id, retryable=True)
    if authorize and dependencies.authorizer is not None:
        try:
            allowed = await _maybe_await(dependencies.authorizer(principal, operation, resource))
        except Exception:
            return None, _problem("unavailable", 503, request_id=request_id, retryable=True)
        if not allowed:
            return None, _problem("forbidden", 403, request_id=request_id)
    return principal, None


async def _authorize(
    request: Any,
    dependencies: RestDependencies,
    principal: AuthenticatedPrincipal | None,
    *,
    operation: str,
    resource: Any = None,
) -> ApiProblem | None:
    """Run the policy decision after request parsing without repeating admission."""

    if dependencies.authorizer is None:
        return None
    try:
        allowed = await _maybe_await(dependencies.authorizer(principal, operation, resource))
    except Exception:
        return _problem(
            "unavailable",
            503,
            request_id=_request_id(request.headers.get("x-request-id")),
            retryable=True,
        )
    if not allowed:
        return _problem("forbidden", 403, request_id=_request_id(request.headers.get("x-request-id")))
    return None


async def _run_with_timeout(awaitable: Any, config: RestConfig) -> Any:
    return await asyncio.wait_for(awaitable, timeout=float(config.request_timeout_seconds))


def create_app(dependencies: RestDependencies, *, config: RestConfig | None = None) -> Any:
    """Create an optional Starlette ASGI application without starting it."""

    try:
        from starlette.applications import Starlette
        from starlette.routing import Route
    except ImportError as exc:  # pragma: no cover - exercised in reduced installs
        raise RestDependencyError("install the optional atlas-pipeline[rest] extra") from exc

    if not isinstance(dependencies, RestDependencies):
        raise TypeError("dependencies must be RestDependencies")
    config = config or RestConfig()
    if not config.loopback_only and (
        not config.tls_enabled
        or dependencies.authenticator is None
        or dependencies.authorizer is None
        or dependencies.rate_limiter is None
        or dependencies.audit_recorder is None
    ):
        raise RestConfigurationError("non-loopback REST requires TLS, authentication, authorization, rate limiting, and audit recording")
    if config.require_auth and dependencies.authenticator is None:
        raise RestConfigurationError("require_auth needs an authenticator")

    command_adapter = CommandContractAdapter(dependencies.command_service)
    status_adapter = StatusContractAdapter(dependencies.status_service)
    redactor = Redactor()

    async def openapi_endpoint(request: Any) -> Any:
        _, problem = await _guard(request, dependencies, config, operation="schema")
        if problem is not None:
            return _problem_response(problem)
        if not _accepts_json(request):
            return _problem_response(_problem("not_acceptable", 406, request_id=_request_id(request.headers.get("x-request-id"))))
        return _response(copy.deepcopy(OPENAPI_DOCUMENT), 200, request_id=_request_id(request.headers.get("x-request-id")))

    async def _health_report(request: Any, *, operation: str) -> tuple[HealthReport | None, ApiProblem | None]:
        _, problem = await _guard(request, dependencies, config, operation=operation)
        if problem is not None:
            return None, problem
        try:
            report: HealthReport = await _run_with_timeout(dependencies.health_evaluator.evaluate(), config)
        except asyncio.TimeoutError:
            return None, _problem(
                "unavailable",
                503,
                request_id=_request_id(request.headers.get("x-request-id")),
                retryable=True,
            )
        except Exception:
            return None, _problem("internal", 500, request_id=_request_id(request.headers.get("x-request-id")))
        return report, None

    async def health_endpoint(request: Any) -> Any:
        report, problem = await _health_report(request, operation="health")
        if problem is not None:
            return _problem_response(problem)
        assert report is not None
        return _response(report.to_dict(), 200, request_id=_request_id(request.headers.get("x-request-id")))

    async def readiness_endpoint(request: Any) -> Any:
        report, problem = await _health_report(request, operation="readiness")
        if problem is not None:
            return _problem_response(problem)
        assert report is not None
        return _response(
            report.to_dict(),
            200 if report.readiness else 503,
            request_id=_request_id(request.headers.get("x-request-id")),
        )

    async def command_endpoint(request: Any) -> Any:
        request_id = _request_id(request.headers.get("x-request-id"))
        principal, problem = await _guard(request, dependencies, config, operation="command", authorize=False)
        if problem is not None:
            return _problem_response(problem)
        if not _is_json_content_type(request):
            return _problem_response(_problem("unsupported_media_type", 415, request_id=request_id))
        body, body_problem = await _bounded_body(request, maximum=config.max_body_bytes)
        if body_problem is not None:
            body_problem = ApiProblem(body_problem.code, body_problem.http_status, body_problem.retryable, request_id, body_problem.field)
            return _problem_response(body_problem)
        try:
            typed = ApiCommandRequest.from_json(body or b"")
        except ApiUnsupportedVersionError as exc:
            return _problem_response(_problem("unsupported_version", 400, request_id=request_id, field=exc.field))
        except ApiContractError as exc:
            return _problem_response(_contract_problem(exc, request_id=request_id))
        authorization_problem = await _authorize(
            request,
            dependencies,
            principal,
            operation="command",
            resource=typed,
        )
        if authorization_problem is not None:
            audit_ok = await _record_audit(
                dependencies,
                _command_audit_event(
                    typed,
                    principal,
                    outcome="denied",
                    policy="deny",
                    result_code=authorization_problem.code,
                ),
            )
            if not audit_ok:
                return _problem_response(_problem("unavailable", 503, request_id=request_id, retryable=True))
            return _problem_response(authorization_problem)
        if not await _record_audit(
            dependencies,
            _command_audit_event(typed, principal, outcome="admitted", policy="allow"),
        ):
            return _problem_response(_problem("unavailable", 503, request_id=request_id, retryable=True))
        try:
            result = await _run_with_timeout(command_adapter.execute(typed), config)
        except asyncio.TimeoutError:
            await _record_audit(
                dependencies,
                _command_audit_event(typed, principal, outcome="unavailable", policy="allow", result_code="timeout"),
            )
            return _problem_response(_problem("unavailable", 503, request_id=typed.request_id, retryable=True))
        if result.problem is not None:
            if not await _record_audit(
                dependencies,
                _command_audit_event(
                    typed,
                    principal,
                    outcome="rejected",
                    policy="allow",
                    result_code=result.problem.code,
                ),
            ):
                return _problem_response(_problem("unavailable", 503, request_id=typed.request_id, retryable=True))
            return _problem_response(result.problem, request_id=typed.request_id)
        assert result.response is not None
        if not await _record_audit(
            dependencies,
            _command_audit_event(
                typed,
                principal,
                outcome=result.response.outcome.value,
                policy="allow",
                command_id=result.response.command_id,
                result_code=result.response.command.get("result_code"),
            ),
        ):
            return _problem_response(_problem("unavailable", 503, request_id=typed.request_id, retryable=True))
        return _response(result.response.to_dict(), result.response.http_status, request_id=typed.request_id)

    async def jobs_endpoint(request: Any) -> Any:
        request_id = _request_id(request.headers.get("x-request-id"))
        _, problem = await _guard(request, dependencies, config, operation="status")
        if problem is not None:
            return _problem_response(problem)
        try:
            query = _query_mapping(
                request,
                allowed=frozenset({"schema_version", "limit", "cursor", "state", "phase"}),
            )
            query["schema_version"] = query.get("schema_version", API_PAGINATION_SCHEMA_VERSION)
            result: ApiStatusResult = await _run_with_timeout(status_adapter.list_jobs(query, request_id=request_id), config)
        except ApiContractError as exc:
            return _problem_response(_contract_problem(exc, request_id=request_id))
        except asyncio.TimeoutError:
            return _problem_response(_problem("unavailable", 503, request_id=request_id, retryable=True))
        if result.problem is not None:
            return _problem_response(result.problem, request_id=request_id)
        assert result.response is not None
        return _response(result.response.to_dict(), 200, request_id=request_id)

    async def job_endpoint(request: Any) -> Any:
        request_id = _request_id(request.headers.get("x-request-id"))
        try:
            job_id = _path_id(request.path_params["job_id"], field_name="job_id")
        except ApiContractError as exc:
            return _problem_response(_contract_problem(exc, request_id=request_id))
        _, problem = await _guard(request, dependencies, config, operation="status", resource=job_id)
        if problem is not None:
            return _problem_response(problem)
        try:
            result = await _run_with_timeout(status_adapter.get_job(job_id, request_id=request_id), config)
        except asyncio.TimeoutError:
            return _problem_response(_problem("unavailable", 503, request_id=request_id, retryable=True))
        if result.problem is not None:
            return _problem_response(result.problem, request_id=request_id)
        assert result.response is not None
        response_document = result.response.to_dict()
        etag = _etag(response_document["payload"])
        if _if_none_match_matches(request.headers.get("if-none-match"), etag):
            return _response({}, 304, request_id=request_id, extra_headers={"ETag": etag})
        return _response(response_document, 200, request_id=request_id, extra_headers={"ETag": etag})

    async def events_endpoint(request: Any) -> Any:
        request_id = _request_id(request.headers.get("x-request-id"))
        try:
            job_id = _path_id(request.path_params["job_id"], field_name="job_id")
            query = _query_mapping(request, allowed=frozenset({"after_sequence", "limit"}))
            after_sequence = _query_integer(query.get("after_sequence"), field_name="after_sequence", minimum=0, maximum=_MAX_QUERY_OFFSET)
            limit = _query_integer(query.get("limit"), field_name="limit", minimum=1, maximum=_MAX_EVENT_QUERY_LIMIT)
        except ApiContractError as exc:
            return _problem_response(_contract_problem(exc, request_id=request_id))
        _, problem = await _guard(request, dependencies, config, operation="events", resource=job_id)
        if problem is not None:
            return _problem_response(problem)
        if dependencies.event_queries is None:
            return _problem_response(_problem("unavailable", 503, request_id=request_id, retryable=True))
        try:
            page = await _run_with_timeout(dependencies.event_queries.replay(f"job:{job_id}", after_sequence=after_sequence, limit=limit), config)
            return _response(_event_document(page, redactor), 200, request_id=request_id)
        except asyncio.TimeoutError:
            return _problem_response(_problem("unavailable", 503, request_id=request_id, retryable=True))
        except ValueError as exc:
            del exc
            return _problem_response(_problem("invalid_request", 400, request_id=request_id))
        except Exception:
            return _problem_response(_problem("internal", 500, request_id=request_id))

    async def evidence_endpoint(request: Any) -> Any:
        request_id = _request_id(request.headers.get("x-request-id"))
        try:
            job_id = _path_id(request.path_params["job_id"], field_name="job_id")
            query = _query_mapping(request, allowed=frozenset({"limit", "offset"}))
            limit = _query_integer(query.get("limit"), field_name="limit", minimum=1, maximum=_MAX_EVIDENCE_QUERY_LIMIT)
            offset = _query_integer(query.get("offset"), field_name="offset", minimum=0, maximum=_MAX_QUERY_OFFSET)
        except ApiContractError as exc:
            return _problem_response(_contract_problem(exc, request_id=request_id))
        _, problem = await _guard(request, dependencies, config, operation="evidence", resource=job_id)
        if problem is not None:
            return _problem_response(problem)
        if dependencies.evidence_service is None:
            return _problem_response(_problem("unavailable", 503, request_id=request_id, retryable=True))
        try:
            records = await _run_with_timeout(
                dependencies.evidence_service.current_for_subject("job", job_id, limit=limit, offset=offset),
                config,
            )
            safe_records = []
            for record in records:
                safe = redactor.redact_value(record.to_dict(), field_name="evidence_record")
                if isinstance(safe, dict):
                    safe_records.append(safe)
            payload = {
                "schema_version": "atlas-evidence-read/v1",
                "subject_kind": "job",
                "subject_ref": job_id,
                "records": safe_records,
                "limit": limit,
                "offset": offset,
                "next_offset": offset + limit if len(records) == limit else None,
            }
            return _response(payload, 200, request_id=request_id)
        except asyncio.TimeoutError:
            return _problem_response(_problem("unavailable", 503, request_id=request_id, retryable=True))
        except Exception:
            return _problem_response(_problem("internal", 500, request_id=request_id))

    async def lineage_output_endpoint(request: Any) -> Any:
        request_id = _request_id(request.headers.get("x-request-id"))
        try:
            output_id = _path_id(request.path_params["output_id"], field_name="output_id")
        except ApiContractError as exc:
            return _problem_response(_contract_problem(exc, request_id=request_id))
        _, problem = await _guard(request, dependencies, config, operation="lineage", resource=output_id)
        if problem is not None:
            return _problem_response(problem)
        if dependencies.lineage_service is None:
            return _problem_response(_problem("unavailable", 503, request_id=request_id, retryable=True))
        try:
            graph = await _run_with_timeout(dependencies.lineage_service.lineage_for_output(output_id), config)
            return _response(_lineage_document(graph, redactor), 200, request_id=request_id)
        except LineageIntegrityError:
            return _problem_response(_problem("invalid_target", 422, request_id=request_id, field="output_id"))
        except asyncio.TimeoutError:
            return _problem_response(_problem("unavailable", 503, request_id=request_id, retryable=True))
        except Exception:
            return _problem_response(_problem("internal", 500, request_id=request_id))

    async def lineage_extraction_endpoint(request: Any) -> Any:
        request_id = _request_id(request.headers.get("x-request-id"))
        try:
            extraction_id = _path_id(request.path_params["extraction_id"], field_name="extraction_id")
            query = _query_mapping(request, allowed=frozenset({"limit", "offset"}))
            limit = _query_integer(query.get("limit"), field_name="limit", minimum=1, maximum=_MAX_EVENT_QUERY_LIMIT)
            offset = _query_integer(query.get("offset"), field_name="offset", minimum=0, maximum=_MAX_QUERY_OFFSET)
        except ApiContractError as exc:
            return _problem_response(_contract_problem(exc, request_id=request_id))
        _, problem = await _guard(request, dependencies, config, operation="lineage", resource=extraction_id)
        if problem is not None:
            return _problem_response(problem)
        if dependencies.lineage_service is None:
            return _problem_response(_problem("unavailable", 503, request_id=request_id, retryable=True))
        try:
            graph = await _run_with_timeout(
                dependencies.lineage_service.lineage_for_extraction(extraction_id, limit=limit, offset=offset),
                config,
            )
            return _response(_lineage_document(graph, redactor), 200, request_id=request_id)
        except LineageIntegrityError:
            return _problem_response(_problem("invalid_target", 422, request_id=request_id, field="extraction_id"))
        except asyncio.TimeoutError:
            return _problem_response(_problem("unavailable", 503, request_id=request_id, retryable=True))
        except Exception:
            return _problem_response(_problem("internal", 500, request_id=request_id))

    async def not_found_handler(request: Any, exc: Exception) -> Any:
        del exc
        return _problem_response(_problem("invalid_target", 404, request_id=_request_id(request.headers.get("x-request-id"))))

    async def method_not_allowed_handler(request: Any, exc: Exception) -> Any:
        del exc
        return _problem_response(_problem("invalid_request", 405, request_id=_request_id(request.headers.get("x-request-id"))))

    async def unhandled_handler(request: Any, exc: Exception) -> Any:
        del exc
        return _problem_response(_problem("internal", 500, request_id=_request_id(request.headers.get("x-request-id"))))

    routes = [
        Route("/api/v1/openapi.json", openapi_endpoint, methods=["GET"]),
        Route("/api/v1/schema", openapi_endpoint, methods=["GET"]),
        Route("/api/v1/health", health_endpoint, methods=["GET"]),
        Route("/api/v1/readiness", readiness_endpoint, methods=["GET"]),
        Route("/api/v1/commands", command_endpoint, methods=["POST"]),
        Route("/api/v1/jobs", jobs_endpoint, methods=["GET"]),
        Route("/api/v1/jobs/{job_id}/events", events_endpoint, methods=["GET"]),
        Route("/api/v1/jobs/{job_id}/evidence", evidence_endpoint, methods=["GET"]),
        Route("/api/v1/jobs/{job_id}", job_endpoint, methods=["GET"]),
        Route("/api/v1/lineage/outputs/{output_id}", lineage_output_endpoint, methods=["GET"]),
        Route("/api/v1/lineage/extractions/{extraction_id}", lineage_extraction_endpoint, methods=["GET"]),
    ]
    app = Starlette(
        debug=False,
        routes=routes,
        exception_handlers={404: not_found_handler, 405: method_not_allowed_handler, Exception: unhandled_handler},
    )
    app.state.atlas_rest_config = config
    app.state.atlas_rest_dependencies = dependencies
    app.state.atlas_rest_schema_version = REST_SCHEMA_VERSION
    return app


__all__ = [
    "DEFAULT_MAX_BODY_BYTES",
    "OPENAPI_DOCUMENT",
    "REST_CONTENT_TYPE",
    "REST_SCHEMA_VERSION",
    "RestConfig",
    "RestConfigurationError",
    "RestDependencyError",
    "create_app",
]
