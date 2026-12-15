"""Typed, no-overwrite destination publication contracts.

Destination authority is intentionally independent from source-read policy and
attempt temporary-file allocation.  A destination target can only be created
from this service, and publication accepts an attempt-owned ``WorkspacePath``
instead of a source path or source handle.
"""

from __future__ import annotations

import ntpath
import os
import platform
import posixpath
import stat
import unicodedata
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Iterable, Protocol

from atlas.artifacts.workspace_paths import WorkspacePath, WorkspacePathError

MAX_DESTINATION_PATH_LENGTH = 4096
MAX_DESTINATION_COMPONENTS = 255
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


class DestinationAccessStatusCode(str, Enum):
    """Stable destination validation and publication outcomes."""

    INVALID_POLICY = "destination.invalid_policy"
    INVALID_PATH = "destination.invalid_path"
    ABSOLUTE_PATH = "destination.absolute_path"
    TRAVERSAL = "destination.traversal"
    RESERVED_COMPONENT = "destination.reserved_component"
    ROOT_INVALID = "destination.root_invalid"
    SOURCE_OVERLAP = "destination.source_overlap"
    PARENT_MISSING = "destination.parent_missing"
    PARENT_NOT_DIRECTORY = "destination.parent_not_directory"
    SYMLINK = "destination.symlink"
    TARGET_EXISTS = "destination.target_exists"
    TARGET_NOT_REGULAR = "destination.target_not_regular"
    CAPABILITY_UNSUPPORTED = "destination.capability_unsupported"
    CROSS_FILESYSTEM = "destination.cross_filesystem"
    STAGED_INVALID = "destination.staged_invalid"
    TYPE_MISMATCH = "destination.type_mismatch"
    EXPECTED_REPLACE_UNSUPPORTED = "destination.expected_replace_unsupported"
    PUBLICATION_FAILED = "destination.publication_failed"


class DestinationAccessError(ValueError):
    """A deterministic destination policy or publication failure."""

    def __init__(self, code: DestinationAccessStatusCode, reason: str) -> None:
        self.code = code
        self.reason = reason
        super().__init__(f"{code.value}: {reason}")


class DestinationCommitMode(str, Enum):
    """Publication semantics exposed by the destination service."""

    NO_REPLACE = "no_replace"
    EXPECTED_REPLACE = "expected_replace"


@dataclass(frozen=True)
class DestinationAccessCapabilities:
    """Native primitives needed for collision-safe no-replace publication."""

    platform: str
    directory_descriptors: bool
    no_follow_open: bool
    no_replace_commit: bool
    stable_file_ids: bool
    probe_version: str = "1.0"

    @classmethod
    def probe(cls) -> "DestinationAccessCapabilities":
        supports_dir_fd = getattr(os, "supports_dir_fd", set())
        directory_open = getattr(os, "open", None) in supports_dir_fd
        link_open = getattr(os, "link", None) in supports_dir_fd
        unlink_open = getattr(os, "unlink", None) in supports_dir_fd
        return cls(
            platform=platform.system().lower() or os.name,
            directory_descriptors=directory_open and hasattr(os, "O_DIRECTORY"),
            no_follow_open=directory_open and hasattr(os, "O_NOFOLLOW"),
            no_replace_commit=link_open and unlink_open,
            stable_file_ids=hasattr(os.stat_result, "st_dev") and hasattr(os.stat_result, "st_ino"),
        )


@dataclass(frozen=True)
class DestinationAccessPolicy:
    """Configured publication root and explicit replacement policy."""

    root: str | Path
    require_existing_parent: bool = True
    allow_expected_replace: bool = False
    max_path_length: int = MAX_DESTINATION_PATH_LENGTH

    def __post_init__(self) -> None:
        raw = Path(self.root).expanduser()
        if not raw.is_absolute() or raw.is_symlink():
            raise DestinationAccessError(DestinationAccessStatusCode.INVALID_POLICY, "destination root must be an absolute non-symlink path")
        if isinstance(self.max_path_length, bool) or not isinstance(self.max_path_length, int) or self.max_path_length <= 0:
            raise DestinationAccessError(DestinationAccessStatusCode.INVALID_POLICY, "max_path_length must be positive")
        object.__setattr__(self, "root", raw.resolve(strict=False))


@dataclass(frozen=True)
class DestinationTarget:
    """A destination-relative target validated by one service instance."""

    policy: DestinationAccessPolicy
    relative_path: str
    path: Path
    _service_token: object = field(repr=False, compare=False)


@dataclass(frozen=True)
class DestinationIdentity:
    """Identity captured from an existing destination without following links."""

    device: int
    inode: int
    size: int
    mtime_ns: int
    mode: int


@dataclass(frozen=True)
class DestinationCommitResult:
    """Evidence returned after a successful publication."""

    mode: DestinationCommitMode
    relative_path: str
    identity: DestinationIdentity


class ExpectedReplaceAdapter(Protocol):
    """Optional platform adapter providing atomic compare-and-replace."""

    def commit_expected_replace(
        self,
        staged: WorkspacePath,
        target: DestinationTarget,
        expected: DestinationIdentity,
    ) -> DestinationCommitResult: ...


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _root_path(value: str | Path, *, field_name: str) -> Path:
    raw = Path(value).expanduser()
    if raw.is_symlink():
        raise DestinationAccessError(DestinationAccessStatusCode.SYMLINK, f"{field_name} may not be a symbolic link")
    return raw.resolve(strict=False)


def _normalize_relative(value: str, *, maximum: int) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum or "\x00" in value:
        raise DestinationAccessError(DestinationAccessStatusCode.INVALID_PATH, "destination-relative name is invalid or too long")
    value = unicodedata.normalize("NFC", value.replace("\\", "/"))
    if value.startswith("/") or ntpath.isabs(value) or ntpath.splitdrive(value)[0]:
        raise DestinationAccessError(DestinationAccessStatusCode.ABSOLUTE_PATH, "destination target must be relative")
    normalized = posixpath.normpath(value)
    if normalized in {".", ".."} or normalized.startswith("../"):
        raise DestinationAccessError(DestinationAccessStatusCode.TRAVERSAL, "destination target must remain under its configured root")
    parts = tuple(part for part in normalized.split("/") if part not in {"", "."})
    if not parts or len(parts) > MAX_DESTINATION_COMPONENTS:
        raise DestinationAccessError(DestinationAccessStatusCode.INVALID_PATH, "destination target has an invalid component count")
    for part in parts:
        if ":" in part or part.rstrip(" .").casefold() in _RESERVED_WINDOWS_NAMES:
            raise DestinationAccessError(DestinationAccessStatusCode.RESERVED_COMPONENT, f"unsafe destination component: {part!r}")
    return "/".join(parts)


def _identity(path: Path) -> DestinationIdentity:
    try:
        metadata = path.stat(follow_symlinks=False)
    except OSError as exc:
        raise DestinationAccessError(DestinationAccessStatusCode.PUBLICATION_FAILED, "destination identity could not be read") from exc
    if stat.S_ISLNK(metadata.st_mode):
        raise DestinationAccessError(DestinationAccessStatusCode.SYMLINK, "destination target may not be a symbolic link")
    if not stat.S_ISREG(metadata.st_mode):
        raise DestinationAccessError(DestinationAccessStatusCode.TARGET_NOT_REGULAR, "destination target is not a regular file")
    return DestinationIdentity(metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns, stat.S_IMODE(metadata.st_mode))


def _identity_from_stat(metadata: os.stat_result) -> DestinationIdentity:
    if stat.S_ISLNK(metadata.st_mode):
        raise DestinationAccessError(DestinationAccessStatusCode.SYMLINK, "destination target may not be a symbolic link")
    if not stat.S_ISREG(metadata.st_mode):
        raise DestinationAccessError(DestinationAccessStatusCode.TARGET_NOT_REGULAR, "destination target is not a regular file")
    return DestinationIdentity(metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns, stat.S_IMODE(metadata.st_mode))


class DestinationAccessService:
    """Validate destination roots and publish attempt-owned staged files."""

    def __init__(
        self,
        policy: DestinationAccessPolicy,
        *,
        source_roots: Iterable[str | Path] = (),
        capabilities: DestinationAccessCapabilities | None = None,
        expected_replace_adapter: ExpectedReplaceAdapter | None = None,
    ) -> None:
        self.policy = policy
        self._service_token = object()
        self.capabilities = capabilities or DestinationAccessCapabilities.probe()
        self._expected_replace_adapter = expected_replace_adapter
        root = _root_path(policy.root, field_name="destination root")
        if not root.is_dir():
            raise DestinationAccessError(DestinationAccessStatusCode.ROOT_INVALID, "destination root must be an existing directory")
        if root.is_symlink():
            raise DestinationAccessError(DestinationAccessStatusCode.SYMLINK, "destination root may not be a symbolic link")
        self._root = root
        self._source_roots = tuple(_root_path(item, field_name="source root") for item in source_roots)
        if any(_inside(root, source) or _inside(source, root) for source in self._source_roots):
            raise DestinationAccessError(DestinationAccessStatusCode.SOURCE_OVERLAP, "destination and source roots must be disjoint")

    @property
    def root(self) -> Path:
        return self._root

    def target(self, relative_path: str) -> DestinationTarget:
        normalized = _normalize_relative(relative_path, maximum=self.policy.max_path_length)
        candidate = self._root.joinpath(*normalized.split("/"))
        parent = candidate.parent
        self._validate_parent(parent)
        if not _inside(candidate.resolve(strict=False), self._root):
            raise DestinationAccessError(DestinationAccessStatusCode.TRAVERSAL, "destination target escapes its configured root")
        if candidate.is_symlink():
            raise DestinationAccessError(DestinationAccessStatusCode.SYMLINK, "destination target may not be a symbolic link")
        return DestinationTarget(self.policy, normalized, candidate, self._service_token)

    def snapshot(self, target: DestinationTarget) -> DestinationIdentity | None:
        self._validate_target(target)
        if not target.path.exists() and not target.path.is_symlink():
            return None
        return _identity(target.path)

    def commit_no_replace(self, staged: WorkspacePath, target: DestinationTarget) -> DestinationCommitResult:
        self._validate_staged(staged)
        self._validate_target(target)
        if not self.capabilities.no_replace_commit or not self.capabilities.directory_descriptors or not self.capabilities.no_follow_open:
            raise DestinationAccessError(
                DestinationAccessStatusCode.CAPABILITY_UNSUPPORTED,
                "native directory-relative no-replace publication is unavailable",
            )
        try:
            staged_metadata = staged.path.stat(follow_symlinks=False)
            parent_metadata = target.path.parent.stat(follow_symlinks=False)
        except OSError as exc:
            raise DestinationAccessError(DestinationAccessStatusCode.STAGED_INVALID, "publication identity could not be read") from exc
        if staged_metadata.st_dev != parent_metadata.st_dev:
            raise DestinationAccessError(DestinationAccessStatusCode.CROSS_FILESYSTEM, "staging and destination are on different filesystems")
        parent_descriptor = self._open_parent_descriptor(target)
        published_identity: DestinationIdentity | None = None
        try:
            try:
                os.link(
                    staged.path,
                    target.path.name,
                    dst_dir_fd=parent_descriptor,
                    follow_symlinks=False,
                )
            except FileExistsError as exc:
                raise DestinationAccessError(DestinationAccessStatusCode.TARGET_EXISTS, "destination appeared during no-replace publication") from exc
            except OSError as exc:
                if getattr(exc, "errno", None) == getattr(os, "EXDEV", 18):
                    raise DestinationAccessError(DestinationAccessStatusCode.CROSS_FILESYSTEM, "staging and destination are on different filesystems") from exc
                raise DestinationAccessError(DestinationAccessStatusCode.PUBLICATION_FAILED, "destination could not be published without replacement") from exc
            try:
                published_metadata = os.stat(target.path.name, dir_fd=parent_descriptor, follow_symlinks=False)
            except OSError as exc:
                raise DestinationAccessError(DestinationAccessStatusCode.PUBLICATION_FAILED, "published destination identity could not be verified") from exc
            published_identity = _identity_from_stat(published_metadata)
        finally:
            os.close(parent_descriptor)
        try:
            staged.path.unlink()
        except OSError as exc:
            raise DestinationAccessError(DestinationAccessStatusCode.PUBLICATION_FAILED, "published staging artifact could not be cleaned up") from exc
        assert published_identity is not None
        return DestinationCommitResult(DestinationCommitMode.NO_REPLACE, target.relative_path, published_identity)

    def commit_expected_replace(
        self,
        staged: WorkspacePath,
        target: DestinationTarget,
        expected: DestinationIdentity,
    ) -> DestinationCommitResult:
        self._validate_staged(staged)
        self._validate_target(target)
        if not isinstance(expected, DestinationIdentity):
            raise DestinationAccessError(DestinationAccessStatusCode.TYPE_MISMATCH, "expected identity must be a destination identity")
        if not self.policy.allow_expected_replace:
            raise DestinationAccessError(DestinationAccessStatusCode.EXPECTED_REPLACE_UNSUPPORTED, "expected replacement is disabled by policy")
        if self._expected_replace_adapter is None:
            raise DestinationAccessError(
                DestinationAccessStatusCode.EXPECTED_REPLACE_UNSUPPORTED,
                "no platform adapter provides atomic compare-and-replace semantics",
            )
        return self._expected_replace_adapter.commit_expected_replace(staged, target, expected)

    def _validate_parent(self, parent: Path) -> None:
        try:
            relative = parent.relative_to(self._root)
        except ValueError as exc:
            raise DestinationAccessError(DestinationAccessStatusCode.TRAVERSAL, "destination parent escapes its configured root") from exc
        current = self._root
        for component in relative.parts:
            current = current / component
            if current.is_symlink():
                raise DestinationAccessError(DestinationAccessStatusCode.SYMLINK, "destination parent may not contain a symbolic link")
            if current.exists() and not current.is_dir():
                raise DestinationAccessError(DestinationAccessStatusCode.PARENT_NOT_DIRECTORY, "destination parent is not a directory")
        if not _inside(parent.resolve(strict=False), self._root):
            raise DestinationAccessError(DestinationAccessStatusCode.TRAVERSAL, "destination parent escapes its configured root")
        if self.policy.require_existing_parent and not parent.is_dir():
            raise DestinationAccessError(DestinationAccessStatusCode.PARENT_MISSING, "destination parent directory does not exist")

    def _validate_target(self, target: DestinationTarget) -> None:
        if not isinstance(target, DestinationTarget) or target._service_token is not self._service_token:
            raise DestinationAccessError(DestinationAccessStatusCode.TYPE_MISMATCH, "destination target belongs to another service")
        normalized = _normalize_relative(target.relative_path, maximum=self.policy.max_path_length)
        expected_path = self._root.joinpath(*normalized.split("/"))
        if target.policy != self.policy or target.relative_path != normalized or target.path != expected_path:
            raise DestinationAccessError(DestinationAccessStatusCode.TYPE_MISMATCH, "destination target identity is invalid")
        self._validate_parent(target.path.parent)
        if target.path.is_symlink():
            raise DestinationAccessError(DestinationAccessStatusCode.SYMLINK, "destination target may not be a symbolic link")

    @staticmethod
    def _validate_staged(staged: WorkspacePath) -> None:
        if not isinstance(staged, WorkspacePath):
            raise DestinationAccessError(DestinationAccessStatusCode.TYPE_MISMATCH, "publication requires an attempt-owned workspace path")
        try:
            staged.workspace.verify_owned()
        except WorkspacePathError as exc:
            raise DestinationAccessError(DestinationAccessStatusCode.STAGED_INVALID, "staged artifact workspace is not attempt-owned") from exc
        if staged.path.is_symlink() or not staged.path.is_file():
            raise DestinationAccessError(DestinationAccessStatusCode.STAGED_INVALID, "staged artifact must be a regular non-symlink file")
        if stat.S_IMODE(staged.path.stat(follow_symlinks=False).st_mode) & (stat.S_IRWXG | stat.S_IRWXO):
            raise DestinationAccessError(DestinationAccessStatusCode.STAGED_INVALID, "staged artifact permissions are too broad")

    def _open_parent_descriptor(self, target: DestinationTarget) -> int:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        descriptor = -1
        try:
            descriptor = os.open(self._root, flags)
            for component in target.path.parent.relative_to(self._root).parts:
                next_descriptor = os.open(component, flags, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = next_descriptor
            return descriptor
        except OSError as exc:
            if descriptor >= 0:
                os.close(descriptor)
            raise DestinationAccessError(DestinationAccessStatusCode.SYMLINK, "destination parent could not be opened without following links") from exc


__all__ = [
    "DestinationAccessCapabilities",
    "DestinationAccessError",
    "DestinationAccessPolicy",
    "DestinationAccessService",
    "DestinationAccessStatusCode",
    "DestinationCommitMode",
    "DestinationCommitResult",
    "DestinationIdentity",
    "DestinationTarget",
    "ExpectedReplaceAdapter",
]
