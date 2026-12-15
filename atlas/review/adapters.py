"""Typed destination adapters for staged, independently verified publication."""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO, Protocol

from atlas.artifacts.workspace_paths import AttemptWorkspace, WorkspaceManager, WorkspacePath, WorkspacePathError
from atlas.models.contracts import bounded_text, document_digest, nonnegative_integer, sha256_digest
from atlas.models.publication import PublicationCommitMode, PublicationIntegrityError, PublicationRequest
from atlas.safety.destination_access import (
    DestinationAccessError,
    DestinationAccessService,
    DestinationCommitResult,
    DestinationIdentity,
)


class PublicationAdapterError(RuntimeError):
    """A destination operation failed with a bounded reconciliation signal."""

    def __init__(self, code: str, reason: str, *, unknown: bool = False) -> None:
        self.code = bounded_text(code, field_name="adapter_error_code", maximum=128)
        self.reason = bounded_text(reason, field_name="adapter_error_reason", maximum=512)
        self.unknown = unknown
        super().__init__(f"{self.code}: {self.reason}")


@dataclass(frozen=True)
class PublicationAdapterCapabilities:
    """Explicit adapter facts used before a side effect is authorized."""

    adapter_id: str
    adapter_version: str
    supports_no_replace: bool
    supports_expected_replace: bool
    queryable: bool
    independent_verification: bool
    same_filesystem_staging: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "adapter_id", bounded_text(self.adapter_id, field_name="adapter_id", maximum=128))
        object.__setattr__(self, "adapter_version", bounded_text(self.adapter_version, field_name="adapter_version", maximum=32))
        for field_name in (
            "supports_no_replace",
            "supports_expected_replace",
            "queryable",
            "independent_verification",
            "same_filesystem_staging",
        ):
            if not isinstance(getattr(self, field_name), bool):
                raise TypeError(f"{field_name} must be boolean")
        if not self.supports_no_replace and not self.supports_expected_replace:
            raise PublicationIntegrityError("publication adapter must provide a commit semantic")
        if not self.queryable or not self.independent_verification:
            raise PublicationIntegrityError("publication adapter must support query and independent verification")

    @property
    def digest(self) -> str:
        return document_digest(
            {
                "adapter_id": self.adapter_id,
                "adapter_version": self.adapter_version,
                "supports_no_replace": self.supports_no_replace,
                "supports_expected_replace": self.supports_expected_replace,
                "queryable": self.queryable,
                "independent_verification": self.independent_verification,
                "same_filesystem_staging": self.same_filesystem_staging,
            }
        )


@dataclass(frozen=True)
class StagedPublication:
    """Ephemeral adapter handle for a verified attempt-owned staging file."""

    attempt_id: str
    adapter_id: str
    destination_id: str
    target_relative_path: str
    content_id: str
    expected_size: int
    stage_ref: str
    stage_digest: str
    path: WorkspacePath | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        object.__setattr__(self, "attempt_id", bounded_text(self.attempt_id, field_name="attempt_id", maximum=256))
        object.__setattr__(self, "adapter_id", bounded_text(self.adapter_id, field_name="adapter_id", maximum=128))
        object.__setattr__(self, "destination_id", bounded_text(self.destination_id, field_name="destination_id", maximum=128))
        object.__setattr__(self, "target_relative_path", bounded_text(self.target_relative_path, field_name="target_relative_path", maximum=4096))
        object.__setattr__(self, "content_id", bounded_text(self.content_id, field_name="content_id", maximum=71))
        object.__setattr__(self, "expected_size", nonnegative_integer(self.expected_size, field_name="expected_size"))
        object.__setattr__(self, "stage_ref", bounded_text(self.stage_ref, field_name="stage_ref", maximum=4096))
        object.__setattr__(self, "stage_digest", sha256_digest(self.stage_digest, field_name="stage_digest"))
        if not isinstance(self.path, WorkspacePath):
            raise TypeError("staged publication path must be an attempt-owned WorkspacePath")
        if self.path.path.is_symlink() or not self.path.path.is_file():
            raise PublicationAdapterError("stage_invalid", "staged publication is not a regular file")
        if not isinstance(self.created_at, datetime) or self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        object.__setattr__(self, "created_at", self.created_at.astimezone(UTC))


@dataclass(frozen=True)
class AdapterCommitResult:
    """Destination commit observation before independent content verification."""

    mode: PublicationCommitMode | str
    relative_path: str
    identity: DestinationIdentity


@dataclass(frozen=True)
class VerifiedDestination:
    """Independent destination byte and identity verification evidence."""

    mode: PublicationCommitMode | str
    relative_path: str
    content_id: str
    size_bytes: int
    identity: DestinationIdentity
    identity_digest: str
    verified_at: datetime


class PublicationAdapter(Protocol):
    """Destination adapter contract; the coordinator remains lifecycle owner."""

    @property
    def adapter_id(self) -> str: ...

    @property
    def capabilities(self) -> PublicationAdapterCapabilities: ...

    def stage(self, request: PublicationRequest, source: BinaryIO, *, attempt_id: str) -> StagedPublication: ...

    def recover(self, request: PublicationRequest, *, attempt_id: str, stage_ref: str) -> StagedPublication: ...

    def commit(self, request: PublicationRequest, staged: StagedPublication) -> AdapterCommitResult: ...

    def inspect(self, request: PublicationRequest) -> VerifiedDestination | None: ...

    def verify(self, request: PublicationRequest, result: AdapterCommitResult) -> VerifiedDestination: ...


def destination_identity_digest(identity: DestinationIdentity) -> str:
    return document_digest(
        {
            "device": identity.device,
            "inode": identity.inode,
            "size": identity.size,
            "mtime_ns": identity.mtime_ns,
            "mode": identity.mode,
        }
    )


def _same_or_nested(first: Path, second: Path) -> bool:
    try:
        first.relative_to(second)
        return True
    except ValueError:
        try:
            second.relative_to(first)
            return True
        except ValueError:
            return False


class LocalFilePublicationAdapter:
    """Local no-replace adapter using attempt-owned staging and safe descriptors."""

    adapter_id = "local_filesystem_publication"
    adapter_version = "1.0.0"

    def __init__(
        self,
        destination: DestinationAccessService,
        staging_root: str | Path,
        *,
        destination_id: str = "local.filesystem",
        chunk_size: int = 1024 * 1024,
    ) -> None:
        self.destination = destination
        self.destination_id = bounded_text(destination_id, field_name="destination_id", maximum=128)
        if isinstance(chunk_size, bool) or not isinstance(chunk_size, int) or not 0 < chunk_size <= 8 * 1024 * 1024:
            raise ValueError("chunk_size must be between 1 byte and 8 MiB")
        self.chunk_size = chunk_size
        raw_staging = Path(staging_root).expanduser()
        if raw_staging.is_symlink() or not raw_staging.is_absolute():
            raise PublicationAdapterError("staging_invalid", "publication staging root must be an absolute non-symlink path")
        self.staging_root = raw_staging.resolve(strict=False)
        self.staging_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.staging_root.chmod(0o700)
        if _same_or_nested(self.staging_root, destination.root):
            raise PublicationAdapterError("staging_overlap", "publication staging and destination roots must be disjoint")
        self._workspace_manager = WorkspaceManager(self.staging_root)
        self._capabilities = PublicationAdapterCapabilities(
            adapter_id=self.adapter_id,
            adapter_version=self.adapter_version,
            supports_no_replace=self.destination.capabilities.no_replace_commit,
            supports_expected_replace=False,
            queryable=True,
            independent_verification=True,
            same_filesystem_staging=self.staging_root.stat().st_dev == self.destination.root.stat().st_dev,
        )

    @property
    def capabilities(self) -> PublicationAdapterCapabilities:
        return self._capabilities

    def _workspace(self, attempt_id: str, *, create: bool) -> AttemptWorkspace:
        if any(character in attempt_id for character in "/\\") or not attempt_id:
            raise PublicationAdapterError("attempt_invalid", "publication attempt identity is not path-safe")
        root = self.staging_root / "publication" / "staging" / attempt_id
        if create:
            try:
                return self._workspace_manager.create("publication", "staging", attempt_id)
            except WorkspacePathError as exc:
                raise PublicationAdapterError("stage_create_failed", "publication staging workspace could not be allocated") from exc
        workspace = AttemptWorkspace("publication", "staging", attempt_id, root=root, manager_root=self.staging_root)
        try:
            workspace.verify_owned(allow_sealed=True)
        except WorkspacePathError as exc:
            raise PublicationAdapterError("stage_invalid", "publication staging ownership could not be proven") from exc
        return workspace

    @staticmethod
    def _stage_ref(workspace: AttemptWorkspace) -> str:
        return f"publication/staging/{workspace.attempt_id}/payload"

    @staticmethod
    def _open_staging(path: Path) -> int:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            descriptor = os.open(path, flags, 0o600)
        except OSError as exc:
            raise PublicationAdapterError("stage_create_failed", "staged publication file could not be created") from exc
        return descriptor

    def _write_source(self, path: WorkspacePath, source: BinaryIO, request: PublicationRequest) -> str:
        path.ensure_parent()
        if path.path.is_symlink() or path.path.exists():
            raise PublicationAdapterError("stage_conflict", "staged publication path already exists")
        descriptor = self._open_staging(path.path)
        digest = hashlib.sha256()
        total = 0
        try:
            with os.fdopen(descriptor, "wb", closefd=True) as output:
                descriptor = -1
                while True:
                    chunk = source.read(self.chunk_size)
                    if not isinstance(chunk, (bytes, bytearray)):
                        raise PublicationAdapterError("source_invalid", "publication source did not return bytes")
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > request.content_size_bytes:
                        raise PublicationAdapterError("content_size_mismatch", "source exceeded the verified content size")
                    digest.update(chunk)
                    output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
            path.path.chmod(0o600)
            directory_descriptor = os.open(path.path.parent, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
            try:
                os.fsync(directory_descriptor)
            finally:
                os.close(directory_descriptor)
        except PublicationAdapterError:
            raise
        except OSError as exc:
            raise PublicationAdapterError("stage_write_failed", "publication staging write failed") from exc
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        observed = digest.hexdigest()
        if total != request.content_size_bytes or request.content_id != f"sha256:{observed}":
            raise PublicationAdapterError("content_identity_mismatch", "staged bytes do not match the verified content identity")
        return observed

    def _staged(self, request: PublicationRequest, workspace: AttemptWorkspace, stage_digest: str) -> StagedPublication:
        path = workspace.child("payload")
        return StagedPublication(
            attempt_id=self._attempt_id_from_workspace(workspace),
            adapter_id=self.adapter_id,
            destination_id=self.destination_id,
            target_relative_path=request.target_relative_path,
            content_id=request.content_id,
            expected_size=request.content_size_bytes,
            stage_ref=self._stage_ref(workspace),
            stage_digest=stage_digest,
            path=path,
        )

    @staticmethod
    def _attempt_id_from_workspace(workspace: AttemptWorkspace) -> str:
        return workspace.attempt_id

    def stage(self, request: PublicationRequest, source: BinaryIO, *, attempt_id: str) -> StagedPublication:
        if request.adapter_id != self.adapter_id or request.destination_id != self.destination_id:
            raise PublicationAdapterError("adapter_mismatch", "publication request does not target this adapter")
        if not self.capabilities.same_filesystem_staging:
            raise PublicationAdapterError("cross_filesystem", "staging and destination are on different filesystems")
        workspace = self._workspace(attempt_id, create=True)
        path = workspace.child("payload")
        try:
            stage_digest = self._write_source(path, source, request)
            return self._staged(request, workspace, stage_digest)
        except BaseException:
            try:
                self._workspace_manager.cleanup(workspace, allow_nonwritable=True)
            except (WorkspacePathError, OSError):
                pass
            raise

    def recover(self, request: PublicationRequest, *, attempt_id: str, stage_ref: str) -> StagedPublication:
        workspace = self._workspace(attempt_id, create=False)
        if stage_ref != self._stage_ref(workspace):
            raise PublicationAdapterError("stage_invalid", "persisted staging reference does not match the attempt-owned workspace")
        path = workspace.child("payload")
        digest = self._verify_staged_file(path, request)
        return self._staged(request, workspace, digest)

    def _verify_staged_file(self, path: WorkspacePath, request: PublicationRequest) -> str:
        return self._hash_file(path.path, request, error_code="stage_invalid")

    def _hash_file(self, path: Path, request: PublicationRequest, *, error_code: str) -> str:
        descriptor = -1
        digest = hashlib.sha256()
        total = 0
        try:
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode) or stat.S_IMODE(before.st_mode) & (stat.S_IRWXG | stat.S_IRWXO):
                raise PublicationAdapterError(error_code, "publication file is not a private regular file")
            with os.fdopen(descriptor, "rb", closefd=True) as source:
                descriptor = -1
                while True:
                    chunk = source.read(self.chunk_size)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > request.content_size_bytes:
                        raise PublicationAdapterError("content_size_mismatch", "destination bytes exceed the verified content size")
                    digest.update(chunk)
            after = path.stat(follow_symlinks=False)
            if before.st_dev != after.st_dev or before.st_ino != after.st_ino or before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns:
                raise PublicationAdapterError("destination_changed", "destination changed during independent verification", unknown=True)
        except PublicationAdapterError:
            raise
        except OSError as exc:
            raise PublicationAdapterError(error_code, "publication file could not be read", unknown=True) from exc
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        observed = digest.hexdigest()
        if total != request.content_size_bytes or request.content_id != f"sha256:{observed}":
            raise PublicationAdapterError("destination_conflict", "destination bytes do not match the requested content", unknown=False)
        return observed

    def _verified(self, request: PublicationRequest, target_path: Path, mode: PublicationCommitMode | str) -> VerifiedDestination:
        target = self.destination.target(request.target_relative_path)
        if target.path != target_path:
            raise PublicationAdapterError("target_mismatch", "destination target identity changed")
        identity = self.destination.snapshot(target)
        if identity is None:
            raise PublicationAdapterError("destination_missing", "destination target is absent", unknown=True)
        self._hash_file(target.path, request, error_code="destination_unreadable")
        return VerifiedDestination(
            mode=mode,
            relative_path=target.relative_path,
            content_id=request.content_id,
            size_bytes=request.content_size_bytes,
            identity=identity,
            identity_digest=destination_identity_digest(identity),
            verified_at=datetime.now(UTC),
        )

    def commit(self, request: PublicationRequest, staged: StagedPublication) -> AdapterCommitResult:
        if staged.adapter_id != self.adapter_id or staged.destination_id != self.destination_id:
            raise PublicationAdapterError("adapter_mismatch", "staged publication belongs to another adapter")
        if not self.capabilities.supports_no_replace:
            raise PublicationAdapterError("capability_unsupported", "local destination lacks no-replace publication primitives")
        try:
            target = self.destination.target(request.target_relative_path)
            result: DestinationCommitResult = self.destination.commit_no_replace(staged.path, target)
            return AdapterCommitResult(PublicationCommitMode.NO_REPLACE.value, result.relative_path, result.identity)
        except DestinationAccessError as exc:
            unknown = exc.code.value in {"destination.publication_failed", "destination.cross_filesystem"}
            raise PublicationAdapterError(exc.code.value, exc.reason, unknown=unknown) from exc

    def inspect(self, request: PublicationRequest) -> VerifiedDestination | None:
        try:
            target = self.destination.target(request.target_relative_path)
            if self.destination.snapshot(target) is None:
                return None
            return self._verified(request, target.path, PublicationCommitMode.EXISTING_VERIFIED.value)
        except DestinationAccessError as exc:
            if exc.code.value == "destination.target_exists":
                raise PublicationAdapterError("destination_conflict", exc.reason, unknown=False) from exc
            raise PublicationAdapterError(exc.code.value, exc.reason, unknown=True) from exc

    def verify(self, request: PublicationRequest, result: AdapterCommitResult) -> VerifiedDestination:
        verified = self._verified(request, self.destination.root / result.relative_path, result.mode)
        if verified.identity != result.identity:
            raise PublicationAdapterError("destination_changed", "destination identity changed between commit and verification", unknown=True)
        return verified


__all__ = [
    "AdapterCommitResult",
    "LocalFilePublicationAdapter",
    "PublicationAdapter",
    "PublicationAdapterCapabilities",
    "PublicationAdapterError",
    "StagedPublication",
    "VerifiedDestination",
    "destination_identity_digest",
]
