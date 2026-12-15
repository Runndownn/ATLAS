"""Deterministic, bounded traversal into durable intake occurrences.

The service deliberately separates traversal from acceptance.  A successful
walk leaves a BUILDING generation for the acceptance task to validate and
seal; a budget or source-integrity boundary is durably BLOCKED/FAILED.  Every
filesystem observation is written through the StateStore before the next one
is processed, so process loss cannot turn an unrecorded walk into an accepted
manifest.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat as stat_module
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

from atlas.artifacts import (
    ArtifactEntryType,
    ArtifactOccurrence,
    IntakeGeneration,
    IntakeGenerationState,
    LinkStatus,
    ObservationDecision,
    SourceRoot,
    normalize_relative_path,
)
from atlas.persistence.base import StateStore
from atlas.safety.source_access import (
    SourceAccessCapabilities,
    SourceAccessMode,
    probe_platform_capabilities,
)


class IntakeErrorCode(str, Enum):
    """Stable service-level reasons for refusing to build a generation."""

    SOURCE_UNAVAILABLE = "source_unavailable"
    SOURCE_NOT_DIRECTORY = "source_not_directory"
    SOURCE_SYMLINK = "source_symlink"
    SOURCE_ROOT_CONFLICT = "source_root_conflict"
    SOURCE_ACCESS_CAPABILITY_UNSUPPORTED = "source_access_capability_unsupported"
    BUDGET_EXHAUSTED = "budget_exhausted"
    TRAVERSAL_ERROR = "traversal_error"


class IntakeError(RuntimeError):
    """A bounded intake operation failed before it could be accepted."""

    def __init__(self, code: IntakeErrorCode, reason: str) -> None:
        self.code = code
        self.reason = reason
        super().__init__(f"{code.value}: {reason}")


@dataclass(frozen=True)
class IntakeTraversalPolicy:
    """Additional bounds layered on the registered source policy.

    Depth, entry, byte, path, symlink, mount, and special-file authority come
    from ``SourceAccessPolicy``.  These limits only add stricter operational
    bounds and can never widen the registered policy.
    """

    max_children: int = 4_096
    max_errors: int = 256
    max_duration_seconds: float = 300.0

    def __post_init__(self) -> None:
        for field_name in ("max_children", "max_errors"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{field_name} must be a positive integer")
        if (
            isinstance(self.max_duration_seconds, bool)
            or not isinstance(self.max_duration_seconds, (int, float))
            or self.max_duration_seconds <= 0
        ):
            raise ValueError("max_duration_seconds must be a positive number")

    def digest_for(self, source_root: SourceRoot) -> str:
        payload = {
            "schema_version": source_root.schema_version,
            "source_policy": source_root.allowed_root_policy.to_dict(),
            "max_children": self.max_children,
            "max_errors": self.max_errors,
            "max_duration_seconds": float(self.max_duration_seconds),
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class IntakeTraversalResult:
    """Bounded outcome of one durable traversal pass."""

    generation: IntakeGeneration
    persisted_occurrences: int
    elapsed_seconds: float
    complete: bool


class IntakeGenerationBuilder:
    """Composition-root adapter for durable intake generation construction."""

    def __init__(
        self,
        store: StateStore,
        *,
        policy: IntakeTraversalPolicy | None = None,
        capabilities: SourceAccessCapabilities | None = None,
    ) -> None:
        self._store = store
        self._policy = policy
        self._capabilities = capabilities

    @property
    def store(self) -> StateStore:
        return self._store

    async def build(
        self,
        source_root: SourceRoot,
        *,
        generation_id: str | None = None,
        supersedes_generation_id: str | None = None,
    ) -> IntakeTraversalResult:
        return await build_intake_generation(
            self._store,
            source_root,
            policy=self._policy,
            capabilities=self._capabilities,
            generation_id=generation_id,
            supersedes_generation_id=supersedes_generation_id,
        )

    async def accept(
        self,
        generation_id: str,
        *,
        required_entry_types: tuple[ArtifactEntryType | str, ...] = (),
    ) -> IntakeGeneration:
        return await accept_generation(
            self._store,
            generation_id,
            required_entry_types=required_entry_types,
        )


@dataclass(frozen=True)
class _ManifestFacts:
    digest: str
    observed: int
    included: int
    excluded: int
    errors: int
    total_bytes: int
    entry_types: frozenset[str]
    included_entry_types: frozenset[str]


def _manifest_occurrence_projection(occurrence: ArtifactOccurrence) -> dict[str, object]:
    """Return stable observation fields; exclude generation-local/clock fields."""

    return {
        "relative_path": occurrence.relative_path,
        "path_key": occurrence.path_key,
        "entry_type": occurrence.entry_type,
        "observation_sequence": occurrence.observation_sequence,
        "decision": occurrence.decision,
        "size_bytes": occurrence.size_bytes,
        "mode_bits": occurrence.mode_bits,
        "link_status": occurrence.link_status,
        "special_kind": occurrence.special_kind,
        "exclusion_reason": occurrence.exclusion_reason,
        "error_reason": occurrence.error_reason,
        "schema_version": occurrence.schema_version,
    }


async def _manifest_facts(
    store: StateStore,
    generation: IntakeGeneration,
    source_root: SourceRoot,
) -> _ManifestFacts:
    digest = hashlib.sha256()
    header = {
        "manifest_schema_version": "1.0",
        "source_root_policy_digest": source_root.policy_digest,
        "source_root_schema_version": source_root.schema_version,
        "traversal_policy_digest": generation.traversal_policy_digest,
        "occurrence_schema_version": generation.schema_version,
    }
    digest.update((json.dumps(header, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8"))
    observed = included = excluded = errors = total_bytes = 0
    entry_types: set[str] = set()
    included_entry_types: set[str] = set()
    async for occurrence in store.intake.iter_occurrences(generation.generation_id):
        projection = _manifest_occurrence_projection(occurrence)
        digest.update((json.dumps(projection, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8"))
        observed += 1
        entry_types.add(occurrence.entry_type)
        if occurrence.decision == ObservationDecision.INCLUDED.value:
            included += 1
            included_entry_types.add(occurrence.entry_type)
            if occurrence.entry_type == ArtifactEntryType.FILE.value and occurrence.size_bytes is not None:
                total_bytes += occurrence.size_bytes
        elif occurrence.decision == ObservationDecision.EXCLUDED.value:
            excluded += 1
        else:
            errors += 1
    return _ManifestFacts(
        digest=digest.hexdigest(),
        observed=observed,
        included=included,
        excluded=excluded,
        errors=errors,
        total_bytes=total_bytes,
        entry_types=frozenset(entry_types),
        included_entry_types=frozenset(included_entry_types),
    )


async def manifest_digest_for_generation(store: StateStore, generation_id: str) -> str:
    """Compute a canonical digest without mutating the generation."""

    generation = await store.intake.get_generation(generation_id)
    if generation is None:
        raise IntakeError(IntakeErrorCode.TRAVERSAL_ERROR, "intake generation does not exist")
    source_root = await store.intake.get_source_root(generation.source_root_id)
    if source_root is None:
        raise IntakeError(IntakeErrorCode.SOURCE_ROOT_CONFLICT, "intake generation source root does not exist")
    return (await _manifest_facts(store, generation, source_root)).digest


async def accepted_generation_context(
    store: StateStore,
    generation_id: str,
    *,
    reject_superseded: bool = True,
) -> tuple[IntakeGeneration, SourceRoot]:
    """Return an accepted generation context or fail closed."""

    generation = await store.intake.get_generation(generation_id)
    if generation is None:
        raise IntakeError(IntakeErrorCode.TRAVERSAL_ERROR, "intake generation does not exist")
    if generation.state != IntakeGenerationState.ACCEPTED.value:
        raise IntakeError(IntakeErrorCode.TRAVERSAL_ERROR, "downstream phase requires an accepted intake generation")
    if reject_superseded and await store.intake.has_superseding_generation(generation.source_root_id, generation_id):
        raise IntakeError(IntakeErrorCode.TRAVERSAL_ERROR, "downstream phase cannot consume a superseded intake generation")
    source_root = await store.intake.get_source_root(generation.source_root_id)
    if source_root is None:
        raise IntakeError(IntakeErrorCode.SOURCE_ROOT_CONFLICT, "accepted generation source root does not exist")
    return generation, source_root


async def accepted_generation_context_for_job(
    store: StateStore,
    job_id: str,
    intake_metadata: dict[str, object],
) -> tuple[IntakeGeneration, SourceRoot]:
    """Require an accepted generation bound to the current job metadata."""

    generation_id = intake_metadata.get("generation_id")
    if not isinstance(generation_id, str) or not generation_id:
        raise IntakeError(IntakeErrorCode.TRAVERSAL_ERROR, "downstream phase requires an intake generation ID")
    if intake_metadata.get("job_id") != job_id:
        raise IntakeError(IntakeErrorCode.TRAVERSAL_ERROR, "intake generation is bound to a different job")
    generation, source_root = await accepted_generation_context(store, generation_id)
    if intake_metadata.get("source_root_id") != source_root.source_root_id:
        raise IntakeError(IntakeErrorCode.SOURCE_ROOT_CONFLICT, "intake source root binding does not match the accepted generation")
    return generation, source_root


async def iter_accepted_occurrences(store: StateStore, generation_id: str):
    """Yield only included occurrences bound to one accepted generation."""

    await accepted_generation_context(store, generation_id)
    async for occurrence in store.intake.iter_occurrences(generation_id):
        if occurrence.decision == ObservationDecision.INCLUDED.value:
            yield occurrence


def path_for_accepted_occurrence(source_root: SourceRoot, occurrence: ArtifactOccurrence) -> Path:
    """Resolve one accepted occurrence while rechecking its captured identity."""

    root = Path(source_root.normalized_locator)
    candidate = root / occurrence.relative_path
    try:
        candidate.relative_to(root)
        current = candidate.lstat()
    except (OSError, ValueError) as exc:
        raise IntakeError(IntakeErrorCode.TRAVERSAL_ERROR, "accepted occurrence is no longer available under its source root") from exc
    if occurrence.device_id != current.st_dev or occurrence.inode != current.st_ino:
        raise IntakeError(IntakeErrorCode.TRAVERSAL_ERROR, "accepted occurrence changed after intake")
    if occurrence.entry_type == ArtifactEntryType.FILE.value and not stat_module.S_ISREG(current.st_mode):
        raise IntakeError(IntakeErrorCode.TRAVERSAL_ERROR, "accepted file occurrence is no longer a regular file")
    return candidate


async def accept_generation(
    store: StateStore,
    generation_id: str,
    *,
    required_entry_types: tuple[ArtifactEntryType | str, ...] = (),
) -> IntakeGeneration:
    """Validate and atomically seal one complete BUILDING generation."""

    required = frozenset(getattr(item, "value", item) for item in required_entry_types)
    unsupported = required - {item.value for item in ArtifactEntryType}
    if unsupported:
        raise ValueError(f"unsupported required entry types: {sorted(unsupported)}")

    async with store.transaction() as transaction:
        generation = await store.intake.get_generation(generation_id)
        if generation is None:
            raise IntakeError(IntakeErrorCode.TRAVERSAL_ERROR, "intake generation does not exist")
        source_root = await store.intake.get_source_root(generation.source_root_id)
        if source_root is None:
            raise IntakeError(IntakeErrorCode.SOURCE_ROOT_CONFLICT, "intake generation source root does not exist")
        facts = await _manifest_facts(store, generation, source_root)

        if generation.state == IntakeGenerationState.ACCEPTED.value:
            if generation.manifest_digest != facts.digest:
                raise IntakeError(IntakeErrorCode.TRAVERSAL_ERROR, "accepted generation manifest no longer matches observations")
            return generation
        if generation.state != IntakeGenerationState.BUILDING.value:
            return generation

        failure_reason: str | None = None
        terminal_state = IntakeGenerationState.FAILED
        try:
            root = Path(source_root.normalized_locator)
            root_stat = root.lstat()
            if stat_module.S_ISLNK(root_stat.st_mode) or not stat_module.S_ISDIR(root_stat.st_mode):
                failure_reason = "source_guard_failed"
            elif facts.observed != generation.observed_entry_count:
                failure_reason = "generation_counter_mismatch"
            elif (
                facts.included != generation.included_entry_count
                or facts.excluded != generation.excluded_entry_count
                or facts.errors != generation.error_count
                or facts.total_bytes != generation.total_bytes
            ):
                failure_reason = "generation_counter_mismatch"
            elif facts.observed > source_root.allowed_root_policy.max_entries or facts.total_bytes > source_root.allowed_root_policy.max_bytes:
                failure_reason = "budget_exceeded"
                terminal_state = IntakeGenerationState.BLOCKED
            elif facts.errors:
                failure_reason = "unresolved_occurrence_errors"
            elif not required.issubset(facts.included_entry_types):
                missing = sorted(required - facts.included_entry_types)
                failure_reason = f"required_entry_type_missing:{','.join(missing)}"
        except OSError:
            failure_reason = "source_guard_failed"

        if failure_reason is not None:
            failed = replace(
                generation,
                state=terminal_state,
                completed_at=datetime.now(UTC),
                failure_reason=failure_reason,
            )
            await store.intake.update_generation(failed, transaction=transaction)
            await store.events.store(
                generation.source_root_id,
                f"atlas.intake.{terminal_state.value}",
                {
                    "generation_id": generation.generation_id,
                    "source_root_id": generation.source_root_id,
                    "reason": failure_reason,
                },
                transaction=transaction,
            )
            return failed

        accepted = replace(
            generation,
            state=IntakeGenerationState.ACCEPTED,
            manifest_digest=facts.digest,
            completed_at=datetime.now(UTC),
            failure_reason=None,
        )
        await store.intake.update_generation(accepted, transaction=transaction)
        await store.events.store(
            generation.source_root_id,
            "atlas.intake.accepted",
            {
                "generation_id": generation.generation_id,
                "source_root_id": generation.source_root_id,
                "manifest_digest": facts.digest,
                "observed_entry_count": facts.observed,
            },
            transaction=transaction,
        )
        return accepted


@dataclass
class _Counters:
    observed: int = 0
    included: int = 0
    excluded: int = 0
    errors: int = 0
    total_bytes: int = 0
    sequence: int = 0


def _entry_type(mode: int) -> ArtifactEntryType:
    if stat_module.S_ISREG(mode):
        return ArtifactEntryType.FILE
    if stat_module.S_ISDIR(mode):
        return ArtifactEntryType.DIRECTORY
    if stat_module.S_ISLNK(mode):
        return ArtifactEntryType.SYMLINK
    return ArtifactEntryType.SPECIAL


def _special_kind(mode: int) -> str:
    if stat_module.S_ISFIFO(mode):
        return "fifo"
    if stat_module.S_ISSOCK(mode):
        return "socket"
    if stat_module.S_ISCHR(mode):
        return "character_device"
    if stat_module.S_ISBLK(mode):
        return "block_device"
    return "special"


def _reason_from_os_error(error: OSError) -> str:
    if isinstance(error, PermissionError):
        return "permission_denied"
    if isinstance(error, FileNotFoundError):
        return "entry_disappeared"
    if isinstance(error, NotADirectoryError):
        return "not_a_directory"
    return "filesystem_error"


def _safe_relative(root: Path, path: Path) -> str:
    relative = os.path.relpath(path, root).replace(os.sep, "/")
    return relative if relative != "." else "."


def _error_relative_path(relative_path: str, reason: str, sequence: int) -> str:
    digest = hashlib.sha256(f"{relative_path}\0{reason}\0{sequence}".encode("utf-8", "surrogatepass")).hexdigest()[:32]
    return f"__atlas_errors__/{digest}"


def _occurrence_id(generation_id: str, path_key: str, sequence: int) -> str:
    return str(uuid5(NAMESPACE_URL, f"atlas:occurrence:{generation_id}:{sequence}:{path_key}"))


def _mode_bits(mode: int) -> int:
    return mode & 0o177777


async def build_intake_generation(
    store: StateStore,
    source_root: SourceRoot,
    *,
    policy: IntakeTraversalPolicy | None = None,
    capabilities: SourceAccessCapabilities | None = None,
    generation_id: str | None = None,
    supersedes_generation_id: str | None = None,
) -> IntakeTraversalResult:
    """Persist one bounded source observation without accepting it.

    A stable source produces the same relative-path/metadata ordering.  The
    generated IDs are scoped to the generation and are intentionally excluded
    from the later manifest identity.  The function never follows a symlink,
    crosses a mount, or admits a special file unless the registered source
    policy explicitly allows it.
    """

    traversal_policy = policy or IntakeTraversalPolicy()
    observed_capabilities = capabilities or probe_platform_capabilities()
    capability_decision = source_root.allowed_root_policy.assess_capabilities(
        observed_capabilities,
        mode=SourceAccessMode.STRONG,
    )
    if not capability_decision.allowed:
        missing = ",".join(capability_decision.missing_capabilities)
        raise IntakeError(
            IntakeErrorCode.SOURCE_ACCESS_CAPABILITY_UNSUPPORTED,
            f"strong source access is unavailable: {missing}",
        )
    existing_root = await store.intake.get_source_root(source_root.source_root_id)
    if existing_root is None:
        try:
            async with store.transaction() as transaction:
                await store.intake.create_source_root(source_root, transaction=transaction)
        except sqlite3.IntegrityError as exc:
            raise IntakeError(IntakeErrorCode.SOURCE_ROOT_CONFLICT, "source root registration failed") from exc
    elif (
        existing_root.provider_type != source_root.provider_type
        or existing_root.normalized_locator != source_root.normalized_locator
        or existing_root.policy_digest != source_root.policy_digest
        or existing_root.schema_version != source_root.schema_version
    ):
        raise IntakeError(IntakeErrorCode.SOURCE_ROOT_CONFLICT, "source root identity or policy conflicts with the registered record")
    else:
        source_root = existing_root

    generation = IntakeGeneration(
        generation_id=generation_id or str(uuid4()),
        source_root_id=source_root.source_root_id,
        traversal_policy_digest=traversal_policy.digest_for(source_root),
        state=IntakeGenerationState.BUILDING,
        created_at=datetime.now(UTC),
        supersedes_generation_id=supersedes_generation_id,
    )
    async with store.transaction() as transaction:
        await store.intake.create_generation(generation, transaction=transaction)

    counters = _Counters()
    started = time.monotonic()
    seen_path_keys: set[str] = set()
    root = Path(source_root.normalized_locator)
    try:
        root_stat = root.lstat()
    except OSError:
        generation = await _fail_generation(store, generation, IntakeErrorCode.SOURCE_UNAVAILABLE.value)
        return IntakeTraversalResult(generation, 0, time.monotonic() - started, False)
    if stat_module.S_ISLNK(root_stat.st_mode):
        generation = await _fail_generation(store, generation, IntakeErrorCode.SOURCE_SYMLINK.value)
        return IntakeTraversalResult(generation, 0, time.monotonic() - started, False)
    if not stat_module.S_ISDIR(root_stat.st_mode):
        generation = await _fail_generation(store, generation, IntakeErrorCode.SOURCE_NOT_DIRECTORY.value)
        return IntakeTraversalResult(generation, 0, time.monotonic() - started, False)

    root_device = root_stat.st_dev
    root_real = os.path.realpath(root)
    visited_directories: set[tuple[int, int]] = {(root_stat.st_dev, root_stat.st_ino)}
    complete = True

    async def persist(
        *,
        relative_path: str,
        entry_type: ArtifactEntryType,
        decision: ObservationDecision,
        stat_result: os.stat_result | None,
        link_status: LinkStatus = LinkStatus.NONE,
        special_kind: str | None = None,
        exclusion_reason: str | None = None,
        error_reason: str | None = None,
        count_bytes: bool = False,
    ) -> bool:
        nonlocal generation
        if counters.observed >= source_root.allowed_root_policy.max_entries:
            return False
        counters.sequence += 1
        normalized, path_key = normalize_relative_path(
            relative_path,
            case_sensitive=source_root.allowed_root_policy.case_sensitive,
        )
        occurrence = ArtifactOccurrence(
            occurrence_id=_occurrence_id(generation.generation_id, path_key, counters.sequence),
            generation_id=generation.generation_id,
            source_root_id=source_root.source_root_id,
            relative_path=normalized,
            path_key=path_key,
            entry_type=entry_type,
            observation_sequence=counters.sequence,
            decision=decision,
            size_bytes=(stat_result.st_size if stat_result is not None and entry_type is ArtifactEntryType.FILE else None),
            mode_bits=_mode_bits(stat_result.st_mode) if stat_result is not None else None,
            observed_at=datetime.now(UTC),
            modified_time_ns=(stat_result.st_mtime_ns if stat_result is not None and stat_result.st_mtime_ns >= 0 else None),
            device_id=(stat_result.st_dev if stat_result is not None and stat_result.st_dev >= 0 else None),
            inode=(stat_result.st_ino if stat_result is not None and stat_result.st_ino >= 0 else None),
            link_status=link_status,
            special_kind=special_kind,
            exclusion_reason=exclusion_reason,
            error_reason=error_reason,
        )
        next_total_bytes = counters.total_bytes
        if count_bytes and occurrence.size_bytes is not None:
            next_total_bytes += occurrence.size_bytes
        next_counters = replace(
            counters,
            observed=counters.observed + 1,
            included=counters.included + int(decision is ObservationDecision.INCLUDED),
            excluded=counters.excluded + int(decision is ObservationDecision.EXCLUDED),
            errors=counters.errors + int(decision is ObservationDecision.ERROR),
            total_bytes=next_total_bytes,
        )
        next_generation = replace(
            generation,
            observed_entry_count=next_counters.observed,
            included_entry_count=next_counters.included,
            excluded_entry_count=next_counters.excluded,
            error_count=next_counters.errors,
            total_bytes=next_counters.total_bytes,
        )
        async with store.transaction() as transaction:
            await store.intake.append_occurrence(occurrence, transaction=transaction)
            await store.intake.update_generation(next_generation, transaction=transaction)
        seen_path_keys.add(path_key)
        counters.observed = next_counters.observed
        counters.included = next_counters.included
        counters.excluded = next_counters.excluded
        counters.errors = next_counters.errors
        counters.total_bytes = next_counters.total_bytes
        generation = next_generation
        return True

    async def persist_error(relative_path: str, reason: str) -> bool:
        nonlocal complete, generation
        if counters.errors >= traversal_policy.max_errors:
            complete = False
            generation = await _block_generation(store, generation, IntakeErrorCode.BUDGET_EXHAUSTED.value)
            return False
        error_path = _error_relative_path(relative_path, reason, counters.sequence + 1)
        while True:
            _, error_key = normalize_relative_path(
                error_path,
                case_sensitive=source_root.allowed_root_policy.case_sensitive,
            )
            if error_key not in seen_path_keys:
                break
            error_path = _error_relative_path(error_path, reason, counters.sequence + 2)
        persisted = await persist(
            relative_path=error_path,
            entry_type=ArtifactEntryType.SPECIAL,
            decision=ObservationDecision.ERROR,
            stat_result=None,
            special_kind="traversal_error",
            error_reason=reason,
        )
        if not persisted:
            complete = False
            generation = await _block_generation(store, generation, IntakeErrorCode.BUDGET_EXHAUSTED.value)
            return False
        return True

    async def budget_check() -> bool:
        nonlocal complete, generation
        if time.monotonic() - started >= traversal_policy.max_duration_seconds:
            complete = False
            generation = await _block_generation(store, generation, "time_budget_exceeded")
            return False
        if counters.observed >= source_root.allowed_root_policy.max_entries:
            complete = False
            generation = await _block_generation(store, generation, "entry_budget_exceeded")
            return False
        return True

    async def visit_directory(directory: Path, relative_directory: str, depth: int) -> None:
        nonlocal complete, generation
        if not await budget_check():
            return
        children: list[os.DirEntry[str]] = []
        overflow = False
        try:
            with os.scandir(directory) as entries:
                for index, entry in enumerate(entries):
                    if index >= traversal_policy.max_children:
                        overflow = True
                        break
                    children.append(entry)
        except OSError as exc:
            await persist_error(relative_directory, _reason_from_os_error(exc))
            return
        try:
            decorated = []
            for entry in children:
                child_relative = f"{relative_directory}/{entry.name}" if relative_directory != "." else entry.name
                try:
                    _, child_key = normalize_relative_path(
                        child_relative,
                        case_sensitive=source_root.allowed_root_policy.case_sensitive,
                    )
                except ValueError:
                    child_key = _error_relative_path(child_relative, "path_normalization_failed", 0)
                decorated.append((child_key, child_relative, entry))
            decorated.sort(key=lambda item: (item[0], item[1]))
        except Exception:
            await persist_error(relative_directory, "directory_ordering_failed")
            complete = False
            generation = await _block_generation(store, generation, IntakeErrorCode.TRAVERSAL_ERROR.value)
            return

        if depth >= source_root.allowed_root_policy.max_depth and decorated:
            complete = False
            await persist_error(relative_directory, "depth_budget_exceeded")
            generation = await _block_generation(store, generation, "depth_budget_exceeded")
            return

        for _, child_relative, entry in decorated:
            if not await budget_check():
                return
            try:
                normalized, _ = normalize_relative_path(
                    child_relative,
                    case_sensitive=source_root.allowed_root_policy.case_sensitive,
                )
                if len(normalized) > source_root.allowed_root_policy.max_path_length:
                    raise ValueError("path length exceeds policy")
                _, child_key = normalize_relative_path(
                    normalized,
                    case_sensitive=source_root.allowed_root_policy.case_sensitive,
                )
                if child_key in seen_path_keys:
                    if not await persist_error(child_relative, "path_key_collision"):
                        return
                    continue
                child_path = Path(entry.path)
                child_stat = child_path.lstat()
            except (OSError, ValueError) as exc:
                reason = "path_length_exceeded" if isinstance(exc, ValueError) else _reason_from_os_error(exc)
                if not await persist_error(child_relative, reason):
                    return
                continue

            kind = _entry_type(child_stat.st_mode)
            link_status = LinkStatus.NONE
            decision = ObservationDecision.INCLUDED
            exclusion_reason: str | None = None
            error_reason: str | None = None
            special_kind: str | None = None
            target_stat: os.stat_result | None = None
            should_descend = kind is ArtifactEntryType.DIRECTORY

            if kind is ArtifactEntryType.SYMLINK:
                if not source_root.allowed_root_policy.follow_symlinks:
                    link_status = LinkStatus.NOT_FOLLOWED
                    should_descend = False
                else:
                    try:
                        target_stat = child_path.stat()
                        link_status = LinkStatus.RESOLVED
                        target_real = os.path.realpath(child_path)
                        if os.path.commonpath((root_real, target_real)) != root_real:
                            decision = ObservationDecision.ERROR
                            error_reason = "symlink_target_outside_root"
                            should_descend = False
                        elif stat_module.S_ISDIR(target_stat.st_mode):
                            should_descend = True
                            target_identity = (target_stat.st_dev, target_stat.st_ino)
                            if target_identity in visited_directories:
                                link_status = LinkStatus.LOOP
                                decision = ObservationDecision.ERROR
                                error_reason = "symlink_loop"
                                should_descend = False
                            elif not source_root.allowed_root_policy.cross_mounts and target_stat.st_dev != root_device:
                                decision = ObservationDecision.EXCLUDED
                                exclusion_reason = "cross_mount_not_allowed"
                                should_descend = False
                            else:
                                visited_directories.add(target_identity)
                        elif not source_root.allowed_root_policy.cross_mounts and target_stat.st_dev != root_device:
                            decision = ObservationDecision.EXCLUDED
                            exclusion_reason = "cross_mount_not_allowed"
                    except FileNotFoundError:
                        link_status = LinkStatus.DANGLING
                        decision = ObservationDecision.ERROR
                        error_reason = "dangling_symlink"
                        should_descend = False
                    except OSError as exc:
                        link_status = LinkStatus.DANGLING
                        decision = ObservationDecision.ERROR
                        error_reason = _reason_from_os_error(exc)
                        should_descend = False
            elif kind is ArtifactEntryType.DIRECTORY:
                if not source_root.allowed_root_policy.cross_mounts and child_stat.st_dev != root_device:
                    decision = ObservationDecision.EXCLUDED
                    exclusion_reason = "cross_mount_not_allowed"
                    should_descend = False
                else:
                    identity = (child_stat.st_dev, child_stat.st_ino)
                    if identity in visited_directories:
                        decision = ObservationDecision.ERROR
                        error_reason = "directory_loop"
                        should_descend = False
                    else:
                        visited_directories.add(identity)
            elif kind is ArtifactEntryType.SPECIAL:
                special_kind = _special_kind(child_stat.st_mode)
                if not source_root.allowed_root_policy.allow_special_files:
                    decision = ObservationDecision.EXCLUDED
                    exclusion_reason = "special_file_not_allowed"

            if kind is ArtifactEntryType.FILE and decision is ObservationDecision.INCLUDED:
                if counters.total_bytes + child_stat.st_size > source_root.allowed_root_policy.max_bytes:
                    decision = ObservationDecision.EXCLUDED
                    exclusion_reason = "byte_budget_exceeded"
                    complete = False

            if not await persist(
                relative_path=child_relative,
                entry_type=kind,
                decision=decision,
                stat_result=child_stat,
                link_status=link_status,
                special_kind=special_kind,
                exclusion_reason=exclusion_reason,
                error_reason=error_reason,
                count_bytes=kind is ArtifactEntryType.FILE and decision is ObservationDecision.INCLUDED,
            ):
                complete = False
                generation = await _block_generation(store, generation, "entry_budget_exceeded")
                return

            if decision is ObservationDecision.ERROR and counters.errors >= traversal_policy.max_errors:
                complete = False
                generation = await _block_generation(store, generation, IntakeErrorCode.BUDGET_EXHAUSTED.value)
                return
            if decision is ObservationDecision.EXCLUDED and exclusion_reason == "byte_budget_exceeded":
                complete = False
                generation = await _block_generation(store, generation, "byte_budget_exceeded")
                return
            if should_descend:
                next_directory = child_path
                if kind is ArtifactEntryType.SYMLINK and target_stat is not None:
                    next_directory = child_path
                await visit_directory(next_directory, child_relative, depth + 1)
                if not complete:
                    return

        if overflow:
            complete = False
            await persist_error(relative_directory, "directory_fanout_budget_exceeded")
            generation = await _block_generation(store, generation, "directory_fanout_budget_exceeded")

    try:
        await visit_directory(root, ".", 0)
    except IntakeError:
        raise
    except Exception as exc:
        complete = False
        generation = await _block_generation(store, generation, IntakeErrorCode.TRAVERSAL_ERROR.value)
        raise IntakeError(IntakeErrorCode.TRAVERSAL_ERROR, "traversal failed after durable partial evidence") from exc

    return IntakeTraversalResult(generation, counters.observed, time.monotonic() - started, complete and generation.state == IntakeGenerationState.BUILDING.value)


async def _fail_generation(store: StateStore, generation: IntakeGeneration, reason: str) -> IntakeGeneration:
    failed = replace(
        generation,
        state=IntakeGenerationState.FAILED,
        completed_at=datetime.now(UTC),
        failure_reason=reason,
    )
    async with store.transaction() as transaction:
        await store.intake.update_generation(failed, transaction=transaction)
    return failed


async def _block_generation(store: StateStore, generation: IntakeGeneration, reason: str) -> IntakeGeneration:
    if generation.state != IntakeGenerationState.BUILDING.value:
        return generation
    blocked = replace(
        generation,
        state=IntakeGenerationState.BLOCKED,
        completed_at=datetime.now(UTC),
        failure_reason=reason,
    )
    async with store.transaction() as transaction:
        await store.intake.update_generation(blocked, transaction=transaction)
    return blocked


__all__ = [
    "IntakeError",
    "IntakeErrorCode",
    "IntakeGenerationBuilder",
    "IntakeTraversalPolicy",
    "IntakeTraversalResult",
    "accept_generation",
    "accepted_generation_context",
    "accepted_generation_context_for_job",
    "build_intake_generation",
    "iter_accepted_occurrences",
    "path_for_accepted_occurrence",
    "manifest_digest_for_generation",
]
