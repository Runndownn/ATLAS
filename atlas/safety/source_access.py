"""Canonical source-read policy and platform capability contracts.

This module owns source authority only.  It deliberately contains no
destination, workspace, extraction, or publication operations.  Those
authorities must be supplied by their owning services after source policy has
accepted the input.
"""

from __future__ import annotations

import hashlib
import json
import ntpath
import os
import platform
import posixpath
import stat
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from typing import Any, BinaryIO, Callable, Iterator, Protocol

MAX_PATH_LENGTH = 4096
MAX_PATH_COMPONENTS = 255
MAX_LOCATOR_LENGTH = 4096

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


class SourceAccessStatusCode(str, Enum):
    """Stable policy and normalization outcomes."""

    OK = "source_access.ok"
    INVALID_VALUE = "source_access.invalid_value"
    NUL_BYTE = "source_access.nul_byte"
    ABSOLUTE_PATH_REQUIRED = "source_access.absolute_path_required"
    ABSOLUTE_PATH_FORBIDDEN = "source_access.absolute_path_forbidden"
    UNC_PATH_FORBIDDEN = "source_access.unc_path_forbidden"
    DRIVE_PATH_FORBIDDEN = "source_access.drive_path_forbidden"
    PARENT_TRAVERSAL = "source_access.parent_traversal"
    RESERVED_PATH_COMPONENT = "source_access.reserved_path_component"
    PATH_TOO_LONG = "source_access.path_too_long"
    PATH_COMPONENTS_EXCEEDED = "source_access.path_components_exceeded"
    INVALID_POLICY = "source_access.invalid_policy"
    CAPABILITY_UNSUPPORTED = "source_access.capability_unsupported"
    SOURCE_NOT_FOUND = "source_access.source_not_found"
    PERMISSION_DENIED = "source_access.permission_denied"
    SYMLINK_NOT_ALLOWED = "source_access.symlink_not_allowed"
    NOT_A_DIRECTORY = "source_access.not_a_directory"
    NOT_A_REGULAR_FILE = "source_access.not_a_regular_file"
    OCCURRENCE_IDENTITY_MISMATCH = "source_access.occurrence_identity_mismatch"
    SOURCE_CHANGED = "source_access.source_changed"
    DESCRIPTOR_EXHAUSTED = "source_access.descriptor_exhausted"
    IO_ERROR = "source_access.io_error"


class SourceAccessError(ValueError):
    """A bounded, machine-readable source policy or normalization failure."""

    def __init__(self, code: SourceAccessStatusCode, message: str) -> None:
        self.code = code
        self.reason = message
        super().__init__(f"{code.value}: {message}")

    def to_dict(self) -> dict[str, str]:
        return {"status_code": self.code.value, "message": str(self)}


class SourceAccessMode(str, Enum):
    """Assurance levels for source reads.

    ``strong`` is the default and is the only mode used by the intake
    boundary.  ``reduced`` is explicit and records that native containment
    primitives are not all available; it is not silently selected.
    """

    STRONG = "strong"
    REDUCED = "reduced"


def _bounded_text(value: str, *, field_name: str, maximum: int) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise SourceAccessError(
            SourceAccessStatusCode.INVALID_VALUE,
            f"{field_name} must be a bounded non-empty string",
        )
    if "\x00" in value:
        raise SourceAccessError(
            SourceAccessStatusCode.NUL_BYTE,
            f"{field_name} must not contain a NUL byte",
        )
    return value


def _positive(value: int, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise SourceAccessError(
            SourceAccessStatusCode.INVALID_POLICY,
            f"{field_name} must be a positive integer",
        )
    return value


def _reject_cross_platform_absolute(value: str, *, field_name: str) -> None:
    """Reject drive and UNC syntax even when running on POSIX.

    Treating a Windows path as a POSIX relative path is an authority bug: a
    later provider or worker could interpret the same bytes differently.
    """

    if value.startswith(("\\\\", "//")):
        raise SourceAccessError(
            SourceAccessStatusCode.UNC_PATH_FORBIDDEN,
            f"{field_name} must not be a UNC path",
        )
    drive, _ = ntpath.splitdrive(value)
    if drive:
        raise SourceAccessError(
            SourceAccessStatusCode.DRIVE_PATH_FORBIDDEN,
            f"{field_name} must not contain a drive-qualified path",
        )


def normalize_local_locator(locator: str) -> str:
    """Return an absolute lexical local locator without resolving links."""

    value = _bounded_text(locator, field_name="normalized_locator", maximum=MAX_LOCATOR_LENGTH)
    _reject_cross_platform_absolute(value, field_name="normalized_locator")
    expanded = os.path.expanduser(value)
    normalized = os.path.normpath(expanded)
    if not os.path.isabs(normalized):
        raise SourceAccessError(
            SourceAccessStatusCode.ABSOLUTE_PATH_REQUIRED,
            "local filesystem locator must be absolute",
        )
    if len(normalized) > MAX_PATH_LENGTH:
        raise SourceAccessError(
            SourceAccessStatusCode.PATH_TOO_LONG,
            "local filesystem locator exceeds the path-length bound",
        )
    return normalized


def _reserved_component(component: str) -> bool:
    """Return whether a component is unsafe under Windows path semantics."""

    if ":" in component:
        return True
    normalized = component.rstrip(" .").casefold()
    return normalized in _RESERVED_WINDOWS_NAMES


def normalize_relative_path(relative_path: str, *, case_sensitive: bool = True) -> tuple[str, str]:
    """Normalize a source-relative path and return its policy-specific key.

    NFC and POSIX separators are canonicalized before the root-escape check.
    The check is lexical and does not grant filesystem traversal authority.
    """

    value = _bounded_text(relative_path, field_name="relative_path", maximum=MAX_PATH_LENGTH)
    value = value.replace("\\", "/")
    _reject_cross_platform_absolute(value, field_name="relative_path")
    if value.startswith("/") or posixpath.isabs(value):
        raise SourceAccessError(
            SourceAccessStatusCode.ABSOLUTE_PATH_FORBIDDEN,
            "relative_path must not be absolute",
        )
    value = unicodedata.normalize("NFC", value)
    normalized = posixpath.normpath(value)
    if normalized == ".." or normalized.startswith("../"):
        raise SourceAccessError(
            SourceAccessStatusCode.PARENT_TRAVERSAL,
            "relative_path must remain under the registered source root",
        )
    if len(normalized) > MAX_PATH_LENGTH:
        raise SourceAccessError(
            SourceAccessStatusCode.PATH_TOO_LONG,
            "relative_path exceeds the path-length bound",
        )
    components = tuple(component for component in normalized.split("/") if component not in {"", "."})
    if len(components) > MAX_PATH_COMPONENTS:
        raise SourceAccessError(
            SourceAccessStatusCode.PATH_COMPONENTS_EXCEEDED,
            "relative_path exceeds the component-count bound",
        )
    for component in components:
        if _reserved_component(component):
            raise SourceAccessError(
                SourceAccessStatusCode.RESERVED_PATH_COMPONENT,
                f"relative_path contains a reserved component: {component!r}",
            )
    if normalized == ".":
        normalized = "."
    key = normalized if case_sensitive else normalized.casefold()
    return normalized, key


@dataclass(frozen=True)
class SourceAccessCapabilities:
    """Observed native primitives relevant to safe local source reads."""

    platform: str
    handle_relative_open: bool
    no_follow_open: bool
    directory_descriptors: bool
    stable_file_ids: bool
    mount_ids: bool
    no_replace_commit: bool
    symlink_lstat: bool
    special_file_classification: bool
    case_sensitive: bool | None
    unicode_normalization: str = "NFC"
    probe_version: str = "1.0"

    @classmethod
    def probe(cls) -> "SourceAccessCapabilities":
        """Probe only interpreter/OS capabilities; do not touch user paths."""

        supports_dir_fd = getattr(os, "supports_dir_fd", set())
        supports_fd = getattr(os, "supports_fd", set())
        open_support = getattr(os, "open", None) in supports_dir_fd
        link_support = getattr(os, "link", None) in supports_dir_fd
        unlink_support = getattr(os, "unlink", None) in supports_dir_fd
        stable_file_ids = hasattr(os.stat_result, "st_ino") and hasattr(os.stat_result, "st_dev")
        directory_descriptors = open_support and hasattr(os, "O_DIRECTORY")
        no_follow_open = open_support and hasattr(os, "O_NOFOLLOW")
        no_replace_commit = link_support and unlink_support
        return cls(
            platform=platform.system().lower() or os.name,
            handle_relative_open=open_support and bool(supports_fd or supports_dir_fd),
            no_follow_open=no_follow_open,
            directory_descriptors=directory_descriptors,
            stable_file_ids=stable_file_ids,
            mount_ids=stable_file_ids and hasattr(os.stat_result, "st_dev"),
            no_replace_commit=no_replace_commit,
            symlink_lstat=hasattr(os, "lstat"),
            special_file_classification=hasattr(stat, "S_IFMT"),
            case_sensitive=(False if os.name == "nt" else None if platform.system().lower() == "darwin" else True),
        )

    @property
    def strong_source_read(self) -> bool:
        return all(
            (
                self.handle_relative_open,
                self.no_follow_open,
                self.directory_descriptors,
                self.stable_file_ids,
                self.mount_ids,
                self.symlink_lstat,
            )
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "handle_relative_open": self.handle_relative_open,
            "no_follow_open": self.no_follow_open,
            "directory_descriptors": self.directory_descriptors,
            "stable_file_ids": self.stable_file_ids,
            "mount_ids": self.mount_ids,
            "no_replace_commit": self.no_replace_commit,
            "symlink_lstat": self.symlink_lstat,
            "special_file_classification": self.special_file_classification,
            "case_sensitive": self.case_sensitive,
            "unicode_normalization": self.unicode_normalization,
            "probe_version": self.probe_version,
            "strong_source_read": self.strong_source_read,
        }

    @property
    def digest(self) -> str:
        encoded = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class SourceAccessDecision:
    """Stable result of evaluating one policy against one capability report."""

    allowed: bool
    status_code: SourceAccessStatusCode
    authority: str
    mode: SourceAccessMode
    policy_digest: str
    capabilities_digest: str
    missing_capabilities: tuple[str, ...] = ()
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "status_code": self.status_code.value,
            "authority": self.authority,
            "mode": self.mode.value,
            "policy_digest": self.policy_digest,
            "capabilities_digest": self.capabilities_digest,
            "missing_capabilities": list(self.missing_capabilities),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class SourceAccessPolicy:
    """Bounded local-filesystem policy captured by a source registration.

    The serialized fields intentionally retain the existing ATLAS policy
    shape and digest.  Capability requirements are derived here so old
    source-root records remain readable while the safety owner becomes
    canonical.
    """

    follow_symlinks: bool = False
    cross_mounts: bool = False
    allow_special_files: bool = False
    case_sensitive: bool = True
    max_depth: int = 32
    max_entries: int = 100_000
    max_bytes: int = 1 << 40
    max_path_length: int = MAX_PATH_LENGTH

    def __post_init__(self) -> None:
        for field_name in ("follow_symlinks", "cross_mounts", "allow_special_files", "case_sensitive"):
            if not isinstance(getattr(self, field_name), bool):
                raise SourceAccessError(
                    SourceAccessStatusCode.INVALID_POLICY,
                    f"{field_name} must be a boolean",
                )
        for field_name in ("max_depth", "max_entries", "max_bytes", "max_path_length"):
            _positive(getattr(self, field_name), field_name=field_name)
        if self.max_path_length > MAX_PATH_LENGTH:
            raise SourceAccessError(
                SourceAccessStatusCode.INVALID_POLICY,
                "max_path_length exceeds the schema bound",
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "follow_symlinks": self.follow_symlinks,
            "cross_mounts": self.cross_mounts,
            "allow_special_files": self.allow_special_files,
            "case_sensitive": self.case_sensitive,
            "max_depth": self.max_depth,
            "max_entries": self.max_entries,
            "max_bytes": self.max_bytes,
            "max_path_length": self.max_path_length,
        }

    @property
    def digest(self) -> str:
        canonical = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @property
    def required_capabilities(self) -> tuple[str, ...]:
        """Native capabilities required for the default strong mode."""

        return (
            "handle_relative_open",
            "no_follow_open",
            "directory_descriptors",
            "stable_file_ids",
            "mount_ids",
            "symlink_lstat",
        )

    def contract(self) -> dict[str, Any]:
        """Return the non-authoritative policy contract for diagnostics/docs."""

        return {
            "authority": "source_read",
            "symlink_policy": "follow" if self.follow_symlinks else "do_not_follow",
            "mount_policy": "allow_cross_mounts" if self.cross_mounts else "same_mount_only",
            "special_file_policy": "allow" if self.allow_special_files else "reject",
            "case_strategy": "preserve" if self.case_sensitive else "casefold_key",
            "unicode_strategy": "NFC",
            "relative_path_separator": "/",
            "required_capabilities": list(self.required_capabilities),
            "bounds": {
                "max_depth": self.max_depth,
                "max_entries": self.max_entries,
                "max_bytes": self.max_bytes,
                "max_path_length": self.max_path_length,
                "max_path_components": MAX_PATH_COMPONENTS,
            },
        }

    def assess_capabilities(
        self,
        capabilities: SourceAccessCapabilities,
        *,
        mode: SourceAccessMode | str = SourceAccessMode.STRONG,
    ) -> SourceAccessDecision:
        """Evaluate capabilities without performing intake or filesystem I/O."""

        try:
            selected_mode = SourceAccessMode(mode)
        except ValueError as exc:
            raise SourceAccessError(
                SourceAccessStatusCode.INVALID_POLICY,
                f"unsupported source-access mode: {mode!r}",
            ) from exc
        if not isinstance(capabilities, SourceAccessCapabilities):
            raise SourceAccessError(
                SourceAccessStatusCode.INVALID_POLICY,
                "capabilities must be a SourceAccessCapabilities record",
            )
        required = self.required_capabilities
        if selected_mode is SourceAccessMode.REDUCED:
            required = ("stable_file_ids", "symlink_lstat")
        missing = tuple(name for name in required if not getattr(capabilities, name))
        if missing:
            return SourceAccessDecision(
                allowed=False,
                status_code=SourceAccessStatusCode.CAPABILITY_UNSUPPORTED,
                authority="source_read",
                mode=selected_mode,
                policy_digest=self.digest,
                capabilities_digest=capabilities.digest,
                missing_capabilities=missing,
                reason="required source-access capabilities are unavailable",
            )
        return SourceAccessDecision(
            allowed=True,
            status_code=SourceAccessStatusCode.OK,
            authority="source_read",
            mode=selected_mode,
            policy_digest=self.digest,
            capabilities_digest=capabilities.digest,
            reason="source-access policy is supported by the observed platform capabilities",
        )


def _same_object_state(first: os.stat_result, second: os.stat_result) -> bool:
    return (
        first.st_dev == second.st_dev
        and first.st_ino == second.st_ino
        and first.st_mode == second.st_mode
        and first.st_size == second.st_size
        and first.st_mtime_ns == second.st_mtime_ns
    )


def _occurrence_matches_stat(stat_result: os.stat_result, occurrence: Any) -> bool:
    if not stat.S_ISREG(stat_result.st_mode):
        return False
    for field_name, actual in (
        ("device_id", stat_result.st_dev),
        ("inode", stat_result.st_ino),
        ("size_bytes", stat_result.st_size),
        ("modified_time_ns", stat_result.st_mtime_ns),
    ):
        expected = getattr(occurrence, field_name, None)
        if expected is not None and actual != expected:
            return False
    expected_mode = getattr(occurrence, "mode_bits", None)
    return expected_mode is None or (stat_result.st_mode & 0o177777) == expected_mode


RevalidateCallback = Callable[[], os.stat_result]


class SourceAccessHandle:
    """Mediated binary source handle with deterministic descriptor ownership."""

    def __init__(
        self,
        stream: BinaryIO,
        *,
        relative_path: str,
        occurrence: Any,
        opened_stat: os.stat_result,
        decision: SourceAccessDecision,
        root_fd: int,
        parent_fd: int,
        revalidate_path: RevalidateCallback,
    ) -> None:
        self._stream = stream
        self._relative_path = relative_path
        self._occurrence = occurrence
        self._opened_stat = opened_stat
        self._decision = decision
        self._root_fd = root_fd
        self._parent_fd = parent_fd
        self._revalidate_path = revalidate_path
        self._closed = False

    @property
    def relative_path(self) -> str:
        return self._relative_path

    @property
    def decision(self) -> SourceAccessDecision:
        return self._decision

    @property
    def opened_stat(self) -> os.stat_result:
        return self._opened_stat

    @property
    def closed(self) -> bool:
        return self._closed or bool(getattr(self._stream, "closed", False))

    def fileno(self) -> int:
        return self._stream.fileno()

    def read(self, size: int = -1) -> bytes:
        return self._stream.read(size)

    def seek(self, offset: int, whence: int = 0) -> int:
        """Provide the minimum seek surface required by archive readers."""

        if self.closed:
            raise ValueError("source access handle is closed")
        return self._stream.seek(offset, whence)

    def tell(self) -> int:
        if self.closed:
            raise ValueError("source access handle is closed")
        return self._stream.tell()

    def readable(self) -> bool:
        return not self.closed and self._stream.readable()

    def seekable(self) -> bool:
        return not self.closed and self._stream.seekable()

    def writable(self) -> bool:
        return False

    def stat(self) -> os.stat_result:
        if self.closed:
            raise ValueError("source access handle is closed")
        return os.fstat(self._stream.fileno())

    def verify_after_read(self) -> os.stat_result:
        """Verify the opened object and source-relative name after reading."""

        if self.closed:
            raise ValueError("source access handle is closed")
        after_handle = self.stat()
        try:
            after_path = self._revalidate_path()
        except FileNotFoundError as exc:
            raise SourceAccessError(
                SourceAccessStatusCode.SOURCE_NOT_FOUND,
                "source_disappeared_after_read",
            ) from exc
        except OSError as exc:
            raise SourceAccessError(
                SourceAccessStatusCode.SOURCE_CHANGED,
                "source-relative occurrence disappeared or became unreadable after read",
            ) from exc
        if not _same_object_state(self._opened_stat, after_handle):
            raise SourceAccessError(
                SourceAccessStatusCode.SOURCE_CHANGED,
                "source_mutated_during_read",
            )
        if not _same_object_state(after_handle, after_path) or not _occurrence_matches_stat(after_path, self._occurrence):
            raise SourceAccessError(
                SourceAccessStatusCode.SOURCE_CHANGED,
                "source_path_changed_during_read",
            )
        return after_handle

    def close(self) -> None:
        if self._closed:
            return
        error: BaseException | None = None
        try:
            close = getattr(self._stream, "close", None)
            if close is not None:
                close()
            else:
                exit_method = getattr(self._stream, "__exit__", None)
                if exit_method is not None:
                    exit_method(None, None, None)
        except BaseException as exc:  # pragma: no cover - defensive close path
            error = exc
        finally:
            for descriptor_name in ("_parent_fd", "_root_fd"):
                descriptor = getattr(self, descriptor_name)
                setattr(self, descriptor_name, -1)
                if descriptor >= 0:
                    try:
                        os.close(descriptor)
                    except OSError as exc:  # pragma: no cover - defensive close path
                        error = error or exc
            self._closed = True
        if error is not None:
            raise error

    def __enter__(self) -> "SourceAccessHandle":
        if self.closed:
            raise ValueError("source access handle is closed")
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.close()


class SourceAccessBackend(Protocol):
    """Backend contract implemented by the platform-specific modules."""

    def open_occurrence(
        self,
        root_locator: str,
        relative_path: str,
        occurrence: Any,
        policy: SourceAccessPolicy,
        decision: SourceAccessDecision,
    ) -> SourceAccessHandle: ...


class SourceAccessService:
    """Canonical source-relative open/stat/read authority."""

    def __init__(
        self,
        *,
        capabilities: SourceAccessCapabilities | None = None,
        mode: SourceAccessMode | str = SourceAccessMode.STRONG,
        backend: SourceAccessBackend | None = None,
    ) -> None:
        try:
            self._mode = SourceAccessMode(mode)
        except ValueError as exc:
            raise SourceAccessError(
                SourceAccessStatusCode.INVALID_POLICY,
                f"unsupported source-access mode: {mode!r}",
            ) from exc
        self._capabilities = capabilities or probe_platform_capabilities()
        self._backend = backend

    @property
    def capabilities(self) -> SourceAccessCapabilities:
        return self._capabilities

    @property
    def mode(self) -> SourceAccessMode:
        return self._mode

    def assess_source_root(self, source_root: Any) -> SourceAccessDecision:
        """Return the source admission decision without opening a path."""

        return self._decision(source_root)

    def _platform_backend(self) -> SourceAccessBackend:
        if self._backend is not None:
            return self._backend
        if os.name == "nt":
            from atlas.safety.source_access_windows import WindowsSourceAccessBackend

            return WindowsSourceAccessBackend()
        from atlas.safety.source_access_posix import PosixSourceAccessBackend

        return PosixSourceAccessBackend()

    def _decision(self, source_root: Any) -> SourceAccessDecision:
        policy = getattr(source_root, "allowed_root_policy", None)
        if not isinstance(policy, SourceAccessPolicy):
            raise SourceAccessError(
                SourceAccessStatusCode.INVALID_POLICY,
                "source root does not carry a SourceAccessPolicy",
            )
        return policy.assess_capabilities(self._capabilities, mode=self._mode)

    def open_occurrence(self, source_root: Any, occurrence: Any) -> SourceAccessHandle:
        """Open one accepted regular-file occurrence without raw-path rebinding."""

        decision = self._decision(source_root)
        if not decision.allowed:
            missing = ",".join(decision.missing_capabilities)
            raise SourceAccessError(
                decision.status_code,
                f"{decision.reason}: {missing}",
            )
        relative_path, path_key = normalize_relative_path(
            getattr(occurrence, "relative_path", ""),
            case_sensitive=getattr(source_root.allowed_root_policy, "case_sensitive", True),
        )
        if relative_path != getattr(occurrence, "relative_path", None) or path_key != getattr(occurrence, "path_key", None):
            raise SourceAccessError(
                SourceAccessStatusCode.OCCURRENCE_IDENTITY_MISMATCH,
                "occurrence path is not canonically normalized under the source policy",
            )
        if getattr(occurrence, "entry_type", None) != "file":
            raise SourceAccessError(
                SourceAccessStatusCode.NOT_A_REGULAR_FILE,
                "source access currently admits regular-file occurrences only",
            )
        return self._platform_backend().open_occurrence(
            getattr(source_root, "normalized_locator", ""),
            relative_path,
            occurrence,
            source_root.allowed_root_policy,
            decision,
        )

    def stat_occurrence(self, source_root: Any, occurrence: Any) -> os.stat_result:
        """Return the trusted opened-object stat and close its handle."""

        with self.open_occurrence(source_root, occurrence) as handle:
            return handle.opened_stat

    @contextmanager
    def read_stream(self, source_root: Any, occurrence: Any) -> Iterator[SourceAccessHandle]:
        """Yield one mediated stream and close all owned descriptors on exit."""

        handle = self.open_occurrence(source_root, occurrence)
        try:
            yield handle
        finally:
            handle.close()


_STARTUP_CAPABILITIES = SourceAccessCapabilities.probe()


def probe_platform_capabilities() -> SourceAccessCapabilities:
    """Return the immutable capability report captured at module startup.

    Native capability availability is a process-start fact.  Keeping this
    report immutable prevents a later library monkeypatch or mutable global
    from changing the admission contract mid-process.  Tests and controlled
    qualification lanes can still inject an explicit report into the intake
    boundary.
    """

    return _STARTUP_CAPABILITIES


__all__ = [
    "MAX_LOCATOR_LENGTH",
    "MAX_PATH_COMPONENTS",
    "MAX_PATH_LENGTH",
    "SourceAccessCapabilities",
    "SourceAccessDecision",
    "SourceAccessError",
    "SourceAccessMode",
    "SourceAccessPolicy",
    "SourceAccessHandle",
    "SourceAccessService",
    "SourceAccessBackend",
    "SourceAccessStatusCode",
    "normalize_local_locator",
    "normalize_relative_path",
    "probe_platform_capabilities",
]
