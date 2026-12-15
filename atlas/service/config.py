"""Typed configuration and filesystem policy for the local ATLAS service."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Mapping


class DaemonConfigError(ValueError):
    """Fail-closed configuration or local-service path diagnostic."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class ServiceMode(str, Enum):
    """The two supported local composition modes."""

    EMBEDDED = "embedded"
    DAEMON = "daemon"


def _absolute_path(value: str | os.PathLike[str], *, field_name: str) -> Path:
    if not isinstance(value, (str, os.PathLike)):
        raise DaemonConfigError("invalid_path", f"{field_name} must be a path")
    raw = os.fspath(value)
    if not raw or "\x00" in raw:
        raise DaemonConfigError("invalid_path", f"{field_name} must be a non-empty path")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    # ``absolute`` normalizes ``.`` without resolving symlinks.  Symlink
    # checks below therefore inspect the actual service path components.
    return path.absolute()


def _existing_components(path: Path) -> tuple[Path, ...]:
    """Return existing path components from the root toward ``path``."""

    current = Path(path.anchor)
    result: list[Path] = []
    for component in path.parts[1:]:
        current /= component
        try:
            os.lstat(current)
        except FileNotFoundError:
            continue
        result.append(current)
    return tuple(result)


def _reject_symlink_components(path: Path, *, field_name: str) -> None:
    for component in _existing_components(path):
        if stat.S_ISLNK(os.lstat(component).st_mode):
            raise DaemonConfigError(
                "symlinked_service_state",
                f"{field_name} contains a symlinked service-state component",
            )


def _check_secure_directory(
    path: Path,
    *,
    field_name: str,
    allow_missing: bool,
    owner_only: bool = False,
) -> None:
    _reject_symlink_components(path, field_name=field_name)
    try:
        info = os.stat(path)
    except FileNotFoundError:
        if allow_missing:
            parent = path.parent
            if parent == path:
                raise DaemonConfigError("missing_service_parent", f"{field_name} parent does not exist")
            _check_secure_directory(parent, field_name=f"{field_name}.parent", allow_missing=False)
            return
        raise DaemonConfigError("missing_service_state", f"{field_name} does not exist")
    if not stat.S_ISDIR(info.st_mode):
        raise DaemonConfigError("not_directory", f"{field_name} must be a directory")
    # Database parents may be group-readable or group-writable in a governed
    # workspace, but never world-writable.  The service-state directory itself
    # is stricter and is created owner-only.
    insecure_bits = 0o022 if owner_only else stat.S_IWOTH
    if stat.S_IMODE(info.st_mode) & insecure_bits:
        scope = "group/world" if owner_only else "world"
        raise DaemonConfigError("insecure_directory", f"{field_name} is {scope} writable")


def _check_service_file(path: Path, *, field_name: str, allow_missing: bool = True) -> None:
    _reject_symlink_components(path, field_name=field_name)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        if allow_missing:
            _check_secure_directory(path.parent, field_name=f"{field_name}.parent", allow_missing=False)
            return
        raise DaemonConfigError("missing_service_state", f"{field_name} does not exist")
    if stat.S_ISLNK(info.st_mode):
        raise DaemonConfigError("symlinked_service_state", f"{field_name} may not be a symlink")
    if not stat.S_ISREG(info.st_mode):
        raise DaemonConfigError("invalid_service_file", f"{field_name} must be a regular file")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise DaemonConfigError("insecure_file", f"{field_name} is accessible by other users")


def _bounded_number(value: Any, *, field_name: str, minimum: float, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DaemonConfigError("invalid_number", f"{field_name} must be numeric")
    parsed = float(value)
    if parsed < minimum or parsed > maximum:
        raise DaemonConfigError(
            "invalid_number",
            f"{field_name} must be between {minimum:g} and {maximum:g}",
        )
    return parsed


@dataclass(frozen=True)
class DaemonConfig:
    """Local daemon contract.

    ``ipc_path`` is intentionally opt-in.  The first production daemon uses
    database-mediated commands and does not open a network or Unix-socket
    listener by default.  The path is nevertheless validated now so a later
    command adapter cannot silently accept an unsafe endpoint.
    """

    db_path: str | Path = "atlas_jobs.db"
    state_dir: str | Path | None = None
    lock_path: str | Path | None = None
    ipc_path: str | Path | None = None
    poll_interval_seconds: float = 0.25
    lease_duration_seconds: float = 30.0
    shutdown_timeout_seconds: float = 30.0
    drain_poll_interval_seconds: float = 0.05
    service_name: str = "atlas-daemon"

    def __post_init__(self) -> None:
        raw_db = self.db_path
        if isinstance(raw_db, str) and raw_db == ":memory:":
            normalized_db: str | Path = ":memory:"
            base_dir = Path.cwd().absolute()
            default_lock_name = ".atlas-memory.daemon.lock"
        else:
            normalized_db = _absolute_path(raw_db, field_name="db_path")
            base_dir = normalized_db.parent
            default_lock_name = f".{normalized_db.name}.daemon.lock"

        if self.state_dir is None:
            normalized_state = base_dir / (".atlas-memory-service" if raw_db == ":memory:" else ".atlas-service")
        else:
            normalized_state = _absolute_path(self.state_dir, field_name="state_dir")
        normalized_lock = (
            _absolute_path(self.lock_path, field_name="lock_path")
            if self.lock_path is not None
            else normalized_state / default_lock_name
        )
        normalized_ipc = (
            _absolute_path(self.ipc_path, field_name="ipc_path")
            if self.ipc_path is not None
            else None
        )

        if isinstance(self.service_name, bool) or not isinstance(self.service_name, str) or not self.service_name.strip():
            raise DaemonConfigError("invalid_service_name", "service_name must be non-empty text")
        if len(self.service_name.strip()) > 128 or any(char in self.service_name for char in "\x00\r\n"):
            raise DaemonConfigError("invalid_service_name", "service_name is too long or contains a control character")

        object.__setattr__(self, "db_path", normalized_db)
        object.__setattr__(self, "state_dir", normalized_state)
        object.__setattr__(self, "lock_path", normalized_lock)
        object.__setattr__(self, "ipc_path", normalized_ipc)
        object.__setattr__(self, "poll_interval_seconds", _bounded_number(self.poll_interval_seconds, field_name="poll_interval_seconds", minimum=0.01, maximum=3600.0))
        object.__setattr__(self, "lease_duration_seconds", _bounded_number(self.lease_duration_seconds, field_name="lease_duration_seconds", minimum=1.0, maximum=7 * 24 * 3600.0))
        object.__setattr__(self, "shutdown_timeout_seconds", _bounded_number(self.shutdown_timeout_seconds, field_name="shutdown_timeout_seconds", minimum=0.1, maximum=24 * 3600.0))
        object.__setattr__(self, "drain_poll_interval_seconds", _bounded_number(self.drain_poll_interval_seconds, field_name="drain_poll_interval_seconds", minimum=0.01, maximum=60.0))

    @property
    def database_is_memory(self) -> bool:
        return self.db_path == ":memory:"

    def validate_paths(self) -> None:
        """Validate local ownership and service-state boundaries."""

        assert isinstance(self.state_dir, Path)
        assert isinstance(self.lock_path, Path)
        state_missing = not self.state_dir.exists()
        _check_secure_directory(self.state_dir, field_name="state_dir", allow_missing=True, owner_only=True)
        if self.database_is_memory:
            # In-memory stores still need an explicit local ownership anchor
            # for daemon-vs-daemon startup tests and service supervision.
            pass
        else:
            assert isinstance(self.db_path, Path)
            _reject_symlink_components(self.db_path, field_name="db_path")
            _check_secure_directory(self.db_path.parent, field_name="db_path.parent", allow_missing=False)
            if self.db_path.exists() and not self.db_path.is_file():
                raise DaemonConfigError("invalid_database_path", "db_path must be a regular file when it exists")
        if not state_missing or self.lock_path.parent != self.state_dir:
            _check_service_file(self.lock_path, field_name="lock_path")
        if self.ipc_path is not None:
            if len(str(self.ipc_path).encode("utf-8")) > 104:
                raise DaemonConfigError("ipc_path_too_long", "ipc_path exceeds the local Unix socket path bound")
            _check_service_file(self.ipc_path, field_name="ipc_path")

    def prepare_state(self) -> None:
        """Create one missing owner-only state directory, then validate it."""

        assert isinstance(self.state_dir, Path)
        if not self.state_dir.exists():
            _check_secure_directory(self.state_dir.parent, field_name="state_dir.parent", allow_missing=False)
            try:
                self.state_dir.mkdir(mode=0o700)
            except FileExistsError:
                pass
            try:
                os.chmod(self.state_dir, 0o700)
            except OSError as exc:
                raise DaemonConfigError("insecure_directory", "state_dir permissions could not be restricted") from exc
        self.validate_paths()

    def to_dict(self) -> dict[str, Any]:
        return {
            "db_path": self.db_path if isinstance(self.db_path, str) else str(self.db_path),
            "state_dir": str(self.state_dir),
            "lock_path": str(self.lock_path),
            "ipc_path": None if self.ipc_path is None else str(self.ipc_path),
            "poll_interval_seconds": self.poll_interval_seconds,
            "lease_duration_seconds": self.lease_duration_seconds,
            "shutdown_timeout_seconds": self.shutdown_timeout_seconds,
            "drain_poll_interval_seconds": self.drain_poll_interval_seconds,
            "service_name": self.service_name,
            "network_listener": False,
        }

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> "DaemonConfig":
        if not isinstance(payload, Mapping):
            raise DaemonConfigError("invalid_config", "daemon configuration must be an object")
        allowed = {
            "db_path",
            "state_dir",
            "lock_path",
            "ipc_path",
            "poll_interval_seconds",
            "lease_duration_seconds",
            "shutdown_timeout_seconds",
            "drain_poll_interval_seconds",
            "service_name",
        }
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise DaemonConfigError("unknown_config", "daemon configuration contains unsupported fields")
        return cls(**dict(payload))


__all__ = ["DaemonConfig", "DaemonConfigError", "ServiceMode"]
