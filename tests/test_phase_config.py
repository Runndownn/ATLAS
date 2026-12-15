"""Typed built-in phase configuration contract tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from atlas.config.models import PipelineDefinitionV1
from atlas.config.phases import (
    PhaseConfigError,
    PhaseConfigSet,
    ReconnaissanceConfig,
)
from atlas.models.states import CANONICAL_PHASES


ROOT = Path(__file__).resolve().parents[1]


def test_default_phase_config_set_is_typed_for_all_six_slots():
    settings = PhaseConfigSet.default()
    assert isinstance(settings.reconnaissance, ReconnaissanceConfig)
    assert [settings.for_phase(phase).__class__.__name__ for phase in CANONICAL_PHASES] == [
        "ReconnaissanceConfig",
        "FingerprintingConfig",
        "StructuralDiscoveryConfig",
        "ExtractionConfig",
        "AnalysisConfig",
        "ReviewConfig",
    ]


def test_phase_config_round_trip_preserves_semantics_and_rejects_unknown_fields():
    payload = PhaseConfigSet.default().to_dict()
    payload["fingerprinting"]["algorithms"] = ["sha256", "blake3"]
    payload["reconnaissance"]["exclusions"] = [".git", "node_modules"]
    restored = PhaseConfigSet.from_dict(payload)
    assert restored.to_dict() == payload
    with pytest.raises(PhaseConfigError, match="unknown fingerprinting"):
        PhaseConfigSet.from_dict({"fingerprinting": {"unknown": True}})


@pytest.mark.parametrize(
    "phase,field,value",
    [
        ("reconnaissance", "max_depth", 0),
        ("fingerprinting", "chunk_size", 0),
        ("structural_discovery", "max_members", 0),
        ("controlled_extraction", "max_workspace_bytes", 0),
        ("deep_understanding", "max_findings", 0),
        ("review_promotion", "max_evidence_items", 0),
    ],
)
def test_invalid_typed_bounds_fail_closed(phase: str, field: str, value: int):
    with pytest.raises(PhaseConfigError):
        PhaseConfigSet.from_dict({phase: {field: value}})


def test_platform_capability_validation_is_explicit():
    settings = PhaseConfigSet.from_dict({"reconnaissance": {"follow_symlinks": True}})
    with pytest.raises(PhaseConfigError, match="symlink capability"):
        settings.validate_platform(symlink_supported=False)
    settings.validate_platform(symlink_supported=True)


def test_schema_and_python_accept_custom_phase_config_and_reject_unknown_fields():
    payload = PipelineDefinitionV1.default("./inputs").to_dict()
    payload["phase_configs"]["fingerprinting"]["chunk_size"] = 4096
    payload["phase_configs"]["deep_understanding"]["max_findings"] = 7
    schema = json.loads((ROOT / "atlas/schema/pipeline-definition-v1.schema.json").read_text(encoding="utf-8"))
    assert list(Draft202012Validator(schema).iter_errors(payload)) == []
    definition = PipelineDefinitionV1.from_dict(payload)
    assert definition.phase_configs.fingerprinting.chunk_size == 4096
    assert definition.phase_configs.deep_understanding.max_findings == 7

    payload["phase_configs"]["deep_understanding"]["future_field"] = True
    assert list(Draft202012Validator(schema).iter_errors(payload))
    with pytest.raises(PhaseConfigError):
        PipelineDefinitionV1.from_dict(payload)


@pytest.mark.parametrize(
    "path,phase",
    [
        ("atlas/phases/reconnaissance.py", "RECONNAISSANCE"),
        ("atlas/phases/fingerprinting.py", "FINGERPRINTING"),
        ("atlas/phases/structural_discovery.py", "STRUCTURAL_DISCOVERY"),
        ("atlas/phases/extraction.py", "CONTROLLED_EXTRACTION"),
        ("atlas/phases/analysis.py", "DEEP_UNDERSTANDING"),
        ("atlas/phases/review.py", "REVIEW_PROMOTION"),
    ],
)
def test_each_builtin_phase_consumes_its_typed_configuration(path: str, phase: str):
    source = (ROOT / path).read_text(encoding="utf-8")
    assert f"config.phase_config(PipelinePhase.{phase})" in source
