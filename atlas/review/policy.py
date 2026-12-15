"""Deployment-visible review actor matrix for promotion decisions."""

from __future__ import annotations

from dataclasses import dataclass, field

from atlas.models.contracts import bounded_text, document_digest
from atlas.models.review import PromotionDecisionKind, ReviewActorType, ReviewIntegrityError


REVIEW_POLICY_SCHEMA_VERSION = "1.0"


class ReviewPolicyError(ReviewIntegrityError):
    """A review actor/scope combination is not authorized by policy."""


@dataclass(frozen=True)
class ReviewPolicy:
    """Conservative initial review matrix.

    ``local_index`` is harmless local bookkeeping and may be approved by the
    deterministic core policy. ``knowledge_publication`` requires an
    attributed human. ``external_publication`` requires an explicitly
    attributed external authority. Destination publication remains disabled
    until the staged adapter and verification task is complete; this policy
    nevertheless resolves the actor rule before that gate can be enabled.
    """

    policy_id: str = "atlas.review.default"
    policy_version: str = "1.0.0"
    local_policy_scopes: tuple[str, ...] = ("local_index",)
    human_scopes: tuple[str, ...] = ("knowledge_publication",)
    external_scopes: tuple[str, ...] = ("external_publication",)
    publication_enabled: bool = False
    schema_version: str = REVIEW_POLICY_SCHEMA_VERSION
    policy_digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "policy_id", bounded_text(self.policy_id, field_name="policy_id", maximum=128))
        object.__setattr__(self, "policy_version", bounded_text(self.policy_version, field_name="policy_version", maximum=32))
        for field_name in ("local_policy_scopes", "human_scopes", "external_scopes"):
            values = getattr(self, field_name)
            if not isinstance(values, (tuple, list)) or not values or not all(isinstance(item, str) and item for item in values):
                raise ReviewPolicyError(f"{field_name} must contain at least one scope")
            if len(set(values)) != len(values):
                raise ReviewPolicyError(f"{field_name} must not contain duplicate scopes")
            object.__setattr__(self, field_name, tuple(values))
        scopes = (*self.local_policy_scopes, *self.human_scopes, *self.external_scopes)
        if len(set(scopes)) != len(scopes):
            raise ReviewPolicyError("review scope classes must be disjoint")
        if not isinstance(self.publication_enabled, bool):
            raise ReviewPolicyError("publication_enabled must be boolean")
        if self.schema_version != REVIEW_POLICY_SCHEMA_VERSION:
            raise ReviewPolicyError(f"unsupported review policy schema {self.schema_version!r}")
        object.__setattr__(self, "policy_digest", document_digest(self.to_dict(include_digest=False)))

    def to_dict(self, *, include_digest: bool = True) -> dict[str, object]:
        payload: dict[str, object] = {
            "policy_id": self.policy_id,
            "policy_version": self.policy_version,
            "local_policy_scopes": list(self.local_policy_scopes),
            "human_scopes": list(self.human_scopes),
            "external_scopes": list(self.external_scopes),
            "publication_enabled": self.publication_enabled,
            "schema_version": self.schema_version,
        }
        if include_digest:
            payload["policy_digest"] = self.policy_digest
        return payload

    def required_actor_type(self, policy_scope: str) -> str:
        if policy_scope in self.local_policy_scopes:
            return ReviewActorType.LOCAL_POLICY.value
        if policy_scope in self.human_scopes:
            return ReviewActorType.HUMAN.value
        if policy_scope in self.external_scopes:
            return ReviewActorType.EXTERNAL_AUTHORITY.value
        raise ReviewPolicyError(f"unknown review policy scope {policy_scope!r}")

    def authorize(
        self,
        *,
        policy_scope: str,
        decision: PromotionDecisionKind | str,
        actor_type: ReviewActorType | str,
    ) -> None:
        required = self.required_actor_type(policy_scope)
        normalized_decision = getattr(decision, "value", decision)
        normalized_actor = getattr(actor_type, "value", actor_type)
        allowed_actors = {item.value for item in ReviewActorType}
        if normalized_actor not in allowed_actors:
            raise ReviewPolicyError(f"unsupported review actor type {normalized_actor!r}")
        if normalized_decision not in {item.value for item in PromotionDecisionKind}:
            raise ReviewPolicyError(f"unsupported promotion decision {normalized_decision!r}")
        if normalized_decision == PromotionDecisionKind.APPROVE.value and normalized_actor != required:
            raise ReviewPolicyError(
                f"{policy_scope} approval requires actor_type={required}, observed {normalized_actor}"
            )

    def assert_publication_enabled(self) -> None:
        if not self.publication_enabled:
            raise ReviewPolicyError(
                "publication is disabled until the staged destination adapter and independent verification contract are enabled"
            )


__all__ = ["REVIEW_POLICY_SCHEMA_VERSION", "ReviewPolicy", "ReviewPolicyError"]
