"""Strict parsing, canonical command equivalence, replay, and schema tests."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import pytest
from jsonschema import Draft202012Validator

from atlas.api.contracts import (
    API_SCHEMA_VERSION,
    ApiCommandRequest,
    ApiContractError,
    ApiPaginationRequest,
    ApiStatusResult,
    ApiStatusResponse,
    CommandContractAdapter,
    StatusContractAdapter,
)
from atlas.core.control_service import ControlRequestService
from atlas.core.job_store import JobRecord, JobStore
from atlas.core.lifecycle import LifecycleCoordinator
from atlas.models.states import StateEntity, TransitionCommand, TransitionReason
from atlas.service.commands import CommandService
from atlas.status.service import StatusService


def _schema() -> dict:
    return json.loads(Path("atlas/schema/api-contracts-v1.schema.json").read_text())


async def _running_job(store: JobStore) -> JobRecord:
    job = JobRecord(job_id="api-job", root_id=str(uuid4()), source_path="/private/source")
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


def _pause_request(job: JobRecord, *, version: int | None = None) -> ApiCommandRequest:
    return ApiCommandRequest.from_mapping(
        {
            "schema_version": API_SCHEMA_VERSION,
            "request_id": "api-request-1",
            "action": "pause",
            "target": {"scope": "job", "job_id": job.job_id},
            "idempotency_key": "api-pause-once",
            "actor": "operator",
            "reason": "hold for review",
            "expected": {"state": job.lifecycle_state, "version": job.state_version if version is None else version},
            "payload": {},
        }
    )


def test_contract_parser_rejects_duplicates_unknowns_and_mass_assignment():
    with pytest.raises(ApiContractError) as duplicate:
        ApiCommandRequest.from_json(
            '{"schema_version":"atlas-api/v1","schema_version":"atlas-api/v1"}'
        )
    assert duplicate.value.code == "duplicate_field"

    with pytest.raises(ApiContractError) as unknown:
        ApiCommandRequest.from_mapping(
            {
                "schema_version": API_SCHEMA_VERSION,
                "request_id": "r",
                "action": "submit",
                "target": {"scope": "submission"},
                "idempotency_key": "i",
                "actor": "a",
                "reason": "r",
                "expected": None,
                "payload": {},
                "state": "completed",
            }
        )
    assert unknown.value.field == "request.state"

    with pytest.raises(ApiContractError) as forbidden:
        ApiCommandRequest.from_mapping(
            {
                "schema_version": API_SCHEMA_VERSION,
                "request_id": "r",
                "action": "submit",
                "target": {"scope": "submission"},
                "idempotency_key": "i",
                "actor": "a",
                "reason": "r",
                "expected": None,
                "payload": {"fencing_token": "must-not-be-accepted"},
            }
        )
    assert forbidden.value.field == "payload.fencing_token"

    with pytest.raises(ApiContractError) as encoding:
        ApiCommandRequest.from_json(b"\xff")
    assert encoding.value.code == "invalid_request"

    with pytest.raises(ApiContractError) as version:
        ApiCommandRequest.from_mapping(
            {
                "schema_version": "atlas-api/v2",
                "request_id": "r",
                "action": "submit",
                "target": {"scope": "submission"},
                "idempotency_key": "i",
                "actor": "a",
                "reason": "r",
                "expected": None,
                "payload": {},
            }
        )
    assert version.value.code == "unsupported_version"

    request = ApiCommandRequest.from_mapping(
        {
            "schema_version": API_SCHEMA_VERSION,
            "request_id": "r",
            "action": "submit",
            "target": {"scope": "submission"},
            "idempotency_key": "i",
            "actor": "a",
            "reason": "r",
            "expected": None,
            "payload": {},
        }
    )
    assert ApiCommandRequest.from_mapping(request.to_dict()).request_digest == request.request_digest


@pytest.mark.asyncio
async def test_external_contract_and_local_service_share_command_outcome_and_replay_after_state_change():
    store = JobStore(":memory:")
    await store.connect()
    try:
        job = await _running_job(store)
        request = _pause_request(job)
        adapter = CommandContractAdapter(CommandService(store.state_store))
        external = await adapter.execute(request)
        assert external.ok
        assert external.response is not None
        assert external.response.outcome.value == "accepted"

        local = await CommandService(store.state_store).submit(**request.command_kwargs())
        assert local.command_id == external.response.command_id
        assert local.state == external.response.state == "pending"

        settled = await ControlRequestService(store.state_store, job_id=job.job_id).control_point()
        assert settled is not None
        replay = await adapter.execute(request)
        assert replay.ok and replay.response is not None
        assert replay.response.command_id == external.response.command_id
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_stale_external_precondition_is_machine_readable_and_does_not_create_command():
    store = JobStore(":memory:")
    await store.connect()
    try:
        job = await _running_job(store)
        request = _pause_request(job, version=job.state_version + 1)
        result = await CommandContractAdapter(CommandService(store.state_store)).execute(request)
        assert not result.ok
        assert result.problem is not None
        assert result.problem.code == "stale_version"
        assert result.problem.http_status == 409
        assert await CommandService(store.state_store).list(job_id=job.job_id) == ()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_contract_and_status_envelopes_validate_against_schema():
    store = JobStore(":memory:")
    await store.connect()
    try:
        job = await _running_job(store)
        request = _pause_request(job)
        request_errors = list(Draft202012Validator(_schema()).iter_errors(request.to_dict()))
        assert request_errors == []
        response = await CommandContractAdapter(CommandService(store.state_store)).execute(request)
        assert response.response is not None
        response_errors = list(Draft202012Validator(_schema()).iter_errors(response.response.to_dict()))
        assert response_errors == []

        status = await StatusService(store.state_store).get_job(job.job_id)
        assert status is not None
        envelope = ApiStatusResponse.from_status(status, request_id=request.request_id)
        status_errors = list(Draft202012Validator(_schema()).iter_errors(envelope.to_dict()))
        assert status_errors == []

        status_result = await StatusContractAdapter(StatusService(store.state_store)).get_job(
            job.job_id,
            request_id=request.request_id,
        )
        assert isinstance(status_result, ApiStatusResult)
        assert status_result.ok
        assert status_result.response is not None
        assert status_result.response.payload["external_schema_version"] == "atlas-status-public/v1"

        page_result = await StatusContractAdapter(StatusService(store.state_store)).list_jobs(
            ApiPaginationRequest.from_mapping(
                {"schema_version": "atlas-api/pagination/v1", "limit": 10}
            ),
            request_id=request.request_id,
        )
        assert page_result.ok
        assert page_result.response is not None
        page_errors = list(Draft202012Validator(_schema()).iter_errors(page_result.to_dict()))
        assert page_errors == []

        missing = await StatusContractAdapter(StatusService(store.state_store)).get_job("missing")
        assert not missing.ok
        assert missing.problem is not None
        assert missing.problem.code == "not_found"
        assert missing.problem.http_status == 404
    finally:
        await store.close()


def test_pagination_contract_is_bounded_and_versioned():
    page = ApiPaginationRequest.from_mapping(
        {"schema_version": "atlas-api/pagination/v1", "limit": 17, "state": "running"}
    )
    assert page.to_dict()["limit"] == 17
    with pytest.raises(ApiContractError):
        ApiPaginationRequest(limit=1001)
