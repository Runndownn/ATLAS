"""Archive safety — bomb detection and safe extraction metadata.

Assesses ZIP and TAR archives for:
- Total uncompressed byte limits (bomb prevention)
- Compression ratio limits
- Nested archive depth limits
- Path traversal in member names
- Suspicious system paths in member names
"""

from __future__ import annotations

import asyncio
from collections import deque
from io import BytesIO
import logging
import math
import os
import shutil
import stat
import tarfile
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Callable, Deque

from atlas.artifacts.structural_inspection import (
    BudgetSnapshot,
    MemberDecision,
    StructuralDecision,
    StructuralReport,
    canonical_member_path,
)
from atlas.artifacts.workspace_paths import WorkspacePath, WorkspacePathError
from atlas.models.contracts import document_digest
from atlas.resources import ResourceBudgetHandle
from atlas.safety.source_access import SourceAccessError, SourceAccessHandle, SourceAccessService

logger = logging.getLogger("atlas.safety.archive")

# Default safety limits
DEFAULT_MAX_TOTAL_UNCOMPRESSED_BYTES = 1 * 1024**3  # 1 GiB
DEFAULT_MAX_TOTAL_COMPRESSED_BYTES = 128 * 1024**2  # 128 MiB
DEFAULT_MAX_MEMBERS = 50000
DEFAULT_MAX_NESTED_DEPTH = 5
DEFAULT_MAX_COMPRESSION_RATIO = 100.0
DEFAULT_MAX_ACTUAL_BYTES = DEFAULT_MAX_TOTAL_UNCOMPRESSED_BYTES
DEFAULT_MAX_INSPECTION_SECONDS = 10.0
DEFAULT_MAX_CPU_SECONDS = DEFAULT_MAX_INSPECTION_SECONDS
DEFAULT_MAX_TEMP_BYTES = 128 * 1024**2
DEFAULT_MAX_INSPECTION_QUEUE = 1024
DEFAULT_MAX_SNIFF_BYTES = 512

# Suspicious path patterns in archive member names
SUSPICIOUS_PATTERNS = [
    "..",           # Path traversal
    "/etc/", "/root/", "/home/",  # System paths
    "\\windows\\", "\\Users\\",    # Windows paths
    ".ssh/", ".gnupg/", ".aws/",   # Sensitive directories
    "/proc/", "/sys/",             # System pseudo-filesystems
]

# Archive extensions that are "dangerous" (nested archives)
NESTED_ARCHIVE_EXTENSIONS = frozenset({
    ".zip", ".rar", ".7z", ".tar", ".tar.gz", ".tgz",
    ".gz", ".bz2", ".xz", ".lz", ".lzma",
})


@dataclass
class ArchiveMember:
    """Information about a single archive member."""

    filename: str
    compressed_size: int
    uncompressed_size: int
    is_dir: bool
    is_symlink: bool
    extension: str


@dataclass
class ArchiveSafetyReport:
    """Safety assessment for an archive."""

    safe: bool
    total_compressed_bytes: int
    total_uncompressed_bytes: int
    member_count: int
    max_compression_ratio: float
    nested_archive_count: int
    suspicious_patterns: list[str] = field(default_factory=list)
    error: str | None = None


@dataclass(frozen=True)
class ArchiveBudgetLimits:
    """Cumulative structural-inspection resource ceilings."""

    max_depth: int = DEFAULT_MAX_NESTED_DEPTH
    max_members: int = DEFAULT_MAX_MEMBERS
    max_declared_bytes: int = DEFAULT_MAX_TOTAL_UNCOMPRESSED_BYTES
    max_actual_bytes: int = DEFAULT_MAX_ACTUAL_BYTES
    max_compressed_bytes: int = DEFAULT_MAX_TOTAL_COMPRESSED_BYTES
    max_compression_ratio: float = DEFAULT_MAX_COMPRESSION_RATIO
    max_elapsed_seconds: float = DEFAULT_MAX_INSPECTION_SECONDS
    max_cpu_seconds: float = DEFAULT_MAX_CPU_SECONDS
    max_temp_bytes: int = DEFAULT_MAX_TEMP_BYTES
    max_queue: int = DEFAULT_MAX_INSPECTION_QUEUE

    def __post_init__(self) -> None:
        for field_name in (
            "max_depth",
            "max_members",
            "max_declared_bytes",
            "max_actual_bytes",
            "max_compressed_bytes",
            "max_temp_bytes",
            "max_queue",
        ):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field_name} must be a non-negative integer")
        if self.max_members == 0 or self.max_declared_bytes == 0 or self.max_actual_bytes == 0 or self.max_compressed_bytes == 0 or self.max_temp_bytes == 0 or self.max_queue == 0:
            raise ValueError("structural resource ceilings must be positive")
        if isinstance(self.max_compression_ratio, bool) or not isinstance(self.max_compression_ratio, (int, float)) or not math.isfinite(float(self.max_compression_ratio)) or self.max_compression_ratio < 0:
            raise ValueError("max_compression_ratio must be a finite non-negative number")
        if isinstance(self.max_elapsed_seconds, bool) or not isinstance(self.max_elapsed_seconds, (int, float)) or not math.isfinite(float(self.max_elapsed_seconds)) or self.max_elapsed_seconds < 0:
            raise ValueError("max_elapsed_seconds must be a finite non-negative number")
        if isinstance(self.max_cpu_seconds, bool) or not isinstance(self.max_cpu_seconds, (int, float)) or not math.isfinite(float(self.max_cpu_seconds)) or self.max_cpu_seconds < 0:
            raise ValueError("max_cpu_seconds must be a finite non-negative number")


@dataclass(frozen=True)
class _QueuedArchive:
    payload: bytes
    display_name: str
    depth: int
    parent_decision_id: str | None


class ArchiveBudgetController:
    """Inspect nested archives through one cumulative, fail-closed budget."""

    _NESTED_EXTENSIONS = frozenset({
        ".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz",
        ".gz", ".bz2", ".xz", ".lz", ".lzma",
    })

    def __init__(
        self,
        *,
        limits: ArchiveBudgetLimits | None = None,
        max_depth: int = DEFAULT_MAX_NESTED_DEPTH,
        max_members: int = DEFAULT_MAX_MEMBERS,
        max_declared_bytes: int = DEFAULT_MAX_TOTAL_UNCOMPRESSED_BYTES,
        max_actual_bytes: int = DEFAULT_MAX_ACTUAL_BYTES,
        max_compressed_bytes: int = DEFAULT_MAX_TOTAL_COMPRESSED_BYTES,
        max_compression_ratio: float = DEFAULT_MAX_COMPRESSION_RATIO,
        max_elapsed_seconds: float = DEFAULT_MAX_INSPECTION_SECONDS,
        max_cpu_seconds: float = DEFAULT_MAX_CPU_SECONDS,
        max_temp_bytes: int = DEFAULT_MAX_TEMP_BYTES,
        max_queue: int = DEFAULT_MAX_INSPECTION_QUEUE,
    ) -> None:
        self.limits = limits or ArchiveBudgetLimits(
            max_depth=max_depth,
            max_members=max_members,
            max_declared_bytes=max_declared_bytes,
            max_actual_bytes=max_actual_bytes,
            max_compressed_bytes=max_compressed_bytes,
            max_compression_ratio=max_compression_ratio,
            max_elapsed_seconds=max_elapsed_seconds,
            max_cpu_seconds=max_cpu_seconds,
            max_temp_bytes=max_temp_bytes,
            max_queue=max_queue,
        )
        self._started = 0.0
        self._started_cpu: float | None = None
        self._members = 0
        self._declared_bytes = 0
        self._actual_bytes = 0
        self._compressed_bytes = 0
        self._nested_archives = 0
        self._max_observed_depth = 0
        self._queue_peak = 0
        self._temp_bytes_peak = 0
        self._decisions: list[MemberDecision] = []
        self._warnings: list[str] = []
        self._complete = True
        self._unknown = False
        self._partial = False
        self._unsafe = False
        self._error: str | None = None
        self._decision_index = 0

    @property
    def decisions(self) -> tuple[MemberDecision, ...]:
        return tuple(self._decisions)

    def failure_report(self, display_name: str, reason: str, *, error: str | None = None) -> StructuralReport:
        """Return a deterministic fail-closed report for a rejected source read."""

        if not self._started:
            self._started = time.monotonic()
            self._started_cpu = time.process_time()
        self._stop(reason, error=error)
        self._decision(
            parent_decision_id=None,
            depth=0,
            raw_name=display_name,
            canonical_name=None,
            decision=StructuralDecision.UNKNOWN,
            reason=reason,
        )
        return self._report(display_name)

    def snapshot(self) -> BudgetSnapshot:
        elapsed = 0.0 if not self._started else max(0.0, time.monotonic() - self._started)
        return BudgetSnapshot(
            max_depth=self.limits.max_depth,
            max_members=self.limits.max_members,
            max_declared_bytes=self.limits.max_declared_bytes,
            max_actual_bytes=self.limits.max_actual_bytes,
            max_compressed_bytes=self.limits.max_compressed_bytes,
            max_compression_ratio=float(self.limits.max_compression_ratio),
            max_elapsed_seconds=float(self.limits.max_elapsed_seconds),
            max_cpu_seconds=float(self.limits.max_cpu_seconds),
            max_temp_bytes=self.limits.max_temp_bytes,
            max_queue=self.limits.max_queue,
            members=self._members,
            declared_bytes=self._declared_bytes,
            actual_bytes=self._actual_bytes,
            compressed_bytes=self._compressed_bytes,
            nested_archives=self._nested_archives,
            max_observed_depth=self._max_observed_depth,
            queue_peak=self._queue_peak,
            temp_bytes_peak=self._temp_bytes_peak,
            elapsed_seconds=elapsed,
            cpu_seconds=(
                0.0
                if self._started_cpu is None
                else max(0.0, time.process_time() - self._started_cpu)
            ),
        )

    def _stop(self, reason: str, *, error: str | None = None) -> None:
        self._complete = False
        self._unknown = True
        self._partial = True
        self._unsafe = True
        if reason not in self._warnings:
            self._warnings.append(reason)
        if self._error is None:
            self._error = error or reason

    def _time_ok(self) -> bool:
        if self._started and time.monotonic() - self._started > self.limits.max_elapsed_seconds:
            self._stop("time_limit")
            return False
        if self._started_cpu is not None and time.process_time() - self._started_cpu > self.limits.max_cpu_seconds:
            self._stop("cpu_limit")
            return False
        return True

    def _decision(
        self,
        *,
        parent_decision_id: str | None,
        depth: int,
        raw_name: str,
        canonical_name: str | None,
        decision: StructuralDecision,
        reason: str,
        declared_bytes: int = 0,
        compressed_bytes: int = 0,
        actual_bytes: int = 0,
        is_container: bool = False,
        content_type: str = "unknown",
    ) -> MemberDecision:
        self._decision_index += 1
        decision_id = document_digest(
            {
                "index": self._decision_index,
                "parent_decision_id": parent_decision_id,
                "depth": depth,
                "raw_name": raw_name,
                "canonical_name": canonical_name,
                "reason": reason,
            }
        )
        result = MemberDecision(
            decision_id=decision_id,
            parent_decision_id=parent_decision_id,
            depth=depth,
            raw_name=raw_name,
            canonical_name=canonical_name,
            decision=decision,
            reason=reason,
            declared_bytes=max(0, declared_bytes),
            compressed_bytes=max(0, compressed_bytes),
            actual_bytes=max(0, actual_bytes),
            is_container=is_container,
            content_type=content_type,
        )
        self._decisions.append(result)
        if decision is not StructuralDecision.ACCEPTED:
            self._unsafe = True
        return result

    def _reserve_member(self, *, depth: int, declared_bytes: int, compressed_bytes: int) -> str | None:
        if not self._time_ok():
            return "time_limit"
        if depth > self.limits.max_depth:
            self._stop("depth_limit")
            return "depth_limit"
        self._members += 1
        self._declared_bytes += max(0, declared_bytes)
        self._compressed_bytes += max(0, compressed_bytes)
        self._max_observed_depth = max(self._max_observed_depth, depth)
        if self._members > self.limits.max_members:
            self._stop("member_limit")
            return "member_limit"
        if self._declared_bytes > self.limits.max_declared_bytes:
            self._stop("declared_bytes_limit")
            return "declared_bytes_limit"
        if self._compressed_bytes > self.limits.max_compressed_bytes:
            self._stop("compressed_bytes_limit")
            return "compressed_bytes_limit"
        if compressed_bytes > 0 and declared_bytes / compressed_bytes > self.limits.max_compression_ratio:
            self._unsafe = True
            return "ratio_limit"
        return None

    def _consume_actual(self, amount: int) -> bool:
        self._actual_bytes += max(0, amount)
        if self._actual_bytes > self.limits.max_actual_bytes:
            self._stop("actual_bytes_limit")
            return False
        return self._time_ok()

    def _read_nested(self, reader: Callable[[], BinaryIO], declared_bytes: int) -> tuple[bytes | None, str | None, int]:
        if declared_bytes > self.limits.max_temp_bytes:
            self._stop("temp_bytes_limit")
            return None, "temp_bytes_limit", 0
        payload = bytearray()
        actual = 0
        try:
            with reader() as stream:
                while True:
                    if not self._time_ok():
                        return None, self._error or "time_limit", actual
                    if self._actual_bytes >= self.limits.max_actual_bytes:
                        self._stop("actual_bytes_limit")
                        return None, "actual_bytes_limit", actual
                    if len(payload) >= self.limits.max_temp_bytes:
                        self._stop("temp_bytes_limit")
                        return None, "temp_bytes_limit", actual
                    remaining = min(
                        self.limits.max_temp_bytes - len(payload),
                        self.limits.max_actual_bytes - self._actual_bytes,
                    )
                    chunk = stream.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    actual += len(chunk)
                    if not self._consume_actual(len(chunk)):
                        return None, self._error or "actual_bytes_limit", actual
                    payload.extend(chunk)
                    if len(payload) > self.limits.max_temp_bytes:
                        self._stop("temp_bytes_limit")
                        return None, "temp_bytes_limit", actual
        except (OSError, EOFError, RuntimeError, zipfile.BadZipFile, tarfile.TarError):
            self._stop("member_read_error")
            return None, "member_read_error", actual
        self._temp_bytes_peak = max(self._temp_bytes_peak, len(payload))
        return bytes(payload), None, actual

    @staticmethod
    def _detect_format(stream: BinaryIO) -> str | None:
        try:
            position = stream.tell()
            stream.seek(0)
            is_zip = zipfile.is_zipfile(stream)
            stream.seek(0)
            if is_zip:
                return "zip"
            try:
                with tarfile.open(fileobj=stream, mode="r:*"):
                    return "tar"
            except (tarfile.TarError, OSError, EOFError):
                return None
            finally:
                stream.seek(position)
        except (AttributeError, OSError, ValueError):
            return None

    @classmethod
    def _is_nested_name(cls, name: str) -> bool:
        return ArchiveSafetyService.get_extension(name) in cls._NESTED_EXTENSIONS

    @staticmethod
    def _path_conflict(canonical: str, seen: dict[str, bool]) -> str | None:
        if canonical in seen:
            return "duplicate_member"
        for previous, was_directory in seen.items():
            if canonical.startswith(previous + "/") and not was_directory:
                return "overlapping_member_path"
            if previous.startswith(canonical + "/"):
                return "overlapping_member_path"
        return None

    def _enqueue(self, queue: Deque[_QueuedArchive], item: _QueuedArchive) -> bool:
        if len(queue) >= self.limits.max_queue:
            self._stop("queue_limit")
            return False
        queue.append(item)
        self._queue_peak = max(self._queue_peak, len(queue))
        return True

    def _inspect_zip(self, stream: BinaryIO, *, name: str, depth: int, parent_id: str | None, queue: Deque[_QueuedArchive]) -> None:
        seen: dict[str, bool] = {}
        try:
            with zipfile.ZipFile(stream, "r") as archive:
                for info in archive.infolist():
                    if not self._time_ok():
                        return
                    raw_name = info.filename
                    canonical, path_reason = canonical_member_path(raw_name)
                    reserve_reason = self._reserve_member(
                        depth=depth,
                        declared_bytes=info.file_size,
                        compressed_bytes=info.compress_size,
                    )
                    if reserve_reason:
                        self._decision(
                            parent_decision_id=parent_id,
                            depth=depth,
                            raw_name=raw_name,
                            canonical_name=canonical,
                            decision=StructuralDecision.UNKNOWN if reserve_reason in {"member_limit", "declared_bytes_limit", "compressed_bytes_limit", "time_limit"} else StructuralDecision.REJECTED,
                            reason=reserve_reason,
                            declared_bytes=info.file_size,
                            compressed_bytes=info.compress_size,
                        )
                        return
                    if path_reason:
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=None, decision=StructuralDecision.REJECTED, reason=path_reason, declared_bytes=info.file_size, compressed_bytes=info.compress_size)
                        continue
                    assert canonical is not None
                    is_directory = info.is_dir()
                    conflict = self._path_conflict(canonical, seen)
                    if conflict:
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.REJECTED, reason=conflict, declared_bytes=info.file_size, compressed_bytes=info.compress_size)
                        continue
                    mode = (info.external_attr >> 16) & 0xFFFF
                    if info.flag_bits & 0x1:
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.UNKNOWN, reason="encrypted_member", declared_bytes=info.file_size, compressed_bytes=info.compress_size)
                        self._stop("encrypted_member")
                        return
                    if not is_directory and mode and stat.S_ISLNK(mode):
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.REJECTED, reason="link_member", declared_bytes=info.file_size, compressed_bytes=info.compress_size)
                        continue
                    # ZIP external_attr commonly carries only permission bits
                    # (for example 0o600) and therefore has no file-type
                    # bits. Treat that as a regular file; reject only an
                    # explicitly encoded non-regular type.
                    if not is_directory and mode and stat.S_IFMT(mode) and not stat.S_ISREG(mode):
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.REJECTED, reason="special_member", declared_bytes=info.file_size, compressed_bytes=info.compress_size)
                        continue
                    seen[canonical] = is_directory
                    if is_directory:
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.ACCEPTED, reason="directory", declared_bytes=0, compressed_bytes=info.compress_size, content_type="directory")
                        continue
                    if not self._is_nested_name(raw_name):
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.ACCEPTED, reason="regular_member", declared_bytes=info.file_size, compressed_bytes=info.compress_size, content_type="file")
                        continue
                    self._nested_archives += 1
                    if depth + 1 > self.limits.max_depth:
                        self._stop("depth_limit")
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.UNKNOWN, reason="depth_limit", declared_bytes=info.file_size, compressed_bytes=info.compress_size)
                        return
                    payload, read_reason, actual = self._read_nested(lambda: archive.open(info, "r"), info.file_size)
                    if read_reason:
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.UNKNOWN, reason=read_reason, declared_bytes=info.file_size, compressed_bytes=info.compress_size, actual_bytes=actual)
                        return
                    assert payload is not None
                    nested_type = self._detect_format(BytesIO(payload))
                    if nested_type is None:
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.UNKNOWN, reason="content_type_unknown", declared_bytes=info.file_size, compressed_bytes=info.compress_size, actual_bytes=actual)
                        self._stop("content_type_unknown")
                        return
                    if len(queue) >= self.limits.max_queue:
                        self._stop("queue_limit")
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.UNKNOWN, reason="queue_limit", declared_bytes=info.file_size, compressed_bytes=info.compress_size, actual_bytes=actual, is_container=True, content_type=nested_type)
                        return
                    decision = self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.ACCEPTED, reason="nested_container", declared_bytes=info.file_size, compressed_bytes=info.compress_size, actual_bytes=actual, is_container=True, content_type=nested_type)
                    self._enqueue(queue, _QueuedArchive(payload, raw_name, depth + 1, decision.decision_id))
                    if not self._complete:
                        return
        except (zipfile.BadZipFile, OSError, EOFError, RuntimeError):
            self._stop("parser_error")

    def _inspect_tar(self, stream: BinaryIO, *, name: str, depth: int, parent_id: str | None, queue: Deque[_QueuedArchive]) -> None:
        seen: dict[str, bool] = {}
        try:
            with tarfile.open(fileobj=stream, mode="r:*") as archive:
                while True:
                    if not self._time_ok():
                        return
                    info = archive.next()
                    if info is None:
                        break
                    raw_name = info.name
                    canonical, path_reason = canonical_member_path(raw_name)
                    declared = max(0, int(info.size))
                    reserve_reason = self._reserve_member(depth=depth, declared_bytes=declared, compressed_bytes=0)
                    if reserve_reason:
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.UNKNOWN, reason=reserve_reason, declared_bytes=declared)
                        return
                    if path_reason:
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=None, decision=StructuralDecision.REJECTED, reason=path_reason, declared_bytes=declared)
                        continue
                    assert canonical is not None
                    is_directory = info.isdir()
                    conflict = self._path_conflict(canonical, seen)
                    if conflict:
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.REJECTED, reason=conflict, declared_bytes=declared)
                        continue
                    if info.issym() or info.islnk():
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.REJECTED, reason="link_member", declared_bytes=declared)
                        continue
                    if not is_directory and not info.isreg():
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.REJECTED, reason="special_member", declared_bytes=declared)
                        continue
                    seen[canonical] = is_directory
                    if is_directory:
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.ACCEPTED, reason="directory", content_type="directory")
                        continue
                    if not self._is_nested_name(raw_name):
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.ACCEPTED, reason="regular_member", declared_bytes=declared, content_type="file")
                        continue
                    self._nested_archives += 1
                    if depth + 1 > self.limits.max_depth:
                        self._stop("depth_limit")
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.UNKNOWN, reason="depth_limit", declared_bytes=declared)
                        return
                    member_stream = archive.extractfile(info)
                    if member_stream is None:
                        self._stop("member_read_error")
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.UNKNOWN, reason="member_read_error", declared_bytes=declared)
                        return
                    payload, read_reason, actual = self._read_nested(lambda: member_stream, declared)
                    if read_reason:
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.UNKNOWN, reason=read_reason, declared_bytes=declared, actual_bytes=actual)
                        return
                    assert payload is not None
                    nested_type = self._detect_format(BytesIO(payload))
                    if nested_type is None:
                        self._stop("content_type_unknown")
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.UNKNOWN, reason="content_type_unknown", declared_bytes=declared, actual_bytes=actual)
                        return
                    if len(queue) >= self.limits.max_queue:
                        self._stop("queue_limit")
                        self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.UNKNOWN, reason="queue_limit", declared_bytes=declared, actual_bytes=actual, is_container=True, content_type=nested_type)
                        return
                    decision = self._decision(parent_decision_id=parent_id, depth=depth, raw_name=raw_name, canonical_name=canonical, decision=StructuralDecision.ACCEPTED, reason="nested_container", declared_bytes=declared, actual_bytes=actual, is_container=True, content_type=nested_type)
                    self._enqueue(queue, _QueuedArchive(payload, raw_name, depth + 1, decision.decision_id))
                    if not self._complete:
                        return
        except (tarfile.TarError, OSError, EOFError, RuntimeError):
            self._stop("parser_error")

    def inspect(self, source: str | Path | BinaryIO, *, display_name: str | None = None) -> StructuralReport:
        """Inspect one archive and its nested containers without extraction."""

        self._started = time.monotonic()
        self._started_cpu = time.process_time()
        name = display_name or (Path(source).name if isinstance(source, (str, Path)) else "<stream>")
        stream: BinaryIO | None = None
        close_stream = False
        try:
            if isinstance(source, (str, Path)):
                path = Path(source)
                if not path.exists() or not path.is_file():
                    self._stop("file_not_found")
                    self._decision(parent_decision_id=None, depth=0, raw_name=name, canonical_name=None, decision=StructuralDecision.UNKNOWN, reason="file_not_found")
                    return self._report(name)
                size = path.stat().st_size
                if size > self.limits.max_compressed_bytes:
                    self._stop("compressed_bytes_limit")
                    self._decision(parent_decision_id=None, depth=0, raw_name=name, canonical_name=None, decision=StructuralDecision.UNKNOWN, reason="compressed_bytes_limit", compressed_bytes=size)
                    return self._report(name)
                stream = path.open("rb")
                close_stream = True
            else:
                stream = source
                try:
                    position = stream.tell()
                    stream.seek(0, os.SEEK_END)
                    size = stream.tell()
                    stream.seek(position)
                except (AttributeError, OSError, ValueError):
                    size = 0
                if size > self.limits.max_compressed_bytes:
                    self._stop("compressed_bytes_limit")
                    self._decision(parent_decision_id=None, depth=0, raw_name=name, canonical_name=None, decision=StructuralDecision.UNKNOWN, reason="compressed_bytes_limit", compressed_bytes=size)
                    return self._report(name)
            # The physical source-size ceiling is checked above. The
            # cumulative counter accounts each inspected container member
            # once; initializing it with the root size would double-count
            # every root member and reject valid archives.
            queue: Deque[_QueuedArchive] = deque()
            fmt = self._detect_format(stream)
            if fmt == "zip":
                self._inspect_zip(stream, name=name, depth=0, parent_id=None, queue=queue)
            elif fmt == "tar":
                self._inspect_tar(stream, name=name, depth=0, parent_id=None, queue=queue)
            else:
                self._stop("unsupported_format")
                self._decision(parent_decision_id=None, depth=0, raw_name=name, canonical_name=None, decision=StructuralDecision.UNKNOWN, reason="unsupported_format", compressed_bytes=size)
                return self._report(name)
            while queue and self._complete:
                item = queue.popleft()
                nested_stream = BytesIO(item.payload)
                fmt = self._detect_format(nested_stream)
                nested_stream.seek(0)
                if fmt == "zip":
                    self._inspect_zip(nested_stream, name=item.display_name, depth=item.depth, parent_id=item.parent_decision_id, queue=queue)
                elif fmt == "tar":
                    self._inspect_tar(nested_stream, name=item.display_name, depth=item.depth, parent_id=item.parent_decision_id, queue=queue)
                else:
                    self._stop("content_type_unknown")
                if not self._time_ok():
                    break
            return self._report(name)
        finally:
            if close_stream and stream is not None:
                stream.close()

    def _report(self, name: str) -> StructuralReport:
        budget = self.snapshot()
        safe = self._complete and not self._unknown and not self._partial and not self._unsafe
        return StructuralReport.build(
            root_name=name,
            safe=safe,
            complete=self._complete,
            unknown=self._unknown,
            partial=self._partial,
            decisions=tuple(self._decisions),
            budget=budget,
            warnings=tuple(self._warnings),
            error=self._error,
        )


class ArchiveSafetyService:
    """Safe archive inspection with bomb detection."""

    def __init__(
        self,
        max_uncompressed_bytes: int = DEFAULT_MAX_TOTAL_UNCOMPRESSED_BYTES,
        max_compressed_bytes: int = DEFAULT_MAX_TOTAL_COMPRESSED_BYTES,
        max_members: int = DEFAULT_MAX_MEMBERS,
        max_nested_depth: int = DEFAULT_MAX_NESTED_DEPTH,
        max_compression_ratio: float = DEFAULT_MAX_COMPRESSION_RATIO,
        *,
        max_actual_bytes: int | None = None,
        max_inspection_seconds: float = DEFAULT_MAX_INSPECTION_SECONDS,
        max_cpu_seconds: float | None = None,
        max_temp_bytes: int = DEFAULT_MAX_TEMP_BYTES,
        max_inspection_queue: int = DEFAULT_MAX_INSPECTION_QUEUE,
    ):
        self.max_uncompressed_bytes = max_uncompressed_bytes
        self.max_compressed_bytes = max_compressed_bytes
        self.max_members = max_members
        self.max_nested_depth = max_nested_depth
        self.max_compression_ratio = max_compression_ratio
        self.max_actual_bytes = max_actual_bytes if max_actual_bytes is not None else max_uncompressed_bytes
        self.max_inspection_seconds = max_inspection_seconds
        self.max_cpu_seconds = max_cpu_seconds if max_cpu_seconds is not None else max_inspection_seconds
        self.max_temp_bytes = max_temp_bytes
        self.max_inspection_queue = max_inspection_queue

    def _inspection_limits(self, *, inspect_nested: bool) -> ArchiveBudgetLimits:
        """Build one cumulative budget from the service's phase policy."""

        return ArchiveBudgetLimits(
            max_depth=self.max_nested_depth if inspect_nested else 0,
            max_members=max(1, self.max_members),
            max_declared_bytes=max(1, self.max_uncompressed_bytes),
            max_actual_bytes=max(1, self.max_actual_bytes),
            max_compressed_bytes=max(1, self.max_compressed_bytes),
            max_compression_ratio=self.max_compression_ratio,
            max_elapsed_seconds=self.max_inspection_seconds,
            max_cpu_seconds=self.max_cpu_seconds,
            max_temp_bytes=max(1, self.max_temp_bytes),
            max_queue=max(1, self.max_inspection_queue),
        )

    def inspect_archive(
        self,
        archive_path: str | Path,
        *,
        inspect_nested: bool = True,
        limits: ArchiveBudgetLimits | None = None,
    ) -> StructuralReport:
        """Produce a cumulative, lineage-preserving structural report."""

        controller = ArchiveBudgetController(
            limits=limits or self._inspection_limits(inspect_nested=inspect_nested),
        )
        return controller.inspect(archive_path)

    def inspect_occurrence(
        self,
        source_root,
        occurrence,
        *,
        source_access: SourceAccessService | None = None,
        inspect_nested: bool = True,
        limits: ArchiveBudgetLimits | None = None,
    ) -> StructuralReport:
        """Inspect an accepted source occurrence through source authority."""

        controller = ArchiveBudgetController(
            limits=limits or self._inspection_limits(inspect_nested=inspect_nested),
        )
        service = source_access or SourceAccessService()
        handle: SourceAccessHandle | None = None
        try:
            handle = service.open_occurrence(source_root, occurrence)
            return controller.inspect(handle, display_name=occurrence.relative_path)
        except SourceAccessError as exc:
            return controller.failure_report(
                getattr(occurrence, "relative_path", "<occurrence>"),
                "source_access_failed",
                error=exc.code.value,
            )
        finally:
            if handle is not None:
                handle.close()

    def assess_archive(self, archive_path: str | Path) -> ArchiveSafetyReport:
        """Assess archive safety without extraction.

        Works with ZIP and TAR formats. Does NOT extract content.
        """
        path = Path(archive_path)

        if not path.exists():
            return ArchiveSafetyReport(
                safe=False,
                total_compressed_bytes=0,
                total_uncompressed_bytes=0,
                member_count=0,
                max_compression_ratio=0,
                nested_archive_count=0,
                suspicious_patterns=["file_not_found"],
                error=f"File not found: {archive_path}",
            )

        # Check compressed size limit
        compressed_size = path.stat().st_size
        if compressed_size > self.max_compressed_bytes:
            return ArchiveSafetyReport(
                safe=False,
                total_compressed_bytes=compressed_size,
                total_uncompressed_bytes=0,
                member_count=0,
                max_compression_ratio=0,
                nested_archive_count=0,
                suspicious_patterns=["compressed_size_limit_exceeded"],
                error=f"Archive compressed size {compressed_size} exceeds limit {self.max_compressed_bytes}",
            )

        ext = self.get_extension(path.name)

        if ext == ".zip":
            return self._assess_zip(path)
        elif ext in {".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz"}:
            return self._assess_tarball(path)
        else:
            return ArchiveSafetyReport(
                safe=False,
                total_compressed_bytes=compressed_size,
                total_uncompressed_bytes=0,
                member_count=0,
                max_compression_ratio=0,
                nested_archive_count=0,
                suspicious_patterns=["unsupported_format"],
                error=f"Unsupported archive format: {ext}",
            )

    def assess_occurrence(
        self,
        source_root,
        occurrence,
        *,
        source_access: SourceAccessService | None = None,
    ) -> ArchiveSafetyReport:
        """Assess an accepted occurrence through the source-read authority."""

        service = source_access or SourceAccessService()
        handle: SourceAccessHandle | None = None
        try:
            handle = service.open_occurrence(source_root, occurrence)
            return self._assess_stream(handle, occurrence.relative_path, handle.opened_stat.st_size)
        except SourceAccessError as exc:
            return ArchiveSafetyReport(
                safe=False,
                total_compressed_bytes=0,
                total_uncompressed_bytes=0,
                member_count=0,
                max_compression_ratio=0,
                nested_archive_count=0,
                suspicious_patterns=["source_access_failed"],
                error=exc.code.value,
            )
        finally:
            if handle is not None:
                handle.close()

    def _assess_stream(self, stream: BinaryIO, display_name: str, compressed_size: int) -> ArchiveSafetyReport:
        """Assess a mediated seekable source stream without reopening a path."""

        ext = self.get_extension(display_name)
        if compressed_size > self.max_compressed_bytes:
            return ArchiveSafetyReport(
                safe=False,
                total_compressed_bytes=compressed_size,
                total_uncompressed_bytes=0,
                member_count=0,
                max_compression_ratio=0,
                nested_archive_count=0,
                suspicious_patterns=["compressed_size_limit_exceeded"],
                error=f"Archive compressed size exceeds limit {self.max_compressed_bytes}",
            )
        if ext == ".zip":
            return self._assess_zip(stream, display_name=display_name, compressed_size=compressed_size)
        if ext in {".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz"}:
            return self._assess_tarball(stream, display_name=display_name, compressed_size=compressed_size)
        return ArchiveSafetyReport(
            safe=False,
            total_compressed_bytes=compressed_size,
            total_uncompressed_bytes=0,
            member_count=0,
            max_compression_ratio=0,
            nested_archive_count=0,
            suspicious_patterns=["unsupported_format"],
            error=f"Unsupported archive format: {ext}",
        )

    def _assess_zip(
        self,
        path: Path | BinaryIO,
        *,
        display_name: str | None = None,
        compressed_size: int | None = None,
    ) -> ArchiveSafetyReport:
        """Assess ZIP archive."""
        size = compressed_size if compressed_size is not None else Path(path).stat().st_size
        total_compressed = 0
        total_uncompressed = 0
        max_ratio = 0.0
        nested_count = 0
        suspicious: list[str] = []
        member_count = 0

        try:
            with zipfile.ZipFile(path, "r") as zf:
                for member in zf.infolist():
                    member_count += 1
                    total_compressed += member.compress_size
                    total_uncompressed += member.file_size

                    if member_count > self.max_members:
                        return ArchiveSafetyReport(
                            safe=False,
                            total_compressed_bytes=total_compressed,
                            total_uncompressed_bytes=total_uncompressed,
                            member_count=member_count,
                            max_compression_ratio=max_ratio,
                            nested_archive_count=nested_count,
                            suspicious_patterns=["too_many_members"],
                        )

                    if member.compress_size > 0:
                        ratio = member.file_size / member.compress_size
                        max_ratio = max(max_ratio, ratio)

                    ext = self.get_extension(member.filename)
                    if ext in NESTED_ARCHIVE_EXTENSIONS:
                        nested_count += 1

                    for pattern in SUSPICIOUS_PATTERNS:
                        if pattern in member.filename:
                            suspicious.append(f"member:{pattern}")
        except zipfile.BadZipFile as exc:
            return ArchiveSafetyReport(
                safe=False,
                total_compressed_bytes=size,
                total_uncompressed_bytes=0,
                member_count=0,
                max_compression_ratio=0,
                nested_archive_count=0,
                suspicious_patterns=["bad_zip_format"],
                error=str(exc),
            )

        safe = (
            total_uncompressed <= self.max_uncompressed_bytes
            and total_compressed <= self.max_compressed_bytes
            and member_count <= self.max_members
            and max_ratio <= self.max_compression_ratio
            and not suspicious  # Suspicious patterns => unsafe
        )

        return ArchiveSafetyReport(
            safe=safe,
            total_compressed_bytes=total_compressed,
            total_uncompressed_bytes=total_uncompressed,
            member_count=member_count,
            max_compression_ratio=round(max_ratio, 2),
            nested_archive_count=nested_count,
            suspicious_patterns=suspicious,
        )

    def _assess_tarball(
        self,
        path: Path | BinaryIO,
        *,
        display_name: str | None = None,
        compressed_size: int | None = None,
    ) -> ArchiveSafetyReport:
        """Assess TAR archive."""
        size = compressed_size if compressed_size is not None else Path(path).stat().st_size
        total_uncompressed = 0
        nested_count = 0
        suspicious: list[str] = []
        member_count = 0

        try:
            if isinstance(path, Path):
                archive = tarfile.open(path, "r:*")
            else:
                archive = tarfile.open(fileobj=path, mode="r:*")
            with archive as tf:
                for member in tf.getmembers():
                    member_count += 1
                    total_uncompressed += member.size

                    if member_count > self.max_members:
                        return ArchiveSafetyReport(
                            safe=False,
                            total_compressed_bytes=size,
                            total_uncompressed_bytes=total_uncompressed,
                            member_count=member_count,
                            max_compression_ratio=0,
                            nested_archive_count=nested_count,
                            suspicious_patterns=["too_many_members"],
                        )

                    ext = self.get_extension(member.name)
                    if ext in NESTED_ARCHIVE_EXTENSIONS:
                        nested_count += 1

                    for pattern in SUSPICIOUS_PATTERNS:
                        if pattern in member.name:
                            suspicious.append(f"member:{pattern}")
        except tarfile.TarError as exc:
            return ArchiveSafetyReport(
                safe=False,
                total_compressed_bytes=size,
                total_uncompressed_bytes=0,
                member_count=0,
                max_compression_ratio=0,
                nested_archive_count=0,
                suspicious_patterns=["bad_tar_format"],
                error=str(exc),
            )

        safe = (
            total_uncompressed <= self.max_uncompressed_bytes
            and member_count <= self.max_members
            and not suspicious  # Suspicious patterns => unsafe
        )

        return ArchiveSafetyReport(
            safe=safe,
            total_compressed_bytes=size,
            total_uncompressed_bytes=total_uncompressed,
            member_count=member_count,
            max_compression_ratio=0,
            nested_archive_count=nested_count,
            suspicious_patterns=suspicious,
        )

    @staticmethod
    def get_extension(filename: str) -> str:
        """Get file extension, handling compound extensions."""
        name_lower = filename.lower()
        for compound in (".tar.gz", ".tar.bz2", ".tar.xz"):
            if name_lower.endswith(compound):
                return compound
        return Path(filename).suffix.lower()


class BudgetedArchiveSafetyService:
    """Async archive adapter that binds local bomb guards to a scoped budget."""

    def __init__(self, service: ArchiveSafetyService, budget_handle: ResourceBudgetHandle) -> None:
        if not isinstance(service, ArchiveSafetyService):
            raise TypeError("service must be an ArchiveSafetyService")
        if not isinstance(budget_handle, ResourceBudgetHandle):
            raise TypeError("budget_handle must be a ResourceBudgetHandle")
        self._service = service
        self._budget_handle = budget_handle

    async def inspect_archive(
        self,
        archive_path: str | Path,
        *,
        inspect_nested: bool = True,
        limits: ArchiveBudgetLimits | None = None,
        budget_idempotency_key: str | None = None,
    ) -> StructuralReport:
        effective_limits = limits or self._service._inspection_limits(inspect_nested=inspect_nested)
        identity = Path(archive_path).name
        key = budget_idempotency_key or f"archive:{document_digest({'operation': 'inspect_archive', 'identity': identity, 'limits': effective_limits.__dict__})}"
        return await self._run(
            lambda: asyncio.to_thread(
                self._service.inspect_archive,
                archive_path,
                inspect_nested=inspect_nested,
                limits=effective_limits,
            ),
            limits=effective_limits,
            idempotency_key=key,
        )

    async def inspect_occurrence(
        self,
        source_root,
        occurrence,
        *,
        inspect_nested: bool = True,
        limits: ArchiveBudgetLimits | None = None,
        budget_idempotency_key: str | None = None,
    ) -> StructuralReport:
        effective_limits = limits or self._service._inspection_limits(inspect_nested=inspect_nested)
        identity = getattr(occurrence, "occurrence_id", "occurrence")
        key = budget_idempotency_key or f"archive:{document_digest({'operation': 'inspect_occurrence', 'identity': identity, 'limits': effective_limits.__dict__})}"
        return await self._run(
            lambda: asyncio.to_thread(
                self._service.inspect_occurrence,
                source_root,
                occurrence,
                inspect_nested=inspect_nested,
                limits=effective_limits,
            ),
            limits=effective_limits,
            idempotency_key=key,
        )

    async def _run(self, operation, *, limits: ArchiveBudgetLimits, idempotency_key: str) -> StructuralReport:
        decision = await self._budget_handle.reserve(
            {
                "bytes_read": float(limits.max_actual_bytes + limits.max_compressed_bytes),
                "cpu_seconds": float(limits.max_cpu_seconds),
                "wall_seconds": float(limits.max_elapsed_seconds),
                "temp_bytes": float(limits.max_temp_bytes),
                "files": float(limits.max_members),
            },
            idempotency_key=idempotency_key,
            ttl_seconds=max(1, min(7 * 24 * 60 * 60, int(limits.max_elapsed_seconds) + 60)),
        )
        if not decision.allowed or decision.reservation_id is None:
            raise RuntimeError(f"archive resource budget rejected: {decision.code}")
        try:
            report = await operation()
            snapshot = report.budget
            committed = await self._budget_handle.commit(
                decision.reservation_id,
                {
                    "bytes_read": float(snapshot.actual_bytes + snapshot.compressed_bytes),
                    "cpu_seconds": float(snapshot.cpu_seconds),
                    "wall_seconds": float(snapshot.elapsed_seconds),
                    "temp_bytes": float(snapshot.temp_bytes_peak),
                    "files": float(snapshot.members),
                },
            )
            if committed.status == "usage_exceeded":
                raise RuntimeError("archive resource budget usage exceeded")
            return report
        except BaseException:
            await self._budget_handle.release(decision.reservation_id)
            raise


class ArchiveMaterializer:
    """Extract archive streams into mediated attempt-owned workspace paths."""

    def __init__(self, safety: ArchiveSafetyService | None = None) -> None:
        self._safety = safety or ArchiveSafetyService()

    def extract_occurrence(
        self,
        source_root,
        occurrence,
        destination: WorkspacePath,
        *,
        source_access: SourceAccessService | None = None,
        allow_overwrite: bool = False,
        max_workspace_bytes: int | None = None,
    ) -> int:
        service = source_access or SourceAccessService()
        handle: SourceAccessHandle | None = None
        try:
            handle = service.open_occurrence(source_root, occurrence)
            return self.extract_stream(
                handle,
                occurrence.relative_path,
                destination,
                allow_overwrite=allow_overwrite,
                max_workspace_bytes=max_workspace_bytes,
            )
        finally:
            if handle is not None:
                handle.close()

    def extract_archive(
        self,
        archive_path: str | Path,
        destination: WorkspacePath | Path,
        *,
        allow_overwrite: bool = False,
        max_workspace_bytes: int | None = None,
    ) -> int:
        """Compatibility adapter for explicitly legacy path callers."""

        if isinstance(destination, WorkspacePath):
            destination.ensure_directory()
            destination_path = destination
        else:
            destination.mkdir(parents=True, exist_ok=True, mode=0o700)
            destination_path = destination
        with Path(archive_path).open("rb") as stream:
            return self.extract_stream(
                stream,
                Path(archive_path).name,
                destination_path,
                allow_overwrite=allow_overwrite,
                max_workspace_bytes=max_workspace_bytes,
            )

    def extract_stream(
        self,
        stream: BinaryIO,
        archive_name: str,
        destination: WorkspacePath | Path,
        *,
        allow_overwrite: bool = False,
        max_workspace_bytes: int | None = None,
    ) -> int:
        """Materialize only regular members through a contained write helper."""

        destination_path = destination.path if isinstance(destination, WorkspacePath) else destination
        if isinstance(destination, WorkspacePath):
            destination.ensure_directory()
        else:
            destination_path.mkdir(parents=True, exist_ok=True, mode=0o700)
        extension = ArchiveSafetyService.get_extension(archive_name.lower())
        extracted = 0

        def enforce_budget() -> None:
            if max_workspace_bytes is None:
                return
            used = 0
            for base, directories, files in os.walk(destination_path, topdown=True, followlinks=False):
                directories[:] = [name for name in directories if not (Path(base) / name).is_symlink()]
                for name in files:
                    candidate = Path(base) / name
                    metadata = candidate.stat(follow_symlinks=False)
                    if stat.S_ISREG(metadata.st_mode):
                        used += metadata.st_size
            if used > max_workspace_bytes:
                raise ValueError(f"extraction workspace budget exceeded: {used}/{max_workspace_bytes} bytes")

        def target_for(member_name: str) -> WorkspacePath | Path | None:
            normalized_name = member_name.rstrip("/\\")
            if not normalized_name:
                return None
            if isinstance(destination, WorkspacePath):
                try:
                    return destination.workspace.child(f"{destination.relative_path}/{normalized_name}")
                except WorkspacePathError:
                    return None
            candidate = destination_path / normalized_name
            if any(component in {"..", ""} for component in normalized_name.replace("\\", "/").split("/")):
                return None
            try:
                candidate.resolve(strict=False).relative_to(destination_path.resolve(strict=False))
            except ValueError:
                return None
            return candidate

        def ensure_directory(target: WorkspacePath | Path) -> None:
            if isinstance(target, WorkspacePath):
                target.ensure_directory()
                return
            if target.is_symlink():
                raise ValueError("archive member directory is a symbolic link")
            target.mkdir(parents=True, exist_ok=True, mode=0o700)
            target.chmod(0o700)

        def write_file(target: WorkspacePath | Path, source: BinaryIO) -> bool:
            target_path = target.path if isinstance(target, WorkspacePath) else target
            if isinstance(target, WorkspacePath):
                target.ensure_parent()
                if target_path.is_symlink():
                    raise ValueError("archive member target is a symbolic link")
            else:
                target_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                if target_path.is_symlink():
                    raise ValueError("archive member target is a symbolic link")
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_CLOEXEC", 0)
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            if not allow_overwrite:
                flags |= os.O_EXCL
            try:
                descriptor = os.open(target_path, flags, 0o600)
            except FileExistsError:
                return False
            try:
                with os.fdopen(descriptor, "wb", closefd=True) as output:
                    shutil.copyfileobj(source, output, length=1024 * 1024)
                    output.flush()
                    os.fsync(output.fileno())
                target_path.chmod(0o600)
            except BaseException:
                try:
                    target_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            return True

        if extension == ".zip":
            with zipfile.ZipFile(stream, "r") as archive:
                for info in archive.infolist():
                    target = target_for(info.filename)
                    if target is None:
                        logger.warning("Skipping unsafe archive member")
                        continue
                    mode = (info.external_attr >> 16) & 0xFFFF
                    if stat.S_ISLNK(mode):
                        logger.warning("Skipping archive link member")
                        continue
                    if info.is_dir():
                        ensure_directory(target)
                        continue
                    with archive.open(info, "r") as member_stream:
                        if write_file(target, member_stream):
                            extracted += 1
                    enforce_budget()
        elif extension in {".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz"}:
            with tarfile.open(fileobj=stream, mode="r:*") as archive:
                for info in archive.getmembers():
                    target = target_for(info.name)
                    if target is None:
                        logger.warning("Skipping unsafe archive member")
                        continue
                    if info.issym() or info.islnk() or not (info.isdir() or info.isfile()):
                        logger.warning("Skipping archive link or special member")
                        continue
                    if info.isdir():
                        ensure_directory(target)
                        continue
                    member_stream = archive.extractfile(info)
                    if member_stream is None:
                        continue
                    with member_stream:
                        if write_file(target, member_stream):
                            extracted += 1
                    enforce_budget()
        return extracted


def extract_manifest(
    archive_path: str | Path,
    safe_only: bool = True,
) -> list[ArchiveMember]:
    """Extract a manifest of archive members without extracting content.

    If safe_only is True, only returns the manifest if the archive passes
    safety assessment.
    """
    path = Path(archive_path)
    service = ArchiveSafetyService()

    if safe_only:
        report = service.assess_archive(path)
        if not report.safe:
            return []

    ext = ArchiveSafetyService.get_extension(path.name)
    members: list[ArchiveMember] = []

    if ext == ".zip":
        with zipfile.ZipFile(path, "r") as zf:
            for info in zf.infolist():
                members.append(ArchiveMember(
                    filename=info.filename,
                    compressed_size=info.compress_size,
                    uncompressed_size=info.file_size,
                    is_dir=info.is_dir(),
                    is_symlink=False,
                    extension=Path(info.filename).suffix.lower(),
                ))
    elif ext in {".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz"}:
        with tarfile.open(path, "r:*") as tf:
            for member in tf.getmembers():
                members.append(ArchiveMember(
                    filename=member.name,
                    compressed_size=0,  # TAR doesn't track compressed size per-member
                    uncompressed_size=member.size,
                    is_dir=member.isdir(),
                    is_symlink=member.issym() or member.islnk(),
                    extension=Path(member.name).suffix.lower(),
                ))

    return members


def extract_manifest_occurrence(
    source_root,
    occurrence,
    *,
    source_access: SourceAccessService | None = None,
    safe_only: bool = True,
) -> list[ArchiveMember]:
    """Return an archive manifest from an accepted source occurrence."""

    service = source_access or SourceAccessService()
    safety = ArchiveSafetyService()
    if safe_only and not safety.assess_occurrence(source_root, occurrence, source_access=service).safe:
        return []
    handle = service.open_occurrence(source_root, occurrence)
    try:
        extension = ArchiveSafetyService.get_extension(occurrence.relative_path)
        members: list[ArchiveMember] = []
        if extension == ".zip":
            with zipfile.ZipFile(handle, "r") as archive:
                for info in archive.infolist():
                    members.append(ArchiveMember(
                        filename=info.filename,
                        compressed_size=info.compress_size,
                        uncompressed_size=info.file_size,
                        is_dir=info.is_dir(),
                        is_symlink=False,
                        extension=Path(info.filename).suffix.lower(),
                    ))
        elif extension in {".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz"}:
            with tarfile.open(fileobj=handle, mode="r:*") as archive:
                for info in archive.getmembers():
                    members.append(ArchiveMember(
                        filename=info.name,
                        compressed_size=0,
                        uncompressed_size=info.size,
                        is_dir=info.isdir(),
                        is_symlink=info.issym() or info.islnk(),
                        extension=Path(info.name).suffix.lower(),
                    ))
        return members
    finally:
        handle.close()


__all__ = [
    "ArchiveBudgetController",
    "ArchiveBudgetLimits",
    "BudgetedArchiveSafetyService",
    "ArchiveMaterializer",
    "ArchiveMember",
    "ArchiveSafetyReport",
    "ArchiveSafetyService",
    "extract_manifest",
    "extract_manifest_occurrence",
]
