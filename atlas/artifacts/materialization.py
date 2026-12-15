"""Exact-report-bound archive materialization.

Structural inspection is an observation authority; this module is the write
authority.  It refuses to write until the report, source bytes, configuration,
policy, member layout, workspace, and cumulative output budgets all agree.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import hashlib
import json
import os
from pathlib import Path
import stat
import tarfile
from typing import Any, BinaryIO
import zipfile

from atlas.artifacts.models import canonical_content_id
from atlas.artifacts.structural_inspection import (
    StructuralReport,
    canonical_member_path,
)
from atlas.artifacts.workspace import ManagedWorkspace
from atlas.artifacts.workspace_paths import WorkspacePath, WorkspacePathError
from atlas.config.phases import PhaseConfigSet
from atlas.models.contracts import bounded_text, document_digest, nonnegative_integer, positive_integer, sha256_digest
from atlas.safety.source_access import SourceAccessError, SourceAccessHandle, SourceAccessService


MATERIALIZATION_SCHEMA_VERSION = "1.0"
_CHUNK_SIZE = 1024 * 1024


class MaterializationCode(str, Enum):
    """Stable fail-closed materialization outcomes."""

    INVALID_PLAN = "materialization.invalid_plan"
    REPORT_MISMATCH = "materialization.report_mismatch"
    CONTENT_MISMATCH = "materialization.content_mismatch"
    CONFIG_MISMATCH = "materialization.config_mismatch"
    POLICY_MISMATCH = "materialization.policy_mismatch"
    SOURCE_REQUIRED = "materialization.source_required"
    SOURCE_ACCESS = "materialization.source_access"
    INPUT_BUDGET = "materialization.input_budget"
    OUTPUT_BUDGET = "materialization.output_budget"
    COLLISION = "materialization.collision"
    WORKSPACE = "materialization.workspace"
    PARSER = "materialization.parser"
    WRITE = "materialization.write"
    CANCELLED = "materialization.cancelled"


class MaterializationError(RuntimeError):
    """A deterministic materialization rejection or preflight failure."""

    def __init__(self, code: MaterializationCode, reason: str) -> None:
        self.code = code
        self.reason = bounded_text(reason, field_name="reason", maximum=512)
        super().__init__(f"{code.value}: {self.reason}")


@dataclass(frozen=True)
class MaterializationPlan:
    """Immutable binding and budget contract for one archive write."""

    report: StructuralReport
    expected_report_id: str
    expected_config_digest: str
    expected_policy_digest: str
    archive_name: str
    expected_content_id: str | None = None
    occurrence_id: str | None = None
    output_prefix: str = "archives/000000"
    max_output_bytes: int = 1 << 30
    max_output_files: int = 50_000
    allow_overwrite: bool = False
    schema_version: str = MATERIALIZATION_SCHEMA_VERSION
    plan_digest: str = field(init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.report, StructuralReport):
            raise MaterializationError(MaterializationCode.INVALID_PLAN, "plan report is not a StructuralReport")
        if self.expected_report_id != self.report.report_id:
            raise MaterializationError(MaterializationCode.REPORT_MISMATCH, "plan report identity does not match the report")
        for field_name in ("expected_config_digest", "expected_policy_digest"):
            bounded_text(getattr(self, field_name), field_name=field_name, maximum=128)
        bounded_text(self.archive_name, field_name="archive_name", maximum=4096)
        if self.report.root_name != self.archive_name:
            raise MaterializationError(
                MaterializationCode.REPORT_MISMATCH,
                "plan archive name does not match the structural report root",
            )
        if self.occurrence_id is not None:
            bounded_text(self.occurrence_id, field_name="occurrence_id", maximum=256)
        prefix, reason = canonical_member_path(self.output_prefix)
        if prefix is None:
            raise MaterializationError(MaterializationCode.INVALID_PLAN, f"invalid output prefix: {reason}")
        object.__setattr__(self, "output_prefix", prefix)
        try:
            object.__setattr__(self, "max_output_bytes", positive_integer(self.max_output_bytes, field_name="max_output_bytes"))
            object.__setattr__(self, "max_output_files", positive_integer(self.max_output_files, field_name="max_output_files"))
        except ValueError as exc:
            raise MaterializationError(MaterializationCode.INVALID_PLAN, str(exc)) from exc
        if self.expected_content_id is not None:
            try:
                object.__setattr__(self, "expected_content_id", canonical_content_id(self.expected_content_id))
            except ValueError as exc:
                raise MaterializationError(MaterializationCode.INVALID_PLAN, "expected_content_id is not canonical") from exc
        if self.allow_overwrite:
            raise MaterializationError(MaterializationCode.POLICY_MISMATCH, "materialization never permits overwrite")
        if self.schema_version != MATERIALIZATION_SCHEMA_VERSION:
            raise MaterializationError(MaterializationCode.INVALID_PLAN, "unsupported materialization plan schema")
        unsigned = {
            "schema_version": self.schema_version,
            "report_id": self.report.report_id,
            "config_digest": self.expected_config_digest,
            "policy_digest": self.expected_policy_digest,
            "archive_name": self.archive_name,
            "expected_content_id": self.expected_content_id,
            "occurrence_id": self.occurrence_id,
            "output_prefix": self.output_prefix,
            "max_output_bytes": self.max_output_bytes,
            "max_output_files": self.max_output_files,
            "allow_overwrite": self.allow_overwrite,
        }
        object.__setattr__(self, "plan_digest", document_digest(unsigned))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "report_id": self.report.report_id,
            "config_digest": self.expected_config_digest,
            "policy_digest": self.expected_policy_digest,
            "archive_name": self.archive_name,
            "expected_content_id": self.expected_content_id,
            "occurrence_id": self.occurrence_id,
            "output_prefix": self.output_prefix,
            "max_output_bytes": self.max_output_bytes,
            "max_output_files": self.max_output_files,
            "allow_overwrite": self.allow_overwrite,
            "plan_digest": self.plan_digest,
        }


@dataclass(frozen=True)
class MaterializedOutput:
    """Hash and size evidence for one successfully written output."""

    relative_path: str
    size_bytes: int
    sha256: str
    member_decision_id: str | None = None
    member_path: str | None = None

    def __post_init__(self) -> None:
        relative, reason = canonical_member_path(self.relative_path)
        if relative is None:
            raise MaterializationError(MaterializationCode.INVALID_PLAN, f"invalid output path: {reason}")
        object.__setattr__(self, "relative_path", relative)
        object.__setattr__(self, "size_bytes", nonnegative_integer(self.size_bytes, field_name="size_bytes"))
        object.__setattr__(self, "sha256", sha256_digest(self.sha256, field_name="sha256"))
        for field_name in ("member_decision_id", "member_path"):
            value = getattr(self, field_name)
            if value is not None:
                bounded_text(value, field_name=field_name, maximum=4096)
        if self.member_path is not None:
            member, reason = canonical_member_path(self.member_path)
            if member is None:
                raise MaterializationError(MaterializationCode.INVALID_PLAN, f"invalid member path: {reason}")
            object.__setattr__(self, "member_path", member)

    def to_dict(self) -> dict[str, Any]:
        return {
            "relative_path": self.relative_path,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "member_decision_id": self.member_decision_id,
            "member_path": self.member_path,
        }


def output_manifest_digest(outputs: tuple[MaterializedOutput, ...] | list[MaterializedOutput]) -> str:
    """Digest output evidence incrementally so large manifests stay bounded."""

    digest = hashlib.sha256()
    digest.update(b"atlas-materialized-output-manifest/v1\0")
    for output in outputs:
        encoded = json.dumps(
            output.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.hexdigest()


@dataclass(frozen=True)
class MaterializationResult:
    """Durable-friendly result projection, including partial outcomes."""

    status: str
    plan_digest: str
    report_id: str
    content_id: str | None
    members_seen: int
    files_written: int
    bytes_written: int
    outputs: tuple[MaterializedOutput, ...] = ()
    error_code: str | None = None
    error: str | None = None
    manifest_digest: str = ""

    def __post_init__(self) -> None:
        if self.status not in {"complete", "partial", "cancelled", "blocked"}:
            raise ValueError("unsupported materialization result status")
        if self.content_id is not None:
            canonical_content_id(self.content_id)
        if self.bytes_written < 0 or self.files_written < 0 or self.members_seen < 0:
            raise ValueError("materialization counters must be non-negative")
        object.__setattr__(self, "outputs", tuple(self.outputs))
        if any(not isinstance(output, MaterializedOutput) for output in self.outputs):
            raise ValueError("outputs must contain MaterializedOutput records")
        if self.files_written != len(self.outputs):
            raise ValueError("files_written must match the output manifest")
        expected_manifest = output_manifest_digest(self.outputs)
        if self.manifest_digest:
            if sha256_digest(self.manifest_digest, field_name="manifest_digest") != expected_manifest:
                raise ValueError("manifest_digest does not match the output manifest")
        else:
            object.__setattr__(self, "manifest_digest", expected_manifest)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": MATERIALIZATION_SCHEMA_VERSION,
            "status": self.status,
            "plan_digest": self.plan_digest,
            "report_id": self.report_id,
            "content_id": self.content_id,
            "members_seen": self.members_seen,
            "files_written": self.files_written,
            "bytes_written": self.bytes_written,
            "outputs": [item.to_dict() for item in self.outputs],
            "error_code": self.error_code,
            "error": self.error,
            "manifest_digest": self.manifest_digest,
        }


@dataclass(frozen=True)
class MaterializationPreflight:
    """Read-only source and member validation completed before workspace use.

    The preflight deliberately contains only bounded evidence.  It does not
    expose archive member names or retain a source handle; the write path
    replays the same checks immediately before opening output targets.
    """

    plan_digest: str
    content_id: str
    members_seen: int
    output_files: int
    output_bytes: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "plan_digest", sha256_digest(self.plan_digest, field_name="plan_digest"))
        object.__setattr__(self, "content_id", canonical_content_id(self.content_id))
        for field_name in ("members_seen", "output_files", "output_bytes"):
            try:
                object.__setattr__(
                    self,
                    field_name,
                    nonnegative_integer(getattr(self, field_name), field_name=field_name),
                )
            except ValueError as exc:
                raise MaterializationError(MaterializationCode.INVALID_PLAN, str(exc)) from exc


@dataclass(frozen=True)
class _MemberSpec:
    raw_name: str
    canonical_name: str
    is_dir: bool
    declared_bytes: int
    compressed_bytes: int
    index: int
    decision_id: str


def binding_digests(
    config: Any,
    phase: Any,
    *,
    context: Any | None = None,
    job_independent: bool = False,
) -> tuple[str, str]:
    """Return the config/policy binding for one phase operation.

    Lifecycle and checkpoint identities remain job-specific.  Deterministic
    artifact operations may instead request a job-independent binding so an
    identical operation can reuse verified evidence across distinct jobs; the
    content identity and current source binding remain separate gates.
    """

    definition = getattr(config, "definition", None)
    if definition is not None:
        payload = definition.to_dict()
        if job_independent:
            payload.pop("pipeline_id", None)
        return (
            document_digest(payload),
            document_digest(definition.phase_policy(phase).to_dict()),
        )
    if job_independent:
        phases = [getattr(item, "value", item) for item in getattr(config, "phases", ())]
        payload = {
            "pipeline_id": config.pipeline_id,
            "name": config.name,
            "phases": phases,
            "metadata": config.metadata,
            "phase_configs": (config.phase_configs or PhaseConfigSet.default()).to_dict(),
        }
        payload.pop("pipeline_id", None)
        return document_digest(payload), document_digest({"mode": "enabled"})
    if context is not None:
        context_config_digest = getattr(context, "config_digest", None)
        context_policy_digest = getattr(context, "policy_digest", None)
        if isinstance(context_config_digest, str) and isinstance(context_policy_digest, str):
            return context_config_digest, context_policy_digest
    phases = [getattr(item, "value", item) for item in getattr(config, "phases", ())]
    payload = {
        "pipeline_id": config.pipeline_id,
        "name": config.name,
        "phases": phases,
        "metadata": config.metadata,
        "phase_configs": (config.phase_configs or PhaseConfigSet.default()).to_dict(),
    }
    return document_digest(payload), document_digest({"mode": "enabled"})


class MaterializationService:
    """Preflight and materialize one archive under an active workspace."""

    def __init__(self, *, source_access: SourceAccessService | None = None) -> None:
        self._source_access = source_access or SourceAccessService()

    @staticmethod
    def _cancelled(cancellation: Any | None) -> bool:
        return bool(getattr(cancellation, "is_cancelled", False))

    @staticmethod
    def _source_identity(stream: BinaryIO, *, max_bytes: int) -> str:
        try:
            stream.seek(0)
        except (AttributeError, OSError, ValueError) as exc:
            raise MaterializationError(MaterializationCode.SOURCE_ACCESS, "source is not seekable") from exc
        digest = hashlib.sha256()
        total = 0
        while True:
            chunk = stream.read(min(_CHUNK_SIZE, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise MaterializationError(MaterializationCode.INPUT_BUDGET, "source exceeds the materialization input budget")
            digest.update(chunk)
        stream.seek(0)
        return f"sha256:{digest.hexdigest()}"

    @staticmethod
    def _root_decisions(report: StructuralReport) -> tuple[Any, ...]:
        return tuple(item for item in report.decisions if item.parent_decision_id is None)

    def _validate_archive_members(self, stream: BinaryIO, report: StructuralReport) -> list[_MemberSpec]:
        expected = self._root_decisions(report)
        actual: list[_MemberSpec] = []

        def compare(raw_name: str, is_dir: bool, declared: int, compressed: int) -> None:
            canonical, reason = canonical_member_path(raw_name)
            index = len(actual)
            if canonical is None:
                raise MaterializationError(MaterializationCode.REPORT_MISMATCH, f"live member path is not canonical: {reason}")
            if index >= len(expected):
                raise MaterializationError(MaterializationCode.REPORT_MISMATCH, "live archive has an unreported member")
            decision = expected[index]
            expected_dir = decision.content_type == "directory"
            if (
                decision.raw_name != raw_name
                or decision.canonical_name != canonical
                or expected_dir != is_dir
                or decision.declared_bytes != declared
                or decision.compressed_bytes != compressed
                or decision.decision != "accepted"
            ):
                raise MaterializationError(MaterializationCode.REPORT_MISMATCH, "live archive member differs from the approved report")
            actual.append(_MemberSpec(raw_name, canonical, is_dir, declared, compressed, index, decision.decision_id))

        try:
            stream.seek(0)
            if zipfile.is_zipfile(stream):
                stream.seek(0)
                with zipfile.ZipFile(stream, "r") as archive:
                    for info in archive.infolist():
                        mode = (info.external_attr >> 16) & 0xFFFF
                        if info.flag_bits & 0x1 or (mode and stat.S_IFMT(mode) and not (info.is_dir() or stat.S_ISREG(mode))):
                            raise MaterializationError(MaterializationCode.REPORT_MISMATCH, "live archive contains an unsafe ZIP member")
                        compare(info.filename, info.is_dir(), info.file_size, info.compress_size)
            else:
                stream.seek(0)
                with tarfile.open(fileobj=stream, mode="r:*") as archive:
                    while True:
                        info = archive.next()
                        if info is None:
                            break
                        if info.issym() or info.islnk() or not (info.isdir() or info.isreg()):
                            raise MaterializationError(MaterializationCode.REPORT_MISMATCH, "live archive contains an unsafe TAR member")
                        compare(info.name, info.isdir(), max(0, int(info.size)), 0)
        except MaterializationError:
            raise
        except (OSError, EOFError, RuntimeError, tarfile.TarError, zipfile.BadZipFile) as exc:
            raise MaterializationError(MaterializationCode.PARSER, "archive could not be replayed against the report") from exc
        if len(actual) != len(expected):
            raise MaterializationError(MaterializationCode.REPORT_MISMATCH, "approved report and live archive member counts differ")
        return actual

    @staticmethod
    def _validate_targets(
        workspace: ManagedWorkspace,
        plan: MaterializationPlan,
        members: list[_MemberSpec],
    ) -> list[tuple[_MemberSpec, WorkspacePath]]:
        MaterializationService._validate_output_budget(plan, members)
        targets: list[tuple[_MemberSpec, WorkspacePath]] = []
        for member in members:
            try:
                target = workspace.child(f"{plan.output_prefix}/{member.canonical_name}")
            except (WorkspacePathError, RuntimeError) as exc:
                raise MaterializationError(MaterializationCode.WORKSPACE, "output path is outside the attempt workspace") from exc
            if target.path.exists() or target.path.is_symlink():
                raise MaterializationError(MaterializationCode.COLLISION, "materialization target already exists")
            targets.append((member, target))
        return targets

    @staticmethod
    def _validate_output_budget(plan: MaterializationPlan, members: list[_MemberSpec]) -> None:
        file_members = [item for item in members if not item.is_dir]
        if len(file_members) > plan.max_output_files:
            raise MaterializationError(MaterializationCode.OUTPUT_BUDGET, "approved output file count exceeds the materialization budget")
        if sum(item.declared_bytes for item in file_members) > plan.max_output_bytes:
            raise MaterializationError(MaterializationCode.OUTPUT_BUDGET, "approved output bytes exceed the materialization budget")

    def preflight(
        self,
        plan: MaterializationPlan,
        *,
        source_root: Any | None = None,
        occurrence: Any | None = None,
        archive_path: str | Path | None = None,
        cancellation: Any | None = None,
        config_digest: str | None = None,
        policy_digest: str | None = None,
    ) -> MaterializationPreflight:
        """Validate source bytes and the selected member plan without writes.

        This method is intentionally independent of ``ManagedWorkspace`` so a
        caller can reject a stale report, source identity, or member layout
        before allocating any attempt-owned output state.  ``materialize``
        repeats the source checks and target validation after workspace
        allocation to close the race between this observation and the write.
        """

        if not plan.report.safe or not plan.report.complete or plan.report.unknown or plan.report.partial:
            raise MaterializationError(MaterializationCode.REPORT_MISMATCH, "only a complete safe report can authorize materialization")
        if config_digest is not None and config_digest != plan.expected_config_digest:
            raise MaterializationError(MaterializationCode.CONFIG_MISMATCH, "current configuration differs from the approved plan")
        if policy_digest is not None and policy_digest != plan.expected_policy_digest:
            raise MaterializationError(MaterializationCode.POLICY_MISMATCH, "current policy differs from the approved plan")
        if (occurrence is None) == (archive_path is None):
            raise MaterializationError(MaterializationCode.SOURCE_REQUIRED, "provide exactly one accepted occurrence or archive path")

        handle: SourceAccessHandle | BinaryIO | None = None
        close_handle = False
        source_stat: os.stat_result | None = None
        try:
            if occurrence is not None:
                if source_root is None:
                    raise MaterializationError(MaterializationCode.SOURCE_REQUIRED, "source_root is required for an occurrence")
                if plan.occurrence_id != getattr(occurrence, "occurrence_id", None):
                    raise MaterializationError(
                        MaterializationCode.REPORT_MISMATCH,
                        "plan occurrence identity differs from the accepted source occurrence",
                    )
                if plan.expected_content_id is None:
                    raise MaterializationError(
                        MaterializationCode.CONTENT_MISMATCH,
                        "accepted occurrence materialization requires a parent content identity",
                    )
                try:
                    handle = self._source_access.open_occurrence(source_root, occurrence)
                except SourceAccessError as exc:
                    raise MaterializationError(MaterializationCode.SOURCE_ACCESS, exc.code.value) from exc
                close_handle = True
                max_input = max(1, int(handle.opened_stat.st_size))
            else:
                path = Path(archive_path)  # type: ignore[arg-type]
                if path.is_symlink() or not path.is_file():
                    raise MaterializationError(MaterializationCode.SOURCE_ACCESS, "archive path is not a regular file")
                source_stat = path.stat()
                handle = path.open("rb")
                close_handle = True
                max_input = max(1, int(source_stat.st_size))

            assert handle is not None
            observed_content_id = self._source_identity(handle, max_bytes=max_input)
            if plan.expected_content_id is not None and observed_content_id != plan.expected_content_id:
                raise MaterializationError(MaterializationCode.CONTENT_MISMATCH, "source content identity differs from the approved plan")
            if isinstance(handle, SourceAccessHandle):
                try:
                    handle.verify_after_read()
                except SourceAccessError as exc:
                    raise MaterializationError(MaterializationCode.CONTENT_MISMATCH, exc.code.value) from exc
            elif source_stat is not None:
                after_stat = Path(archive_path).stat()  # type: ignore[arg-type]
                if (after_stat.st_dev, after_stat.st_ino, after_stat.st_size, after_stat.st_mtime_ns) != (
                    source_stat.st_dev,
                    source_stat.st_ino,
                    source_stat.st_size,
                    source_stat.st_mtime_ns,
                ):
                    raise MaterializationError(MaterializationCode.CONTENT_MISMATCH, "archive changed during preflight")

            members = self._validate_archive_members(handle, plan.report)
            if isinstance(handle, SourceAccessHandle):
                try:
                    handle.verify_after_read()
                except SourceAccessError as exc:
                    raise MaterializationError(MaterializationCode.CONTENT_MISMATCH, exc.code.value) from exc
            self._validate_output_budget(plan, members)
            if self._cancelled(cancellation):
                raise MaterializationError(MaterializationCode.CANCELLED, "materialization was cancelled during preflight")
            return MaterializationPreflight(
                plan_digest=plan.plan_digest,
                content_id=observed_content_id,
                members_seen=len(members),
                output_files=sum(1 for item in members if not item.is_dir),
                output_bytes=sum(item.declared_bytes for item in members if not item.is_dir),
            )
        except MaterializationError:
            raise
        except (OSError, EOFError, RuntimeError, tarfile.TarError, zipfile.BadZipFile) as exc:
            raise MaterializationError(MaterializationCode.PARSER, "archive could not be replayed against the report") from exc
        finally:
            if close_handle and handle is not None:
                handle.close()

    @staticmethod
    def _manifest(outputs: tuple[MaterializedOutput, ...]) -> str:
        return output_manifest_digest(outputs)

    def _result(
        self,
        plan: MaterializationPlan,
        *,
        status: str,
        content_id: str | None,
        members_seen: int,
        outputs: list[MaterializedOutput],
        error: MaterializationError | None = None,
    ) -> MaterializationResult:
        output_tuple = tuple(outputs)
        return MaterializationResult(
            status=status,
            plan_digest=plan.plan_digest,
            report_id=plan.report.report_id,
            content_id=content_id,
            members_seen=members_seen,
            files_written=len(output_tuple),
            bytes_written=sum(item.size_bytes for item in output_tuple),
            outputs=output_tuple,
            error_code=error.code.value if error else None,
            error=error.reason if error else None,
            manifest_digest=self._manifest(output_tuple),
        )

    def materialize(
        self,
        plan: MaterializationPlan,
        workspace: ManagedWorkspace,
        *,
        source_root: Any | None = None,
        occurrence: Any | None = None,
        archive_path: str | Path | None = None,
        cancellation: Any | None = None,
        config_digest: str | None = None,
        policy_digest: str | None = None,
    ) -> MaterializationResult:
        """Materialize only after all report/content/policy preflight checks."""

        if not plan.report.safe or not plan.report.complete or plan.report.unknown or plan.report.partial:
            raise MaterializationError(MaterializationCode.REPORT_MISMATCH, "only a complete safe report can authorize materialization")
        if config_digest is not None and config_digest != plan.expected_config_digest:
            raise MaterializationError(MaterializationCode.CONFIG_MISMATCH, "current configuration differs from the approved plan")
        if policy_digest is not None and policy_digest != plan.expected_policy_digest:
            raise MaterializationError(MaterializationCode.POLICY_MISMATCH, "current policy differs from the approved plan")
        if (occurrence is None) == (archive_path is None):
            raise MaterializationError(MaterializationCode.SOURCE_REQUIRED, "provide exactly one accepted occurrence or archive path")
        if not isinstance(workspace, ManagedWorkspace):
            raise MaterializationError(MaterializationCode.WORKSPACE, "materialization requires a durable attempt workspace")

        handle: SourceAccessHandle | BinaryIO | None = None
        close_handle = False
        source_stat: os.stat_result | None = None
        try:
            if occurrence is not None:
                if source_root is None:
                    raise MaterializationError(MaterializationCode.SOURCE_REQUIRED, "source_root is required for an occurrence")
                if plan.occurrence_id != getattr(occurrence, "occurrence_id", None):
                    raise MaterializationError(
                        MaterializationCode.REPORT_MISMATCH,
                        "plan occurrence identity differs from the accepted source occurrence",
                    )
                if plan.expected_content_id is None:
                    raise MaterializationError(
                        MaterializationCode.CONTENT_MISMATCH,
                        "accepted occurrence materialization requires a parent content identity",
                    )
                try:
                    handle = self._source_access.open_occurrence(source_root, occurrence)
                except SourceAccessError as exc:
                    raise MaterializationError(MaterializationCode.SOURCE_ACCESS, exc.code.value) from exc
                close_handle = True
                max_input = max(1, int(handle.opened_stat.st_size))
            else:
                path = Path(archive_path)  # type: ignore[arg-type]
                if path.is_symlink() or not path.is_file():
                    raise MaterializationError(MaterializationCode.SOURCE_ACCESS, "archive path is not a regular file")
                source_stat = path.stat()
                handle = path.open("rb")
                close_handle = True
                max_input = max(1, int(source_stat.st_size))

            assert handle is not None
            observed_content_id = self._source_identity(handle, max_bytes=max_input)
            if plan.expected_content_id is not None and observed_content_id != plan.expected_content_id:
                raise MaterializationError(MaterializationCode.CONTENT_MISMATCH, "source content identity differs from the approved plan")
            if isinstance(handle, SourceAccessHandle):
                try:
                    handle.verify_after_read()
                except SourceAccessError as exc:
                    raise MaterializationError(MaterializationCode.CONTENT_MISMATCH, exc.code.value) from exc
            elif source_stat is not None:
                after_stat = Path(archive_path).stat()  # type: ignore[arg-type]
                if (after_stat.st_dev, after_stat.st_ino, after_stat.st_size, after_stat.st_mtime_ns) != (source_stat.st_dev, source_stat.st_ino, source_stat.st_size, source_stat.st_mtime_ns):
                    raise MaterializationError(MaterializationCode.CONTENT_MISMATCH, "archive changed during preflight")

            members = self._validate_archive_members(handle, plan.report)
            if isinstance(handle, SourceAccessHandle):
                try:
                    handle.verify_after_read()
                except SourceAccessError as exc:
                    raise MaterializationError(MaterializationCode.CONTENT_MISMATCH, exc.code.value) from exc
            targets = self._validate_targets(workspace, plan, members)
            if self._cancelled(cancellation):
                return self._result(plan, status="cancelled", content_id=observed_content_id, members_seen=0, outputs=[])

            outputs: list[MaterializedOutput] = []
            members_seen = 0
            stream = handle
            stream.seek(0)
            if zipfile.is_zipfile(stream):
                stream.seek(0)
                with zipfile.ZipFile(stream, "r") as archive:
                    for member, target in targets:
                        if self._cancelled(cancellation):
                            return self._result(plan, status="cancelled", content_id=observed_content_id, members_seen=members_seen, outputs=outputs)
                        if member.is_dir:
                            target.ensure_directory()
                            members_seen += 1
                            continue
                        info = archive.infolist()[member.index]
                        with archive.open(info, "r") as source_stream:
                            self._write_member(member, target, source_stream, plan, outputs)
                        members_seen += 1
            else:
                stream.seek(0)
                with tarfile.open(fileobj=stream, mode="r:*") as archive:
                    infos = archive.getmembers()
                    for member, target in targets:
                        if self._cancelled(cancellation):
                            return self._result(plan, status="cancelled", content_id=observed_content_id, members_seen=members_seen, outputs=outputs)
                        info = infos[member.index]
                        if member.is_dir:
                            target.ensure_directory()
                            members_seen += 1
                            continue
                        source_stream = archive.extractfile(info)
                        if source_stream is None:
                            raise MaterializationError(MaterializationCode.PARSER, "approved TAR member is unreadable")
                        with source_stream:
                            self._write_member(member, target, source_stream, plan, outputs)
                        members_seen += 1
            if isinstance(handle, SourceAccessHandle):
                try:
                    handle.verify_after_read()
                except SourceAccessError as exc:
                    raise MaterializationError(MaterializationCode.CONTENT_MISMATCH, exc.code.value) from exc
            return self._result(plan, status="complete", content_id=observed_content_id, members_seen=members_seen, outputs=outputs)
        except MaterializationError as exc:
            if exc.code in {MaterializationCode.WRITE, MaterializationCode.OUTPUT_BUDGET} and "outputs" in locals():
                return self._result(
                    plan,
                    status="partial",
                    content_id=locals().get("observed_content_id"),
                    members_seen=locals().get("members_seen", 0),
                    outputs=locals().get("outputs", []),
                    error=exc,
                )
            raise
        except (OSError, EOFError, RuntimeError, tarfile.TarError, zipfile.BadZipFile):
            partial = locals().get("outputs", [])
            members_seen = locals().get("members_seen", 0)
            return self._result(
                plan,
                status="partial",
                content_id=locals().get("observed_content_id"),
                members_seen=members_seen,
                outputs=partial,
                error=MaterializationError(MaterializationCode.WRITE, "materialization stopped after a write or parser fault"),
            )
        finally:
            if close_handle and handle is not None:
                handle.close()

    def _write_member(
        self,
        member: _MemberSpec,
        target: WorkspacePath,
        source: BinaryIO,
        plan: MaterializationPlan,
        outputs: list[MaterializedOutput],
    ) -> None:
        target.ensure_parent()
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0)
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = -1
        digest = hashlib.sha256()
        size = 0
        try:
            descriptor = os.open(target.path, flags, 0o600)
            with os.fdopen(descriptor, "wb", closefd=True) as output:
                descriptor = -1
                while True:
                    remaining = plan.max_output_bytes - sum(item.size_bytes for item in outputs) - size
                    if remaining == 0:
                        if source.read(1):
                            raise MaterializationError(MaterializationCode.OUTPUT_BUDGET, "written output exceeds the materialization byte budget")
                        break
                    if remaining < 0:
                        raise MaterializationError(MaterializationCode.OUTPUT_BUDGET, "written output exceeds the materialization byte budget")
                    chunk = source.read(min(_CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    size += len(chunk)
                    if size + sum(item.size_bytes for item in outputs) > plan.max_output_bytes:
                        raise MaterializationError(MaterializationCode.OUTPUT_BUDGET, "written output exceeds the materialization byte budget")
                    digest.update(chunk)
                    written = output.write(chunk)
                    if written != len(chunk):
                        raise MaterializationError(MaterializationCode.WRITE, "short write while materializing output")
                output.flush()
                os.fsync(output.fileno())
            target.path.chmod(0o600)
        except FileExistsError as exc:
            raise MaterializationError(MaterializationCode.COLLISION, "materialization target appeared during write") from exc
        except MaterializationError:
            try:
                target.path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        except OSError as exc:
            try:
                target.path.unlink(missing_ok=True)
            except OSError:
                pass
            raise MaterializationError(MaterializationCode.WRITE, "output file could not be written") from exc
        outputs.append(
            MaterializedOutput(
                target.relative_path,
                size,
                digest.hexdigest(),
                member_decision_id=member.decision_id,
                member_path=member.canonical_name,
            )
        )


__all__ = [
    "MATERIALIZATION_SCHEMA_VERSION",
    "MaterializationCode",
    "MaterializationError",
    "MaterializationPreflight",
    "MaterializationPlan",
    "MaterializationResult",
    "MaterializationService",
    "MaterializedOutput",
    "binding_digests",
    "output_manifest_digest",
]
