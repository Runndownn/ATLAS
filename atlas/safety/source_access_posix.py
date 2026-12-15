"""POSIX strong source-access backend.

The backend never reconstructs an absolute candidate after admission. It keeps
an open root and parent directory descriptor, walks with ``dir_fd`` and
``O_NOFOLLOW``, and returns a handle that owns every descriptor it created.
"""

from __future__ import annotations

import errno
import os
import stat
from typing import Any

from atlas.safety.source_access import (
    SourceAccessDecision,
    SourceAccessError,
    SourceAccessHandle,
    SourceAccessPolicy,
    SourceAccessStatusCode,
    _occurrence_matches_stat,
)


def _flags(*, directory: bool) -> int:
    flags = os.O_RDONLY
    flags |= getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    if directory:
        flags |= getattr(os, "O_DIRECTORY", 0)
    return flags


def _error_for_os_error(error: OSError, *, operation: str) -> SourceAccessError:
    if error.errno in {errno.ELOOP}:
        return SourceAccessError(
            SourceAccessStatusCode.SYMLINK_NOT_ALLOWED,
            f"{operation} encountered a symlink or reparse-like link",
        )
    if error.errno in {errno.ENOENT, errno.ENOTDIR}:
        code = SourceAccessStatusCode.SOURCE_NOT_FOUND if error.errno == errno.ENOENT else SourceAccessStatusCode.NOT_A_DIRECTORY
        return SourceAccessError(code, f"{operation} source component is unavailable")
    if error.errno in {errno.EACCES, errno.EPERM}:
        return SourceAccessError(SourceAccessStatusCode.PERMISSION_DENIED, f"{operation} permission denied")
    if error.errno in {errno.EMFILE, errno.ENFILE}:
        return SourceAccessError(SourceAccessStatusCode.DESCRIPTOR_EXHAUSTED, f"{operation} descriptor budget exhausted")
    return SourceAccessError(SourceAccessStatusCode.IO_ERROR, f"{operation} failed: {type(error).__name__}")


class PosixSourceAccessBackend:
    """Descriptor-relative POSIX source reader."""

    def open_occurrence(
        self,
        root_locator: str,
        relative_path: str,
        occurrence: Any,
        policy: SourceAccessPolicy,
        decision: SourceAccessDecision,
    ) -> SourceAccessHandle:
        if getattr(os, "O_NOFOLLOW", None) is None:
            raise SourceAccessError(
                SourceAccessStatusCode.CAPABILITY_UNSUPPORTED,
                "platform_lacks_no_follow_open",
            )
        if getattr(os, "O_DIRECTORY", None) is None:
            raise SourceAccessError(
                SourceAccessStatusCode.CAPABILITY_UNSUPPORTED,
                "platform_lacks_directory_open",
            )
        if getattr(os, "open", None) not in getattr(os, "supports_dir_fd", set()):
            raise SourceAccessError(
                SourceAccessStatusCode.CAPABILITY_UNSUPPORTED,
                "platform_lacks_handle_relative_open",
            )
        if policy.follow_symlinks:
            raise SourceAccessError(
                SourceAccessStatusCode.CAPABILITY_UNSUPPORTED,
                "follow_symlinks_requires_an_explicit_verified_adapter",
            )

        root_fd = -1
        parent_fd = -1
        current_fd = -1
        file_fd = -1
        try:
            try:
                root_fd = os.open(root_locator, _flags(directory=True))
            except OSError as exc:
                raise _error_for_os_error(exc, operation="open_root") from exc
            root_stat = os.fstat(root_fd)
            if not stat.S_ISDIR(root_stat.st_mode):
                raise SourceAccessError(SourceAccessStatusCode.NOT_A_DIRECTORY, "registered source root is not a directory")

            components = tuple(component for component in relative_path.split("/") if component not in {"", "."})
            if not components:
                raise SourceAccessError(SourceAccessStatusCode.NOT_A_REGULAR_FILE, "source occurrence names the root directory")

            parent_fd = os.dup(root_fd)
            current_fd = parent_fd
            for component in components[:-1]:
                try:
                    next_fd = os.open(component, _flags(directory=True), dir_fd=current_fd)
                except OSError as exc:
                    raise _error_for_os_error(exc, operation="walk_source") from exc
                try:
                    component_stat = os.fstat(next_fd)
                    if not stat.S_ISDIR(component_stat.st_mode):
                        raise SourceAccessError(SourceAccessStatusCode.NOT_A_DIRECTORY, "source component is not a directory")
                    if not policy.cross_mounts and component_stat.st_dev != root_stat.st_dev:
                        raise SourceAccessError(SourceAccessStatusCode.OCCURRENCE_IDENTITY_MISMATCH, "source component crosses the registered mount")
                except BaseException:
                    os.close(next_fd)
                    raise
                os.close(current_fd)
                current_fd = next_fd
            parent_fd = current_fd
            current_fd = -1
            leaf_name = components[-1]
            try:
                file_fd = os.open(leaf_name, _flags(directory=False), dir_fd=parent_fd)
            except OSError as exc:
                raise _error_for_os_error(exc, operation="open_source") from exc
            opened_stat = os.fstat(file_fd)
            if not stat.S_ISREG(opened_stat.st_mode) or not _occurrence_matches_stat(opened_stat, occurrence):
                raise SourceAccessError(
                    SourceAccessStatusCode.OCCURRENCE_IDENTITY_MISMATCH,
                    "opened object does not match the accepted occurrence",
                )
            if not policy.cross_mounts and opened_stat.st_dev != root_stat.st_dev:
                raise SourceAccessError(SourceAccessStatusCode.OCCURRENCE_IDENTITY_MISMATCH, "source file crosses the registered mount")
            try:
                stream = os.fdopen(file_fd, "rb", closefd=True)
            except (OSError, ValueError) as exc:
                raise SourceAccessError(SourceAccessStatusCode.IO_ERROR, "source descriptor could not become a binary stream") from exc
            file_fd = -1

            parent_descriptor = parent_fd

            def revalidate_path() -> os.stat_result:
                return os.stat(leaf_name, dir_fd=parent_descriptor, follow_symlinks=False)

            handle = SourceAccessHandle(
                stream,
                relative_path=relative_path,
                occurrence=occurrence,
                opened_stat=opened_stat,
                decision=decision,
                root_fd=root_fd,
                parent_fd=parent_fd,
                revalidate_path=revalidate_path,
            )
            root_fd = -1
            parent_fd = -1
            return handle
        except SourceAccessError:
            raise
        except OSError as exc:
            raise _error_for_os_error(exc, operation="source_access") from exc
        finally:
            for descriptor in (file_fd, current_fd, parent_fd, root_fd):
                if descriptor >= 0:
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass


__all__ = ["PosixSourceAccessBackend"]
