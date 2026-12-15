"""Reference-safe retention planning, execution, and reconciliation.

Retention is deliberately a two-authority operation: the StateStore owns
references, holds, plans, and evidence; a provider owns the final byte/object
operation.  The manager never derives a deletion target from an arbitrary
filesystem path and never treats an unavailable provider observation as a
successful delete.
"""

from __future__ import annotations

import errno
import os
import stat as stat_module
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from atlas.models.contracts import aware_utc, bounded_text, document_digest
from atlas.persistence.base import StateStore

from .models import (
    CleanupAttempt,
    CleanupAttemptStatus,
    RetentionEligibility,
    RetentionHold,
    RetentionHoldKind,
    RetentionObject,
    RetentionObjectStatus,
    RetentionPlan,
    RetentionPlanItem,
    RetentionPlanItemStatus,
    RetentionPolicy,
    RetentionPolicyError,
    RetentionTombstone,
    TombstoneStatus,
)


class RetentionExecutionError(RuntimeError):
    """A retention command cannot safely continue."""


@dataclass(frozen=True)
class RetentionDeletionReceipt:
    """Provider observation returned after a bounded delete or reconciliation."""

    status: TombstoneStatus | str
    bytes_deleted: int = 0
    reason: str = "provider_observed"
    provider_status: str | None = None

    def __post_init__(self) -> None:
        normalized = getattr(self.status, "value", self.status)
        if normalized not in {item.value for item in TombstoneStatus}:
            raise RetentionPolicyError(f"unsupported provider deletion status {normalized!r}")
        object.__setattr__(self, "status", str(normalized))
        if isinstance(self.bytes_deleted, bool) or not isinstance(self.bytes_deleted, int) or self.bytes_deleted < 0:
            raise RetentionPolicyError("bytes_deleted must be a non-negative integer")
        object.__setattr__(self, "reason", bounded_text(self.reason, field_name="provider_reason", maximum=2048))
        if self.provider_status is not None:
            object.__setattr__(self, "provider_status", bounded_text(self.provider_status, field_name="provider_status", maximum=256))


@dataclass(frozen=True)
class RetentionExecutionResult:
    """Bounded summary of one execution or reconciliation command."""

    plan_id: str
    status: str
    attempted: int
    deleted: int
    already_absent: int
    blocked: int
    failed: int
    unknown: int
    bytes_deleted: int
    remaining: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "status": self.status,
            "attempted": self.attempted,
            "deleted": self.deleted,
            "already_absent": self.already_absent,
            "blocked": self.blocked,
            "failed": self.failed,
            "unknown": self.unknown,
            "bytes_deleted": self.bytes_deleted,
            "remaining": self.remaining,
        }


class RetentionDeletionProvider(Protocol):
    """Provider-owned deletion boundary."""

    @property
    def provider(self) -> str: ...

    async def delete(self, target: RetentionObject, *, reason: str) -> RetentionDeletionReceipt: ...


class SafeManagedPathDeleter:
    """Delete one regular file below a fixed, non-symlink managed root.

    Provider keys are walked with directory file descriptors and
    ``O_NOFOLLOW``.  The caller cannot supply an absolute path, a parent
    traversal, or a replacement target.  A hard link, type mismatch, size
    mismatch, symlink, or unsupported platform is a non-success observation.
    """

    provider = "managed_filesystem"

    def __init__(self, root: str | Path, *, root_id: str = "default") -> None:
        candidate = Path(root).expanduser()
        if not candidate.is_absolute():
            raise RetentionExecutionError("managed retention root must be absolute")
        if candidate.is_symlink() or not candidate.is_dir():
            raise RetentionExecutionError("managed retention root must be an existing real directory")
        self.root = candidate.resolve(strict=True)
        self.root_id = bounded_text(root_id, field_name="managed_root_id", maximum=256)

    @staticmethod
    def _unsupported() -> RetentionDeletionReceipt:
        return RetentionDeletionReceipt(TombstoneStatus.BLOCKED, reason="safe_directory_walk_unavailable", provider_status="unsupported")

    def _open_parent(self, key: str) -> tuple[int, str, list[int]]:
        if os.name != "posix" or not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
            raise OSError(errno.ENOTSUP, "safe directory walk is unavailable")
        parts = key.split("/")
        leaf = parts[-1]
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
        root_fd = os.open(self.root, flags)
        descriptors = [root_fd]
        try:
            current = root_fd
            for component in parts[:-1]:
                child = os.open(component, flags, dir_fd=current)
                descriptors.append(child)
                current = child
            return current, leaf, descriptors
        except BaseException:
            for descriptor in reversed(descriptors):
                try:
                    os.close(descriptor)
                except OSError:
                    pass
            raise

    @staticmethod
    def _close_descriptors(descriptors: list[int]) -> None:
        for descriptor in reversed(descriptors):
            try:
                os.close(descriptor)
            except OSError:
                pass

    @staticmethod
    def _provider_error(exc: OSError, *, reason: str) -> RetentionDeletionReceipt:
        provider_status = errno.errorcode.get(exc.errno or 0, "OSERROR")
        if exc.errno in {errno.ENOENT, errno.ENOTDIR}:
            return RetentionDeletionReceipt(TombstoneStatus.ALREADY_ABSENT, reason="provider_object_absent", provider_status=provider_status)
        if exc.errno in {errno.EACCES, errno.EPERM, errno.ELOOP, errno.ENOTSUP}:
            return RetentionDeletionReceipt(TombstoneStatus.BLOCKED, reason=reason, provider_status=provider_status)
        return RetentionDeletionReceipt(TombstoneStatus.UNKNOWN, reason=reason, provider_status=provider_status)

    def _validate_target(self, target: RetentionObject) -> RetentionDeletionReceipt | None:
        if target.provider != self.provider:
            return RetentionDeletionReceipt(TombstoneStatus.BLOCKED, reason="provider_identity_mismatch", provider_status="provider")
        if target.managed_root_id is not None and target.managed_root_id != self.root_id:
            return RetentionDeletionReceipt(TombstoneStatus.BLOCKED, reason="managed_root_identity_mismatch", provider_status="root")
        return None

    def _delete_sync(self, target: RetentionObject) -> RetentionDeletionReceipt:
        invalid = self._validate_target(target)
        if invalid is not None:
            return invalid
        if os.name != "posix" or not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
            return self._unsupported()
        descriptors: list[int] = []
        try:
            try:
                parent_fd, leaf, descriptors = self._open_parent(target.provider_key)
            except OSError as exc:
                return self._provider_error(exc, reason="safe_parent_walk_failed")
            try:
                observed = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
            except OSError as exc:
                return self._provider_error(exc, reason="provider_object_observation_failed")
            if stat_module.S_ISLNK(observed.st_mode):
                return RetentionDeletionReceipt(TombstoneStatus.BLOCKED, reason="provider_object_is_symlink", provider_status="symlink")
            if not stat_module.S_ISREG(observed.st_mode):
                return RetentionDeletionReceipt(TombstoneStatus.BLOCKED, reason="provider_object_is_not_regular", provider_status="type")
            if observed.st_nlink != 1:
                return RetentionDeletionReceipt(TombstoneStatus.BLOCKED, reason="provider_object_has_multiple_links", provider_status="nlink")
            if observed.st_size != target.size_bytes:
                return RetentionDeletionReceipt(TombstoneStatus.BLOCKED, reason="provider_object_size_changed", provider_status="size")
            try:
                file_fd = os.open(leaf, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=parent_fd)
            except OSError as exc:
                return self._provider_error(exc, reason="provider_object_open_failed")
            try:
                verified = os.fstat(file_fd)
                if (
                    verified.st_dev != observed.st_dev
                    or verified.st_ino != observed.st_ino
                    or verified.st_size != target.size_bytes
                    or verified.st_nlink != 1
                ):
                    return RetentionDeletionReceipt(TombstoneStatus.UNKNOWN, reason="provider_object_changed_during_observation", provider_status="race")
            finally:
                os.close(file_fd)
            try:
                os.unlink(leaf, dir_fd=parent_fd)
                os.fsync(parent_fd)
            except OSError as exc:
                return self._provider_error(exc, reason="provider_unlink_not_confirmed")
            return RetentionDeletionReceipt(TombstoneStatus.DELETED, bytes_deleted=target.size_bytes, reason="provider_unlink_confirmed", provider_status="unlinked")
        finally:
            self._close_descriptors(descriptors)

    async def delete(self, target: RetentionObject, *, reason: str) -> RetentionDeletionReceipt:
        del reason
        return self._delete_sync(target)

    def _reconcile_sync(self, target: RetentionObject) -> RetentionDeletionReceipt:
        invalid = self._validate_target(target)
        if invalid is not None:
            return invalid
        if os.name != "posix" or not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
            return self._unsupported()
        descriptors: list[int] = []
        try:
            try:
                parent_fd, leaf, descriptors = self._open_parent(target.provider_key)
            except OSError as exc:
                if exc.errno in {errno.ENOENT, errno.ENOTDIR}:
                    return RetentionDeletionReceipt(TombstoneStatus.UNKNOWN, reason="provider_root_or_parent_unknown", provider_status="absent_parent")
                return self._provider_error(exc, reason="safe_reconcile_walk_failed")
            try:
                observed = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
            except OSError as exc:
                if exc.errno == errno.ENOENT:
                    return RetentionDeletionReceipt(TombstoneStatus.ALREADY_ABSENT, reason="provider_object_absent_after_interruption", provider_status="absent")
                return self._provider_error(exc, reason="provider_reconcile_observation_failed")
            if stat_module.S_ISLNK(observed.st_mode) or not stat_module.S_ISREG(observed.st_mode):
                return RetentionDeletionReceipt(TombstoneStatus.BLOCKED, reason="provider_object_type_changed", provider_status="type")
            return RetentionDeletionReceipt(TombstoneStatus.UNKNOWN, reason="provider_object_remains_present_after_interruption", provider_status="present")
        finally:
            self._close_descriptors(descriptors)

    async def reconcile(self, target: RetentionObject) -> RetentionDeletionReceipt:
        return self._reconcile_sync(target)


class ContentStoreDeletionAdapter:
    """Use a content provider only when it explicitly advertises tombstones."""

    provider = "content_store"

    def __init__(self, content_store: Any) -> None:
        self._content_store = content_store

    async def delete(self, target: RetentionObject, *, reason: str) -> RetentionDeletionReceipt:
        if target.provider != self.provider:
            return RetentionDeletionReceipt(TombstoneStatus.BLOCKED, reason="provider_identity_mismatch", provider_status="provider")
        capabilities = getattr(self._content_store, "capabilities", None)
        if capabilities is None or not getattr(capabilities, "supports_tombstone", False):
            return RetentionDeletionReceipt(TombstoneStatus.BLOCKED, reason="provider_tombstone_unsupported", provider_status="unsupported")
        try:
            await self._content_store.tombstone(target.provider_key, reason=reason)
        except Exception as exc:  # provider detail never enters durable evidence
            return RetentionDeletionReceipt(
                TombstoneStatus.FAILED,
                reason="provider_tombstone_failed",
                provider_status=type(exc).__name__[:256] or "provider_error",
            )
        return RetentionDeletionReceipt(TombstoneStatus.DELETED, bytes_deleted=target.size_bytes, reason="provider_tombstone_confirmed", provider_status="tombstoned")


class RetentionManager:
    """Create immutable plans and execute only their revalidated items."""

    _SAFETY_BLOCKS = frozenset(
        {
            "active_hold",
            "referenced",
            "leased",
            "active_or_nonterminal",
            "unknown_ownership",
            "backup_unverified",
            "replay_unverified",
            "object_in_deletion",
            "object_blocked",
        }
    )

    def __init__(
        self,
        store: StateStore,
        *,
        providers: Mapping[str, RetentionDeletionProvider] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._providers = dict(providers or {})
        self._clock = clock or (lambda: datetime.now(UTC))
        for provider_name, provider in self._providers.items():
            bounded_text(provider_name, field_name="provider_name", maximum=256)
            if getattr(provider, "provider", provider_name) != provider_name:
                raise RetentionExecutionError("provider map key does not match provider identity")

    def _now(self, value: datetime | None) -> datetime:
        return aware_utc(value if value is not None else self._clock(), field_name="retention_now")

    @staticmethod
    def _limit(value: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= 1000:
            raise ValueError("retention operation limit must be between 1 and 1000")
        return value

    @staticmethod
    def _hold_digest(holds: tuple[RetentionHold, ...] | list[RetentionHold]) -> str:
        return document_digest({"holds": [hold.record_digest for hold in holds if hold.active]})

    @classmethod
    def _eligibility(
        cls,
        target: RetentionObject,
        policy: RetentionPolicy,
        holds: tuple[RetentionHold, ...] | list[RetentionHold],
        *,
        now: datetime,
    ) -> RetentionEligibility:
        current = aware_utc(now, field_name="retention_now")
        rule = policy.rule_for(target.retention_class)
        active_holds = tuple(hold for hold in holds if hold.active)
        hold_ids = tuple(hold.hold_id for hold in active_holds)
        hold_digest = cls._hold_digest(active_holds)
        precondition = document_digest(
            {
                "object_digest": target.record_digest,
                "hold_digest": hold_digest,
                "policy_digest": policy.policy_digest,
            }
        )
        eligible_at = max(target.created_at, target.last_referenced_at or target.created_at) + timedelta(seconds=rule.minimum_age_seconds)
        if target.status == RetentionObjectStatus.DELETED.value:
            eligible, reason_code, reason = False, "already_deleted", "object is already durably marked deleted"
        elif target.status == RetentionObjectStatus.DELETING.value:
            eligible, reason_code, reason = False, "object_in_deletion", "object has an unresolved deletion in progress"
        elif target.status == RetentionObjectStatus.BLOCKED.value:
            eligible, reason_code, reason = False, "object_blocked", "object is blocked by a prior safety observation"
        elif rule.preserve_required:
            eligible, reason_code, reason = False, "preserved_class", "retention class is required preservation"
        elif active_holds:
            eligible, reason_code, reason = False, "active_hold", "one or more active retention holds apply"
        elif target.reference_count > 0:
            eligible, reason_code, reason = False, "referenced", "durable references remain"
        elif target.lease_count > 0:
            eligible, reason_code, reason = False, "leased", "durable leases remain"
        elif target.lifecycle_state != "terminal":
            eligible, reason_code, reason = False, "active_or_nonterminal", "lifecycle authority has not reached terminal state"
        elif target.ownership_state != "managed":
            eligible, reason_code, reason = False, "unknown_ownership", "object ownership is not managed by ATLAS"
        elif rule.backup_required and target.backup_state != "verified":
            eligible, reason_code, reason = False, "backup_unverified", "required backup evidence is not verified"
        elif rule.replay_required and target.backup_state != "verified":
            eligible, reason_code, reason = False, "replay_unverified", "required replay evidence is not verified"
        elif current < eligible_at:
            eligible, reason_code, reason = False, "too_young", "minimum retention age has not elapsed"
        elif not policy.deletion_enabled:
            eligible, reason_code, reason = False, "deletion_disabled", "policy snapshot does not enable deletion"
        else:
            eligible, reason_code, reason = True, "eligible", "all reference, hold, ownership, lifecycle, backup, and age checks passed"
        return RetentionEligibility(
            object_id=target.object_id,
            eligible=eligible,
            reason_code=reason_code,
            reason=reason,
            policy_digest=policy.policy_digest,
            observed_at=current,
            eligible_at=eligible_at,
            hold_ids=hold_ids,
            precondition_digest=precondition,
        )

    async def register_object(self, target: RetentionObject) -> None:
        async with self._store.transaction() as transaction:
            await self._store.retention.upsert_object(target, transaction=transaction)

    async def add_hold(
        self,
        *,
        object_id: str,
        hold_id: str,
        kind: RetentionHoldKind | str,
        reason: str,
        actor: str,
        created_at: datetime | None = None,
    ) -> RetentionHold:
        hold = RetentionHold(
            hold_id=hold_id,
            object_id=object_id,
            kind=kind,
            reason=reason,
            actor=actor,
            created_at=self._now(created_at),
        )
        async with self._store.transaction() as transaction:
            target = await self._store.retention.get_object(object_id)
            if target is None:
                raise RetentionExecutionError("cannot hold an unknown retention object")
            if target.status != RetentionObjectStatus.ACTIVE.value:
                raise RetentionExecutionError("cannot add a hold after retention cleanup has begun")
            await self._store.retention.add_hold(hold, transaction=transaction)
        return hold

    async def release_hold(self, hold_id: str, *, released_at: datetime | None = None) -> RetentionHold:
        when = self._now(released_at)
        async with self._store.transaction() as transaction:
            released = await self._store.retention.release_hold(hold_id, released_at=when, transaction=transaction)
        if released is None:
            raise RetentionExecutionError("retention hold does not exist")
        return released

    async def create_plan(
        self,
        policy: RetentionPolicy,
        *,
        actor: str,
        reason: str,
        now: datetime | None = None,
        limit: int = 1000,
        plan_id: str | None = None,
    ) -> RetentionPlan:
        if not isinstance(policy, RetentionPolicy):
            raise TypeError("policy must be a RetentionPolicy")
        limit = self._limit(limit)
        observed_at = self._now(now)
        normalized_actor = bounded_text(actor, field_name="retention_actor", maximum=256)
        normalized_reason = bounded_text(reason, field_name="retention_reason", maximum=2048)
        selected_plan_id = plan_id or f"retention-plan-{uuid4().hex}"
        async with self._store.transaction() as transaction:
            objects = await self._store.retention.list_objects(limit=limit)
            items: list[RetentionPlanItem] = []
            for target in objects:
                holds = await self._store.retention.list_holds(target.object_id, active_only=True)
                eligibility = self._eligibility(target, policy, holds, now=observed_at)
                decision = "eligible" if eligibility.eligible else ("blocked" if eligibility.reason_code in self._SAFETY_BLOCKS else "retain")
                execution_status = RetentionPlanItemStatus.PENDING.value if eligibility.eligible else (
                    RetentionPlanItemStatus.BLOCKED.value if decision == "blocked" else RetentionPlanItemStatus.RETAINED.value
                )
                item_id = f"{selected_plan_id}:{target.object_id}"
                items.append(
                    RetentionPlanItem(
                        item_id=item_id,
                        plan_id=selected_plan_id,
                        object_id=target.object_id,
                        decision=decision,
                        reason_code=eligibility.reason_code,
                        reason=eligibility.reason,
                        object_digest=target.record_digest,
                        hold_digest=self._hold_digest(holds),
                        precondition_digest=eligibility.precondition_digest,
                        size_bytes=target.size_bytes,
                        execution_status=execution_status,
                    )
                )
            plan = RetentionPlan(
                plan_id=selected_plan_id,
                policy_version=policy.policy_version,
                policy_digest=policy.policy_digest,
                policy_document=policy.to_dict(),
                created_at=observed_at,
                actor=normalized_actor,
                reason=normalized_reason,
                item_count=len(items),
                eligible_count=sum(item.decision == "eligible" for item in items),
                eligible_bytes=sum(item.size_bytes for item in items if item.decision == "eligible"),
                precondition_digest=document_digest({"policy_digest": policy.policy_digest, "items": [item.precondition_digest for item in items]}),
            )
            await self._store.retention.save_policy(policy, transaction=transaction)
            await self._store.retention.create_plan(plan, tuple(items), transaction=transaction)
        return plan

    async def confirm_plan(self, plan_id: str, *, actor: str, confirmed_at: datetime | None = None) -> RetentionPlan:
        normalized_actor = bounded_text(actor, field_name="retention_confirmer", maximum=256)
        when = self._now(confirmed_at)
        async with self._store.transaction() as transaction:
            plan = await self._store.retention.get_plan(plan_id)
            if plan is None:
                raise RetentionExecutionError("retention plan does not exist")
            policy = RetentionPolicy.from_dict(plan.policy_document)
            if policy.policy_digest != plan.policy_digest:
                raise RetentionExecutionError("retention plan policy snapshot digest is invalid")
            if not policy.deletion_enabled:
                raise RetentionExecutionError("retention policy does not enable deletion")
            if plan.status == "confirmed":
                return plan
            if plan.status != "planned":
                raise RetentionExecutionError("only a planned retention run can be confirmed")
            confirmed = plan.evolve(status="confirmed", confirmed_at=when, confirmed_by=normalized_actor)
            await self._store.retention.update_plan(confirmed, transaction=transaction)
            return confirmed

    async def _begin_attempt(self, plan: RetentionPlan, item: RetentionPlanItem, target: RetentionObject, *, now: datetime) -> CleanupAttempt:
        attempt_number = await self._store.retention.next_attempt_number(item.item_id)
        attempt = CleanupAttempt(
            attempt_id=f"retention-attempt-{uuid4().hex}",
            plan_id=plan.plan_id,
            item_id=item.item_id,
            object_id=target.object_id,
            attempt_number=attempt_number,
            status=CleanupAttemptStatus.IN_FLIGHT,
            started_at=now,
            precondition_digest=item.precondition_digest,
        )
        in_flight = item.evolve(execution_status=RetentionPlanItemStatus.IN_FLIGHT.value, last_attempt_id=attempt.attempt_id)
        async with self._store.transaction() as transaction:
            await self._store.retention.update_plan_item(in_flight, transaction=transaction)
            await self._store.retention.update_object_status(target.object_id, status=RetentionObjectStatus.DELETING.value, transaction=transaction)
            await self._store.retention.append_attempt(attempt, transaction=transaction)
        return attempt

    async def _persist_outcome(
        self,
        plan: RetentionPlan,
        item: RetentionPlanItem,
        target: RetentionObject,
        attempt: CleanupAttempt,
        receipt: RetentionDeletionReceipt,
        *,
        now: datetime,
    ) -> None:
        status = receipt.status
        if status == TombstoneStatus.REQUESTED.value:
            status = TombstoneStatus.UNKNOWN.value
            receipt = RetentionDeletionReceipt(status, reason="provider_left_deletion_unresolved", provider_status=receipt.provider_status)
        if status == TombstoneStatus.DELETED.value and receipt.bytes_deleted != target.size_bytes:
            status = TombstoneStatus.UNKNOWN.value
            receipt = RetentionDeletionReceipt(
                status,
                reason="provider_size_confirmation_mismatch",
                provider_status=receipt.provider_status,
            )
        item_status = {
            TombstoneStatus.DELETED.value: RetentionPlanItemStatus.DELETED.value,
            TombstoneStatus.ALREADY_ABSENT.value: RetentionPlanItemStatus.ALREADY_ABSENT.value,
            TombstoneStatus.BLOCKED.value: RetentionPlanItemStatus.BLOCKED.value,
            TombstoneStatus.FAILED.value: RetentionPlanItemStatus.FAILED.value,
            TombstoneStatus.UNKNOWN.value: RetentionPlanItemStatus.UNKNOWN.value,
        }.get(status, RetentionPlanItemStatus.UNKNOWN.value)
        terminal_attempt_status = {
            RetentionPlanItemStatus.DELETED.value: CleanupAttemptStatus.DELETED.value,
            RetentionPlanItemStatus.ALREADY_ABSENT.value: CleanupAttemptStatus.ALREADY_ABSENT.value,
            RetentionPlanItemStatus.BLOCKED.value: CleanupAttemptStatus.BLOCKED.value,
            RetentionPlanItemStatus.FAILED.value: CleanupAttemptStatus.FAILED.value,
            RetentionPlanItemStatus.UNKNOWN.value: CleanupAttemptStatus.UNKNOWN.value,
        }[item_status]
        tombstone_id = f"retention-tombstone-{uuid4().hex}"
        tombstone = RetentionTombstone(
            tombstone_id=tombstone_id,
            plan_id=plan.plan_id,
            item_id=item.item_id,
            attempt_id=attempt.attempt_id,
            object_id=target.object_id,
            provider=target.provider,
            provider_key=target.provider_key,
            status=status,
            bytes_deleted=receipt.bytes_deleted,
            observed_at=now,
            reason=receipt.reason,
            precondition_digest=item.precondition_digest,
        )
        finished_attempt = attempt.evolve(
            status=terminal_attempt_status,
            finished_at=now,
            provider_status=receipt.provider_status,
            error_code=None if status in {TombstoneStatus.DELETED.value, TombstoneStatus.ALREADY_ABSENT.value} else status,
            error_reason=None if status in {TombstoneStatus.DELETED.value, TombstoneStatus.ALREADY_ABSENT.value} else receipt.reason,
            tombstone_id=tombstone_id,
        )
        final_item = item.evolve(
            execution_status=item_status,
            last_attempt_id=attempt.attempt_id,
            tombstone_id=tombstone_id,
        )
        object_status = RetentionObjectStatus.DELETED.value if status in {TombstoneStatus.DELETED.value, TombstoneStatus.ALREADY_ABSENT.value} else RetentionObjectStatus.BLOCKED.value
        async with self._store.transaction() as transaction:
            await self._store.retention.append_tombstone(tombstone, transaction=transaction)
            await self._store.retention.update_attempt(finished_attempt, transaction=transaction)
            await self._store.retention.update_plan_item(final_item, transaction=transaction)
            await self._store.retention.update_object_status(target.object_id, status=object_status, transaction=transaction)

    async def _record_blocked(
        self,
        plan: RetentionPlan,
        item: RetentionPlanItem,
        target: RetentionObject,
        *,
        reason: str,
        now: datetime,
    ) -> None:
        attempt_number = await self._store.retention.next_attempt_number(item.item_id)
        attempt_id = f"retention-attempt-{uuid4().hex}"
        attempt = CleanupAttempt(
            attempt_id=attempt_id,
            plan_id=plan.plan_id,
            item_id=item.item_id,
            object_id=target.object_id,
            attempt_number=attempt_number,
            status=CleanupAttemptStatus.BLOCKED,
            started_at=now,
            finished_at=now,
            provider_status="precondition",
            error_code="precondition_changed",
            error_reason=reason,
            precondition_digest=item.precondition_digest,
        )
        receipt = RetentionDeletionReceipt(TombstoneStatus.BLOCKED, reason=reason, provider_status="precondition")
        tombstone = RetentionTombstone(
            tombstone_id=f"retention-tombstone-{uuid4().hex}",
            plan_id=plan.plan_id,
            item_id=item.item_id,
            attempt_id=attempt_id,
            object_id=target.object_id,
            provider=target.provider,
            provider_key=target.provider_key,
            status=receipt.status,
            bytes_deleted=0,
            observed_at=now,
            reason=receipt.reason,
            precondition_digest=item.precondition_digest,
        )
        final_item = item.evolve(
            execution_status=RetentionPlanItemStatus.BLOCKED.value,
            last_attempt_id=attempt_id,
            tombstone_id=tombstone.tombstone_id,
        )
        async with self._store.transaction() as transaction:
            await self._store.retention.append_attempt(attempt, transaction=transaction)
            await self._store.retention.append_tombstone(tombstone, transaction=transaction)
            await self._store.retention.update_plan_item(final_item, transaction=transaction)
            await self._store.retention.update_object_status(target.object_id, status=RetentionObjectStatus.BLOCKED.value, transaction=transaction)

    async def execute_plan(
        self,
        plan_id: str,
        *,
        actor: str,
        now: datetime | None = None,
        limit: int = 1000,
    ) -> RetentionExecutionResult:
        del actor  # actor is already durably recorded at confirmation; no secret enters the provider boundary
        limit = self._limit(limit)
        observed_at = self._now(now)
        plan = await self._store.retention.get_plan(plan_id)
        if plan is None:
            raise RetentionExecutionError("retention plan does not exist")
        if plan.status == "completed":
            return await self._result(plan_id)
        policy = RetentionPolicy.from_dict(plan.policy_document)
        if not policy.deletion_enabled:
            raise RetentionExecutionError("retention policy does not enable deletion")
        if plan.status not in {"confirmed", "executing", "partial", "interrupted", "blocked"}:
            raise RetentionExecutionError("retention plan is not confirmed for execution")
        async with self._store.transaction() as transaction:
            current = await self._store.retention.get_plan(plan_id)
            if current is None:
                raise RetentionExecutionError("retention plan disappeared during execution")
            if current.status != "executing":
                current = current.evolve(status="executing")
                await self._store.retention.update_plan(current, transaction=transaction)
            plan = current
        items = await self._store.retention.list_plan_items(plan_id)
        processed = 0
        for item in items:
            if processed >= limit:
                break
            if item.decision != "eligible" or item.execution_status != RetentionPlanItemStatus.PENDING.value:
                continue
            target = await self._store.retention.get_object(item.object_id)
            if target is None:
                continue
            holds = await self._store.retention.list_holds(target.object_id, active_only=True)
            eligibility = self._eligibility(target, policy, holds, now=observed_at)
            current_hold_digest = self._hold_digest(holds)
            if (
                target.record_digest != item.object_digest
                or current_hold_digest != item.hold_digest
                or not eligibility.eligible
                or eligibility.precondition_digest != item.precondition_digest
            ):
                await self._record_blocked(plan, item, target, reason="retention precondition changed after planning", now=observed_at)
                processed += 1
                continue
            attempt = await self._begin_attempt(plan, item, target, now=observed_at)
            provider = self._providers.get(target.provider)
            if provider is None:
                receipt = RetentionDeletionReceipt(TombstoneStatus.BLOCKED, reason="provider_not_registered", provider_status="unavailable")
            else:
                try:
                    receipt = await provider.delete(target, reason="confirmed_retention_plan")
                    if not isinstance(receipt, RetentionDeletionReceipt):
                        receipt = RetentionDeletionReceipt(TombstoneStatus.UNKNOWN, reason="provider_receipt_invalid", provider_status="contract")
                except Exception as exc:  # provider detail never enters durable evidence
                    receipt = RetentionDeletionReceipt(
                        TombstoneStatus.FAILED,
                        reason="provider_exception",
                        provider_status=type(exc).__name__[:256] or "provider_error",
                    )
            await self._persist_outcome(plan, item, target, attempt, receipt, now=observed_at)
            processed += 1
        await self._finalize_plan(plan_id)
        return await self._result(plan_id)

    async def reconcile_plan(
        self,
        plan_id: str,
        *,
        now: datetime | None = None,
        limit: int = 1000,
    ) -> RetentionExecutionResult:
        limit = self._limit(limit)
        observed_at = self._now(now)
        plan = await self._store.retention.get_plan(plan_id)
        if plan is None:
            raise RetentionExecutionError("retention plan does not exist")
        policy = RetentionPolicy.from_dict(plan.policy_document)
        del policy
        items = await self._store.retention.list_plan_items(plan_id)
        reconciled = 0
        for item in items:
            if reconciled >= limit or item.execution_status != RetentionPlanItemStatus.IN_FLIGHT.value:
                continue
            target = await self._store.retention.get_object(item.object_id)
            attempts = await self._store.retention.list_attempts(item_id=item.item_id, limit=1000)
            attempt = attempts[-1] if attempts else None
            if target is None or attempt is None:
                continue
            provider = self._providers.get(target.provider)
            reconcile = getattr(provider, "reconcile", None) if provider is not None else None
            if reconcile is None:
                continue
            try:
                receipt = await reconcile(target)
                if not isinstance(receipt, RetentionDeletionReceipt):
                    receipt = RetentionDeletionReceipt(TombstoneStatus.UNKNOWN, reason="provider_reconcile_receipt_invalid", provider_status="contract")
            except Exception as exc:  # provider detail never enters durable evidence
                receipt = RetentionDeletionReceipt(
                    TombstoneStatus.UNKNOWN,
                    reason="provider_reconcile_exception",
                    provider_status=type(exc).__name__[:256] or "provider_error",
                )
            await self._persist_outcome(plan, item, target, attempt, receipt, now=observed_at)
            reconciled += 1
        await self._finalize_plan(plan_id)
        return await self._result(plan_id)

    async def _finalize_plan(self, plan_id: str) -> None:
        items = await self._store.retention.list_plan_items(plan_id)
        if any(item.execution_status == RetentionPlanItemStatus.IN_FLIGHT.value for item in items):
            status = "interrupted"
        elif any(item.decision == "eligible" and item.execution_status in {RetentionPlanItemStatus.PENDING.value} for item in items):
            status = "partial"
        elif any(item.execution_status == RetentionPlanItemStatus.UNKNOWN.value for item in items):
            status = "interrupted"
        elif any(item.execution_status == RetentionPlanItemStatus.FAILED.value for item in items):
            status = "partial"
        elif any(item.execution_status == RetentionPlanItemStatus.BLOCKED.value for item in items):
            status = "blocked"
        else:
            status = "completed"
        async with self._store.transaction() as transaction:
            plan = await self._store.retention.get_plan(plan_id)
            if plan is not None and plan.status != status:
                await self._store.retention.update_plan(plan.evolve(status=status), transaction=transaction)

    async def _result(self, plan_id: str) -> RetentionExecutionResult:
        plan = await self._store.retention.get_plan(plan_id)
        if plan is None:
            raise RetentionExecutionError("retention plan does not exist")
        items = await self._store.retention.list_plan_items(plan_id)
        counts = {status: 0 for status in RetentionPlanItemStatus}
        bytes_deleted = 0
        for item in items:
            try:
                counts[RetentionPlanItemStatus(item.execution_status)] += 1
            except ValueError:
                continue
            if item.execution_status in {RetentionPlanItemStatus.DELETED.value, RetentionPlanItemStatus.ALREADY_ABSENT.value}:
                bytes_deleted += item.size_bytes if item.execution_status == RetentionPlanItemStatus.DELETED.value else 0
        deleted = counts[RetentionPlanItemStatus.DELETED]
        already_absent = counts[RetentionPlanItemStatus.ALREADY_ABSENT]
        blocked = counts[RetentionPlanItemStatus.BLOCKED]
        failed = counts[RetentionPlanItemStatus.FAILED]
        unknown = counts[RetentionPlanItemStatus.UNKNOWN]
        remaining = counts[RetentionPlanItemStatus.PENDING] + counts[RetentionPlanItemStatus.IN_FLIGHT]
        return RetentionExecutionResult(
            plan_id=plan.plan_id,
            status=plan.status,
            attempted=sum(item.last_attempt_id is not None for item in items),
            deleted=deleted,
            already_absent=already_absent,
            blocked=blocked,
            failed=failed,
            unknown=unknown,
            bytes_deleted=bytes_deleted,
            remaining=remaining,
        )


__all__ = [
    "ContentStoreDeletionAdapter",
    "RetentionDeletionProvider",
    "RetentionDeletionReceipt",
    "RetentionExecutionError",
    "RetentionExecutionResult",
    "RetentionManager",
    "SafeManagedPathDeleter",
]
