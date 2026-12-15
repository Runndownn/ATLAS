"""Bounded machine-readable evidence capture for ATLAS characterization tests."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from .manifest import canonical_json_bytes, normalize_for_comparison

MAX_TEXT = 16_384
MAX_ROWS = 1_000
MAX_FILES = 256
MAX_FILE_BYTES = 1_048_576
UUID_TEXT = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
ISO_TIMESTAMP_TEXT = re.compile(
    r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})\b"
)
SECRET_TEXT = re.compile(
    r"-----BEGIN [^-]+ PRIVATE KEY-----.*?-----END [^-]+ PRIVATE KEY-----|"
    r"(?:password|passwd|secret|token)\s*[:=]\s*[^\s,;]+",
    re.IGNORECASE | re.DOTALL,
)


def _bounded_text(value: str, *, temp_root: Path | None = None) -> str:
    text = str(value)
    if temp_root is not None:
        root = str(temp_root.resolve(strict=False))
        text = text.replace(root, "<TEMP_ROOT>")
    text = UUID_TEXT.sub("<UUID>", text)
    text = ISO_TIMESTAMP_TEXT.sub("<TIMESTAMP>", text)
    text = SECRET_TEXT.sub("<REDACTED>", text)
    return text[:MAX_TEXT] + ("<TRUNCATED>" if len(text) > MAX_TEXT else "")


def _safe_json(value: Any, *, temp_root: Path | None = None) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _safe_json(nested, temp_root=temp_root) for key, nested in value.items()}
    if isinstance(value, list):
        return [_safe_json(nested, temp_root=temp_root) for nested in value[:MAX_ROWS]]
    if isinstance(value, tuple):
        return [_safe_json(nested, temp_root=temp_root) for nested in value[:MAX_ROWS]]
    if isinstance(value, str):
        return _bounded_text(value, temp_root=temp_root)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _bounded_text(repr(value), temp_root=temp_root)


def _digest_file(path: Path) -> tuple[str, int, bool]:
    digest = hashlib.sha256()
    size = 0
    truncated = False
    with path.open("rb") as handle:
        while chunk := handle.read(64 * 1024):
            size += len(chunk)
            if size <= MAX_FILE_BYTES:
                digest.update(chunk)
            else:
                truncated = True
    return digest.hexdigest(), size, truncated


def snapshot_filesystem(root: Path, *, temp_root: Path | None = None) -> dict[str, Any]:
    """Capture bounded path/kind/size/digest evidence without retaining content."""

    root = root.resolve(strict=False)
    if not root.exists():
        return {"root": str(root), "exists": False, "entries": [], "truncated": False}
    entries: list[dict[str, Any]] = []
    for path in sorted(root.rglob("*"), key=lambda item: item.as_posix()):
        if len(entries) >= MAX_FILES:
            break
        relative = path.relative_to(root).as_posix()
        record: dict[str, Any] = {
            "relative_path": relative,
            "is_dir": path.is_dir(),
            "is_symlink": path.is_symlink(),
            "mode": path.lstat().st_mode & 0o7777,
        }
        if path.is_symlink():
            record["link_target"] = _bounded_text(path.readlink().as_posix(), temp_root=temp_root)
        elif path.is_file():
            digest, size, truncated = _digest_file(path)
            record.update({"size": size, "sha256": digest, "digest_truncated": truncated})
        entries.append(record)
    return {
        "root": _bounded_text(str(root), temp_root=temp_root),
        "exists": True,
        "entries": entries,
        "truncated": len(entries) >= MAX_FILES,
    }


def _decode_database_row(table: str, row: sqlite3.Row) -> dict[str, Any]:
    columns = tuple(row.keys())
    result = {key: row[key] for key in columns}
    if table == "atlas_jobs" and isinstance(result.get("metadata"), str):
        try:
            result["metadata"] = json.loads(result["metadata"])
        except json.JSONDecodeError:
            result["metadata"] = {"_invalid_json": True}
    if table == "atlas_events" and isinstance(result.get("payload"), str):
        try:
            result["payload"] = json.loads(result["payload"])
        except json.JSONDecodeError:
            result["payload"] = {"_invalid_json": True}
    return result


def snapshot_sqlite(db_path: Path, *, temp_root: Path | None = None) -> dict[str, Any]:
    """Capture the authoritative current SQLite tables with bounded row counts."""

    db_path = db_path.resolve(strict=False)
    if not db_path.exists():
        return {"path": _bounded_text(str(db_path), temp_root=temp_root), "exists": False, "tables": {}}
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    try:
        tables: dict[str, list[dict[str, Any]]] = {}
        for table in ("atlas_jobs", "atlas_phases", "atlas_events"):
            rows = connection.execute(
                f"SELECT rowid, * FROM {table} ORDER BY rowid LIMIT ?", (MAX_ROWS,)
            ).fetchall()
            tables[table] = [_decode_database_row(table, row) for row in rows]
        return {
            "path": _bounded_text(str(db_path), temp_root=temp_root),
            "exists": True,
            "tables": tables,
        }
    finally:
        connection.close()


def _job_id_from_output(stdout: str, stderr: str = "") -> str | None:
    match = re.search(r"job_id=([0-9a-f-]{36})", f"{stdout}\n{stderr}", re.IGNORECASE)
    return match.group(1) if match else None


def capture_evidence(
    *,
    scenario_id: str,
    db_path: Path,
    source_roots: Iterable[Path],
    temp_root: Path,
    job_id: str | None = None,
    returncode: int | None = None,
    stdout: str = "",
    stderr: str = "",
    exception: BaseException | None = None,
    invocation: Mapping[str, Any] | None = None,
    emitted_events: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a normalized, hashable evidence bundle for one scenario run."""

    database = snapshot_sqlite(db_path, temp_root=temp_root)
    inferred_job_id = job_id or _job_id_from_output(stdout, stderr)
    bundle: dict[str, Any] = {
        "schema_version": "evidence-v0.1",
        "scenario_id": scenario_id,
        "invocation": _safe_json(dict(invocation or {}), temp_root=temp_root),
        "returncode": returncode,
        "job_id": inferred_job_id,
        "stdout": _bounded_text(stdout, temp_root=temp_root),
        "stderr": _bounded_text(stderr, temp_root=temp_root),
        "exception": (
            {"type": type(exception).__name__, "message": _bounded_text(str(exception), temp_root=temp_root)}
            if exception is not None
            else None
        ),
        "emitted_events": [_safe_json(dict(event), temp_root=temp_root) for event in (emitted_events or [])][:MAX_ROWS],
        "database": database,
        "filesystem": [snapshot_filesystem(root, temp_root=temp_root) for root in source_roots],
    }
    normalized = normalize_for_comparison(bundle, temp_root=temp_root)
    normalized["stdout"] = _bounded_text(normalized["stdout"], temp_root=temp_root)
    normalized["stderr"] = _bounded_text(normalized["stderr"], temp_root=temp_root)
    normalized["evidence_sha256"] = hashlib.sha256(canonical_json_bytes(normalized)).hexdigest()
    return normalized


def authoritative_projection(bundle: Mapping[str, Any]) -> dict[str, Any]:
    """Extract outcome fields suitable for CLI/Python path comparison."""

    tables = bundle["database"]["tables"]
    jobs = tables.get("atlas_jobs", [])
    phases = tables.get("atlas_phases", [])
    events = tables.get("atlas_events", [])
    return {
        "job_statuses": [row.get("status") for row in jobs],
        "phase_outcomes": [
            {"phase": row.get("phase"), "status": row.get("status"), "error": row.get("error")}
            for row in phases
        ],
        "event_routing_keys": [row.get("routing_key") for row in events],
        "event_count": len(events),
    }
