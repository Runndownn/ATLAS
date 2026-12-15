"""Attempt-owned temporary files and directories.

The temporary-file authority is deliberately separate from source access and
destination publication.  Callers receive a typed workspace object and a
managed handle; they do not choose an arbitrary filesystem directory.
"""

from __future__ import annotations

import os
import posixpath
import shutil
import stat
import tempfile
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import BinaryIO

from atlas.artifacts.workspace_paths import (
    AttemptWorkspace,
    WorkspacePath,
    WorkspacePathError,
)

MAX_TEMP_NAME_LENGTH = 128


class TempFileStatusCode(str, Enum):
    """Stable temporary-file allocation and cleanup outcomes."""

    INVALID_NAME = "tempfile.invalid_name"
    WORKSPACE_INVALID = "tempfile.workspace_invalid"
    PATH_ESCAPE = "tempfile.path_escape"
    NOT_REGULAR = "tempfile.not_regular"
    SYMLINK = "tempfile.symlink"
    ALLOCATION_FAILED = "tempfile.allocation_failed"
    CLEANUP_FAILED = "tempfile.cleanup_failed"
    CLOSED = "tempfile.closed"


class TempFileError(ValueError):
    """A bounded temporary-file contract failure."""

    def __init__(self, code: TempFileStatusCode, reason: str) -> None:
        self.code = code
        self.reason = reason
        super().__init__(f"{code.value}: {reason}")


def _safe_name(value: str, *, field_name: str, default: str) -> str:
    if value == "":
        value = default
    if not isinstance(value, str) or len(value) > MAX_TEMP_NAME_LENGTH or "\x00" in value:
        raise TempFileError(TempFileStatusCode.INVALID_NAME, f"{field_name} is not a bounded name")
    if value in {".", ".."} or any(separator in value for separator in ("/", "\\")):
        raise TempFileError(TempFileStatusCode.INVALID_NAME, f"{field_name} must not contain path separators")
    if ":" in value:
        raise TempFileError(TempFileStatusCode.INVALID_NAME, f"{field_name} must not contain a drive or stream separator")
    return value


def _workspace_is_owned(workspace: AttemptWorkspace) -> None:
    try:
        workspace.verify_owned()
    except WorkspacePathError as exc:
        raise TempFileError(TempFileStatusCode.WORKSPACE_INVALID, exc.reason) from exc


def _assert_contained(path: WorkspacePath) -> None:
    """Reject symlinked parents before any cleanup or open operation."""

    _workspace_is_owned(path.workspace)
    current = path.workspace.root
    for component in path.relative_path.split("/")[:-1]:
        current = current / component
        if current.is_symlink() or not current.is_dir():
            raise TempFileError(TempFileStatusCode.PATH_ESCAPE, "temporary-file parent is not a real workspace directory")
    try:
        resolved = path.path.resolve(strict=False)
        resolved.relative_to(path.workspace.root)
    except (OSError, ValueError) as exc:
        raise TempFileError(TempFileStatusCode.PATH_ESCAPE, "temporary-file path escapes the attempt workspace") from exc


def _remove_owned(path: WorkspacePath) -> None:
    _assert_contained(path)
    try:
        path.path.unlink(missing_ok=True)
    except OSError as exc:
        raise TempFileError(TempFileStatusCode.CLEANUP_FAILED, "temporary file could not be removed") from exc


@dataclass
class ManagedTempFile:
    """A unique, attempt-owned temporary file."""

    workspace_path: WorkspacePath
    _descriptor: int
    _stream: BinaryIO | None = None
    _closed: bool = False
    _removed: bool = False

    @property
    def path(self) -> WorkspacePath:
        """Return the mediated workspace path, never an arbitrary path."""

        return self.workspace_path

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def removed(self) -> bool:
        return self._removed

    def open(self) -> BinaryIO:
        if self._closed:
            raise TempFileError(TempFileStatusCode.CLOSED, "temporary file is closed")
        if self._stream is None:
            self._stream = os.fdopen(self._descriptor, "w+b", closefd=True)
            self._descriptor = -1
        return self._stream

    def fileno(self) -> int:
        if self._closed:
            raise TempFileError(TempFileStatusCode.CLOSED, "temporary file is closed")
        if self._stream is not None:
            return self._stream.fileno()
        return self._descriptor

    def close(self, *, remove: bool = True) -> None:
        if not self._closed:
            if self._stream is not None:
                self._stream.close()
            elif self._descriptor >= 0:
                os.close(self._descriptor)
            self._descriptor = -1
            self._closed = True
        if remove and not self._removed:
            _remove_owned(self.workspace_path)
            self._removed = True

    def release(self) -> None:
        """Close the descriptor while retaining the owned path for publication."""

        self.close(remove=False)

    def __enter__(self) -> "ManagedTempFile":
        return self

    def __exit__(self, _exc_type: object, _exc_value: object, _traceback: object) -> None:
        self.close()


@dataclass
class ManagedTempDirectory:
    """An attempt-owned temporary directory with idempotent cleanup."""

    workspace_path: WorkspacePath
    _removed: bool = False

    @property
    def path(self) -> WorkspacePath:
        return self.workspace_path

    @property
    def removed(self) -> bool:
        return self._removed

    def cleanup(self) -> None:
        if self._removed:
            return
        _assert_contained(self.workspace_path)
        directory = self.workspace_path.path
        if not directory.exists():
            self._removed = True
            return
        if directory.is_symlink() or not directory.is_dir():
            raise TempFileError(TempFileStatusCode.SYMLINK, "temporary directory is not a real directory")
        try:
            shutil.rmtree(directory)
        except OSError as exc:
            raise TempFileError(TempFileStatusCode.CLEANUP_FAILED, "temporary directory could not be removed") from exc
        self._removed = True

    close = cleanup

    def __enter__(self) -> "ManagedTempDirectory":
        return self

    def __exit__(self, _exc_type: object, _exc_value: object, _traceback: object) -> None:
        self.cleanup()


class TempFileService:
    """Allocate unique restrictive files and directories below one workspace."""

    def __init__(self, workspace: AttemptWorkspace) -> None:
        _workspace_is_owned(workspace)
        self.workspace = workspace

    def create_file(self, *, prefix: str = "tmp", suffix: str = ".tmp") -> ManagedTempFile:
        safe_prefix = _safe_name(prefix, field_name="prefix", default="tmp")
        safe_suffix = _safe_name(suffix, field_name="suffix", default=".tmp")
        _workspace_is_owned(self.workspace)
        try:
            descriptor, raw_path = tempfile.mkstemp(
                prefix=f".{safe_prefix}-",
                suffix=safe_suffix,
                dir=self.workspace.root,
                text=False,
            )
            os.chmod(raw_path, stat.S_IRUSR | stat.S_IWUSR)
            relative_path = posixpath.relpath(raw_path, self.workspace.root)
            workspace_path = self.workspace.child(relative_path)
            _assert_contained(workspace_path)
            return ManagedTempFile(workspace_path, descriptor)
        except (OSError, WorkspacePathError, TempFileError) as exc:
            if "raw_path" in locals():
                try:
                    Path(raw_path).unlink(missing_ok=True)
                except OSError:
                    pass
            if isinstance(exc, TempFileError):
                raise
            raise TempFileError(TempFileStatusCode.ALLOCATION_FAILED, "temporary file could not be allocated") from exc

    def create_directory(self, *, prefix: str = "tmpdir") -> ManagedTempDirectory:
        safe_prefix = _safe_name(prefix, field_name="prefix", default="tmpdir")
        _workspace_is_owned(self.workspace)
        try:
            raw_path = tempfile.mkdtemp(prefix=f".{safe_prefix}-", dir=self.workspace.root)
            os.chmod(raw_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
            relative_path = posixpath.relpath(raw_path, self.workspace.root)
            workspace_path = self.workspace.child(relative_path)
            _assert_contained(workspace_path)
            return ManagedTempDirectory(workspace_path)
        except (OSError, WorkspacePathError, TempFileError) as exc:
            if "raw_path" in locals():
                try:
                    shutil.rmtree(raw_path)
                except OSError:
                    pass
            if isinstance(exc, TempFileError):
                raise
            raise TempFileError(TempFileStatusCode.ALLOCATION_FAILED, "temporary directory could not be allocated") from exc


__all__ = [
    "ManagedTempDirectory",
    "ManagedTempFile",
    "TempFileError",
    "TempFileService",
    "TempFileStatusCode",
]
