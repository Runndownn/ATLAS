"""Bounded, versioned structural-inspection evidence.

This module contains only normalized evidence contracts.  Archive parsing and
budget authority live in :mod:`atlas.safety.archive_safety`; keeping the
records here prevents parser adapters from becoming lifecycle or policy
owners.
"""

from __future__ import annotations

import ntpath
import hashlib
import json
import posixpath
from dataclasses import dataclass
from enum import Enum
from typing import Any

from atlas.models.contracts import (
    bounded_text,
    document_digest,
    nonnegative_integer,
    optional_bounded_text,
)


STRUCTURAL_INSPECTION_SCHEMA_VERSION = "1.0"
MAX_MEMBER_NAME_LENGTH = 4096
_RESERVED_WINDOWS_NAMES = frozenset(
    {
        "aux",
        "con",
        "nul",
        "prn",
        "clock$",
        *(f"com{index}" for index in range(1, 10)),
        *(f"lpt{index}" for index in range(1, 10)),
    }
)


def _member_manifest_digest(decisions: tuple["MemberDecision", ...]) -> str:
    """Digest normalized member evidence without a bounded-document overflow."""

    digest = hashlib.sha256()
    digest.update(b"atlas-structural-member-manifest/v1\0")
    for decision in decisions:
        encoded = json.dumps(
            decision.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.hexdigest()


class StructuralDecision(str, Enum):
    """Stable disposition for one archive member."""

    ACCEPTED = "accepted"
    REJECTED = "rejected"
    SKIPPED = "skipped"
    UNKNOWN = "unknown"


def canonical_member_path(name: str) -> tuple[str | None, str | None]:
    """Return a safe canonical member path or a stable rejection reason."""

    if not isinstance(name, str) or not name or len(name) > MAX_MEMBER_NAME_LENGTH or "\x00" in name:
        return None, "invalid_member_name"
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or ntpath.isabs(normalized) or ntpath.splitdrive(normalized)[0]:
        return None, "absolute_member_path"
    parts = tuple(part for part in normalized.split("/") if part not in {"", "."})
    if not parts or any(part == ".." for part in parts):
        return None, "parent_traversal"
    def is_reserved_component(component: str) -> bool:
        # Windows device names remain reserved when an extension is appended
        # (for example ``CON.txt``).  Rejecting them on every host keeps the
        # same archive decision stable across POSIX and Windows workers.
        stem = component.rstrip(" .").split(".", 1)[0].casefold()
        return stem in _RESERVED_WINDOWS_NAMES

    if any(":" in part or is_reserved_component(part) for part in parts):
        return None, "reserved_member_component"
    canonical = posixpath.normpath("/".join(parts))
    if canonical in {"", ".", ".."} or canonical.startswith("../"):
        return None, "parent_traversal"
    return canonical, None


@dataclass(frozen=True)
class MemberDecision:
    """Bounded decision/evidence record for one member occurrence."""

    decision_id: str
    parent_decision_id: str | None
    depth: int
    raw_name: str
    canonical_name: str | None
    decision: StructuralDecision | str
    reason: str
    declared_bytes: int = 0
    compressed_bytes: int = 0
    actual_bytes: int = 0
    is_container: bool = False
    content_type: str = "unknown"

    def __post_init__(self) -> None:
        object.__setattr__(self, "decision_id", bounded_text(self.decision_id, field_name="decision_id", maximum=128))
        object.__setattr__(self, "parent_decision_id", optional_bounded_text(self.parent_decision_id, field_name="parent_decision_id", maximum=128))
        object.__setattr__(self, "depth", nonnegative_integer(self.depth, field_name="depth"))
        object.__setattr__(self, "raw_name", bounded_text(self.raw_name, field_name="raw_name", maximum=MAX_MEMBER_NAME_LENGTH))
        if self.canonical_name is not None:
            object.__setattr__(self, "canonical_name", bounded_text(self.canonical_name, field_name="canonical_name", maximum=MAX_MEMBER_NAME_LENGTH))
        normalized_decision = getattr(self.decision, "value", self.decision)
        if normalized_decision not in {item.value for item in StructuralDecision}:
            raise ValueError("unsupported structural decision")
        object.__setattr__(self, "decision", normalized_decision)
        object.__setattr__(self, "reason", bounded_text(self.reason, field_name="reason", maximum=128))
        for field_name in ("declared_bytes", "compressed_bytes", "actual_bytes"):
            object.__setattr__(self, field_name, nonnegative_integer(getattr(self, field_name), field_name=field_name))
        object.__setattr__(self, "content_type", bounded_text(self.content_type, field_name="content_type", maximum=128))
        if not isinstance(self.is_container, bool):
            raise ValueError("is_container must be boolean")

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "parent_decision_id": self.parent_decision_id,
            "depth": self.depth,
            "raw_name": self.raw_name,
            "canonical_name": self.canonical_name,
            "decision": self.decision,
            "reason": self.reason,
            "declared_bytes": self.declared_bytes,
            "compressed_bytes": self.compressed_bytes,
            "actual_bytes": self.actual_bytes,
            "is_container": self.is_container,
            "content_type": self.content_type,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "MemberDecision":
        """Rehydrate one bounded decision and re-run its field validation."""

        if not isinstance(payload, dict):
            raise ValueError("member decision must be an object")
        return cls(
            decision_id=payload["decision_id"],
            parent_decision_id=payload.get("parent_decision_id"),
            depth=payload["depth"],
            raw_name=payload["raw_name"],
            canonical_name=payload.get("canonical_name"),
            decision=payload["decision"],
            reason=payload["reason"],
            declared_bytes=payload.get("declared_bytes", 0),
            compressed_bytes=payload.get("compressed_bytes", 0),
            actual_bytes=payload.get("actual_bytes", 0),
            is_container=payload.get("is_container", False),
            content_type=payload.get("content_type", "unknown"),
        )


@dataclass(frozen=True)
class BudgetSnapshot:
    """Cumulative resource counters and configured ceilings."""

    max_depth: int
    max_members: int
    max_declared_bytes: int
    max_actual_bytes: int
    max_compressed_bytes: int
    max_compression_ratio: float
    max_elapsed_seconds: float
    max_cpu_seconds: float
    max_temp_bytes: int
    max_queue: int
    members: int = 0
    declared_bytes: int = 0
    actual_bytes: int = 0
    compressed_bytes: int = 0
    nested_archives: int = 0
    max_observed_depth: int = 0
    queue_peak: int = 0
    temp_bytes_peak: int = 0
    elapsed_seconds: float = 0.0
    cpu_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_depth": self.max_depth,
            "max_members": self.max_members,
            "max_declared_bytes": self.max_declared_bytes,
            "max_actual_bytes": self.max_actual_bytes,
            "max_compressed_bytes": self.max_compressed_bytes,
            "max_compression_ratio": self.max_compression_ratio,
            "max_elapsed_seconds": self.max_elapsed_seconds,
            "max_cpu_seconds": self.max_cpu_seconds,
            "max_temp_bytes": self.max_temp_bytes,
            "max_queue": self.max_queue,
            "members": self.members,
            "declared_bytes": self.declared_bytes,
            "actual_bytes": self.actual_bytes,
            "compressed_bytes": self.compressed_bytes,
            "nested_archives": self.nested_archives,
            "max_observed_depth": self.max_observed_depth,
            "queue_peak": self.queue_peak,
            "temp_bytes_peak": self.temp_bytes_peak,
            "elapsed_seconds": round(self.elapsed_seconds, 6),
            "cpu_seconds": round(self.cpu_seconds, 6),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "BudgetSnapshot":
        """Rehydrate a budget snapshot without accepting unknown fields."""

        if not isinstance(payload, dict):
            raise ValueError("budget snapshot must be an object")
        expected = {
            "max_depth", "max_members", "max_declared_bytes", "max_actual_bytes",
            "max_compressed_bytes", "max_compression_ratio", "max_elapsed_seconds",
            "max_cpu_seconds", "max_temp_bytes", "max_queue", "members",
            "declared_bytes", "actual_bytes", "compressed_bytes", "nested_archives",
            "max_observed_depth", "queue_peak", "temp_bytes_peak", "elapsed_seconds",
            "cpu_seconds",
        }
        unknown = set(payload) - expected
        if unknown:
            raise ValueError(f"unknown budget snapshot fields: {sorted(unknown)}")
        missing = expected - set(payload)
        if missing:
            raise ValueError(f"budget snapshot is missing fields: {sorted(missing)}")
        return cls(**{key: payload[key] for key in expected})


@dataclass(frozen=True)
class StructuralReport:
    """Complete or explicitly partial structural-inspection result."""

    report_id: str
    root_name: str
    safe: bool
    complete: bool
    unknown: bool
    partial: bool
    decisions: tuple[MemberDecision, ...]
    budget: BudgetSnapshot
    warnings: tuple[str, ...] = ()
    error: str | None = None
    schema_version: str = STRUCTURAL_INSPECTION_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "report_id", bounded_text(self.report_id, field_name="report_id", maximum=128))
        object.__setattr__(self, "root_name", bounded_text(self.root_name, field_name="root_name", maximum=MAX_MEMBER_NAME_LENGTH))
        for field_name in ("safe", "complete", "unknown", "partial"):
            if not isinstance(getattr(self, field_name), bool):
                raise ValueError(f"{field_name} must be boolean")
        object.__setattr__(self, "decisions", tuple(self.decisions))
        object.__setattr__(self, "warnings", tuple(bounded_text(item, field_name="warning", maximum=128) for item in self.warnings))
        if self.error is not None:
            object.__setattr__(self, "error", bounded_text(self.error, field_name="error", maximum=512))
        if self.schema_version != STRUCTURAL_INSPECTION_SCHEMA_VERSION:
            raise ValueError(f"unsupported structural report schema {self.schema_version!r}")
        decision_ids: set[str] = set()
        for decision in self.decisions:
            if decision.decision_id in decision_ids:
                raise ValueError("structural decision IDs must be unique")
            if decision.parent_decision_id is not None and decision.parent_decision_id not in decision_ids:
                raise ValueError("structural decision parent must precede its child")
            decision_ids.add(decision.decision_id)
        if self.safe and (not self.complete or self.unknown or self.partial):
            raise ValueError("an incomplete, unknown, or partial report cannot be safe")
        if self.safe and any(item.decision != StructuralDecision.ACCEPTED.value for item in self.decisions):
            raise ValueError("a safe structural report cannot contain a non-accepted decision")

    @property
    def member_count(self) -> int:
        return len(self.decisions)

    @property
    def nested_archive_count(self) -> int:
        return self.budget.nested_archives

    @classmethod
    def build(
        cls,
        *,
        root_name: str,
        safe: bool,
        complete: bool,
        unknown: bool,
        partial: bool,
        decisions: tuple[MemberDecision, ...],
        budget: BudgetSnapshot,
        warnings: tuple[str, ...] = (),
        error: str | None = None,
    ) -> "StructuralReport":
        identity = document_digest(
            {
                "root_name": root_name,
                "member_manifest_digest": _member_manifest_digest(decisions),
                "member_count": len(decisions),
                "budget": budget.to_dict(),
                "warnings": list(warnings),
                "error": error,
            }
        )
        return cls(
            report_id=identity,
            root_name=root_name,
            safe=safe,
            complete=complete,
            unknown=unknown,
            partial=partial,
            decisions=decisions,
            budget=budget,
            warnings=warnings,
            error=error,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_id": self.report_id,
            "root_name": self.root_name,
            "safe": self.safe,
            "complete": self.complete,
            "unknown": self.unknown,
            "partial": self.partial,
            "member_count": self.member_count,
            "nested_archive_count": self.nested_archive_count,
            "decisions": [item.to_dict() for item in self.decisions],
            "budget": self.budget.to_dict(),
            "warnings": list(self.warnings),
            "error": self.error,
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "StructuralReport":
        """Rehydrate and digest-verify a persisted structural report."""

        if not isinstance(payload, dict):
            raise ValueError("structural report must be an object")
        if payload.get("schema_version") != STRUCTURAL_INSPECTION_SCHEMA_VERSION:
            raise ValueError("unsupported structural report schema")
        decisions = tuple(MemberDecision.from_dict(item) for item in payload.get("decisions", ()))
        budget = BudgetSnapshot.from_dict(payload["budget"])
        report = cls.build(
            root_name=payload["root_name"],
            safe=payload["safe"],
            complete=payload["complete"],
            unknown=payload["unknown"],
            partial=payload["partial"],
            decisions=decisions,
            budget=budget,
            warnings=tuple(payload.get("warnings", ())),
            error=payload.get("error"),
        )
        if report.report_id != payload.get("report_id"):
            raise ValueError("structural report digest does not match its report_id")
        return report


__all__ = [
    "BudgetSnapshot",
    "MAX_MEMBER_NAME_LENGTH",
    "MemberDecision",
    "STRUCTURAL_INSPECTION_SCHEMA_VERSION",
    "StructuralDecision",
    "StructuralReport",
    "canonical_member_path",
]
