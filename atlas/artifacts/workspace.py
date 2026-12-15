"""Durable attempt-owned workspace lifecycle authority.

The path-only contracts in :mod:`atlas.artifacts.workspace_paths` protect
individual filesystem operations.  This module adds the missing durable
boundary: one uniquely allocated workspace per attempt, persisted lifecycle
state, quota accounting, sealing, and crash reconciliation.  A workspace is
never removed unless both its database identity and its on-disk ownership
marker still prove that it belongs to this manager.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any, TYPE_CHECKING
from uuid import uuid4

from atlas.artifacts.workspace_paths import (
    AttemptWorkspace,
    WorkspaceManager as PathWorkspaceManager,
    WorkspacePath,
    WorkspacePathError,
)
from atlas.models.contracts import (
    aware_utc,
    bounded_text,
    document_digest,
    nonnegative_integer,
    positive_integer,
    sha256_digest,
)
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode

if TYPE_CHECKING:
    from atlas.persistence.base import StateStore


WORKSPACE_SCHEMA_VERSION = "1.0"
WORKSPACE_MARKER_SCHEMA = "atlas-workspace/v2"
DEFAULT_QUOTA_BYTES = 1 * 1024 * 1024 * 1024
DEFAULT_QUOTA_FILES = 100_000
_OWNER_MARKER = ".atlas-workspace-owner.json"
_EMPTY_MANIFEST_DIGEST = hashlib.sha256(b"").hexdigest()


class WorkspaceStatus(str, Enum):
    """Durable lifecycle states for one attempt-owned workspace."""

    CREATED = "CREATED"
    ACTIVE = "ACTIVE"
    SEALED = "SEALED"
    CLEANUP_PENDING = "CLEANUP_PENDING"
    CLEANED = "CLEANED"
    ORPHANED = "ORPHANED"
    BLOCKED = "BLOCKED"


class WorkspaceLifecycleCode(str, Enum):
    """Stable workspace lifecycle and safety failures."""

    INVALID_IDENTITY = "workspace.invalid_identity"
    INVALID_QUOTA = "workspace.invalid_quota"
    INVALID_PERMISSIONS = "workspace.invalid_permissions"
    INVALID_PROVIDER = "workspace.invalid_provider"
    SOURCE_OVERLAP = "workspace.source_overlap"
    OWNERSHIP_UNCERTAIN = "workspace.ownership_uncertain"
    QUOTA_EXCEEDED = "workspace.quota_exceeded"
    SEALED = "workspace.sealed"
    INVALID_TRANSITION = "workspace.invalid_transition"
    PERSISTENCE_REQUIRED = "workspace.persistence_required"
    NOT_FOUND = "workspace.not_found"
    CLEANUP_FAILED = "workspace.cleanup_failed"


class WorkspaceLifecycleError(RuntimeError):
    """A fail-closed workspace lifecycle error without raw path disclosure."""

    def __init__(self, code: WorkspaceLifecycleCode, reason: str) -> None:
        self.code = code
        self.reason = reason
        super().__init__(f"{code.value}: {reason}")


class WorkspaceQuotaError(WorkspaceLifecycleError):
    """Raised after the durable record has been moved to ``BLOCKED``."""


def _identity(value: object, *, field_name: str) -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=256)
    if normalized in {".", ".."} or any(character in normalized for character in "/\\"):
        raise WorkspaceLifecycleError(
            WorkspaceLifecycleCode.INVALID_IDENTITY,
            f"{field_name} must be a single path-safe identity token",
        )
    return normalized


def _timestamp(value: object, *, field_name: str) -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"{field_name} must be an ISO-8601 timestamp") from exc
    return aware_utc(value, field_name=field_name)


def _optional_timestamp(value: object, *, field_name: str) -> datetime | None:
    return None if value is None else _timestamp(value, field_name=field_name)


@dataclass(frozen=True)
class WorkspaceRecord:
    """Versioned durable record for one attempt-owned workspace."""

    workspace_id: str
    job_id: str
    phase_id: str
    phase_run_id: str
    attempt_id: str
    root_path: str
    quota_bytes: int
    quota_files: int
    permissions_mode: int = 0o700
    provider: str = "local-fs"
    manifest_digest: str = _EMPTY_MANIFEST_DIGEST
    status: WorkspaceStatus | str = WorkspaceStatus.CREATED
    usage_bytes: int = 0
    usage_files: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    sealed_at: datetime | None = None
    cleaned_at: datetime | None = None
    status_reason: str | None = None
    root_device: int = 0
    root_inode: int = 0
    state_version: int = 0
    schema_version: str = WORKSPACE_SCHEMA_VERSION
    record_digest: str = ""

    def __post_init__(self) -> None:
        for field_name in ("workspace_id", "job_id", "phase_id", "phase_run_id", "attempt_id"):
            object.__setattr__(self, field_name, _identity(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "root_path", bounded_text(self.root_path, field_name="root_path", maximum=4096))
        for field_name in ("quota_bytes", "quota_files"):
            object.__setattr__(self, field_name, positive_integer(getattr(self, field_name), field_name=field_name))
        for field_name in ("usage_bytes", "usage_files", "root_device", "root_inode", "state_version"):
            object.__setattr__(self, field_name, nonnegative_integer(getattr(self, field_name), field_name=field_name))
        if isinstance(self.permissions_mode, bool) or not isinstance(self.permissions_mode, int):
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.INVALID_PERMISSIONS, "permissions_mode must be an integer")
        if stat.S_IMODE(self.permissions_mode) != 0o700:
            raise WorkspaceLifecycleError(
                WorkspaceLifecycleCode.INVALID_PERMISSIONS,
                "workspace permissions must be owner-only mode 0700",
            )
        object.__setattr__(self, "provider", bounded_text(self.provider, field_name="provider", maximum=128))
        if not self.provider or self.provider != "local-fs":
            raise WorkspaceLifecycleError(
                WorkspaceLifecycleCode.INVALID_PROVIDER,
                "only the local-fs workspace provider is currently supported",
            )
        object.__setattr__(self, "manifest_digest", sha256_digest(self.manifest_digest, field_name="manifest_digest"))
        normalized_status = getattr(self.status, "value", self.status)
        if normalized_status not in {item.value for item in WorkspaceStatus}:
            raise ValueError("unsupported workspace lifecycle status")
        object.__setattr__(self, "status", normalized_status)
        object.__setattr__(self, "created_at", _timestamp(self.created_at, field_name="created_at"))
        object.__setattr__(self, "updated_at", _timestamp(self.updated_at, field_name="updated_at"))
        object.__setattr__(self, "sealed_at", _optional_timestamp(self.sealed_at, field_name="sealed_at"))
        object.__setattr__(self, "cleaned_at", _optional_timestamp(self.cleaned_at, field_name="cleaned_at"))
        if self.status_reason is not None:
            object.__setattr__(self, "status_reason", bounded_text(self.status_reason, field_name="status_reason", maximum=1024))
        if self.schema_version != WORKSPACE_SCHEMA_VERSION:
            raise ValueError(f"unsupported workspace schema version {self.schema_version!r}")
        expected_digest = document_digest(self._unsigned_dict())
        if self.record_digest:
            supplied = sha256_digest(self.record_digest, field_name="record_digest")
            if supplied != expected_digest:
                raise ValueError("record_digest does not match the workspace record")
        else:
            object.__setattr__(self, "record_digest", expected_digest)

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "job_id": self.job_id,
            "phase_id": self.phase_id,
            "phase_run_id": self.phase_run_id,
            "attempt_id": self.attempt_id,
            "root_path": self.root_path,
            "quota_bytes": self.quota_bytes,
            "quota_files": self.quota_files,
            "permissions_mode": self.permissions_mode,
            "provider": self.provider,
            "manifest_digest": self.manifest_digest,
            "status": self.status,
            "usage_bytes": self.usage_bytes,
            "usage_files": self.usage_files,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "sealed_at": None if self.sealed_at is None else self.sealed_at.isoformat(),
            "cleaned_at": None if self.cleaned_at is None else self.cleaned_at.isoformat(),
            "status_reason": self.status_reason,
            "root_device": self.root_device,
            "root_inode": self.root_inode,
            "state_version": self.state_version,
            "schema_version": self.schema_version,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "record_digest": self.record_digest}

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "WorkspaceRecord":
        return cls(**dict(payload))

    def evolve(self, **changes: Any) -> "WorkspaceRecord":
        changes.setdefault("updated_at", datetime.now(UTC))
        changes.setdefault("state_version", self.state_version + 1)
        changes["record_digest"] = ""
        return replace(self, **changes)


@dataclass(frozen=True)
class ManagedWorkspace:
    """Typed filesystem handle paired with its durable workspace record."""

    manager: "WorkspaceManager"
    record: WorkspaceRecord
    path_workspace: AttemptWorkspace

    @property
    def root(self) -> Path:
        return self.path_workspace.root

    @property
    def marker_path(self) -> Path:
        return self.path_workspace.marker_path

    @property
    def owner_key(self) -> str:
        return self.record.workspace_id

    def child(self, relative_path: str) -> WorkspacePath:
        return self.manager.child(self, relative_path)

    def verify_owned(self) -> None:
        self.manager.verify_owned(self)


@dataclass(frozen=True)
class WorkspaceReconciliationReport:
    """Bounded startup reconciliation evidence."""

    inspected: int
    marked_orphaned: tuple[str, ...] = ()
    blocked: tuple[str, ...] = ()
    recovered_markers: tuple[str, ...] = ()
    unknown_markers: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "inspected": self.inspected,
            "marked_orphaned": list(self.marked_orphaned),
            "blocked": list(self.blocked),
            "recovered_markers": list(self.recovered_markers),
            "unknown_markers": list(self.unknown_markers),
        }


_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    WorkspaceStatus.CREATED.value: frozenset({WorkspaceStatus.ACTIVE.value, WorkspaceStatus.ORPHANED.value, WorkspaceStatus.BLOCKED.value}),
    WorkspaceStatus.ACTIVE.value: frozenset({WorkspaceStatus.SEALED.value, WorkspaceStatus.CLEANUP_PENDING.value, WorkspaceStatus.ORPHANED.value, WorkspaceStatus.BLOCKED.value}),
    WorkspaceStatus.SEALED.value: frozenset({WorkspaceStatus.CLEANUP_PENDING.value, WorkspaceStatus.ORPHANED.value, WorkspaceStatus.BLOCKED.value}),
    WorkspaceStatus.CLEANUP_PENDING.value: frozenset({WorkspaceStatus.CLEANED.value, WorkspaceStatus.ORPHANED.value, WorkspaceStatus.BLOCKED.value}),
    WorkspaceStatus.ORPHANED.value: frozenset({WorkspaceStatus.CLEANUP_PENDING.value, WorkspaceStatus.BLOCKED.value}),
    WorkspaceStatus.BLOCKED.value: frozenset(),
    WorkspaceStatus.CLEANED.value: frozenset(),
}


class WorkspaceManager:
    """Durable allocator and lifecycle manager for attempt-owned workspaces."""

    def __init__(
        self,
        base_dir: str | Path,
        *,
        store: "StateStore | None" = None,
        provider: str = "local-fs",
        default_quota_bytes: int = DEFAULT_QUOTA_BYTES,
        default_quota_files: int = DEFAULT_QUOTA_FILES,
    ) -> None:
        if provider != "local-fs":
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.INVALID_PROVIDER, "only local-fs is supported")
        self._path_manager = PathWorkspaceManager(base_dir)
        self._store = store
        self._default_quota_bytes = positive_integer(default_quota_bytes, field_name="default_quota_bytes")
        self._default_quota_files = positive_integer(default_quota_files, field_name="default_quota_files")
        self._provider = provider

    @property
    def base_dir(self) -> Path:
        return self._path_manager.base_dir

    @property
    def store(self) -> "StateStore | None":
        return self._store

    def _require_store(self) -> "StateStore":
        if self._store is None:
            raise WorkspaceLifecycleError(
                WorkspaceLifecycleCode.PERSISTENCE_REQUIRED,
                "durable workspace lifecycle requires a connected StateStore",
            )
        return self._store

    def _validate_quota(self, value: int | None, *, field_name: str, default: int) -> int:
        return positive_integer(default if value is None else value, field_name=field_name)

    @staticmethod
    def _assert_transition(current: str, target: str) -> None:
        if current == target:
            return
        if target not in _ALLOWED_TRANSITIONS.get(current, frozenset()):
            raise WorkspaceLifecycleError(
                WorkspaceLifecycleCode.INVALID_TRANSITION,
                f"workspace transition {current}->{target} is not permitted",
            )

    def _allocate_path_workspace(
        self,
        job_id: str,
        phase_id: str,
        attempt_id: str,
        workspace_id: str,
        *,
        source_root: str | Path | None,
    ) -> AttemptWorkspace:
        # The random suffix is part of the path-owned attempt token.  The
        # durable attempt_id remains separately recorded and marker-bound.
        validated_attempt = _identity(attempt_id, field_name="attempt_id")
        attempt_digest = hashlib.sha256(validated_attempt.encode("utf-8")).hexdigest()[:16]
        path_attempt_id = f"{validated_attempt[:210]}-{attempt_digest}-{workspace_id[:16]}"
        return self._path_manager.create(
            _identity(job_id, field_name="job_id"),
            _identity(phase_id, field_name="phase_id"),
            path_attempt_id,
            source_root=source_root,
        )

    def _marker_payload(self, record: WorkspaceRecord, path_workspace: AttemptWorkspace) -> dict[str, Any]:
        return {
            "schema_version": "atlas-workspace/v1",
            "durable_schema_version": WORKSPACE_MARKER_SCHEMA,
            "owner_key": path_workspace.owner_key,
            "job_id": path_workspace.job_id,
            "phase_id": path_workspace.phase_id,
            "attempt_id": path_workspace.attempt_id,
            "workspace_id": record.workspace_id,
            "durable_job_id": record.job_id,
            "durable_phase_id": record.phase_id,
            "phase_run_id": record.phase_run_id,
            "durable_attempt_id": record.attempt_id,
            "path_attempt_id": path_workspace.attempt_id,
            "root_path": record.root_path,
            "quota_bytes": record.quota_bytes,
            "quota_files": record.quota_files,
            "permissions_mode": record.permissions_mode,
            "provider": record.provider,
            "manifest_digest": record.manifest_digest,
            "usage_bytes": record.usage_bytes,
            "usage_files": record.usage_files,
            "lifecycle_status": record.status,
            "created_at": record.created_at.isoformat(),
            "updated_at": record.updated_at.isoformat(),
            "sealed_at": None if record.sealed_at is None else record.sealed_at.isoformat(),
            "cleaned_at": None if record.cleaned_at is None else record.cleaned_at.isoformat(),
            "status_reason": record.status_reason,
            "root_device": record.root_device,
            "root_inode": record.root_inode,
            "state_version": record.state_version,
            "record_schema_version": record.schema_version,
            "record_digest": record.record_digest,
        }

    def _write_marker(self, record: WorkspaceRecord, path_workspace: AttemptWorkspace) -> None:
        root = path_workspace.root
        if root.is_symlink() or not root.is_dir():
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace root is not a real directory")
        marker = path_workspace.marker_path
        if marker.exists() and marker.is_symlink():
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace marker is a symbolic link")
        temporary = root / f".atlas-owner-{uuid4().hex}.tmp"
        descriptor = -1
        previous_root_mode: int | None = None
        try:
            if os.name != "nt":
                previous_root_mode = stat.S_IMODE(root.stat().st_mode)
                if not (previous_root_mode & stat.S_IWUSR):
                    root.chmod(record.permissions_mode)
            descriptor = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0),
                0o600,
            )
            payload = (json.dumps(self._marker_payload(record, path_workspace), sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
            with os.fdopen(descriptor, "wb", closefd=True) as handle:
                descriptor = -1
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.chmod(0o600)
            os.replace(temporary, marker)
            marker.chmod(0o600)
        except OSError as exc:
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace ownership marker could not be updated") from exc
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
            if previous_root_mode is not None:
                try:
                    root.chmod(previous_root_mode)
                except OSError:
                    pass

    def _read_marker(self, root: Path) -> dict[str, Any]:
        marker = root / _OWNER_MARKER
        if marker.is_symlink() or not marker.is_file():
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace ownership marker is missing or unsafe")
        try:
            payload = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace ownership marker is unreadable") from exc
        if not isinstance(payload, dict) or payload.get("durable_schema_version") != WORKSPACE_MARKER_SCHEMA:
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace marker is not a durable ATLAS marker")
        return payload

    def _path_for_record(self, record: WorkspaceRecord) -> Path:
        root = Path(record.root_path).expanduser().resolve(strict=False)
        base = self.base_dir
        try:
            root.relative_to(base)
        except ValueError as exc:
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace root is outside the configured manager root") from exc
        if root == base or root.is_symlink():
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace root is not an owned child root")
        return root

    def _managed_from_record(self, record: WorkspaceRecord) -> ManagedWorkspace:
        root = self._path_for_record(record)
        marker = self._read_marker(root)
        path_attempt_id = marker.get("path_attempt_id")
        if not isinstance(path_attempt_id, str):
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace marker has no path identity")
        try:
            path_workspace = AttemptWorkspace(
                record.job_id,
                record.phase_id,
                path_attempt_id,
                root=root,
                manager_root=self.base_dir,
            )
        except (WorkspacePathError, ValueError) as exc:
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace path identity is invalid") from exc
        expected = {
            "workspace_id": record.workspace_id,
            "durable_job_id": record.job_id,
            "durable_phase_id": record.phase_id,
            "phase_run_id": record.phase_run_id,
            "durable_attempt_id": record.attempt_id,
            "root_path": record.root_path,
        }
        if any(marker.get(key) != value for key, value in expected.items()):
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace marker does not match its durable record")
        try:
            path_workspace.verify_owned(allow_sealed=True)
        except WorkspacePathError as exc:
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace path ownership verification failed") from exc
        return ManagedWorkspace(self, record, path_workspace)

    def _verify_record(self, managed: ManagedWorkspace, *, allow_sealed: bool = True) -> None:
        root = managed.root
        try:
            metadata = root.stat()
        except OSError as exc:
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace root cannot be inspected") from exc
        record = managed.record
        if record.root_device and (metadata.st_dev != record.root_device or metadata.st_ino != record.root_inode):
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace root identity changed")
        if os.name != "nt":
            mode = stat.S_IMODE(metadata.st_mode)
            if record.status in {WorkspaceStatus.SEALED.value, WorkspaceStatus.ORPHANED.value}:
                allowed = {0o500}
            else:
                allowed = {record.permissions_mode}
            if mode not in allowed:
                raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace root permissions changed")
        marker = self._read_marker(root)
        if marker.get("lifecycle_status") != record.status:
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace marker lifecycle does not match durable state")
        if marker.get("record_digest") != record.record_digest:
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace marker digest does not match durable state")
        if record.status == WorkspaceStatus.SEALED.value and not allow_sealed:
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.SEALED, "workspace is sealed")

    def verify_owned(self, workspace: ManagedWorkspace) -> None:
        self._verify_record(workspace, allow_sealed=False)

    async def create_for_attempt(
        self,
        job_id: str,
        phase_id: str,
        attempt_id: str,
        *,
        phase_run_id: str | None = None,
        source_root: str | Path | None = None,
        quota_bytes: int | None = None,
        quota_files: int | None = None,
    ) -> ManagedWorkspace:
        """Allocate, persist, and activate one uniquely owned workspace."""

        store = self._require_store()
        job_id = _identity(job_id, field_name="job_id")
        phase_id = _identity(phase_id, field_name="phase_id")
        attempt_id = _identity(attempt_id, field_name="attempt_id")
        phase_run_id = _identity(phase_run_id or phase_id, field_name="phase_run_id")
        # Validate the source boundary even for an idempotent retry that will
        # return an already-persisted workspace.
        self._path_manager._assert_disjoint_source(source_root)
        existing = await store.workspaces.get_for_attempt(attempt_id)
        if existing is not None:
            if existing.status == WorkspaceStatus.CLEANED.value:
                raise WorkspaceLifecycleError(WorkspaceLifecycleCode.INVALID_TRANSITION, "attempt already owns a cleaned workspace")
            return self._managed_from_record(existing)
        workspace_id = uuid4().hex
        path_workspace = self._allocate_path_workspace(
            job_id,
            phase_id,
            attempt_id,
            workspace_id,
            source_root=source_root,
        )
        root_stat = path_workspace.root.stat()
        now = datetime.now(UTC)
        record = WorkspaceRecord(
            workspace_id=workspace_id,
            job_id=job_id,
            phase_id=phase_id,
            phase_run_id=phase_run_id,
            attempt_id=attempt_id,
            root_path=str(path_workspace.root),
            quota_bytes=self._validate_quota(quota_bytes, field_name="quota_bytes", default=self._default_quota_bytes),
            quota_files=self._validate_quota(quota_files, field_name="quota_files", default=self._default_quota_files),
            provider=self._provider,
            created_at=now,
            updated_at=now,
            root_device=root_stat.st_dev,
            root_inode=root_stat.st_ino,
        )
        self._write_marker(record, path_workspace)
        try:
            async with store.transaction() as transaction:
                await store.workspaces.create(record, transaction=transaction)
        except BaseException as exc:
            if isinstance(exc, PersistenceError) and exc.code is PersistenceErrorCode.CONSTRAINT:
                existing = await store.workspaces.get_for_attempt(attempt_id)
                if existing is not None:
                    try:
                        self._path_manager.cleanup(path_workspace)
                    except BaseException:
                        self._best_effort_orphan_marker(record, path_workspace)
                    return self._managed_from_record(existing)
            self._best_effort_orphan_marker(record, path_workspace)
            raise
        active = record.evolve(status=WorkspaceStatus.ACTIVE.value, status_reason="workspace activated")
        self._write_marker(active, path_workspace)
        try:
            async with store.transaction() as transaction:
                await store.workspaces.update(active, transaction=transaction)
        except BaseException:
            # The CREATED row and marker remain authoritative for startup
            # reconciliation if activation is interrupted.
            self._best_effort_orphan_marker(record, path_workspace)
            raise
        return ManagedWorkspace(self, active, path_workspace)

    def _best_effort_orphan_marker(self, record: WorkspaceRecord, path_workspace: AttemptWorkspace) -> None:
        try:
            orphaned = record.evolve(status=WorkspaceStatus.ORPHANED.value, status_reason="workspace allocation interrupted")
            self._write_marker(orphaned, path_workspace)
        except BaseException:
            # The root is deliberately preserved.  A future reconciliation
            # must treat an unreadable marker as unknown operator data.
            return

    async def _current(self, workspace: ManagedWorkspace) -> ManagedWorkspace:
        if self._store is None:
            return workspace
        record = await self._store.workspaces.get(workspace.record.workspace_id)
        if record is None:
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.NOT_FOUND, "workspace record is not present")
        if record.status == WorkspaceStatus.CLEANED.value:
            return replace(workspace, record=record)
        if record.status == WorkspaceStatus.CLEANUP_PENDING.value and not Path(record.root_path).exists():
            # A crash after the owned root was removed but before the final
            # durable commit is recoverable and idempotent.
            return replace(workspace, record=record)
        return self._managed_from_record(record)

    def child(self, workspace: ManagedWorkspace, relative_path: str) -> WorkspacePath:
        if workspace.record.status != WorkspaceStatus.ACTIVE.value:
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.SEALED, "workspace is not writable")
        self._verify_record(workspace, allow_sealed=False)
        return workspace.path_workspace.child(relative_path)

    @staticmethod
    def _scan_usage(managed: ManagedWorkspace) -> tuple[int, int, str]:
        root = managed.root
        total_bytes = 0
        total_files = 0
        entries: list[tuple[str, str, int]] = []
        for directory, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
            directory_path = Path(directory)
            safe_dirs: list[str] = []
            for name in dirnames:
                candidate = directory_path / name
                if candidate.is_symlink():
                    raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace contains a symbolic-link directory")
                safe_dirs.append(name)
            dirnames[:] = safe_dirs
            for name in filenames:
                candidate = directory_path / name
                if name == _OWNER_MARKER:
                    continue
                try:
                    metadata = candidate.lstat()
                except OSError as exc:
                    raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace entry cannot be inspected") from exc
                if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
                    raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace contains a link or special file")
                relative = candidate.relative_to(root).as_posix()
                total_bytes += metadata.st_size
                total_files += 1
                entries.append((relative, "file", metadata.st_size))
        manifest_digest = hashlib.sha256(
            "\n".join(f"{path}\0{kind}\0{size}" for path, kind, size in sorted(entries)).encode("utf-8")
        ).hexdigest()
        return total_bytes, total_files, manifest_digest

    async def account(self, workspace: ManagedWorkspace) -> ManagedWorkspace:
        """Re-scan, persist usage, and block atomically on quota overflow."""

        current = await self._current(workspace)
        if current.record.status == WorkspaceStatus.CLEANED.value:
            return current
        if current.record.status == WorkspaceStatus.BLOCKED.value:
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.QUOTA_EXCEEDED, "workspace is blocked")
        if current.record.status != WorkspaceStatus.ACTIVE.value:
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.SEALED, "workspace is not active")
        try:
            self._verify_record(current, allow_sealed=False)
            usage_bytes, usage_files, manifest_digest = self._scan_usage(current)
        except WorkspaceLifecycleError as exc:
            blocked = current.record.evolve(
                status=WorkspaceStatus.BLOCKED.value,
                status_reason=f"workspace accounting failed: {exc.code.value}",
            )
            await self._persist(blocked)
            raise
        if usage_bytes > current.record.quota_bytes or usage_files > current.record.quota_files:
            blocked = current.record.evolve(
                usage_bytes=usage_bytes,
                usage_files=usage_files,
                manifest_digest=manifest_digest,
                status=WorkspaceStatus.BLOCKED.value,
                status_reason="workspace quota exceeded",
            )
            await self._persist(blocked)
            raise WorkspaceQuotaError(WorkspaceLifecycleCode.QUOTA_EXCEEDED, "workspace quota exceeded")
        updated = current.record.evolve(
            usage_bytes=usage_bytes,
            usage_files=usage_files,
            manifest_digest=manifest_digest,
        )
        await self._persist(updated)
        return self._managed_from_record(updated) if self._store is not None else replace(current, record=updated)

    async def seal(self, workspace: ManagedWorkspace) -> ManagedWorkspace:
        """Freeze writes and persist a sealed lifecycle state."""

        current = await self._current(workspace)
        if current.record.status == WorkspaceStatus.CLEANED.value:
            return current
        if current.record.status == WorkspaceStatus.SEALED.value:
            return current
        if current.record.status != WorkspaceStatus.ACTIVE.value:
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.SEALED, "only an active workspace can be sealed")
        current = await self.account(current)
        sealed = current.record.evolve(
            status=WorkspaceStatus.SEALED.value,
            sealed_at=datetime.now(UTC),
            status_reason="workspace sealed",
        )
        self._write_marker(sealed, current.path_workspace)
        try:
            self._set_tree_permissions(current.root, writable=False)
            # The marker already contains the sealed record.  The root is
            # intentionally read-only now, so do not attempt a second marker
            # write after the database commit.
            await self._persist(sealed, update_marker=False)
        except BaseException:
            # The sealed marker and restrictive permissions are intentionally
            # retained if persistence fails; reconciliation will preserve it.
            raise
        return self._managed_from_record(sealed) if self._store is not None else replace(current, record=sealed)

    async def cleanup(self, workspace: ManagedWorkspace, *, allow_orphaned: bool = False) -> ManagedWorkspace:
        """Idempotently remove only a still-proven owned workspace root."""

        current = await self._current(workspace)
        if current.record.status == WorkspaceStatus.CLEANED.value:
            return current
        if current.record.status == WorkspaceStatus.ORPHANED.value and not allow_orphaned:
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "orphaned workspace evidence requires explicit operator review")
        if current.record.status == WorkspaceStatus.BLOCKED.value:
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "blocked workspace evidence is retained")
        root = self._path_for_record(current.record)
        if not root.exists():
            if current.record.status == WorkspaceStatus.CLEANUP_PENDING.value:
                self._assert_transition(current.record.status, WorkspaceStatus.CLEANED.value)
                cleaned = current.record.evolve(status=WorkspaceStatus.CLEANED.value, cleaned_at=datetime.now(UTC), status_reason="workspace root already absent")
                await self._persist(cleaned)
                return replace(current, record=cleaned)
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace root is absent")
        self._verify_record(current, allow_sealed=True)
        self._assert_transition(current.record.status, WorkspaceStatus.CLEANUP_PENDING.value)
        pending = current.record.evolve(status=WorkspaceStatus.CLEANUP_PENDING.value, status_reason="workspace cleanup started")
        self._set_tree_permissions(root, writable=True)
        self._write_marker(pending, current.path_workspace)
        await self._persist(pending)
        try:
            self._path_manager.cleanup(current.path_workspace, allow_nonwritable=True)
        except (WorkspacePathError, OSError) as exc:
            self._assert_transition(pending.status, WorkspaceStatus.BLOCKED.value)
            blocked = pending.evolve(status=WorkspaceStatus.BLOCKED.value, status_reason="workspace cleanup could not prove or remove the root")
            await self._persist(blocked)
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.CLEANUP_FAILED, "workspace cleanup failed; evidence was retained") from exc
        self._assert_transition(pending.status, WorkspaceStatus.CLEANED.value)
        cleaned = pending.evolve(status=WorkspaceStatus.CLEANED.value, cleaned_at=datetime.now(UTC), status_reason="workspace cleaned")
        await self._persist(cleaned)
        return replace(current, record=cleaned)

    async def _persist(self, record: WorkspaceRecord, *, update_marker: bool = True) -> None:
        store = self._require_store()
        if update_marker and record.status != WorkspaceStatus.CLEANED.value:
            # Publish the ownership marker first.  If the database update is
            # interrupted, startup sees the mismatched digest and blocks the
            # root rather than guessing which side is authoritative.
            managed = self._managed_from_record(record)
            self._write_marker(record, managed.path_workspace)
        async with store.transaction() as transaction:
            await store.workspaces.update(record, transaction=transaction)

    @staticmethod
    def _set_tree_permissions(root: Path, *, writable: bool) -> None:
        if os.name == "nt":
            return
        directory_mode = 0o700 if writable else 0o500
        file_mode = 0o600 if writable else 0o400
        for directory, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
            directory_path = Path(directory)
            for name in dirnames:
                candidate = directory_path / name
                if candidate.is_symlink():
                    raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace contains a symbolic-link directory")
                candidate.chmod(directory_mode)
            for name in filenames:
                candidate = directory_path / name
                if candidate.is_symlink():
                    raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "workspace contains a symbolic-link file")
                candidate.chmod(file_mode)
            directory_path.chmod(directory_mode)
        root.chmod(directory_mode)

    async def reconcile(self) -> WorkspaceReconciliationReport:
        """Reconcile persisted and marker-only workspaces without auto-delete."""

        store = self._require_store()
        records = await store.workspaces.list(limit=100_000)
        orphaned: list[str] = []
        blocked: list[str] = []
        for record in records:
            if record.status in {WorkspaceStatus.CLEANED.value, WorkspaceStatus.BLOCKED.value}:
                continue
            if record.status == WorkspaceStatus.CLEANUP_PENDING.value and not Path(record.root_path).exists():
                try:
                    self._path_for_record(record)
                    self._assert_transition(record.status, WorkspaceStatus.CLEANED.value)
                    cleaned = record.evolve(
                        status=WorkspaceStatus.CLEANED.value,
                        cleaned_at=datetime.now(UTC),
                        status_reason="workspace root absent after interrupted cleanup",
                    )
                    await self._persist(cleaned, update_marker=False)
                    continue
                except BaseException:
                    pass
            try:
                managed = self._managed_from_record(record)
                self._verify_record(managed, allow_sealed=True)
                next_status = WorkspaceStatus.ORPHANED.value
                reason = "workspace requires operator-directed recovery after process restart"
                if record.status != next_status:
                    self._set_tree_permissions(managed.root, writable=False)
                    self._assert_transition(record.status, next_status)
                    updated = record.evolve(status=next_status, status_reason=reason)
                    await self._persist(updated)
                    orphaned.append(record.workspace_id)
            except WorkspaceLifecycleError as exc:
                updated = record.evolve(status=WorkspaceStatus.BLOCKED.value, status_reason=f"startup reconciliation blocked: {exc.code.value}")
                try:
                    # Ownership is no longer proven, so the durable status is
                    # updated without touching the uncertain marker/root.
                    await self._persist(updated, update_marker=False)
                except BaseException:
                    pass
                blocked.append(record.workspace_id)

        known = {record.workspace_id for record in records}
        recovered: list[str] = []
        unknown: list[str] = []
        for marker in self._durable_markers():
            try:
                payload = self._read_marker(marker.parent)
                workspace_id = payload.get("workspace_id")
                if not isinstance(workspace_id, str) or workspace_id in known:
                    continue
                recovered_record = self._record_from_marker(payload, marker.parent)
                async with store.transaction() as transaction:
                    await store.workspaces.create(recovered_record, transaction=transaction)
                known.add(workspace_id)
                if recovered_record.status != WorkspaceStatus.ORPHANED.value:
                    self._assert_transition(recovered_record.status, WorkspaceStatus.ORPHANED.value)
                    recovered_record = recovered_record.evolve(
                        status=WorkspaceStatus.ORPHANED.value,
                        status_reason="workspace recovered after an interrupted owner process",
                    )
                    managed = self._managed_from_record(recovered_record)
                    self._set_tree_permissions(managed.root, writable=False)
                    await self._persist(recovered_record)
                recovered.append(workspace_id)
            except BaseException:
                unknown.append(str(marker))
        return WorkspaceReconciliationReport(
            inspected=len(records),
            marked_orphaned=tuple(orphaned),
            blocked=tuple(blocked),
            recovered_markers=tuple(recovered),
            unknown_markers=tuple(unknown),
        )

    def _durable_markers(self) -> list[Path]:
        markers: list[Path] = []
        for directory, dirnames, filenames in os.walk(self.base_dir, topdown=True, followlinks=False):
            dirnames[:] = [name for name in dirnames if not (Path(directory) / name).is_symlink()]
            if _OWNER_MARKER in filenames:
                markers.append(Path(directory) / _OWNER_MARKER)
        return markers

    def _record_from_marker(self, payload: dict[str, Any], root: Path) -> WorkspaceRecord:
        try:
            metadata = root.stat()
            now = _timestamp(payload.get("created_at"), field_name="created_at")
            record = WorkspaceRecord(
                workspace_id=payload["workspace_id"],
                job_id=payload["durable_job_id"],
                phase_id=payload["durable_phase_id"],
                phase_run_id=payload["phase_run_id"],
                attempt_id=payload["durable_attempt_id"],
                root_path=str(root.resolve(strict=False)),
                quota_bytes=payload["quota_bytes"],
                quota_files=payload["quota_files"],
                permissions_mode=payload.get("permissions_mode", 0o700),
                provider=payload.get("provider", self._provider),
                manifest_digest=payload.get("manifest_digest", _EMPTY_MANIFEST_DIGEST),
                status=payload.get("lifecycle_status", WorkspaceStatus.ORPHANED.value),
                usage_bytes=payload.get("usage_bytes", 0),
                usage_files=payload.get("usage_files", 0),
                created_at=now,
                updated_at=payload.get("updated_at", datetime.now(UTC).isoformat()),
                sealed_at=payload.get("sealed_at"),
                cleaned_at=payload.get("cleaned_at"),
                status_reason=payload.get("status_reason"),
                root_device=payload.get("root_device", metadata.st_dev),
                root_inode=payload.get("root_inode", metadata.st_ino),
                state_version=payload.get("state_version", 0),
                schema_version=payload.get("record_schema_version", WORKSPACE_SCHEMA_VERSION),
                record_digest=payload.get("record_digest", ""),
            )
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise WorkspaceLifecycleError(WorkspaceLifecycleCode.OWNERSHIP_UNCERTAIN, "durable marker cannot be converted into a workspace record") from exc
        self._path_for_record(record)
        return record


__all__ = [
    "DEFAULT_QUOTA_BYTES",
    "DEFAULT_QUOTA_FILES",
    "ManagedWorkspace",
    "WORKSPACE_MARKER_SCHEMA",
    "WORKSPACE_SCHEMA_VERSION",
    "WorkspaceLifecycleCode",
    "WorkspaceLifecycleError",
    "WorkspaceManager",
    "WorkspaceQuotaError",
    "WorkspaceRecord",
    "WorkspaceReconciliationReport",
    "WorkspaceStatus",
]
