"""Bounded, sanitized, and no-replace diagnostic bundle collection.

The builder is intentionally read-only with respect to ATLAS state.  It
collects allowlisted projections, redacts them before serialization, writes a
fixed-layout ZIP archive, and publishes it with same-directory hard-link
no-replace semantics.  Raw artifact bytes, unrestricted environment values,
logs, plugin execution, and external commands are never part of collection.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import platform
import stat
import tempfile
import asyncio
import zipfile
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atlas import __version__
from atlas.models.contracts import aware_utc
from atlas.persistence.base import StateStore
from atlas.status.health import HealthEvaluator
from atlas.status.projection import StatusProjection
from atlas.status.service import StatusService
from atlas.telemetry.redaction import REDACTION_SCHEMA_VERSION, Redactor


DIAGNOSTIC_BUNDLE_SCHEMA_VERSION = "atlas-diagnostic-bundle/v1"
DIAGNOSTIC_MANIFEST_SCHEMA_VERSION = "atlas-diagnostic-manifest/v1"
_MANIFEST_NAME = "manifest.json"
_MAX_MANIFEST_BYTES = 1024 * 1024
_MAX_ARCHIVE_ENTRIES = 64
_FIXED_ZIP_TIME = (1980, 1, 1, 0, 0, 0)


class DiagnosticBundleError(RuntimeError):
    """A diagnostic request was rejected without changing lifecycle state."""

    def __init__(self, code: str, message: str = "diagnostic bundle request rejected") -> None:
        self.code = code
        super().__init__(message)


def _canonical_json(value: Mapping[str, Any]) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _safe_archive_name(name: object) -> str:
    if not isinstance(name, str) or not name or len(name) > 128:
        raise DiagnosticBundleError("invalid_archive_name")
    path = Path(name)
    if path.is_absolute() or "\\" in name or any(part in {"", ".", ".."} for part in path.parts):
        raise DiagnosticBundleError("unsafe_archive_name")
    if "/" in name and any(part in {"", ".", ".."} for part in name.split("/")):
        raise DiagnosticBundleError("unsafe_archive_name")
    return name


def _reject_symlink_components(path: Path) -> None:
    current = Path(path.anchor)
    for component in path.parts[1:]:
        current /= component
        try:
            if stat.S_ISLNK(os.lstat(current).st_mode):
                raise DiagnosticBundleError("symlinked_output_path")
        except FileNotFoundError:
            continue


def _validate_destination(destination: str | Path) -> Path:
    path = Path(destination).expanduser().absolute()
    _reject_symlink_components(path.parent)
    if not path.parent.is_dir():
        raise DiagnosticBundleError("missing_output_parent")
    parent_mode = stat.S_IMODE(os.stat(path.parent).st_mode)
    if parent_mode & 0o002 and not parent_mode & stat.S_ISVTX:
        raise DiagnosticBundleError("insecure_output_parent")
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return path
    if stat.S_ISLNK(info.st_mode):
        raise DiagnosticBundleError("symlinked_output_path")
    raise DiagnosticBundleError("destination_exists")


def _zip_info(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=_FIXED_ZIP_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = (0o600 & 0xFFFF) << 16
    return info


@dataclass(frozen=True)
class DiagnosticBundleVerification:
    """Manifest and archive verification result without exposing payloads."""

    valid: bool
    reason_code: str
    manifest_digest: str | None = None
    file_count: int = 0
    omissions: tuple[str, ...] = ()
    degraded_collectors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "reason_code": self.reason_code,
            "manifest_digest": self.manifest_digest,
            "file_count": self.file_count,
            "omissions": list(self.omissions),
            "degraded_collectors": list(self.degraded_collectors),
        }


@dataclass(frozen=True)
class DiagnosticBundleResult:
    """Published bundle identity and verification facts."""

    path: str
    bundle_sha256: str
    manifest_digest: str
    file_count: int
    omissions: tuple[str, ...]
    degraded_collectors: tuple[str, ...]
    verification: DiagnosticBundleVerification

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "bundle_sha256": self.bundle_sha256,
            "manifest_digest": self.manifest_digest,
            "file_count": self.file_count,
            "omissions": list(self.omissions),
            "degraded_collectors": list(self.degraded_collectors),
            "verification": self.verification.to_dict(),
        }


Collector = Callable[[], Awaitable[Mapping[str, Any]] | Mapping[str, Any]]


class DiagnosticBundleBuilder:
    """Collect and publish one sanitized diagnostic bundle."""

    def __init__(
        self,
        state_store: StateStore,
        *,
        health_evaluator: HealthEvaluator | None = None,
        redactor: Redactor | None = None,
        clock: Callable[[], datetime] | None = None,
        max_collectors: int = 16,
        max_file_bytes: int = 256 * 1024,
        max_bundle_bytes: int = 2 * 1024 * 1024,
        max_jobs: int = 32,
        collector_timeout_seconds: float = 5.0,
    ) -> None:
        self._state_store = state_store
        self._redactor = redactor or Redactor()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._health = health_evaluator or HealthEvaluator(
            state_store,
            clock=self._clock,
            redactor=self._redactor,
        )
        for name, value, maximum in (
            ("max_collectors", max_collectors, 64),
            ("max_file_bytes", max_file_bytes, 16 * 1024 * 1024),
            ("max_bundle_bytes", max_bundle_bytes, 64 * 1024 * 1024),
            ("max_jobs", max_jobs, 1000),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= maximum:
                raise ValueError(f"{name} must be between 1 and {maximum}")
        self._max_collectors = max_collectors
        self._max_file_bytes = max_file_bytes
        self._max_bundle_bytes = max_bundle_bytes
        self._max_jobs = max_jobs
        if (
            isinstance(collector_timeout_seconds, bool)
            or not isinstance(collector_timeout_seconds, (int, float))
            or not 0.01 <= float(collector_timeout_seconds) <= 60.0
        ):
            raise ValueError("collector_timeout_seconds must be between 0.01 and 60")
        self._collector_timeout_seconds = float(collector_timeout_seconds)

    async def build(
        self,
        destination: str | Path,
        *,
        job_id: str | None = None,
    ) -> DiagnosticBundleResult:
        """Build, verify, and publish a bundle using no-replace semantics."""

        output = _validate_destination(destination)
        if job_id is not None and (not isinstance(job_id, str) or not job_id or len(job_id) > 256 or "\x00" in job_id):
            raise DiagnosticBundleError("invalid_job_id")

        payloads, omissions, degraded = await self._collect(job_id=job_id)
        created_at = aware_utc(self._clock(), field_name="diagnostic.created_at").isoformat()
        file_entries: list[dict[str, Any]] = []
        for name in sorted(payloads):
            encoded = payloads[name]
            file_entries.append(
                {
                    "name": _safe_archive_name(name),
                    "size_bytes": len(encoded),
                    "sha256": _sha256_bytes(encoded),
                    "schema_version": self._payload_schema(payloads[name]),
                }
            )
        manifest_body: dict[str, Any] = {
            "manifest_schema_version": DIAGNOSTIC_MANIFEST_SCHEMA_VERSION,
            "bundle_schema_version": DIAGNOSTIC_BUNDLE_SCHEMA_VERSION,
            "created_at": created_at,
            "redaction_policy_version": REDACTION_SCHEMA_VERSION,
            "files": file_entries,
            "omissions": omissions,
            "degraded_collectors": degraded,
            "collector_limit": self._max_collectors,
            "collector_timeout_seconds": self._collector_timeout_seconds,
            "file_size_limit_bytes": self._max_file_bytes,
            "raw_artifacts_included": False,
        }
        manifest = {
            **manifest_body,
            "manifest_digest": _sha256_bytes(_canonical_json(manifest_body)),
        }
        manifest_bytes = _canonical_json(manifest)
        if len(manifest_bytes) > _MAX_MANIFEST_BYTES:
            raise DiagnosticBundleError("manifest_too_large")

        fd, temporary_name = tempfile.mkstemp(
            prefix=f".{output.name}.",
            suffix=".tmp",
            dir=str(output.parent),
        )
        temporary = Path(temporary_name)
        published = False
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                with zipfile.ZipFile(handle, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
                    for name in sorted(payloads):
                        archive.writestr(_zip_info(name), payloads[name])
                    archive.writestr(_zip_info(_MANIFEST_NAME), manifest_bytes)
                handle.flush()
                os.fsync(handle.fileno())
            if temporary.stat().st_size > self._max_bundle_bytes:
                raise DiagnosticBundleError("bundle_too_large")
            verification = verify_diagnostic_bundle(temporary)
            if not verification.valid:
                raise DiagnosticBundleError("bundle_verification_failed")
            try:
                os.link(temporary, output)
            except FileExistsError as exc:
                raise DiagnosticBundleError("destination_exists") from exc
            published = True
            os.unlink(temporary)
            temporary = Path("")
            directory_fd = os.open(output.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except DiagnosticBundleError:
            raise
        except (OSError, zipfile.BadZipFile, ValueError) as exc:
            raise DiagnosticBundleError("bundle_write_failed") from exc
        finally:
            if fd >= 0:
                os.close(fd)
            if not published and temporary.name:
                try:
                    temporary.unlink()
                except FileNotFoundError:
                    pass

        final_verification = verify_diagnostic_bundle(output)
        if not final_verification.valid:
            raise DiagnosticBundleError("published_bundle_verification_failed")
        return DiagnosticBundleResult(
            path=str(output),
            bundle_sha256=_sha256_file(output),
            manifest_digest=manifest["manifest_digest"],
            file_count=len(payloads),
            omissions=tuple(item["collector"] for item in omissions),
            degraded_collectors=tuple(degraded),
            verification=final_verification,
        )

    async def _collect(self, *, job_id: str | None) -> tuple[dict[str, bytes], list[dict[str, Any]], list[str]]:
        payloads: dict[str, bytes] = {}
        omissions: list[dict[str, Any]] = []
        degraded: list[str] = []

        collectors: tuple[tuple[str, Collector], ...] = (
            ("health", self._collect_health),
            ("schema", self._collect_schema),
            ("runtime", self._collect_runtime),
            ("status", lambda: self._collect_status(job_id=job_id)),
            ("evidence", lambda: self._collect_evidence(job_id=job_id)),
            ("policy", self._collect_policy),
        )
        for collector_name, collector in collectors[: self._max_collectors]:
            try:
                value = collector()
                if inspect.isawaitable(value):
                    value = await asyncio.wait_for(value, timeout=self._collector_timeout_seconds)
                if not isinstance(value, Mapping):
                    raise TypeError("collector did not return a mapping")
                sanitized = self._redactor.redact_value(value, field_name="diagnostic_document")
                if not isinstance(sanitized, dict):
                    raise TypeError("collector result was not JSON-shaped")
                encoded = _canonical_json(sanitized)
                if len(encoded) > self._max_file_bytes:
                    raise DiagnosticBundleError("collector_output_too_large")
                payloads[f"{collector_name}.json"] = encoded
            except Exception as exc:
                degraded.append(collector_name)
                omission: dict[str, Any] = {
                    "collector": collector_name,
                    "reason_code": "collector_failed",
                    "recovery_action": "preserve the bundle and inspect the named dependency before retrying",
                }
                if isinstance(exc, DiagnosticBundleError) and exc.code == "collector_output_too_large":
                    omission["reason_code"] = "collector_output_too_large"
                elif isinstance(exc, TimeoutError):
                    omission["reason_code"] = "collector_timeout"
                else:
                    omission["exception_type"] = f"{type(exc).__module__}.{type(exc).__qualname__}"
                    omission["exception_digest"] = hashlib.sha256(
                        (str(exc) or type(exc).__name__).encode("utf-8", errors="replace")
                    ).hexdigest()
                omissions.append(omission)

        omissions_bytes = _canonical_json(
            {
                "schema_version": "atlas-diagnostic-omissions/v1",
                "omissions": omissions,
                "degraded_collectors": degraded,
            }
        )
        if len(omissions_bytes) > self._max_file_bytes:
            raise DiagnosticBundleError("omissions_too_large")
        payloads["omissions.json"] = omissions_bytes
        return payloads, omissions, degraded

    async def _collect_health(self) -> Mapping[str, Any]:
        return self._health_result(await self._health.evaluate())

    async def _collect_schema(self) -> Mapping[str, Any]:
        capabilities = self._state_store.capabilities
        return {
            "schema_version": "atlas-diagnostic-schema/v1",
            "backend": str(getattr(capabilities, "backend", "unknown")),
            "migration_version": str(getattr(capabilities, "schema_version", "unknown")),
            "schema_fingerprint": str(getattr(capabilities, "schema_fingerprint", "unknown")),
            "supports_transactions": bool(getattr(capabilities, "supports_transactions", False)),
            "isolation": str(getattr(capabilities, "isolation", "unknown")),
            "foreign_keys": bool(getattr(capabilities, "foreign_keys", False)),
        }

    async def _collect_runtime(self) -> Mapping[str, Any]:
        return {
            "schema_version": "atlas-diagnostic-runtime/v1",
            "atlas_version": __version__,
            "python_major": os.sys.version_info.major,
            "python_minor": os.sys.version_info.minor,
            "platform": platform.system(),
            "architecture": platform.machine(),
            "external_commands_executed": False,
            "plugins_executed": False,
        }

    async def _collect_status(self, *, job_id: str | None) -> Mapping[str, Any]:
        service = StatusService(
            self._state_store,
            projection=StatusProjection(self._state_store, clock=self._clock),
        )
        if job_id is not None:
            status = await service.get_job(job_id)
            if status is None:
                return {
                    "schema_version": "atlas-diagnostic-status/v1",
                    "selected_job": True,
                    "found": False,
                }
            payload = status.to_dict()
            payload.pop("projected_at", None)
            payload.pop("projection_digest", None)
            payload["schema_version"] = "atlas-diagnostic-status/v1"
            payload["selected_job"] = True
            return payload

        page = await service.list_jobs_page(limit=self._max_jobs)
        jobs: list[dict[str, Any]] = []
        for status in page.items:
            payload = status.to_dict()
            payload.pop("projected_at", None)
            payload.pop("projection_digest", None)
            jobs.append(payload)
        return {
            "schema_version": "atlas-diagnostic-status/v1",
            "selected_job": False,
            "job_count": len(jobs),
            "has_more": page.next_cursor is not None,
            "jobs": jobs,
        }

    async def _collect_evidence(self, *, job_id: str | None) -> Mapping[str, Any]:
        return {
            "schema_version": "atlas-diagnostic-evidence/v1",
            "source": "canonical_status_projection",
            "selected_job": job_id is not None,
            "raw_content_included": False,
            "references_are_bounded": True,
        }

    async def _collect_policy(self) -> Mapping[str, Any]:
        policy = self._redactor.policy
        return {
            "schema_version": "atlas-diagnostic-policy/v1",
            "redaction_policy_version": policy.schema_version,
            "max_string_length": policy.max_string_length,
            "max_depth": policy.max_depth,
            "max_collection_items": policy.max_collection_items,
            "raw_artifacts_included": False,
            "environment_included": False,
            "logs_included": False,
            "external_commands_allowed": False,
        }

    @staticmethod
    def _health_result(report: Any) -> Mapping[str, Any]:
        return {
            "schema_version": "atlas-diagnostic-health/v1",
            **report.to_dict(),
        }

    @staticmethod
    def _payload_schema(encoded: bytes) -> str:
        try:
            payload = json.loads(encoded.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return "unknown"
        value = payload.get("schema_version") if isinstance(payload, dict) else None
        return value if isinstance(value, str) else "unknown"


def verify_diagnostic_bundle(path: str | Path) -> DiagnosticBundleVerification:
    """Verify archive safety, manifest digest, and every listed file hash."""

    candidate = Path(path).expanduser()
    try:
        info = os.lstat(candidate)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            return DiagnosticBundleVerification(False, "invalid_bundle_path")
        if info.st_size <= 0:
            return DiagnosticBundleVerification(False, "empty_bundle")
        with zipfile.ZipFile(candidate, "r") as archive:
            infos = archive.infolist()
            names = [info.filename for info in infos]
            if len(names) > _MAX_ARCHIVE_ENTRIES or len(names) != len(set(names)):
                return DiagnosticBundleVerification(False, "archive_entries_invalid")
            for info in infos:
                _safe_archive_name(info.filename)
                mode = (info.external_attr >> 16) & 0xFFFF
                if stat.S_ISLNK(mode) or stat.S_ISDIR(mode):
                    return DiagnosticBundleVerification(False, "archive_member_type_invalid")
            if _MANIFEST_NAME not in names:
                return DiagnosticBundleVerification(False, "manifest_missing")
            manifest_bytes = archive.read(_MANIFEST_NAME)
            if len(manifest_bytes) > _MAX_MANIFEST_BYTES:
                return DiagnosticBundleVerification(False, "manifest_too_large")
            manifest = json.loads(manifest_bytes.decode("utf-8"))
            if not isinstance(manifest, dict):
                return DiagnosticBundleVerification(False, "manifest_invalid")
            required = {
                "manifest_schema_version",
                "bundle_schema_version",
                "created_at",
                "redaction_policy_version",
                "files",
                "omissions",
                "degraded_collectors",
                "manifest_digest",
            }
            if not required.issubset(manifest):
                return DiagnosticBundleVerification(False, "manifest_fields_missing")
            body = {key: value for key, value in manifest.items() if key != "manifest_digest"}
            expected_digest = _sha256_bytes(_canonical_json(body))
            supplied_digest = manifest.get("manifest_digest")
            if supplied_digest != expected_digest:
                return DiagnosticBundleVerification(False, "manifest_digest_mismatch")
            entries = manifest["files"]
            if not isinstance(entries, list) or len(entries) > _MAX_ARCHIVE_ENTRIES - 1:
                return DiagnosticBundleVerification(False, "manifest_files_invalid")
            listed: set[str] = set()
            for entry in entries:
                if not isinstance(entry, dict):
                    return DiagnosticBundleVerification(False, "manifest_file_entry_invalid")
                name = _safe_archive_name(entry.get("name"))
                if name == _MANIFEST_NAME or name in listed:
                    return DiagnosticBundleVerification(False, "manifest_file_name_invalid")
                listed.add(name)
                data = archive.read(name)
                if entry.get("size_bytes") != len(data) or entry.get("sha256") != _sha256_bytes(data):
                    return DiagnosticBundleVerification(False, "file_digest_mismatch")
            actual = set(names) - {_MANIFEST_NAME}
            if actual != listed:
                return DiagnosticBundleVerification(False, "archive_manifest_mismatch")
            omissions = manifest.get("omissions", [])
            degraded = manifest.get("degraded_collectors", [])
            omission_names = tuple(
                item.get("collector") for item in omissions if isinstance(item, dict) and isinstance(item.get("collector"), str)
            )
            degraded_names = tuple(item for item in degraded if isinstance(item, str)) if isinstance(degraded, list) else ()
            return DiagnosticBundleVerification(
                True,
                "verified",
                manifest_digest=supplied_digest,
                file_count=len(listed),
                omissions=omission_names,
                degraded_collectors=degraded_names,
            )
    except (OSError, KeyError, TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError, zipfile.BadZipFile, DiagnosticBundleError):
        return DiagnosticBundleVerification(False, "bundle_verification_failed")


__all__ = [
    "DIAGNOSTIC_BUNDLE_SCHEMA_VERSION",
    "DiagnosticBundleBuilder",
    "DiagnosticBundleError",
    "DiagnosticBundleResult",
    "DiagnosticBundleVerification",
    "verify_diagnostic_bundle",
]
