"""T23.1.2 explicit compatibility catalog, translators, and status tests."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from atlas.compat import (
    DEFAULT_COMPATIBILITY_CATALOG,
    CompatibilityCatalog,
    CompatibilityOperation,
    CompatibilityStatus,
    ContractDescriptor,
    DeprecationTelemetry,
    TranslationError,
    TranslatorRegistry,
    TranslatorSpec,
    register_builtin_translators,
)
from atlas.models.contracts import document_digest
from atlas.plugins.contracts import PluginDescriptor, PluginProvenance, PluginResourceLimits
from atlas.status.projection import CompatibilityStatusProjection, project_compatibility_status


def test_default_catalog_is_complete_and_round_trips_by_digest() -> None:
    completeness = DEFAULT_COMPATIBILITY_CATALOG.completeness()
    assert completeness.complete
    assert len(completeness.required_contract_ids) >= 50
    assert DEFAULT_COMPATIBILITY_CATALOG.from_dict(DEFAULT_COMPATIBILITY_CATALOG.to_dict()).catalog_digest == DEFAULT_COMPATIBILITY_CATALOG.catalog_digest
    assert DEFAULT_COMPATIBILITY_CATALOG.get("atlas.database").write_versions == ("33",)


def test_read_write_and_deprecation_policies_are_explicit() -> None:
    legacy_read = DEFAULT_COMPATIBILITY_CATALOG.evaluate(
        "atlas.pipeline.legacy-config", "0.1", CompatibilityOperation.READ
    )
    legacy_write = DEFAULT_COMPATIBILITY_CATALOG.evaluate(
        "atlas.pipeline.legacy-config", "0.1", CompatibilityOperation.WRITE
    )
    unknown = DEFAULT_COMPATIBILITY_CATALOG.evaluate("atlas.pipeline.definition", "9.0")

    assert legacy_read.status == CompatibilityStatus.DEPRECATED.value
    assert legacy_read.allowed is True
    assert legacy_read.translator_required is True
    assert legacy_write.allowed is False
    assert legacy_write.reason_code == "read_only_version"
    assert unknown.allowed is False
    assert unknown.reason_code == "unknown_version"


def test_newer_and_downgrade_requests_fail_closed_without_field_guessing() -> None:
    descriptor = ContractDescriptor(
        contract_id="test.authority",
        kind="test",
        current_version="2.0",
        read_versions=("1.0", "2.0"),
        write_versions=("2.0",),
        version_order=("1.0", "2.0", "3.0"),
        source="tests/test_compatibility.py",
    )
    catalog = CompatibilityCatalog((descriptor,))
    newer = catalog.evaluate("test.authority", "3.0")
    downgrade_write = catalog.evaluate("test.authority", "1.0", CompatibilityOperation.WRITE)

    assert newer.reason_code == "newer_version_unsupported"
    assert newer.allowed is False
    assert downgrade_write.status == CompatibilityStatus.REQUIRES_TRANSLATION.value
    assert downgrade_write.translator_required is True
    with pytest.raises(KeyError, match="unknown compatibility contract"):
        catalog.get("test.missing")


def test_builtin_legacy_translation_is_deterministic_and_digest_traced() -> None:
    telemetry = DeprecationTelemetry(max_events=4, max_keys=4)
    registry = register_builtin_translators(TranslatorRegistry(telemetry=telemetry))
    payload = {
        "name": "compatibility-golden",
        "source_path": "./inputs",
        "phases": ["reconnaissance", "fingerprinting"],
    }
    first = registry.translate(
        "atlas.pipeline.legacy-config",
        payload,
        source_version="0.1",
        target_contract_id="atlas.pipeline.definition",
        target_version="1.0",
    )
    second = registry.translate(
        "atlas.pipeline.legacy-config",
        payload,
        source_version="0.1",
        target_contract_id="atlas.pipeline.definition",
        target_version="1.0",
    )

    assert first.payload == second.payload
    assert first.trace == second.trace
    assert first.trace.original_digest == document_digest(payload)
    assert first.trace.output_digest == document_digest(first.payload)
    assert first.trace.translator_chain == ("atlas.pipeline.legacy-config-to-v1",)
    assert telemetry.snapshot()["counts"]["atlas.pipeline.legacy-config:0.1:read"] == 2
    assert all("source_path" not in event for event in telemetry.snapshot()["events"])


def test_translator_rejects_unknown_fields_and_lossy_authority_edges() -> None:
    telemetry = DeprecationTelemetry()
    registry = TranslatorRegistry(telemetry=telemetry)
    registry.register(
        TranslatorSpec(
            translator_id="test.authority-v1-to-v2",
            source_contract_id="atlas.pipeline.definition",
            source_version="1.0",
            target_contract_id="atlas.config",
            target_version="1.0",
            transform=lambda value: {"schema_version": "1.0", "name": value["name"]},
            input_fields=frozenset({"name"}),
            required_input_fields=frozenset({"name"}),
            output_fields=frozenset({"schema_version", "name"}),
        )
    )
    with pytest.raises(TranslationError, match="unknown_input_fields"):
        registry.translate(
            "atlas.pipeline.definition",
            {"name": "x", "authority": "do-not-guess"},
            source_version="1.0",
            target_contract_id="atlas.config",
            target_version="1.0",
        )
    with pytest.raises(ValueError, match="lossy authority-bearing"):
        TranslatorSpec(
            translator_id="test.lossy",
            source_contract_id="atlas.pipeline.definition",
            source_version="1.0",
            target_contract_id="atlas.config",
            target_version="1.0",
            transform=lambda value: value,
            input_fields=frozenset({"name"}),
            output_fields=frozenset({"name"}),
            lossy=True,
        )


def test_plugin_and_protocol_negotiation_fail_closed() -> None:
    descriptor = PluginDescriptor(
        plugin_id="compat.test",
        plugin_version="1.0.0",
        api_min_version="1.0",
        api_max_version="1.0",
        input_content_types=("text/plain",),
        input_artifact_types=("file",),
        output_schema_versions=("1.0",),
        resources=PluginResourceLimits(1, 1024, 1024, 0, 5),
        provenance=PluginProvenance("tests", "builtin://compat", "a" * 64),
        supported_backends=("in_process",),
    )
    negotiated = DEFAULT_COMPATIBILITY_CATALOG.negotiate_plugin(descriptor, protocol_versions=("1.0",))
    rejected = DEFAULT_COMPATIBILITY_CATALOG.negotiate_plugin(descriptor, protocol_versions=("2.0",))

    assert negotiated.accepted is True
    assert negotiated.api_version == "1.0"
    assert negotiated.protocol_version == "1.0"
    assert rejected.accepted is False
    assert any(item.startswith("protocol:") for item in rejected.failures)


def test_deprecation_telemetry_is_bounded_and_secret_free() -> None:
    telemetry = DeprecationTelemetry(max_events=2, max_keys=1)
    for index in range(5):
        telemetry.record(
            contract_id="atlas.pipeline.legacy-config",
            input_version="0.1",
            operation="read",
            target_contract_id="atlas.pipeline.definition",
            target_version="1.0",
            target_digest="b" * 64,
        )
    snapshot = telemetry.snapshot()
    assert len(snapshot["events"]) == 2
    assert len(snapshot["counts"]) == 1
    assert snapshot["overflow_count"] == 0
    assert all("secret" not in repr(event).casefold() for event in snapshot["events"])


def test_compatibility_status_projection_is_digest_bound_and_round_trips() -> None:
    report = DEFAULT_COMPATIBILITY_CATALOG.report([
        {"contract_id": "atlas.pipeline.legacy-config", "version": "0.1", "operation": "read"},
        {"contract_id": "atlas.api.transport", "version": "atlas-api/v1", "operation": "read"},
    ])
    projection = project_compatibility_status(
        report,
        deprecation_event_count=3,
        projected_at=datetime(2026, 11, 11, tzinfo=UTC),
    )
    restored = CompatibilityStatusProjection.from_dict(projection.to_dict())

    assert projection.state == "legacy"
    assert projection.affected_count == 1
    assert restored == projection
