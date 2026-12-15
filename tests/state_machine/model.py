"""Small reference model for the durable job, phase, and attempt machines.

The model deliberately owns only state/version/fencing semantics.  It does not
reuse repository SQL or deserialize repository rows, so generated tests can
compare the implementation's durable projection against an independent
expected outcome.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from atlas.models.states import (
    AttemptState,
    StateEntity,
    TransitionCommand,
    TransitionError,
    TransitionErrorCode,
    TransitionPolicy,
    TransitionReason,
)

SEQUENCE_SCHEMA = "atlas-state-sequence/v1"
MAX_SEQUENCE_STEPS = 24


@dataclass(frozen=True)
class EntitySnapshot:
    """Authoritative fields needed to predict one persisted entity."""

    entity: str
    entity_id: str
    state: str
    version: int = 0
    fencing_epoch: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity": self.entity,
            "entity_id": self.entity_id,
            "state": self.state,
            "version": self.version,
            "fencing_epoch": self.fencing_epoch,
        }


@dataclass(frozen=True)
class ModelOutcome:
    """Expected result of one command against the reference model."""

    accepted: bool
    outcome: str
    error_code: str | None
    transition_id: str | None
    resulting_version: int | None
    fencing_epoch: int | None


@dataclass(frozen=True)
class SequenceAction:
    """A bounded generator instruction, never a raw untrusted command."""

    entity: str
    mode: str
    target_index: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity": self.entity,
            "mode": self.mode,
            "target_index": self.target_index,
        }


class ReferenceLifecycleModel:
    """Independent state/version/fencing oracle for persisted lifecycle rows."""

    def __init__(self) -> None:
        self._policy = TransitionPolicy()
        self._states: dict[str, EntitySnapshot] = {
            "job": EntitySnapshot("job", "job-1", "pending"),
            "phase": EntitySnapshot("phase", "run-1", "pending"),
            "attempt": EntitySnapshot("attempt", "attempt-1", "ready"),
        }
        self._fencing_tokens = {"attempt-1": "token-1"}

    def snapshot(self) -> dict[str, EntitySnapshot]:
        return dict(self._states)

    def build_command(self, action: SequenceAction, *, step: int) -> TransitionCommand:
        if action.entity not in self._states:
            raise ValueError(f"unsupported persisted entity: {action.entity}")
        current = self._states[action.entity]
        table = self._policy.table(action.entity)
        successors = table.successors(current.state)

        if action.mode == "unknown_state":
            requested = "future_unknown_state"
        elif action.mode == "invalid_edge":
            candidates = [state for state in table.states if state != current.state and state not in successors]
            requested = candidates[action.target_index % len(candidates)] if candidates else current.state
        else:
            requested = successors[action.target_index % len(successors)] if successors else current.state

        rule = next(
            (item for item in table.transitions if item.source == current.state and item.target == requested),
            None,
        )
        reason: str | TransitionReason = rule.reason if rule is not None else TransitionReason.RECONCILIATION
        if action.mode == "wrong_reason" and requested != current.state:
            reason = TransitionReason.RECONCILIATION

        evidence_refs: tuple[str, ...] = ()
        if action.mode != "missing_evidence" and rule is not None and rule.requires_evidence:
            evidence_refs = (f"sequence:{step}",)

        expected_version = current.version
        if action.mode == "stale_version":
            expected_version = current.version + 1

        actor = "plugin" if action.mode == "unauthorized" else "lifecycle_coordinator"
        fencing_token: str | None = None
        expected_fencing_epoch: int | None = None
        if action.entity == StateEntity.ATTEMPT.value:
            is_claim = current.state == AttemptState.READY.value and requested == AttemptState.RUNNING.value
            expected_fencing_epoch = (
                self._states[StateEntity.PHASE.value].fencing_epoch if is_claim else current.fencing_epoch
            )
            fencing_token = self._fencing_tokens[current.entity_id]
            if action.mode == "stale_fence":
                fencing_token = "stale-token"
                expected_fencing_epoch += 1
            elif action.mode == "missing_fence":
                fencing_token = None
                expected_fencing_epoch = None

        return TransitionCommand(
            entity=action.entity,
            entity_id=current.entity_id,
            current=current.state,
            requested=requested,
            reason=reason,
            actor=actor,
            evidence_refs=evidence_refs,
            expected_version=expected_version,
            correlation_id=f"generated:{step}",
            fencing_token=fencing_token,
            expected_fencing_epoch=expected_fencing_epoch,
        )

    def apply(self, command: TransitionCommand) -> ModelOutcome:
        entity = str(getattr(command.entity, "value", command.entity))
        current_text = str(getattr(command.current, "value", command.current))
        requested_text = str(getattr(command.requested, "value", command.requested))
        try:
            expected = self._policy.validate(command)
        except TransitionError as error:
            return ModelOutcome(False, "rejected", error.code.value, None, None, None)

        current = self._states.get(entity)
        if current is None or current.entity_id != command.entity_id:
            return ModelOutcome(False, "rejected", TransitionErrorCode.UNKNOWN_RECORD.value, None, None, None)
        if current.state != current_text or current.version != command.expected_version:
            return ModelOutcome(False, "rejected", TransitionErrorCode.STALE_VERSION.value, None, None, current.fencing_epoch)

        if entity == StateEntity.ATTEMPT.value:
            token = self._fencing_tokens[current.entity_id]
            if command.fencing_token is not None and command.fencing_token != token:
                return ModelOutcome(False, "rejected", TransitionErrorCode.STALE_FENCE.value, None, None, current.fencing_epoch)
            is_claim = current.state == AttemptState.READY.value and requested_text == AttemptState.RUNNING.value
            expected_epoch = self._states[StateEntity.PHASE.value].fencing_epoch if is_claim else current.fencing_epoch
            if command.expected_fencing_epoch is not None and command.expected_fencing_epoch != expected_epoch:
                return ModelOutcome(False, "rejected", TransitionErrorCode.STALE_FENCE.value, None, None, current.fencing_epoch)
            if is_claim and self._states[StateEntity.PHASE.value].state != "running":
                return ModelOutcome(False, "rejected", TransitionErrorCode.STALE_FENCE.value, None, None, current.fencing_epoch)

        if requested_text == current.state:
            return ModelOutcome(True, "noop", None, "model-noop", current.version, current.fencing_epoch)

        resulting_epoch = current.fencing_epoch
        if entity == StateEntity.ATTEMPT.value and current.state == AttemptState.READY.value and requested_text == AttemptState.RUNNING.value:
            phase = self._states[StateEntity.PHASE.value]
            phase = EntitySnapshot(phase.entity, phase.entity_id, phase.state, phase.version, phase.fencing_epoch + 1)
            self._states[StateEntity.PHASE.value] = phase
            resulting_epoch = phase.fencing_epoch

        updated = EntitySnapshot(
            current.entity,
            current.entity_id,
            expected.requested,
            current.version + 1,
            resulting_epoch,
        )
        self._states[entity] = updated
        return ModelOutcome(True, "applied", None, "model-applied", updated.version, updated.fencing_epoch)


def action_from_dict(payload: dict[str, Any]) -> SequenceAction:
    """Parse one sanitized fixture action with strict bounded fields."""

    entity = payload.get("entity")
    mode = payload.get("mode")
    target_index = payload.get("target_index", 0)
    if entity not in {"job", "phase", "attempt"}:
        raise ValueError("state sequence entity is unsupported")
    if mode not in {
        "legal",
        "invalid_edge",
        "unknown_state",
        "stale_version",
        "stale_fence",
        "missing_fence",
        "missing_evidence",
        "wrong_reason",
        "unauthorized",
    }:
        raise ValueError("state sequence mode is unsupported")
    if isinstance(target_index, bool) or not isinstance(target_index, int) or not 0 <= target_index <= 1024:
        raise ValueError("state sequence target_index is out of bounds")
    return SequenceAction(entity, mode, target_index)


__all__ = [
    "EntitySnapshot",
    "MAX_SEQUENCE_STEPS",
    "ModelOutcome",
    "ReferenceLifecycleModel",
    "SEQUENCE_SCHEMA",
    "SequenceAction",
    "action_from_dict",
]
