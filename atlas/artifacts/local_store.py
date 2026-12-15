"""Private, immutable local content-addressed storage.

The local provider has one publication path: stream into an exclusive stage,
verify the stage against the requested identity, then publish with an atomic
no-replace hard link.  A digest path is never opened for replacement.  A
provider record is published separately and atomically; a crash between those
steps is reported as an orphan/unknown object rather than a committed blob.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from atlas.artifacts.models import (
    BlobIntegrity,
    BlobIntegrityError,
    BlobRecord,
    BlobStatus,
    canonical_content_id,
)
from atlas.artifacts.store import (
    BlobCommitError,
    BlobLease,
    BlobObservation,
    BlobObservationKind,
    BlobPutRequest,
    BlobStage,
    BlobUnavailableError,
    BlobWriteReceipt,
    CONTENT_STORE_SCHEMA_VERSION,
    ContentStoreCapabilities,
    ContentStoreError,
)
from atlas.artifacts.store_paths import ContentStorePaths, StorePathError


_DEFAULT_CHUNK_SIZE = 1024 * 1024
_PRIVATE_FILE_MODE = stat.S_IRUSR | stat.S_IWUSR
_PRIVATE_DIRECTORY_MODE = stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR


class LocalStoreIntegrityIncident(BlobCommitError, BlobIntegrityError):
    """A digest-keyed object exists but its bytes or record do not agree."""


class LocalStoreDurabilityError(ContentStoreError):
    """A required local durability or no-replace primitive is unavailable."""


class _LocalStoreMetadataMissing(ContentStoreError):
    """A valid payload has no published provider record yet."""


@dataclass(frozen=True)
class LocalStoreDurability:
    """Native capability facts used by policy and evidence tests."""

    no_replace_commit: bool
    file_fsync: bool
    directory_fsync: bool
    no_follow_open: bool


def _now() -> datetime:
    return datetime.now(UTC)


def _private_mode(path: Path, *, directory: bool) -> None:
    mode = _PRIVATE_DIRECTORY_MODE if directory else _PRIVATE_FILE_MODE
    if os.chmod in getattr(os, "supports_follow_symlinks", set()):
        os.chmod(path, mode, follow_symlinks=False)
    else:
        path.chmod(mode)


def _is_regular(path: Path) -> bool:
    try:
        metadata = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return False
    return stat.S_ISREG(metadata.st_mode)


def _is_private_regular(path: Path) -> bool:
    try:
        metadata = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return False
    return stat.S_ISREG(metadata.st_mode) and not (metadata.st_mode & (stat.S_IRWXG | stat.S_IRWXO))


def _write_all(descriptor: int, payload: bytes) -> None:
    offset = 0
    while offset < len(payload):
        written = os.write(descriptor, payload[offset:])
        if written <= 0:
            raise OSError("short write returned no progress")
        offset += written


class LocalContentStore:
    """A crash-visible, no-overwrite local content-addressed provider."""

    provider = "local"

    def __init__(
        self,
        root: str | Path,
        *,
        chunk_size: int = _DEFAULT_CHUNK_SIZE,
        max_blob_bytes: int | None = None,
        require_durability: bool = True,
    ) -> None:
        if isinstance(chunk_size, bool) or not isinstance(chunk_size, int) or not 0 < chunk_size <= 8 * 1024 * 1024:
            raise ValueError("chunk_size must be between 1 byte and 8 MiB")
        if max_blob_bytes is not None and (
            isinstance(max_blob_bytes, bool) or not isinstance(max_blob_bytes, int) or max_blob_bytes <= 0
        ):
            raise ValueError("max_blob_bytes must be positive or None")
        self.paths = ContentStorePaths(Path(root))
        self.paths.ensure_layout()
        self.chunk_size = chunk_size
        self.max_blob_bytes = max_blob_bytes
        self.require_durability = require_durability
        self._stages: dict[str, BlobStage] = {}
        self.durability = LocalStoreDurability(
            no_replace_commit=self.paths.is_supported_no_replace(),
            file_fsync=hasattr(os, "fsync"),
            directory_fsync=hasattr(os, "fsync") and hasattr(os, "O_DIRECTORY"),
            no_follow_open=hasattr(os, "O_NOFOLLOW"),
        )
        if self.require_durability and not self.durability.no_replace_commit:
            raise LocalStoreDurabilityError("local CAS requires directory-relative no-replace publication")
        if self.require_durability and not self.durability.file_fsync:
            raise LocalStoreDurabilityError("local CAS requires file fsync support")

    @property
    def capabilities(self) -> ContentStoreCapabilities:
        """Return only the operations implemented by this provider stage."""

        return ContentStoreCapabilities(
            provider=self.provider,
            supports_staging=True,
            supports_verified_open=True,
            supports_leases=False,
            supports_tombstone=False,
            supports_reconciliation=True,
            max_blob_bytes=self.max_blob_bytes,
        )

    def _open_no_follow(self, path: Path, flags: int, *, mode: int = _PRIVATE_FILE_MODE) -> int:
        if not hasattr(os, "O_NOFOLLOW"):
            raise LocalStoreDurabilityError("local CAS requires O_NOFOLLOW")
        return os.open(path, flags | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), mode)

    def _fsync(self, descriptor: int, *, what: str) -> None:
        if not self.require_durability:
            return
        try:
            os.fsync(descriptor)
        except OSError as exc:
            raise LocalStoreDurabilityError(f"{what} fsync is unavailable") from exc

    def _open_directory(self, directory: Path) -> int:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        try:
            return self._open_no_follow(directory, flags)
        except OSError as exc:
            raise LocalStoreDurabilityError(f"directory could not be opened without following links: {directory}") from exc

    def _fsync_directory(self, directory: Path) -> None:
        descriptor = self._open_directory(directory)
        try:
            self._fsync(descriptor, what=f"directory {directory}")
        finally:
            os.close(descriptor)

    def _ensure_blob_parent(self, content_id: str) -> Path:
        target = self.paths.blob_path(content_id)
        current = self.paths.blobs_root
        try:
            relative = target.parent.relative_to(current)
        except ValueError as exc:
            raise StorePathError("derived blob parent escaped the blob root") from exc
        for component in relative.parts:
            current = current / component
            if current.exists() and (current.is_symlink() or not current.is_dir()):
                raise LocalStoreIntegrityIncident(f"blob parent is not a real directory: {current}")
            current.mkdir(exist_ok=True, mode=_PRIVATE_DIRECTORY_MODE)
            _private_mode(current, directory=True)
        return target.parent

    def _open_blob_parent(self, content_id: str) -> int:
        parent = self._ensure_blob_parent(content_id)
        root = self.paths.blobs_root
        descriptor = self._open_directory(root)
        try:
            for component in parent.relative_to(root).parts:
                next_descriptor = self._open_directory_at(descriptor, component)
                os.close(descriptor)
                descriptor = next_descriptor
            return descriptor
        except BaseException:
            os.close(descriptor)
            raise

    def _open_directory_at(self, parent_descriptor: int, component: str) -> int:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        try:
            return os.open(component, flags | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), dir_fd=parent_descriptor)
        except OSError as exc:
            raise LocalStoreIntegrityIncident("blob parent could not be opened without following links") from exc

    def _write_json_exclusive(self, path: Path, payload: dict[str, object], *, what: str) -> None:
        if path.exists() or path.is_symlink():
            raise ContentStoreError(f"{what} already exists")
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        descriptor = -1
        try:
            descriptor = self._open_no_follow(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
            _write_all(descriptor, encoded)
            self._fsync(descriptor, what=what)
        except FileExistsError as exc:
            raise ContentStoreError(f"{what} already exists") from exc
        except OSError as exc:
            raise ContentStoreError(f"{what} could not be written") from exc
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        _private_mode(path, directory=False)
        self._fsync_directory(path.parent)

    def _read_json(self, path: Path, *, what: str) -> dict[str, object]:
        descriptor = -1
        try:
            if not _is_private_regular(path):
                raise LocalStoreIntegrityIncident(f"{what} permissions or type are unsafe")
            descriptor = self._open_no_follow(path, os.O_RDONLY)
            with os.fdopen(descriptor, "rb", closefd=True) as stream:
                descriptor = -1
                payload = json.loads(stream.read().decode("utf-8"))
        except (OSError, UnicodeError, ValueError, TypeError) as exc:
            raise LocalStoreIntegrityIncident(f"{what} is unreadable") from exc
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        if not isinstance(payload, dict):
            raise LocalStoreIntegrityIncident(f"{what} is not an object")
        return payload

    def _stage_from_payload(self, payload: dict[str, object]) -> BlobStage:
        try:
            created_at = datetime.fromisoformat(str(payload["created_at"]))
            expires_raw = payload.get("expires_at")
            expires_at = datetime.fromisoformat(str(expires_raw)) if expires_raw else None
            stage = BlobStage(
                stage_id=str(payload["stage_id"]),
                content_id=str(payload["content_id"]),
                provider=str(payload["provider"]),
                provider_key=str(payload["provider_key"]),
                expected_size=int(payload["expected_size"]),
                retention_mode=str(payload["retention_mode"]),
                capture_attempt_id=(str(payload["capture_attempt_id"]) if payload.get("capture_attempt_id") is not None else None),
                source_occurrence_id=(str(payload["source_occurrence_id"]) if payload.get("source_occurrence_id") is not None else None),
                created_at=created_at,
                expires_at=expires_at,
                stage_digest=str(payload.get("stage_digest", "")),
                schema_version=str(payload.get("schema_version", CONTENT_STORE_SCHEMA_VERSION)),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise LocalStoreIntegrityIncident("staging metadata is invalid") from exc
        return stage

    def _load_stage(self, stage_id: str) -> BlobStage:
        try:
            stage = self._stages.get(stage_id)
            if stage is None:
                stage = self._stage_from_payload(
                    self._read_json(self.paths.staging_metadata_path(stage_id), what="staging metadata")
                )
                self._stages[stage_id] = stage
            if stage.stage_id != stage_id or stage.provider != self.provider:
                raise LocalStoreIntegrityIncident("staging metadata identity does not match the provider")
            if stage.provider_key != self.paths.staging_relative_path(stage_id):
                raise LocalStoreIntegrityIncident("staging provider key does not match the provider path")
            if not _is_private_regular(self.paths.staging_path(stage_id)):
                raise LocalStoreIntegrityIncident("staging payload is missing or not a regular file")
            return stage
        except StorePathError as exc:
            raise LocalStoreIntegrityIncident("staging identifier is invalid") from exc

    def _load_record(self, content_id: str) -> BlobRecord:
        canonical = canonical_content_id(content_id)
        metadata_path = self.paths.metadata_path(canonical)
        if not metadata_path.exists() and not metadata_path.is_symlink():
            raise _LocalStoreMetadataMissing("blob provider record is not published")
        payload = self._read_json(metadata_path, what="blob metadata")
        try:
            record = BlobRecord.from_dict(payload)
        except (KeyError, TypeError, ValueError) as exc:
            raise LocalStoreIntegrityIncident("blob metadata is invalid") from exc
        expected_key = self.paths.blob_relative_path(canonical)
        if (
            record.content_id != canonical
            or record.provider != self.provider
            or record.provider_key != expected_key
            or record.status != BlobStatus.COMMITTED.value
            or record.integrity != BlobIntegrity.VERIFIED.value
        ):
            raise LocalStoreIntegrityIncident("blob metadata identity or lifecycle state is inconsistent")
        return record

    def _measure_file(self, path: Path, *, expected_id: str, expected_size: int) -> tuple[str, int]:
        descriptor = -1
        try:
            descriptor = self._open_no_follow(path, os.O_RDONLY)
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode):
                raise LocalStoreIntegrityIncident("CAS object is not a regular file")
            if before.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
                raise LocalStoreIntegrityIncident("CAS object permissions are too broad")
            digest = hashlib.sha256()
            size = 0
            with os.fdopen(descriptor, "rb", closefd=True) as stream:
                descriptor = -1
                while True:
                    chunk = stream.read(self.chunk_size)
                    if not chunk:
                        break
                    digest.update(chunk)
                    size += len(chunk)
                    if self.max_blob_bytes is not None and size > self.max_blob_bytes:
                        raise LocalStoreIntegrityIncident("CAS object exceeds the provider byte quota")
            after = path.stat(follow_symlinks=False)
            if (
                before.st_dev != after.st_dev
                or before.st_ino != after.st_ino
                or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns
            ):
                raise LocalStoreIntegrityIncident("CAS object changed while it was being verified")
        except LocalStoreIntegrityIncident:
            raise
        except (OSError, ValueError) as exc:
            raise LocalStoreIntegrityIncident("CAS object could not be verified") from exc
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        observed = digest.hexdigest()
        if size != expected_size or observed != expected_id.removeprefix("sha256:"):
            raise LocalStoreIntegrityIncident(
                f"CAS object bytes do not match {expected_id} (size={size}, digest=sha256:{observed})"
            )
        return observed, size

    def _record_for_stage(self, stage: BlobStage, *, verified_at: datetime | None = None) -> BlobRecord:
        if stage.capture_attempt_id is None and stage.source_occurrence_id is None:
            raise BlobCommitError("committed local blobs require source occurrence or capture-attempt provenance")
        timestamp = verified_at or _now()
        return BlobRecord(
            blob_id=f"local:{stage.content_id.removeprefix('sha256:')}",
            content_id=stage.content_id,
            provider=self.provider,
            provider_key=self.paths.blob_relative_path(stage.content_id),
            status=BlobStatus.COMMITTED,
            integrity=BlobIntegrity.VERIFIED,
            size_bytes=stage.expected_size,
            retention_mode=stage.retention_mode,
            source_occurrence_id=stage.source_occurrence_id,
            capture_attempt_id=stage.capture_attempt_id,
            created_at=stage.created_at,
            updated_at=timestamp,
            verified_at=timestamp,
        )

    def _records_compatible(self, first: BlobRecord, second: BlobRecord) -> bool:
        return (
            first.content_id == second.content_id
            and first.provider == second.provider
            and first.provider_key == second.provider_key
            and first.status == second.status
            and first.integrity == second.integrity
            and first.size_bytes == second.size_bytes
        )

    def _publish_record(self, record: BlobRecord) -> BlobRecord:
        target = self.paths.metadata_path(record.content_id)
        parent = target.parent
        self._ensure_blob_parent(record.content_id)
        if target.exists() or target.is_symlink():
            existing = self._load_record(record.content_id)
            if not self._records_compatible(existing, record):
                raise LocalStoreIntegrityIncident("existing blob metadata conflicts with the verified object")
            return existing

        token = uuid4().hex
        temporary = self.paths.metadata_temp_path(record.content_id, token)
        self._write_json_exclusive(temporary, record.to_dict(), what="blob metadata staging")
        parent_descriptor = self._open_directory(parent)
        try:
            try:
                os.link(temporary, target.name, dst_dir_fd=parent_descriptor, follow_symlinks=False)
            except FileExistsError:
                existing = self._load_record(record.content_id)
                if not self._records_compatible(existing, record):
                    raise LocalStoreIntegrityIncident("existing blob metadata conflicts with the verified object")
                return existing
            except OSError as exc:
                raise ContentStoreError("blob metadata could not be published without replacement") from exc
            self._fsync(parent_descriptor, what="blob metadata parent directory")
        finally:
            os.close(parent_descriptor)
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                # A valid final record is still authoritative; reconciliation
                # can classify this provider-generated temporary as an orphan.
                pass
        _private_mode(target, directory=False)
        return record

    def _cleanup_stage(self, stage: BlobStage) -> None:
        paths = (
            self.paths.staging_path(stage.stage_id),
            self.paths.staging_metadata_path(stage.stage_id),
            self.paths.staging_receipt_path(stage.stage_id),
        )
        for path in paths:
            try:
                if path.is_symlink() or path.exists():
                    path.unlink()
            except OSError:
                # Publication is already immutable and valid.  Leave the
                # artifact for bounded reconciliation rather than risking a
                # broad or unsafe cleanup.
                continue
        try:
            self._fsync_directory(self.paths.staging_root)
        except ContentStoreError:
            pass
        self._stages.pop(stage.stage_id, None)

    async def stage_put(self, request: BlobPutRequest) -> BlobStage:
        if request.provider_hint not in {"", self.provider}:
            raise ContentStoreError(f"local provider cannot satisfy provider hint {request.provider_hint!r}")
        if self.max_blob_bytes is not None and request.expected_size > self.max_blob_bytes:
            raise BlobCommitError("requested blob exceeds the local provider byte quota")
        if request.capture_attempt_id is None and request.source_occurrence_id is None:
            raise BlobCommitError("local blob staging requires source occurrence or capture-attempt provenance")

        stage_id = uuid4().hex
        stage = BlobStage(
            stage_id=stage_id,
            content_id=request.content_id,
            provider=self.provider,
            provider_key=self.paths.staging_relative_path(stage_id),
            expected_size=request.expected_size,
            retention_mode=request.retention_mode,
            capture_attempt_id=request.capture_attempt_id,
            source_occurrence_id=request.source_occurrence_id,
        )
        stage_path = self.paths.staging_path(stage_id)
        descriptor = -1
        try:
            descriptor = self._open_no_follow(stage_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
            self._fsync(descriptor, what="empty staging file")
        except FileExistsError as exc:
            raise ContentStoreError("provider-issued staging identifier collided") from exc
        except OSError as exc:
            raise ContentStoreError("local staging file could not be allocated") from exc
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        _private_mode(stage_path, directory=False)
        try:
            self._write_json_exclusive(
                self.paths.staging_metadata_path(stage_id),
                stage.to_dict(),
                what="staging metadata",
            )
        except BaseException:
            # The empty private stage remains an explicit orphan if metadata
            # publication failed; it is never presented as a committed blob.
            raise
        self._stages[stage_id] = stage
        return stage

    async def write_stage(self, stage: BlobStage, source: BinaryIO) -> BlobWriteReceipt:
        loaded = self._load_stage(stage.stage_id)
        if loaded != stage:
            raise BlobCommitError("staging evidence does not match the provider-owned stage")
        if not hasattr(source, "read"):
            raise TypeError("source must provide a synchronous read() method")
        receipt_path = self.paths.staging_receipt_path(stage.stage_id)
        if receipt_path.exists() or receipt_path.is_symlink():
            raise BlobCommitError("staging has already been written")

        stage_path = self.paths.staging_path(stage.stage_id)
        descriptor = -1
        bytes_written = 0
        digest = hashlib.sha256()
        try:
            descriptor = self._open_no_follow(stage_path, os.O_WRONLY | os.O_TRUNC)
            while True:
                chunk = source.read(self.chunk_size)
                if chunk == b"":
                    break
                if not isinstance(chunk, bytes):
                    raise TypeError("staged source must return bytes")
                bytes_written += len(chunk)
                if bytes_written > stage.expected_size or (
                    self.max_blob_bytes is not None and bytes_written > self.max_blob_bytes
                ):
                    raise BlobCommitError("staged source exceeds its declared byte budget")
                _write_all(descriptor, chunk)
                digest.update(chunk)
            self._fsync(descriptor, what="staging file")
        except BlobCommitError:
            raise
        except (OSError, TypeError, ValueError) as exc:
            raise BlobCommitError("staged source could not be written") from exc
        finally:
            if descriptor >= 0:
                os.close(descriptor)

        observed_digest = digest.hexdigest()
        verified = bytes_written == stage.expected_size and observed_digest == stage.content_id.removeprefix("sha256:")
        receipt = BlobWriteReceipt(
            stage_id=stage.stage_id,
            content_id=stage.content_id,
            provider=self.provider,
            provider_key=stage.provider_key,
            bytes_written=bytes_written,
            observed_digest=observed_digest,
            verified=verified,
        )
        self._write_json_exclusive(receipt_path, {
            "schema_version": CONTENT_STORE_SCHEMA_VERSION,
            "stage_id": receipt.stage_id,
            "content_id": receipt.content_id,
            "provider": receipt.provider,
            "provider_key": receipt.provider_key,
            "bytes_written": receipt.bytes_written,
            "observed_digest": receipt.observed_digest,
            "completed_at": receipt.completed_at.isoformat(),
            "verified": receipt.verified,
        }, what="staging write receipt")
        return receipt

    async def commit_stage(self, receipt: BlobWriteReceipt) -> BlobRecord:
        if receipt.provider != self.provider:
            raise BlobCommitError("receipt belongs to another provider")
        if not self.durability.no_replace_commit:
            raise LocalStoreDurabilityError("local CAS no-replace publication is unavailable")
        stage = self._load_stage(receipt.stage_id)
        if (
            receipt.content_id != stage.content_id
            or receipt.provider_key != stage.provider_key
            or receipt.bytes_written != stage.expected_size
            or receipt.observed_digest != stage.content_id.removeprefix("sha256:")
            or not receipt.verified
        ):
            raise BlobCommitError("staged receipt is not verified against its requested content")

        # Re-read the stage immediately before publication.  The receipt is
        # evidence, not authority, and the stage may have been substituted.
        self._measure_file(
            self.paths.staging_path(stage.stage_id),
            expected_id=stage.content_id,
            expected_size=stage.expected_size,
        )
        target = self.paths.blob_path(stage.content_id)
        self._ensure_blob_parent(stage.content_id)
        if target.exists() or target.is_symlink():
            if target.is_symlink() or not _is_private_regular(target):
                raise LocalStoreIntegrityIncident("existing CAS target is not a regular file")
            self._measure_file(target, expected_id=stage.content_id, expected_size=stage.expected_size)
        else:
            parent_descriptor = self._open_blob_parent(stage.content_id)
            try:
                try:
                    os.link(
                        self.paths.staging_path(stage.stage_id),
                        target.name,
                        dst_dir_fd=parent_descriptor,
                        follow_symlinks=False,
                    )
                except FileExistsError:
                    if target.is_symlink() or not _is_private_regular(target):
                        raise LocalStoreIntegrityIncident("existing CAS target is not a regular file")
                    self._measure_file(target, expected_id=stage.content_id, expected_size=stage.expected_size)
                except OSError as exc:
                    if exc.errno == errno.EXDEV:
                        raise LocalStoreDurabilityError("CAS staging and blob roots are on different filesystems") from exc
                    raise LocalStoreDurabilityError("CAS target could not be published without replacement") from exc
                self._fsync(parent_descriptor, what="blob parent directory")
            finally:
                os.close(parent_descriptor)
            _private_mode(target, directory=False)

        record = self._record_for_stage(stage)
        published_record = self._publish_record(record)
        self._cleanup_stage(stage)
        return published_record

    async def verify(self, content_id: str) -> BlobObservation:
        canonical = canonical_content_id(content_id)
        target = self.paths.blob_path(canonical)
        observed_at = _now()
        if target.is_symlink():
            return BlobObservation(canonical, self.provider, BlobObservationKind.CORRUPT, status=BlobStatus.CORRUPT, reason="CAS target is a symbolic link", observed_at=observed_at)
        if not target.exists():
            return BlobObservation(canonical, self.provider, BlobObservationKind.ABSENT, status=BlobStatus.MISSING, reason="CAS target is absent", observed_at=observed_at)
        if not _is_private_regular(target):
            return BlobObservation(canonical, self.provider, BlobObservationKind.CORRUPT, status=BlobStatus.CORRUPT, reason="CAS target is not a regular file", observed_at=observed_at)
        try:
            record = self._load_record(canonical)
            _digest, size = self._measure_file(target, expected_id=canonical, expected_size=record.size_bytes)
        except _LocalStoreMetadataMissing:
            try:
                _digest, size = self._measure_file(
                    target,
                    expected_id=canonical,
                    expected_size=target.stat(follow_symlinks=False).st_size,
                )
            except LocalStoreIntegrityIncident as exc:
                return BlobObservation(canonical, self.provider, BlobObservationKind.CORRUPT, status=BlobStatus.CORRUPT, reason=str(exc), observed_at=observed_at)
            return BlobObservation(
                canonical,
                self.provider,
                BlobObservationKind.UNKNOWN,
                status=BlobStatus.ORPHANED,
                size_bytes=size,
                reason="verified payload has no published provider record",
                observed_at=observed_at,
            )
        except LocalStoreIntegrityIncident as exc:
            return BlobObservation(canonical, self.provider, BlobObservationKind.CORRUPT, status=BlobStatus.CORRUPT, size_bytes=target.stat(follow_symlinks=False).st_size, reason=str(exc), observed_at=observed_at)
        return BlobObservation(canonical, self.provider, BlobObservationKind.VERIFIED, status=BlobStatus.COMMITTED, size_bytes=size, record=record, observed_at=observed_at)

    async def stat(self, content_id: str) -> BlobObservation:
        canonical = canonical_content_id(content_id)
        target = self.paths.blob_path(canonical)
        observed_at = _now()
        if target.is_symlink():
            return BlobObservation(canonical, self.provider, BlobObservationKind.CORRUPT, status=BlobStatus.CORRUPT, reason="CAS target is a symbolic link", observed_at=observed_at)
        if not target.exists():
            return BlobObservation(canonical, self.provider, BlobObservationKind.ABSENT, status=BlobStatus.MISSING, reason="CAS target is absent", observed_at=observed_at)
        if not _is_private_regular(target):
            return BlobObservation(canonical, self.provider, BlobObservationKind.CORRUPT, status=BlobStatus.CORRUPT, reason="CAS target is not a regular file", observed_at=observed_at)
        try:
            record = self._load_record(canonical)
        except _LocalStoreMetadataMissing:
            return BlobObservation(
                canonical,
                self.provider,
                BlobObservationKind.UNKNOWN,
                status=BlobStatus.ORPHANED,
                size_bytes=target.stat(follow_symlinks=False).st_size,
                reason="payload exists without a published provider record",
                observed_at=observed_at,
            )
        except LocalStoreIntegrityIncident as exc:
            return BlobObservation(canonical, self.provider, BlobObservationKind.CORRUPT, status=BlobStatus.CORRUPT, size_bytes=target.stat(follow_symlinks=False).st_size, reason=str(exc), observed_at=observed_at)
        return BlobObservation(canonical, self.provider, BlobObservationKind.UNKNOWN, status=BlobStatus.COMMITTED, size_bytes=target.stat(follow_symlinks=False).st_size, record=record, reason="bytes require verification before reuse", observed_at=observed_at)

    async def open_verified(self, content_id: str) -> BinaryIO:
        canonical = canonical_content_id(content_id)
        observation = await self.verify(canonical)
        if observation.availability != BlobObservationKind.VERIFIED.value or observation.record is None:
            raise BlobUnavailableError(observation.reason or "verified local blob is unavailable")
        descriptor = -1
        try:
            descriptor = self._open_no_follow(self.paths.blob_path(canonical), os.O_RDONLY)
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode) or before.st_size != observation.size_bytes:
                raise BlobUnavailableError("local blob changed before verified open")
            digest = hashlib.sha256()
            size = 0
            while True:
                chunk = os.read(descriptor, self.chunk_size)
                if not chunk:
                    break
                digest.update(chunk)
                size += len(chunk)
            after = os.fstat(descriptor)
            if (
                size != observation.size_bytes
                or digest.hexdigest() != canonical.removeprefix("sha256:")
                or before.st_dev != after.st_dev
                or before.st_ino != after.st_ino
                or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns
            ):
                raise BlobUnavailableError("local blob changed during verified open")
            os.lseek(descriptor, 0, os.SEEK_SET)
            stream = os.fdopen(descriptor, "rb", closefd=True)
            descriptor = -1
            return stream
        except BlobUnavailableError:
            raise
        except (OSError, ValueError) as exc:
            raise BlobUnavailableError("local blob could not be opened without following links") from exc
        finally:
            if descriptor >= 0:
                os.close(descriptor)

    async def reconcile(self, *, cursor: str | None = None, limit: int = 100) -> tuple[BlobObservation, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 4096 or "\x00" in cursor):
            raise ValueError("cursor must be a bounded path token")
        candidates: list[tuple[str, Path, str]] = []
        for directory, _subdirectories, filenames in os.walk(self.paths.blobs_root, followlinks=False):
            directory_path = Path(directory)
            for filename in filenames:
                path = directory_path / filename
                content_id = self.paths.content_id_from_blob_path(path)
                if content_id is not None:
                    candidates.append((path.relative_to(self.paths.root).as_posix(), path, content_id))
        for path in sorted(self.paths.staging_root.iterdir(), key=lambda item: item.name):
            if not path.name.endswith(".stage.json"):
                continue
            try:
                stage = self._load_stage(path.name.removesuffix(".stage.json"))
            except LocalStoreIntegrityIncident:
                continue
            candidates.append((path.relative_to(self.paths.root).as_posix(), path, stage.content_id))
        candidates.sort(key=lambda item: item[0])
        selected = [item for item in candidates if cursor is None or item[0] > cursor][:limit]
        observations: list[BlobObservation] = []
        for relative, path, content_id in selected:
            if path.is_relative_to(self.paths.staging_root):
                observations.append(
                    BlobObservation(
                        content_id,
                        self.provider,
                        BlobObservationKind.UNKNOWN,
                        status=BlobStatus.STAGING,
                        reason=f"orphaned staging artifact: {relative}",
                        scan_cursor=relative,
                    )
                )
            else:
                observations.append(replace(await self.stat(content_id), scan_cursor=relative))
        return tuple(observations)

    async def acquire_lease(self, content_id: str, *, owner_id: str, ttl_seconds: int) -> BlobLease:
        raise ContentStoreError("local provider leases are deferred to the durable reference layer")

    async def release_lease(self, lease: BlobLease) -> None:
        raise ContentStoreError("local provider leases are deferred to the durable reference layer")

    async def tombstone(self, content_id: str, *, reason: str) -> BlobRecord:
        raise ContentStoreError("local provider tombstones are deferred to the durable reference layer")


__all__ = [
    "LocalContentStore",
    "LocalStoreDurability",
    "LocalStoreDurabilityError",
    "LocalStoreIntegrityIncident",
]
