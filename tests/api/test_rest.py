"""ASGI-level REST v1 contract, safety, and convergence tests."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import yaml
from jsonschema import Draft202012Validator

from atlas.api import (
    API_SCHEMA_VERSION,
    AuthenticatedPrincipal,
    OPENAPI_DOCUMENT,
    RestConfig,
    RestConfigurationError,
    RestDependencies,
    create_app,
)
from atlas.core.job_store import JobRecord, JobStore
from atlas.core.lifecycle import LifecycleCoordinator
from atlas.models.commands import CommandTarget
from atlas.models.states import StateEntity, TransitionCommand, TransitionReason


async def _running_job(store: JobStore, *, job_id: str = "rest-job") -> JobRecord:
    await store.connect()
    job = JobRecord(job_id=job_id, root_id=str(uuid4()), source_path="/private/source")
    await store.create_job(job)
    await LifecycleCoordinator(store.state_store).transition_job(
        TransitionCommand(
            entity=StateEntity.JOB,
            entity_id=job.job_id,
            current="pending",
            requested="running",
            reason=TransitionReason.WORKER_CLAIMED,
            expected_version=job.state_version,
            correlation_id=str(uuid4()),
        ),
        job=job,
    )
    return job


def _command_body(job: JobRecord, *, request_id: str = "rest-command-1", version: int | None = None) -> dict[str, object]:
    return {
        "schema_version": API_SCHEMA_VERSION,
        "request_id": request_id,
        "action": "pause",
        "target": {"scope": "job", "job_id": job.job_id},
        "idempotency_key": f"rest-pause-{job.job_id}-{request_id}",
        "actor": "operator",
        "reason": "hold for review",
        "expected": {"state": job.lifecycle_state, "version": job.state_version if version is None else version},
        "payload": {},
    }


async def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


@pytest.mark.asyncio
async def test_rest_routes_status_events_evidence_lineage_and_etag_are_bounded() -> None:
    store = JobStore(":memory:")
    job = await _running_job(store)
    app = create_app(RestDependencies.from_state_store(store.state_store))
    async with await _client(app) as client:
        openapi = await client.get("/api/v1/openapi.json", headers={"X-Request-ID": "request-1"})
        assert openapi.status_code == 200
        assert openapi.headers["x-request-id"] == "request-1"
        assert openapi.json() == OPENAPI_DOCUMENT

        schema = await client.get("/api/v1/schema", headers={"Accept": "text/plain"})
        assert schema.status_code == 406
        assert schema.json()["code"] == "not_acceptable"

        health = await client.get("/api/v1/health")
        assert health.status_code == 200
        assert health.json()["schema_version"] == "atlas-health/v1"
        readiness = await client.get("/api/v1/readiness")
        assert readiness.status_code in {200, 503}
        assert readiness.json().get("schema_version") in {"atlas-health/v1", "atlas-api/problem/v1"}

        jobs = await client.get("/api/v1/jobs")
        assert jobs.status_code == 200
        assert jobs.json()["schema_version"] == "atlas-api/status/v1"
        assert jobs.json()["payload"]["items"]

        status = await client.get(f"/api/v1/jobs/{job.job_id}")
        assert status.status_code == 200
        assert status.headers["etag"].startswith('"')
        public_status = status.json()["payload"]
        serialized_status = json.dumps(public_status)
        assert "/private/source" not in serialized_status
        assert "fencing_token" not in serialized_status

        not_modified = await client.get(
            f"/api/v1/jobs/{job.job_id}",
            headers={"If-None-Match": status.headers["etag"]},
        )
        assert not_modified.status_code == 304
        assert not_modified.content == b""
        assert not_modified.headers["etag"] == status.headers["etag"]

        events = await client.get(f"/api/v1/jobs/{job.job_id}/events?limit=10")
        assert events.status_code == 200
        assert events.json()["schema_version"] == "atlas-event-read/v1"
        assert all("payload" not in event for event in events.json()["events"])

        evidence = await client.get(f"/api/v1/jobs/{job.job_id}/evidence?limit=10")
        assert evidence.status_code == 200
        assert evidence.json()["schema_version"] == "atlas-evidence-read/v1"

        lineage = await client.get("/api/v1/lineage/outputs/absent-output")
        assert lineage.status_code == 422
        assert lineage.json()["code"] == "invalid_target"

        unknown_query = await client.get(f"/api/v1/jobs/{job.job_id}/events?unexpected=1")
        assert unknown_query.status_code == 400
        assert unknown_query.json()["code"] == "invalid_request"
        assert "access-control-allow-origin" not in status.headers
    await store.close()


@pytest.mark.asyncio
async def test_rest_command_retries_converge_with_local_service_and_stale_is_safe() -> None:
    store = JobStore(":memory:")
    job = await _running_job(store)
    dependencies = RestDependencies.from_state_store(store.state_store)
    app = create_app(dependencies)
    body = _command_body(job)
    async with await _client(app) as client:
        first = await client.post("/api/v1/commands", json=body)
        assert first.status_code in {200, 202}
        first_document = first.json()
        assert first_document["command_id"] == body["request_id"]

        retry = await client.post("/api/v1/commands", json=body)
        assert retry.status_code == first.status_code
        assert retry.json() == first_document

        local = await dependencies.command_service.submit(
            **{
                "action": body["action"],
                "actor": body["actor"],
                "reason": body["reason"],
                "target": CommandTarget(**body["target"]),
                "idempotency_key": body["idempotency_key"],
                "command_id": body["request_id"],
                "payload_digest": dependencies.command_service.digest_payload(body["payload"]),
                "expected_state": body["expected"]["state"],
                "expected_version": body["expected"]["version"],
            }
        )
        assert local.command_id == first_document["command_id"]
        assert local.record_digest == first_document["command"]["record_digest"]

        stale = _command_body(job, request_id="rest-command-stale", version=job.state_version + 1)
        stale["idempotency_key"] = "rest-stale-version"
        response = await client.post("/api/v1/commands", json=stale)
        assert response.status_code == 409
        assert response.json()["code"] == "stale_version"
        assert await dependencies.command_service.get("rest-command-stale") is None

        duplicate_json = b'{"schema_version":"atlas-api/v1","schema_version":"atlas-api/v1"}'
        duplicate = await client.post(
            "/api/v1/commands",
            content=duplicate_json,
            headers={"Content-Type": "application/json"},
        )
        assert duplicate.status_code == 400
        assert duplicate.json()["code"] == "duplicate_field"

        unsupported = await client.post("/api/v1/commands", content=b"{}", headers={"Content-Type": "text/plain"})
        assert unsupported.status_code == 415
        assert unsupported.json()["code"] == "unsupported_media_type"

        bounded_app = create_app(dependencies, config=RestConfig(max_body_bytes=1024))
        async with await _client(bounded_app) as bounded_client:
            oversized = await bounded_client.post(
                "/api/v1/commands",
                content=b"{" + b"a" * 2048 + b"}",
                headers={"Content-Type": "application/json"},
            )
        assert oversized.status_code == 413
        assert oversized.json()["code"] == "request_too_large"
    await store.close()


@pytest.mark.asyncio
async def test_rest_auth_authorization_and_rate_limit_are_single_admission_steps() -> None:
    store = JobStore(":memory:")
    job = await _running_job(store)
    calls: list[tuple[str, str]] = []
    audit_events: list[dict[str, object]] = []

    async def authenticate(headers):
        return AuthenticatedPrincipal("operator") if headers.get("authorization") == "Bearer test" else None

    async def authorize(principal, operation, resource):
        del resource
        calls.append((principal.subject if principal else "anonymous", operation))
        return principal is not None

    async def rate_limit(subject, path):
        calls.append((subject, path))
        return True

    async def audit(event):
        audit_events.append(dict(event))

    dependencies = RestDependencies.from_state_store(
        store.state_store,
        authenticator=authenticate,
        authorizer=authorize,
        rate_limiter=rate_limit,
        audit_recorder=audit,
    )
    app = create_app(dependencies, config=RestConfig(require_auth=True))
    async with await _client(app) as client:
        unauthenticated = await client.get("/api/v1/health")
        assert unauthenticated.status_code == 401
        assert unauthenticated.json()["code"] == "authentication_required"

        calls.clear()
        authorized = await client.post(
            "/api/v1/commands",
            json=_command_body(job, request_id="auth-command"),
            headers={"Authorization": "Bearer test"},
        )
        assert authorized.status_code in {200, 202}
        assert calls.count(("operator", "/api/v1/commands")) == 1
        assert calls.count(("operator", "command")) == 1
        assert [event["outcome"] for event in audit_events] == ["admitted", "accepted"]
        assert audit_events[-1]["command_id"] == "auth-command"
    await store.close()


@pytest.mark.asyncio
async def test_rest_rate_limit_and_authorization_fail_closed() -> None:
    store = JobStore(":memory:")
    await store.connect()

    async def authenticate(headers):
        del headers
        return AuthenticatedPrincipal("operator")

    async def deny(principal, operation, resource):
        del principal, operation, resource
        return False

    denied_dependencies = RestDependencies.from_state_store(
        store.state_store,
        authenticator=authenticate,
        authorizer=deny,
        rate_limiter=lambda subject, path: True,
    )
    denied_app = create_app(denied_dependencies, config=RestConfig(require_auth=True))
    async with await _client(denied_app) as client:
        denied = await client.get("/api/v1/health")
        assert denied.status_code == 403
        assert denied.json()["code"] == "forbidden"

    limited_dependencies = RestDependencies.from_state_store(
        store.state_store,
        authenticator=authenticate,
        authorizer=lambda principal, operation, resource: True,
        rate_limiter=lambda subject, path: False,
    )
    limited_app = create_app(limited_dependencies, config=RestConfig(require_auth=True))
    async with await _client(limited_app) as client:
        limited = await client.get("/api/v1/health")
        assert limited.status_code == 429
        assert limited.json()["code"] == "rate_limited"
    await store.close()


@pytest.mark.asyncio
async def test_rest_configuration_fails_closed_for_non_loopback() -> None:
    store = JobStore(":memory:")
    dependencies = RestDependencies.from_state_store(store.state_store)
    with pytest.raises(RestConfigurationError):
        create_app(dependencies, config=RestConfig(bind_host="0.0.0.0"))

    secure = RestConfig(bind_host="0.0.0.0", tls_enabled=True, require_auth=True)
    secure_dependencies = RestDependencies.from_state_store(
        store.state_store,
        authenticator=lambda headers: AuthenticatedPrincipal("operator"),
        authorizer=lambda principal, operation, resource: True,
        rate_limiter=lambda subject, path: True,
        audit_recorder=lambda event: True,
    )
    app = create_app(secure_dependencies, config=secure)
    assert app.state.atlas_rest_config.bind_host == "0.0.0.0"
    await store.close()


def test_openapi_yaml_is_valid_and_route_operations_match_runtime_contract() -> None:
    spec = yaml.safe_load(Path("openapi/atlas-v1.yaml").read_text(encoding="utf-8"))
    assert spec["openapi"] == OPENAPI_DOCUMENT["openapi"]
    assert set(spec["paths"]) == set(OPENAPI_DOCUMENT["paths"])
    for path, operations in OPENAPI_DOCUMENT["paths"].items():
        assert set(spec["paths"][path]) == set(operations)
        for method, operation in operations.items():
            assert spec["paths"][path][method]["operationId"] == operation["operationId"]
            assert set(spec["paths"][path][method]["responses"]) == set(operation["responses"])
    assert set(spec["components"]["schemas"]) == set(OPENAPI_DOCUMENT["components"]["schemas"])
    assert set(spec["components"]["securitySchemes"]) == set(OPENAPI_DOCUMENT["components"]["securitySchemes"])
    for schema in spec["components"]["schemas"].values():
        Draft202012Validator.check_schema(schema)
