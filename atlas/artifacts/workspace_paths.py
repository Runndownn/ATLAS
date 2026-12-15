"""Attempt-owned workspace path contracts.

Workspace paths are write-side objects and are intentionally distinct from
source-relative occurrences and source-read handles.  The manager owns the
root marker and will only clean roots it created under its configured parent.
"""

from __future__ import annotations

import json
import ntpath
import os
import posixpath
import shutil
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

MAX_WORKSPACE_COMPONENTS = 255
MAX_WORKSPACE_PATH_LENGTH = 4096
_OWNER_MARKER = ".atlas-workspace-owner.json"
_RESERVED_WINDOWS_NAMES = frozenset(
    {
        "aux",
        "con",
        "nul",
        "prn",
        "clock$",
        *(f"com{index}" for index in range(1, 10)),
        *(f"lpt{index}" for index in range(1, 10)),
    }
)


class WorkspaceStatusCode(str, Enum):
    """Stable workspace allocation and cleanup outcomes."""

    INVALID_OWNER = "workspace.invalid_owner"
    INVALID_PATH = "workspace.invalid_path"
    ABSOLUTE_PATH = "workspace.absolute_path"
    TRAVERSAL = "workspace.traversal"
    ROOT_ESCAPE = "workspace.root_escape"
    COLLISION = "workspace.collision"
    SOURCE_OVERLAP = "workspace.source_overlap"
    MARKER_INVALID = "workspace.marker_invalid"
    SEALED = "workspace.sealed"
    CLEANUP_FAILED = "workspace.cleanup_failed"


class WorkspacePathError(ValueError):
    """A bounded workspace path or ownership failure."""

    def __init__(self, code: WorkspaceStatusCode, reason: str) -> None:
        self.code = code
        self.reason = reason
        super().__init__(f"{code.value}: {reason}")


def _owner_token(value: str, *, field_name: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 256 or "\x00" in value:
        raise WorkspacePathError(WorkspaceStatusCode.INVALID_OWNER, f"{field_name} must be a bounded token")
    if any(character in value for character in "/\\") or value in {".", ".."}:
        raise WorkspacePathError(WorkspaceStatusCode.INVALID_OWNER, f"{field_name} must not contain path separators")
    return value


def _normalize_relative(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_WORKSPACE_PATH_LENGTH or "\x00" in value:
        raise WorkspacePathError(WorkspaceStatusCode.INVALID_PATH, "workspace relative path is invalid or too long")
    value = value.replace("\\", "/")
    if value.startswith("/") or ntpath.isabs(value) or ntpath.splitdrive(value)[0]:
        raise WorkspacePathError(WorkspaceStatusCode.ABSOLUTE_PATH, "workspace child path must be relative")
    normalized = posixpath.normpath(value)
    if normalized == "." or normalized == ".." or normalized.startswith("../"):
        raise WorkspacePathError(WorkspaceStatusCode.TRAVERSAL, "workspace child path must remain below the attempt root")
    parts = tuple(part for part in normalized.split("/") if part not in {"", "."})
    if len(parts) > MAX_WORKSPACE_COMPONENTS:
        raise WorkspacePathError(WorkspaceStatusCode.INVALID_PATH, "workspace child path has too many components")
    if any(":" in part or part.rstrip(" .").casefold() in _RESERVED_WINDOWS_NAMES for part in parts):
        raise WorkspacePathError(WorkspaceStatusCode.INVALID_PATH, "workspace child path contains a reserved or stream component")
    return normalized


def _resolved(path: Path) -> Path:
    if path.is_symlink():
        raise WorkspacePathError(WorkspaceStatusCode.ROOT_ESCAPE, "workspace roots may not be symbolic links")
    return path.expanduser().resolve(strict=False)


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


@dataclass(frozen=True)
class AttemptWorkspace:
    """An attempt-owned root and its immutable ownership identity."""

    job_id: str
    phase_id: str
    attempt_id: str
    root: Path
    manager_root: Path

    def __post_init__(self) -> None:
        for field_name in ("job_id", "phase_id", "attempt_id"):
            _owner_token(getattr(self, field_name), field_name=field_name)
        root = _resolved(Path(self.root))
        manager_root = _resolved(Path(self.manager_root))
        if not _inside(root, manager_root) or root == manager_root:
            raise WorkspacePathError(WorkspaceStatusCode.ROOT_ESCAPE, "attempt workspace is outside its manager root")
        object.__setattr__(self, "root", root)
        object.__setattr__(self, "manager_root", manager_root)

    @property
    def owner_key(self) -> str:
        return f"{self.job_id}:{self.phase_id}:{self.attempt_id}"

    @property
    def marker_path(self) -> Path:
        return self.root / _OWNER_MARKER

    def child(self, relative_path: str) -> "WorkspacePath":
        normalized = _normalize_relative(relative_path)
        path = self.root.joinpath(*normalized.split("/"))
        if not _inside(_resolved(path), self.root):
            raise WorkspacePathError(WorkspaceStatusCode.ROOT_ESCAPE, "workspace child escapes the attempt root")
        return WorkspacePath(self, normalized, path)

    def ensure_parent(self, child: "WorkspacePath") -> None:
        if child.workspace != self:
            raise WorkspacePathError(WorkspaceStatusCode.ROOT_ESCAPE, "workspace path belongs to another attempt")
        parent = child.path.parent
        if not _inside(_resolved(parent), self.root):
            raise WorkspacePathError(WorkspaceStatusCode.ROOT_ESCAPE, "workspace parent escapes the attempt root")
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        parent.chmod(0o700)

    def verify_owned(self, *, allow_sealed: bool = False) -> None:
        """Prove that this root is still the manager-created attempt root."""

        if self.root.is_symlink() or not self.root.is_dir():
            raise WorkspacePathError(WorkspaceStatusCode.ROOT_ESCAPE, "attempt workspace is not a real directory")
        marker = self.marker_path
        if marker.is_symlink() or not marker.is_file():
            raise WorkspacePathError(WorkspaceStatusCode.MARKER_INVALID, "workspace ownership marker is missing or unsafe")
        try:
            payload = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise WorkspacePathError(WorkspaceStatusCode.MARKER_INVALID, "workspace ownership marker is unreadable") from exc
        expected = {
            "schema_version": "atlas-workspace/v1",
            "owner_key": self.owner_key,
            "job_id": self.job_id,
            "phase_id": self.phase_id,
            "attempt_id": self.attempt_id,
        }
        if any(payload.get(key) != value for key, value in expected.items()):
            raise WorkspacePathError(WorkspaceStatusCode.MARKER_INVALID, "workspace ownership marker does not match")
        if payload.get("lifecycle_status") in {"SEALED", "ORPHANED", "BLOCKED", "CLEANUP_PENDING"} and not allow_sealed:
            raise WorkspacePathError(WorkspaceStatusCode.SEALED, "workspace is not writable")


@dataclass(frozen=True)
class WorkspacePath:
    """Typed path proven to be under one attempt-owned workspace."""

    workspace: AttemptWorkspace
    relative_path: str
    path: Path

    def __post_init__(self) -> None:
        normalized = _normalize_relative(self.relative_path)
        expected = self.workspace.root.joinpath(*normalized.split("/"))
        if _resolved(Path(self.path)) != _resolved(expected):
            raise WorkspacePathError(WorkspaceStatusCode.ROOT_ESCAPE, "workspace path does not match its owner")
        object.__setattr__(self, "relative_path", normalized)
        object.__setattr__(self, "path", expected)

    def ensure_parent(self) -> None:
        self.workspace.verify_owned()
        self.workspace.ensure_parent(self)

    def ensure_directory(self) -> None:
        """Create this child as a restrictive directory under the workspace."""

        self.workspace.verify_owned()
        self.workspace.ensure_parent(self)
        if self.path.is_symlink():
            raise WorkspacePathError(WorkspaceStatusCode.ROOT_ESCAPE, "workspace directory may not be a symbolic link")
        self.path.mkdir(exist_ok=True, mode=0o700)
        if not self.path.is_dir():
            raise WorkspacePathError(WorkspaceStatusCode.INVALID_PATH, "workspace child is not a directory")
        self.path.chmod(0o700)


class WorkspaceManager:
    """Allocate and clean attempt roots under one configured parent."""

    def __init__(self, base_dir: str | Path) -> None:
        raw = Path(base_dir).expanduser()
        if raw.exists() and raw.is_symlink():
            raise WorkspacePathError(WorkspaceStatusCode.ROOT_ESCAPE, "workspace base may not be a symbolic link")
        self._base_dir = raw.resolve(strict=False)
        self._base_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._base_dir.chmod(0o700)

    @property
    def base_dir(self) -> Path:
        return self._base_dir

    def _assert_disjoint_source(self, source_root: str | Path | None) -> None:
        if source_root is None:
            return
        source = _resolved(Path(source_root))
        if _inside(self._base_dir, source) or _inside(source, self._base_dir):
            raise WorkspacePathError(WorkspaceStatusCode.SOURCE_OVERLAP, "workspace and source roots must be disjoint")

    def create(
        self,
        job_id: str,
        phase_id: str,
        attempt_id: str,
        *,
        source_root: str | Path | None = None,
    ) -> AttemptWorkspace:
        self._assert_disjoint_source(source_root)
        owner_ids = tuple(_owner_token(value, field_name=name) for name, value in (
            ("job_id", job_id),
            ("phase_id", phase_id),
            ("attempt_id", attempt_id),
        ))
        parent = self._base_dir
        for component in owner_ids[:2]:
            parent = parent / component
            if parent.exists() and parent.is_symlink():
                raise WorkspacePathError(WorkspaceStatusCode.ROOT_ESCAPE, "workspace owner directory is a symbolic link")
            parent.mkdir(exist_ok=True, mode=0o700)
            parent.chmod(0o700)
        root = parent / owner_ids[2]
        if root.is_symlink():
            raise WorkspacePathError(WorkspaceStatusCode.ROOT_ESCAPE, "attempt workspace root is a symbolic link")
        try:
            root.mkdir(mode=0o700)
        except FileExistsError as exc:
            raise WorkspacePathError(WorkspaceStatusCode.COLLISION, "attempt workspace already exists") from exc
        root.chmod(0o700)
        workspace = AttemptWorkspace(*owner_ids, root=root, manager_root=self._base_dir)
        marker_payload = {
            "schema_version": "atlas-workspace/v1",
            "owner_key": workspace.owner_key,
            "job_id": workspace.job_id,
            "phase_id": workspace.phase_id,
            "attempt_id": workspace.attempt_id,
        }
        try:
            descriptor = os.open(
                workspace.marker_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0),
                0o600,
            )
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8", closefd=True) as handle:
                    descriptor = -1
                    json.dump(marker_payload, handle, sort_keys=True, separators=(",", ":"))
                    handle.write("\n")
                workspace.marker_path.chmod(0o600)
            finally:
                if descriptor >= 0:
                    os.close(descriptor)
        except BaseException:
            shutil.rmtree(root, ignore_errors=True)
            raise
        return workspace

    def cleanup(self, workspace: AttemptWorkspace, *, allow_nonwritable: bool = False) -> None:
        if workspace.manager_root != self._base_dir:
            raise WorkspacePathError(WorkspaceStatusCode.ROOT_ESCAPE, "workspace belongs to another manager")
        if not _inside(workspace.root, self._base_dir) or workspace.root == self._base_dir:
            raise WorkspacePathError(WorkspaceStatusCode.ROOT_ESCAPE, "workspace cleanup target is outside the manager root")
        if workspace.root.is_symlink():
            raise WorkspacePathError(WorkspaceStatusCode.ROOT_ESCAPE, "workspace cleanup target is a symbolic link")
        if not workspace.root.exists():
            return
        workspace.verify_owned(allow_sealed=allow_nonwritable)
        try:
            shutil.rmtree(workspace.root)
        except OSError as exc:
            raise WorkspacePathError(WorkspaceStatusCode.CLEANUP_FAILED, "workspace cleanup failed") from exc


__all__ = [
    "AttemptWorkspace",
    "MAX_WORKSPACE_COMPONENTS",
    "MAX_WORKSPACE_PATH_LENGTH",
    "WorkspaceManager",
    "WorkspacePath",
    "WorkspacePathError",
    "WorkspaceStatusCode",
]
