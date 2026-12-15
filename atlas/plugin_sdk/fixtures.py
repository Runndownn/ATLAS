"""Bounded synthetic fixtures for public plugin contract tests.

Fixtures are JSON-shaped, inert, and explicitly marked synthetic. They are
not persistence records and carry no filesystem authority, credentials, or
real customer identifiers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from atlas.models.contracts import canonical_document, document_digest, nonnegative_integer


FIXTURE_SCHEMA_VERSION = "1.0"
_SYNTHETIC_DIGEST = "a" * 64


@dataclass(frozen=True)
class SyntheticFixture:
    """One deterministic, bounded fixture document."""

    fixture_type: str
    payload: dict[str, Any]
    schema_version: str = FIXTURE_SCHEMA_VERSION
    fixture_digest: str = field(init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.fixture_type, str) or not self.fixture_type or len(self.fixture_type) > 128:
            raise ValueError("fixture_type must be bounded text")
        normalized, _ = canonical_document(self.payload)
        object.__setattr__(self, "payload", normalized)
        if self.schema_version != FIXTURE_SCHEMA_VERSION:
            raise ValueError(f"unsupported fixture schema {self.schema_version!r}")
        object.__setattr__(self, "fixture_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "fixture_type": self.fixture_type,
            "payload": self.payload,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "fixture_digest": self.fixture_digest}


class SyntheticCancellationToken:
    """Mutable test-only cancellation observation implementing the public token shape."""

    def __init__(self, *, cancelled: bool = False) -> None:
        if not isinstance(cancelled, bool):
            raise TypeError("cancelled must be boolean")
        self._cancelled = cancelled

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled

    def cancel(self) -> None:
        self._cancelled = True

    def reset(self) -> None:
        self._cancelled = False


def build_analysis_input(
    *,
    relative_path: str = "fixture/input.txt",
    size_bytes: int = 12,
    content_ref: str = "sha256:" + _SYNTHETIC_DIGEST,
) -> SyntheticFixture:
    size = nonnegative_integer(size_bytes, field_name="size_bytes")
    return SyntheticFixture(
        "analysis_input",
        {
            "source_ref": "synthetic://atlas-plugin-sdk/input",
            "relative_path": relative_path,
            "artifact_type": "file",
            "size_bytes": size,
            "content_ref": content_ref,
            "content_type": "text/plain",
        },
    )


def build_content_identity(*, size_bytes: int = 12, digest: str = _SYNTHETIC_DIGEST) -> SyntheticFixture:
    size = nonnegative_integer(size_bytes, field_name="size_bytes")
    return SyntheticFixture(
        "content_identity",
        {
            "authority": "synthetic_fixture",
            "content_id": f"sha256:{digest}",
            "algorithm": "sha256",
            "digest": digest,
            "size_bytes": size,
            "integrity_status": "verified",
            "blob_retained": False,
            "replayable": False,
        },
    )


def build_structural_report(*, accepted: bool = True) -> SyntheticFixture:
    return SyntheticFixture(
        "structural_report",
        {
            "report_id": "fixture-structural-report",
            "root_name": "fixture.zip",
            "safe": bool(accepted),
            "complete": bool(accepted),
            "unknown": False,
            "partial": False,
            "decisions": [
                {
                    "decision_id": "member-0",
                    "raw_name": "input.txt",
                    "canonical_name": "input.txt",
                    "decision": "accepted" if accepted else "rejected",
                    "reason": "fixture",
                    "declared_bytes": 12,
                    "compressed_bytes": 12,
                    "actual_bytes": 12,
                }
            ],
            "budget": {
                "max_members": 16,
                "max_declared_bytes": 1024,
                "max_actual_bytes": 1024,
                "max_depth": 4,
            },
        },
    )


def build_extracted_artifact(*, relative_path: str = "output/input.txt") -> SyntheticFixture:
    return SyntheticFixture(
        "extracted_artifact",
        {
            "output_id": "fixture-output-0",
            "extraction_id": "fixture-extraction",
            "output_relative_path": relative_path,
            "size_bytes": 12,
            "sha256": _SYNTHETIC_DIGEST,
            "child_content_id": f"sha256:{_SYNTHETIC_DIGEST}",
            "status": "verified",
        },
    )


def build_finding(*, category: str = "fixture.observation", observation: str = "synthetic observation") -> SyntheticFixture:
    return SyntheticFixture(
        "finding",
        {
            "plugin_id": "fixture.plugin",
            "plugin_version": "1.0.0",
            "output_schema_version": "1.0",
            "category": category,
            "observation": observation,
            "source_ref": "synthetic://atlas-plugin-sdk/input",
            "severity": "info",
            "confidence": "high",
            "evidence_type": "direct_observation",
        },
    )


def build_budget(*, max_cpu_seconds: float = 5.0, max_memory_bytes: int = 16 * 1024 * 1024) -> SyntheticFixture:
    return SyntheticFixture(
        "resource_budget",
        {
            "scope": {"scope_kind": "plugin", "scope_id": "fixture.plugin"},
            "limits": [
                {"dimension": "cpu_seconds", "hard_limit": max_cpu_seconds, "enforcement": "enforced"},
                {"dimension": "memory_bytes", "hard_limit": max_memory_bytes, "enforcement": "enforced"},
            ],
        },
    )


def build_checkpoint() -> SyntheticFixture:
    return SyntheticFixture(
        "checkpoint",
        {
            "checkpoint_id": "fixture-checkpoint",
            "phase": "deep_understanding",
            "safe_point_class": "item",
            "cursor": {"offset": 0},
            "output_refs": ["synthetic://atlas-plugin-sdk/output/0"],
            "input_digest": _SYNTHETIC_DIGEST,
            "config_digest": "b" * 64,
            "policy_digest": "c" * 64,
        },
    )


def build_error(*, code: str = "fixture.validation") -> SyntheticFixture:
    return SyntheticFixture(
        "error",
        {
            "schema_version": "1.0",
            "code": code,
            "category": "validation",
            "message": "synthetic validation failure",
            "unknown_outcome": False,
        },
    )


def build_cancellation(*, cancelled: bool = False) -> SyntheticCancellationToken:
    return SyntheticCancellationToken(cancelled=cancelled)


def build_fixture_manifest() -> tuple[SyntheticFixture, ...]:
    """Return the complete bounded fixture set used by SDK contract tests."""

    return (
        build_analysis_input(),
        build_content_identity(),
        build_structural_report(),
        build_extracted_artifact(),
        build_finding(),
        build_budget(),
        build_checkpoint(),
        build_error(),
    )


__all__ = [
    "FIXTURE_SCHEMA_VERSION",
    "SyntheticCancellationToken",
    "SyntheticFixture",
    "build_analysis_input",
    "build_budget",
    "build_cancellation",
    "build_checkpoint",
    "build_content_identity",
    "build_error",
    "build_extracted_artifact",
    "build_finding",
    "build_fixture_manifest",
    "build_structural_report",
]
