"""Pre-workspace validation for exact structural/extraction bindings.

This module is the boundary between durable structural evidence and the
materialization write authority.  It accepts only a report selected by the
current job, the accepted intake occurrence, and the current phase binding.
It never re-inspects a live path and never allocates a workspace.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from atlas.models.contracts import document_digest, sha256_digest

from .materialization import (
    MaterializationCode,
    MaterializationError,
    MaterializationPlan,
    MaterializationPreflight,
    MaterializationService,
)
from .models import (
    ArtifactOccurrence,
    ContentIdentity,
    STRUCTURAL_REPORT_SCHEMA_VERSION,
    StructuralAcceptance,
    StructuralReport,
    StructuralReportIntegrityError,
    SourceRoot,
    canonical_content_id,
)


STRUCTURAL_VALIDATION_SCHEMA_VERSION = "1.0"
EXPECTED_INSPECTOR_NAME = "atlas.archive_safety"
EXPECTED_INSPECTOR_VERSION = "1.0"
EXPECTED_OPERATION_VERSION = "structural-discovery.v1"


class StructuralValidationError(MaterializationError):
    """A stable report, ownership, source, or binding rejection."""


StructuralBindingError = StructuralValidationError


def _reject(reason: str, code: MaterializationCode = MaterializationCode.REPORT_MISMATCH) -> None:
    raise StructuralValidationError(code, reason)


def _digest(value: object, *, field_name: str) -> str:
    try:
        return sha256_digest(value, field_name=field_name)
    except ValueError as exc:
        _reject(f"{field_name} is not a canonical digest")
        raise AssertionError("unreachable") from exc


def _required_text(entry: Mapping[str, object], field_name: str) -> str:
    value = entry.get(field_name)
    if not isinstance(value, str) or not value or len(value) > 256 or "\x00" in value:
        _reject(f"structural report {field_name} is missing or invalid")
    return value


def _required_bool(entry: Mapping[str, object], field_name: str) -> bool:
    value = entry.get(field_name)
    if not isinstance(value, bool):
        _reject(f"structural report {field_name} is missing or invalid")
    return value


@dataclass(frozen=True)
class ValidatedStructuralBinding:
    """All immutable inputs needed to enter materialization."""

    report: StructuralReport
    report_entry: dict[str, object]
    content_identity: ContentIdentity
    occurrence: ArtifactOccurrence
    plan: MaterializationPlan
    preflight: MaterializationPreflight
    validation_digest: str


async def validate_structural_binding(
    store: Any,
    *,
    job_id: str,
    occurrence: ArtifactOccurrence,
    source_root: SourceRoot,
    report_entry: Mapping[str, object] | None,
    expected_generation_id: str,
    expected_source_root_id: str,
    structural_config_digest: str | None,
    structural_policy_digest: str | None,
    config_digest: str,
    policy_digest: str,
    archive_index: int,
    max_output_bytes: int,
    max_output_files: int,
    allow_overwrite: bool,
    materialization_service: MaterializationService,
) -> ValidatedStructuralBinding:
    """Validate one accepted occurrence before workspace creation or writes.

    Every comparison is made after the same canonical validation used by the
    durable contracts.  A caller cannot turn a missing, superseded, foreign,
    or stale report into a live re-inspection fallback.
    """

    if not isinstance(report_entry, Mapping):
        _reject("no durable structural report is bound to the accepted occurrence")
    if occurrence.entry_type != "file" or occurrence.decision != "included":
        _reject("accepted extraction requires an included regular-file occurrence", MaterializationCode.SOURCE_ACCESS)
    if occurrence.generation_id != expected_generation_id:
        _reject("accepted occurrence belongs to a different intake generation")
    if occurrence.source_root_id != expected_source_root_id or source_root.source_root_id != expected_source_root_id:
        _reject("accepted occurrence is bound to a different source root", MaterializationCode.SOURCE_ACCESS)
    if not isinstance(job_id, str) or not job_id:
        _reject("current job identity is missing")

    entry = dict(report_entry)
    entry_occurrence_id = _required_text(entry, "occurrence_id")
    if entry_occurrence_id != occurrence.occurrence_id:
        _reject("structural report occurrence identity differs from the accepted occurrence")
    entry_job_id = _required_text(entry, "job_id")
    if entry_job_id != job_id:
        _reject("structural report is owned by a different job")
    entry_generation_id = _required_text(entry, "generation_id")
    if entry_generation_id != occurrence.generation_id:
        _reject("structural report is owned by a different intake generation")
    entry_source_root_id = _required_text(entry, "source_root_id")
    if entry_source_root_id != source_root.source_root_id:
        _reject("structural report is owned by a different source root")
    if entry.get("durable") is not True:
        _reject("structural extraction requires a durable report ID")
    if entry.get("path") != occurrence.relative_path:
        _reject("structural report path differs from the accepted occurrence")

    report_id = _digest(entry.get("report_id"), field_name="report_id")
    parent_content_id = entry.get("content_id")
    try:
        parent_content_id = canonical_content_id(parent_content_id)
    except (TypeError, ValueError) as exc:
        _reject("structural report does not carry a canonical parent content identity", MaterializationCode.CONTENT_MISMATCH)
        raise AssertionError("unreachable") from exc

    if structural_config_digest is None or structural_policy_digest is None:
        _reject("structural phase binding digests are missing")
    structural_config = _digest(structural_config_digest, field_name="structural_config_digest")
    structural_policy = _digest(structural_policy_digest, field_name="structural_policy_digest")
    extraction_config = _digest(config_digest, field_name="config_digest")
    extraction_policy = _digest(policy_digest, field_name="policy_digest")
    if _digest(entry.get("config_digest"), field_name="report_entry.config_digest") != structural_config:
        _reject("structural report configuration binding is stale", MaterializationCode.CONFIG_MISMATCH)
    if _digest(entry.get("policy_digest"), field_name="report_entry.policy_digest") != structural_policy:
        _reject("structural report policy binding is stale", MaterializationCode.POLICY_MISMATCH)

    if entry.get("schema_version") != STRUCTURAL_REPORT_SCHEMA_VERSION:
        _reject("structural report schema is not supported")
    for field_name in ("safe", "complete", "unknown", "partial"):
        if field_name not in entry:
            _reject(f"structural report {field_name} state is missing")

    try:
        report = await store.structures.get(report_id, include_members=True)
    except (TypeError, ValueError, StructuralReportIntegrityError) as exc:
        _reject("durable structural report could not be loaded")
        raise AssertionError("unreachable") from exc
    if report is None:
        _reject("durable structural report is absent")
    if not isinstance(report, StructuralReport):
        _reject("durable structural repository returned an invalid report")
    if report.report_id != report_id:
        _reject("durable structural report identity differs from the selected report")
    if report.parent_content_id != parent_content_id:
        _reject("durable structural report is bound to different parent bytes", MaterializationCode.CONTENT_MISMATCH)
    if report.schema_version != entry["schema_version"]:
        _reject("structural report schema binding differs from the selected report")
    if (
        report.inspector_name != EXPECTED_INSPECTOR_NAME
        or report.inspector_version != EXPECTED_INSPECTOR_VERSION
        or report.operation_version != EXPECTED_OPERATION_VERSION
    ):
        _reject("structural report inspector or operation version is not authorized")
    if report.config_digest != structural_config:
        _reject("durable structural report configuration binding is stale", MaterializationCode.CONFIG_MISMATCH)
    if report.policy_digest != structural_policy:
        _reject("durable structural report policy binding is stale", MaterializationCode.POLICY_MISMATCH)
    if report.acceptance_decision != StructuralAcceptance.ACCEPTED.value or not report.safe or not report.complete or report.unknown or report.partial:
        _reject("only an accepted complete safe structural report can authorize extraction")
    if report.members_loaded is not True:
        _reject("selected structural member plan was not loaded")
    if entry.get("member_count") != report.member_count:
        _reject("selected structural member count differs from the durable report")
    if _digest(entry.get("member_manifest_digest"), field_name="member_manifest_digest") != report.member_manifest_digest:
        _reject("selected structural member plan differs from the durable report")
    for field_name in ("safe", "complete", "unknown", "partial"):
        if entry[field_name] != getattr(report, field_name):
            _reject(f"selected structural {field_name} state differs from the durable report")

    has_superseding = getattr(store.structures, "has_superseding", None)
    if not callable(has_superseding) or await has_superseding(report.report_id):
        _reject("selected structural report has been superseded")

    identity = await store.content.get_identity(parent_content_id)
    if identity is None or getattr(identity.integrity_status, "value", identity.integrity_status) != "verified":
        _reject("parent ContentIdentity is absent or not verified", MaterializationCode.CONTENT_MISMATCH)
    if identity.content_id != parent_content_id:
        _reject("parent ContentIdentity identity does not match the report", MaterializationCode.CONTENT_MISMATCH)
    if occurrence.size_bytes is not None and identity.size_bytes != occurrence.size_bytes:
        _reject("parent ContentIdentity size differs from the accepted occurrence", MaterializationCode.CONTENT_MISMATCH)
    links = await store.content.list_occurrence_links(occurrence.occurrence_id)
    if not any(
        link.content_id == parent_content_id
        and getattr(link.capture_status, "value", link.capture_status) == "verified"
        and getattr(link.mutation_result, "value", link.mutation_result) == "unchanged"
        for link in links
    ):
        _reject("accepted occurrence has no verified link to the report parent bytes", MaterializationCode.CONTENT_MISMATCH)

    try:
        plan = MaterializationPlan(
            report=report,
            expected_report_id=report.report_id,
            expected_config_digest=extraction_config,
            expected_policy_digest=extraction_policy,
            archive_name=occurrence.relative_path,
            expected_content_id=parent_content_id,
            occurrence_id=occurrence.occurrence_id,
            output_prefix=f"archives/{archive_index:06d}",
            max_output_bytes=max_output_bytes,
            max_output_files=max_output_files,
            allow_overwrite=allow_overwrite,
        )
        preflight = materialization_service.preflight(
            plan,
            source_root=source_root,
            occurrence=occurrence,
            config_digest=extraction_config,
            policy_digest=extraction_policy,
        )
    except MaterializationError:
        raise
    except (TypeError, ValueError, OSError) as exc:
        _reject("materialization binding could not be constructed")
        raise AssertionError("unreachable") from exc
    if preflight.content_id != parent_content_id:
        _reject("materialization preflight observed different parent bytes", MaterializationCode.CONTENT_MISMATCH)

    validation_digest = document_digest(
        {
            "schema_version": STRUCTURAL_VALIDATION_SCHEMA_VERSION,
            "job_id": job_id,
            "generation_id": occurrence.generation_id,
            "source_root_id": source_root.source_root_id,
            "occurrence_id": occurrence.occurrence_id,
            "report_id": report.report_id,
            "parent_content_id": parent_content_id,
            "structural_config_digest": structural_config,
            "structural_policy_digest": structural_policy,
            "config_digest": extraction_config,
            "policy_digest": extraction_policy,
            "plan_digest": plan.plan_digest,
            "preflight_content_id": preflight.content_id,
            "member_manifest_digest": report.member_manifest_digest,
        }
    )
    return ValidatedStructuralBinding(
        report=report,
        report_entry=entry,
        content_identity=identity,
        occurrence=occurrence,
        plan=plan,
        preflight=preflight,
        validation_digest=validation_digest,
    )


__all__ = [
    "EXPECTED_INSPECTOR_NAME",
    "EXPECTED_INSPECTOR_VERSION",
    "EXPECTED_OPERATION_VERSION",
    "STRUCTURAL_VALIDATION_SCHEMA_VERSION",
    "StructuralBindingError",
    "StructuralValidationError",
    "ValidatedStructuralBinding",
    "validate_structural_binding",
]
