"""Process-level local ownership guard for ATLAS service modes."""

from __future__ import annotations

import errno
import json
import os
import stat
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from uuid import uuid4

if os.name == "nt":  # pragma: no cover - exercised by the Windows CI lane
    import ctypes
    import msvcrt
    from ctypes import wintypes
else:
    import fcntl

from atlas.service.config import DaemonConfig, DaemonConfigError


if os.name == "nt":  # pragma: no cover - exercised by the Windows CI lane
    class _WindowsOverlapped(ctypes.Structure):
        _fields_ = [
            ("internal", ctypes.c_void_p),
            ("internal_high", ctypes.c_void_p),
            ("offset", wintypes.DWORD),
            ("offset_high", wintypes.DWORD),
            ("event", wintypes.HANDLE),
        ]


    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _KERNEL32.LockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_WindowsOverlapped),
    ]
    _KERNEL32.LockFileEx.restype = wintypes.BOOL
    _KERNEL32.UnlockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_WindowsOverlapped),
    ]
    _KERNEL32.UnlockFileEx.restype = wintypes.BOOL

    _LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
    _LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
    _ERROR_LOCK_VIOLATION = 33
    _ERROR_SHARING_VIOLATION = 32


def _acquire_platform_lock(fd: int, mode: "OwnershipMode") -> object | None:
    """Acquire one non-blocking kernel lock byte for the ownership anchor."""

    if os.name == "nt":  # pragma: no cover - exercised by the Windows CI lane
        overlapped = _WindowsOverlapped()
        flags = _LOCKFILE_FAIL_IMMEDIATELY
        if mode is OwnershipMode.EXCLUSIVE:
            flags |= _LOCKFILE_EXCLUSIVE_LOCK
        locked = _KERNEL32.LockFileEx(
            msvcrt.get_osfhandle(fd),
            flags,
            0,
            1,
            0,
            ctypes.byref(overlapped),
        )
        if not locked:
            error = ctypes.get_last_error()
            if error in {_ERROR_LOCK_VIOLATION, _ERROR_SHARING_VIOLATION}:
                raise OwnershipError("already_owned", "another local ATLAS owner is active")
            raise OwnershipError(
                "ownership_lock_failed",
                f"service ownership lock could not be acquired (Windows error {error})",
            )
        return overlapped

    operation = fcntl.LOCK_SH if mode is OwnershipMode.SHARED else fcntl.LOCK_EX
    try:
        fcntl.flock(fd, operation | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in {errno.EACCES, errno.EAGAIN}:
            raise OwnershipError("already_owned", "another local ATLAS owner is active") from exc
        raise OwnershipError("ownership_lock_failed", "service ownership lock could not be acquired") from exc
    return None


def _release_platform_lock(fd: int, lock_token: object | None) -> None:
    """Release the platform lock while the descriptor is still valid."""

    if os.name == "nt":  # pragma: no cover - exercised by the Windows CI lane
        if lock_token is None:
            return
        unlocked = _KERNEL32.UnlockFileEx(
            msvcrt.get_osfhandle(fd),
            0,
            1,
            0,
            ctypes.byref(lock_token),
        )
        if not unlocked:
            error = ctypes.get_last_error()
            raise OSError(error, f"Windows ownership lock release failed ({error})")
        return

    fcntl.flock(fd, fcntl.LOCK_UN)


class OwnershipMode(str, Enum):
    """Advisory lock mode used by a runtime composition."""

    SHARED = "shared"
    EXCLUSIVE = "exclusive"


class OwnershipError(RuntimeError):
    """A local service ownership boundary rejected an operation."""

    def __init__(self, code: str, message: str = "local service ownership rejected") -> None:
        self.code = code
        super().__init__(message)


class LocalOwnershipGuard:
    """Small cross-platform advisory lock with fail-closed state checks.

    The descriptor remains open for the lifetime of the composition.  The
    lock file is retained after release as a bounded diagnostic anchor; lock
    validity comes from the kernel descriptor, never from its contents.  POSIX
    hosts use ``flock``; Windows hosts use the native ``LockFileEx`` API so
    the portable import and ownership boundary do not depend on ``fcntl``.
    """

    def __init__(self, lock_path: str | Path, *, actor: str, protocol_version: str = "1.0") -> None:
        self._lock_path = Path(lock_path)
        self._actor = actor
        if not isinstance(protocol_version, str) or not protocol_version.strip() or len(protocol_version) > 32:
            raise ValueError("protocol_version must be bounded text")
        self._protocol_version = protocol_version.strip()
        self._owner_id = f"{os.getpid()}-{uuid4().hex}"
        self._fd: int | None = None
        self._mode: OwnershipMode | None = None
        self._lock_token: object | None = None

    @property
    def lock_path(self) -> Path:
        return self._lock_path

    @property
    def owner_id(self) -> str:
        return self._owner_id

    @property
    def held(self) -> bool:
        return self._fd is not None

    @property
    def mode(self) -> OwnershipMode | None:
        return self._mode

    def read_owner_record(self) -> dict[str, str | int] | None:
        """Read only the bounded diagnostic record from the previous owner.

        The kernel lock remains authoritative.  This record is used solely to
        bind stale-claim fencing and version-change diagnostics after a new
        owner has acquired the lock; malformed or inaccessible diagnostics are
        treated as unavailable rather than as proof of ownership.
        """

        try:
            info = os.lstat(self._lock_path)
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
                return None
            with self._lock_path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        owner_id = payload.get("owner_id")
        actor = payload.get("actor")
        protocol_version = payload.get("protocol_version", "unknown")
        pid = payload.get("pid")
        acquired_at = payload.get("acquired_at")
        if (
            not isinstance(owner_id, str)
            or not owner_id
            or len(owner_id) > 256
            or not isinstance(actor, str)
            or not actor
            or len(actor) > 128
            or not isinstance(protocol_version, str)
            or not protocol_version
            or len(protocol_version) > 32
            or isinstance(pid, bool)
            or not isinstance(pid, int)
            or pid <= 0
            or not isinstance(acquired_at, str)
            or not acquired_at
            or len(acquired_at) > 64
        ):
            return None
        return {
            "owner_id": owner_id,
            "actor": actor,
            "protocol_version": protocol_version,
            "pid": pid,
            "acquired_at": acquired_at,
        }

    def acquire(self, mode: OwnershipMode) -> None:
        if self.held:
            if self._mode is mode:
                return
            raise OwnershipError("ownership_mode_conflict")
        try:
            config = DaemonConfig(lock_path=self._lock_path, state_dir=self._lock_path.parent)
            config.prepare_state()
            config.validate_paths()
        except DaemonConfigError as exc:
            raise OwnershipError(exc.code, str(exc)) from exc

        flags = os.O_RDWR | os.O_CREAT
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(self._lock_path, flags, 0o600)
        except OSError as exc:
            raise OwnershipError("ownership_lock_open", "service ownership lock could not be opened") from exc
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise OwnershipError("invalid_ownership_lock", "service ownership lock is not a regular file")
            if stat.S_IMODE(info.st_mode) & 0o007:
                raise OwnershipError("insecure_ownership_lock", "service ownership lock is accessible by other users")
            if os.name != "nt":
                os.fchmod(fd, 0o600)
            lock_token = _acquire_platform_lock(fd, mode)
            self._fd = fd
            self._mode = mode
            self._lock_token = lock_token
            if mode is OwnershipMode.EXCLUSIVE:
                self._write_owner_record(fd)
        except BaseException:
            os.close(fd)
            raise

    def _write_owner_record(self, fd: int) -> None:
        payload = {
            "actor": self._actor,
            "owner_id": self._owner_id,
            "pid": os.getpid(),
            "mode": OwnershipMode.EXCLUSIVE.value,
            "protocol_version": self._protocol_version,
            "acquired_at": datetime.now(UTC).isoformat(),
        }
        encoded = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        os.ftruncate(fd, 0)
        os.write(fd, encoded)
        os.fsync(fd)

    def release(self) -> None:
        fd, self._fd = self._fd, None
        lock_token, self._lock_token = self._lock_token, None
        self._mode = None
        if fd is None:
            return
        try:
            _release_platform_lock(fd, lock_token)
        finally:
            os.close(fd)

    def __enter__(self) -> "LocalOwnershipGuard":
        self.acquire(OwnershipMode.EXCLUSIVE)
        return self

    def __exit__(self, *_: object) -> None:
        self.release()


__all__ = ["LocalOwnershipGuard", "OwnershipError", "OwnershipMode"]
