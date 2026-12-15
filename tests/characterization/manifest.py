"""Validation and bounded normalization for ATLAS characterization manifests.

This module owns test-fixture safety, not ATLAS lifecycle state.  It deliberately
keeps current observations separate from target behavior and never turns a
target expectation into evidence that the product already implements it.
"""

from __future__ import annotations

import copy
import json
import re
import shutil
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from jsonschema import Draft202012Validator

CHARACTERIZATION_DIR = Path(__file__).resolve().parent
SCHEMA_PATH = CHARACTERIZATION_DIR / "manifest.schema.json"
MANIFEST_PATH = CHARACTERIZATION_DIR.parent / "fixtures" / "v0_1" / "manifest.json"
EXPECTED_GAPS = {f"GAP-{number:03d}" for number in range(1, 16)}
SAFE_FIXTURE_TEXT = re.compile(
    r"(?:-----BEGIN (?:RSA|EC|OPENSSH|DSA|PGP) PRIVATE KEY-----|"
    r"(?:AKIA|ASIA)[A-Z0-9]{16}|gh[pousr]_[A-Za-z0-9_\-]{20,}|"
    r"(?:password|passwd|secret|token)\s*[:=]\s*[^\s]+)",
    re.IGNORECASE,
)
UUID_PATTERN = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)


class ManifestContractError(ValueError):
    """Raised when a manifest violates a safety or traceability contract."""


def load_json(path: Path) -> Any:
    """Load UTF-8 JSON without accepting a non-JSON fixture format."""

    return json.loads(path.read_text(encoding="utf-8"))


def load_schema() -> dict[str, Any]:
    schema = load_json(SCHEMA_PATH)
    Draft202012Validator.check_schema(schema)
    return schema


def _schema_error_text(errors: Iterable[Any]) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in error.absolute_path) or '<root>'}: {error.message}"
        for error in errors
    )


def _assert_safe_relative_path(value: str, *, field: str) -> None:
    if not isinstance(value, str) or not value:
        raise ManifestContractError(f"{field} must be a non-empty relative path")
    if "\x00" in value or "\\" in value:
        raise ManifestContractError(f"{field} contains a forbidden path character")
    path = PurePosixPath(value)
    if path.is_absolute() or len(path.parts) > 0 and path.parts[0].endswith(":"):
        raise ManifestContractError(f"{field} must remain relative: {value!r}")
    if ".." in path.parts:
        raise ManifestContractError(f"{field} escapes the test-owned root: {value!r}")


def _assert_under_root(root: Path, relative_path: str, *, field: str) -> Path:
    _assert_safe_relative_path(relative_path, field=field)
    candidate = (root / PurePosixPath(relative_path)).resolve(strict=False)
    resolved_root = root.resolve(strict=False)
    try:
        candidate.relative_to(resolved_root)
    except ValueError as exc:
        raise ManifestContractError(
            f"{field} resolves outside the test-owned root: {relative_path!r}"
        ) from exc
    return candidate


def _walk_strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for nested in value.values():
            yield from _walk_strings(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from _walk_strings(nested)


def _validate_fixture_paths(fixture: Mapping[str, Any]) -> None:
    setup = fixture["setup"]
    for key in ("relative_path",):
        _assert_safe_relative_path(setup["source"][key], field=f"{fixture['fixture_id']}.setup.source.{key}")
        _assert_safe_relative_path(setup["database"][key], field=f"{fixture['fixture_id']}.setup.database.{key}")
    for index, directory in enumerate(setup["directories"]):
        _assert_safe_relative_path(directory, field=f"{fixture['fixture_id']}.setup.directories[{index}]")
    for index, file_entry in enumerate(setup["files"]):
        relative_path = file_entry["relative_path"]
        _assert_safe_relative_path(relative_path, field=f"{fixture['fixture_id']}.setup.files[{index}]")
        if SAFE_FIXTURE_TEXT.search(file_entry["content"]):
            raise ManifestContractError(
                f"{fixture['fixture_id']} contains secret-like fixture content"
            )
    cleanup = fixture["cleanup"]
    for key in ("allowed_paths", "must_not_delete"):
        for index, relative_path in enumerate(cleanup[key]):
            _assert_safe_relative_path(
                relative_path,
                field=f"{fixture['fixture_id']}.cleanup.{key}[{index}]",
            )
    if "." not in cleanup["allowed_paths"]:
        raise ManifestContractError(
            f"{fixture['fixture_id']} cleanup must explicitly allow its owned root"
        )
    for value in _walk_strings(fixture["invocation"]["arguments"]):
        if "\x00" in value:
            raise ManifestContractError(f"{fixture['fixture_id']} contains a NUL invocation argument")


def validate_manifest_contract(manifest: Mapping[str, Any]) -> None:
    """Validate JSON Schema plus cross-record safety and lineage invariants."""

    schema = load_schema()
    errors = sorted(Draft202012Validator(schema).iter_errors(manifest), key=lambda error: list(error.absolute_path))
    if errors:
        raise ManifestContractError(_schema_error_text(errors))

    fixtures = manifest["fixtures"]
    gap_ids = {gap for fixture in fixtures for gap in fixture["gap_ids"]}
    if gap_ids != EXPECTED_GAPS:
        missing = sorted(EXPECTED_GAPS - gap_ids)
        extra = sorted(gap_ids - EXPECTED_GAPS)
        raise ManifestContractError(f"GAP lineage mismatch; missing={missing}, extra={extra}")
    if len({fixture["fixture_id"] for fixture in fixtures}) != len(fixtures):
        raise ManifestContractError("fixture_id values must be unique")
    for fixture in fixtures:
        if fixture["expected_current"]["classification"] == "TARGET_BEHAVIOR":
            raise ManifestContractError(
                f"{fixture['fixture_id']} labels current behavior as TARGET_BEHAVIOR"
            )
        if fixture["expected_current"]["evidence_status"] != fixture["evidence_status"]:
            raise ManifestContractError(
                f"{fixture['fixture_id']} has inconsistent evidence status"
            )
        if fixture["setup"]["input_limits"]["max_bytes"] != fixture["provenance"]["max_input_bytes"]:
            raise ManifestContractError(
                f"{fixture['fixture_id']} has inconsistent byte bounds"
            )
        if fixture["setup"]["input_limits"]["max_entries"] != fixture["provenance"]["max_input_entries"]:
            raise ManifestContractError(
                f"{fixture['fixture_id']} has inconsistent entry bounds"
            )
        total_bytes = sum(len(entry["content"].encode("utf-8")) for entry in fixture["setup"]["files"])
        if total_bytes > fixture["provenance"]["max_input_bytes"]:
            raise ManifestContractError(f"{fixture['fixture_id']} exceeds its byte bound")
        if len(fixture["setup"]["files"]) + len(fixture["setup"]["directories"]) > fixture["provenance"]["max_input_entries"]:
            raise ManifestContractError(f"{fixture['fixture_id']} exceeds its entry bound")
        _validate_fixture_paths(fixture)


def load_and_validate_manifest() -> dict[str, Any]:
    manifest = load_json(MANIFEST_PATH)
    validate_manifest_contract(manifest)
    return manifest


def _replace_root(value: str, temp_root: Path | None) -> str:
    if temp_root is None:
        return value
    root = temp_root.resolve(strict=False)
    candidate = Path(value)
    if not candidate.is_absolute():
        return value
    try:
        candidate.resolve(strict=False).relative_to(root)
    except ValueError:
        return value
    suffix = candidate.resolve(strict=False).relative_to(root).as_posix()
    return "<TEMP_ROOT>" if suffix == "." else f"<TEMP_ROOT>/{suffix}"


def normalize_for_comparison(value: Any, *, temp_root: Path | None = None, field_name: str | None = None) -> Any:
    """Normalize only declared nondeterminism while preserving security evidence."""

    if isinstance(value, Mapping):
        normalized: dict[str, Any] = {}
        for key, nested in value.items():
            if key in {
                "created_at",
                "updated_at",
                "started_at",
                "ended_at",
                "completed_at",
                "paused_at",
                "cancelled_at",
                "resumed_at",
                "progress_updated_at",
                "timestamp",
            }:
                normalized[key] = "<TIMESTAMP>"
            elif key in {
                "job_id",
                "root_id",
                "phase_id",
                "attempt_id",
                "event_id",
                "request_id",
                "checkpoint_id",
            }:
                normalized[key] = "<UUID>"
            else:
                normalized[key] = normalize_for_comparison(nested, temp_root=temp_root, field_name=key)
        return normalized
    if isinstance(value, list):
        return [normalize_for_comparison(nested, temp_root=temp_root, field_name=field_name) for nested in value]
    if isinstance(value, str):
        replaced = _replace_root(value, temp_root)
        if temp_root is not None:
            replaced = replaced.replace(str(temp_root.resolve(strict=False)), "<TEMP_ROOT>")
        if UUID_PATTERN.fullmatch(replaced):
            return "<UUID>"
        if field_name in {
            "job_id",
            "root_id",
            "phase_id",
            "attempt_id",
            "event_id",
            "request_id",
            "checkpoint_id",
        }:
            return "<UUID>" if UUID_PATTERN.fullmatch(replaced) else replaced
        return replaced
    return value


def canonical_json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def canonical_manifest_bytes(manifest: Mapping[str, Any]) -> bytes:
    """Return deterministic bytes with fixture order normalized by fixture_id only."""

    normalized = copy.deepcopy(dict(manifest))
    normalized["fixtures"] = sorted(normalized["fixtures"], key=lambda fixture: fixture["fixture_id"])
    return canonical_json_bytes(normalized)


def materialize_fixture(fixture: Mapping[str, Any], root: Path) -> Path:
    """Materialize bounded synthetic inputs under an already-created temp root."""

    _validate_fixture_paths(fixture)
    root = root.resolve(strict=False)
    root.mkdir(parents=True, exist_ok=False)
    for directory in fixture["setup"]["directories"]:
        _assert_under_root(root, directory, field=f"{fixture['fixture_id']}.directory")
        (root / PurePosixPath(directory)).mkdir(parents=True, exist_ok=True)
    for file_entry in fixture["setup"]["files"]:
        destination = _assert_under_root(root, file_entry["relative_path"], field=f"{fixture['fixture_id']}.file")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(file_entry["content"], encoding=file_entry["encoding"])
    return root


def cleanup_owned_root(root: Path) -> None:
    """Delete exactly one existing test-owned root; refuse broad or escaped paths."""

    resolved = root.resolve(strict=False)
    if resolved == resolved.parent or resolved.name in {"", ".", ".."}:
        raise ManifestContractError(f"refusing to remove broad path: {root}")
    if not resolved.exists():
        return
    if not resolved.is_dir():
        raise ManifestContractError(f"test-owned cleanup root is not a directory: {root}")
    if not (resolved / ".atlas-characterization-root").is_file():
        raise ManifestContractError(f"cleanup root lacks its ownership marker: {root}")
    shutil.rmtree(resolved)
