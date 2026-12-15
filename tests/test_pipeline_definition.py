"""Contract and orchestration tests for PipelineDefinitionV1."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from atlas.config.models import PhasePolicy, PipelineDefinitionError, PipelineDefinitionV1
from atlas.core.event_bus import InMemoryEventBus
from atlas.core.job_store import JobStore
from atlas.core.orchestrator import PipelineStatus, PipelineOrchestrator
from atlas.models.states import CANONICAL_PHASES, FailurePolicy, PhaseMode


ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "atlas" / "schema" / "pipeline-definition-v1.schema.json"
EXAMPLE_ROOT = ROOT / "examples" / "pipelines"


def _payload(*, phases=None, **overrides):
    value = PipelineDefinitionV1.default("./inputs", name="contract-test").to_dict()
    if phases is not None:
        value["phases"] = phases
    value.update(overrides)
    return value


def test_default_definition_has_exact_canonical_a_to_f_slots():
    definition = PipelineDefinitionV1.default("./inputs")
    assert tuple(policy.phase for policy in definition.phases) == CANONICAL_PHASES
    assert all(policy.mode is PhaseMode.ENABLED for policy in definition.phases)
    assert definition.failure_policy is FailurePolicy.ABORT
    assert definition.to_dict()["schema_version"] == "1.0"


@pytest.mark.parametrize(
    "phases",
    [
        list(reversed(PipelineDefinitionV1.default("./inputs").to_dict()["phases"])),
        PipelineDefinitionV1.default("./inputs").to_dict()["phases"][:-1]
        + [PipelineDefinitionV1.default("./inputs").to_dict()["phases"][0]],
    ],
    ids=["reordered", "duplicate-missing-slot"],
)
def test_reordered_or_duplicate_slots_are_rejected(phases):
    with pytest.raises(PipelineDefinitionError, match="canonical order"):
        PipelineDefinitionV1.from_dict(_payload(phases=phases))


def test_disabled_and_inapplicable_slots_require_explicit_non_required_reason():
    phases = PipelineDefinitionV1.default("./inputs").to_dict()["phases"]
    phases[-1] = {
        "phase": "review_promotion",
        "mode": "inapplicable",
        "required": False,
        "reason": "offline-only intake",
    }
    definition = PipelineDefinitionV1.from_dict(_payload(phases=phases))
    assert definition.phases[-1].reason == "offline-only intake"
    for invalid in (
        {"phase": "review_promotion", "mode": "disabled", "required": True, "reason": "x"},
        {"phase": "review_promotion", "mode": "disabled", "required": False},
        {"phase": "review_promotion", "mode": "enabled", "required": True, "reason": "x"},
    ):
        invalid_phases = list(PipelineDefinitionV1.default("./inputs").to_dict()["phases"])
        invalid_phases[-1] = invalid
        with pytest.raises(PipelineDefinitionError):
            PipelineDefinitionV1.from_dict(_payload(phases=invalid_phases))


def test_legacy_failure_flags_are_rejected_before_definition_creation():
    with pytest.raises(PipelineDefinitionError, match="contradictory"):
        PipelineDefinitionV1.from_legacy_flags(
            name="legacy",
            source_ref="./inputs",
            phases=list(CANONICAL_PHASES),
            continue_on_phase_error=True,
            abort_on_error=True,
        )
    with pytest.raises(PipelineDefinitionError, match="one failure_policy"):
        PipelineDefinitionV1.from_dict(
            _payload(continue_on_phase_error=True, abort_on_error=False)
        )


def test_schema_and_python_model_agree_on_examples():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    for name in ("pipeline-v1-valid.json", "pipeline-v1-skipped.json"):
        payload = json.loads((EXAMPLE_ROOT / name).read_text(encoding="utf-8"))
        assert list(validator.iter_errors(payload)) == []
        definition = PipelineDefinitionV1.from_dict(payload)
        assert definition.to_dict() == payload

    invalid = json.loads((EXAMPLE_ROOT / "pipeline-v1-invalid.json").read_text(encoding="utf-8"))
    assert list(validator.iter_errors(invalid))
    with pytest.raises(PipelineDefinitionError):
        PipelineDefinitionV1.from_dict(invalid)


@pytest.mark.asyncio
async def test_disabled_slots_are_durably_skipped_in_canonical_order():
    phases = [
        PhasePolicy.skipped(phase, reason="disabled for contract test")
        for phase in CANONICAL_PHASES
    ]
    definition = PipelineDefinitionV1(
        name="all-skipped",
        source_ref="./inputs",
        phases=tuple(phases),
    )
    store = JobStore(":memory:")
    bus = InMemoryEventBus()
    orchestrator = PipelineOrchestrator(store, bus)
    await store.connect()
    job = await orchestrator.start_pipeline(definition)
    deadline = asyncio.get_event_loop().time() + 5
    while True:
        current = await orchestrator.get_job(job.job_id)
        if current and getattr(current.status, "value", current.status) in {"completed", "error"}:
            break
        if asyncio.get_event_loop().time() > deadline:
            pytest.fail("definition pipeline timed out")
        await asyncio.sleep(0.01)
    records = await store.list_phases(job.job_id)
    assert [record.phase for record in records] == [phase.value for phase in CANONICAL_PHASES]
    assert [record.status for record in records] == [PipelineStatus.SKIPPED.value] * 6
    assert all(record.error == "disabled for contract test" for record in records)
    events = await store.list_events(job.job_id)
    assert sum(event["routing_key"].endswith(".skipped") for event in events) == 6
    await store.close()
    await bus.close()
