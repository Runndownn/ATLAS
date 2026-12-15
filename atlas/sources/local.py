"""Local filesystem implementation of the source-provider contract.

The adapter delegates containment and descriptor-relative reads to
``SourceAccessService``.  Intake traversal and acceptance remain owned by
``atlas.intake`` so this adapter cannot create or mutate lifecycle state.
"""

from __future__ import annotations

import os
import stat
from datetime import UTC, datetime
from typing import Any

from atlas.artifacts import SourceProvider as ArtifactSourceProvider
from atlas.artifacts import SourceRoot
from atlas.safety.source_access import (
    SourceAccessError,
    SourceAccessService,
    SourceAccessStatusCode,
    normalize_relative_path,
)
from atlas.sources.provider import (
    ProviderAssurance,
    ProviderCapability,
    ProviderErrorCode,
    SourceMutationCheck,
    SourceMutationState,
    SourceObservation,
    SourceObservationToken,
    SourceOccurrence,
    SourceProviderDescriptor,
    SourceProviderError,
    SourceProviderRegistration,
    SourceRootBinding,
    mutation_token_for,
    registration_id_for,
)

LOCAL_PROVIDER_ID = ArtifactSourceProvider.LOCAL_FILESYSTEM.value
LOCAL_PROVIDER_VERSION = "1.0"


class LocalFileSystemProvider:
    """Read-only local provider backed by the existing source-access authority."""

    def __init__(self, *, source_access: SourceAccessService | None = None) -> None:
        self._source_access = source_access or SourceAccessService()
        self._descriptor = self._build_descriptor()
        self._roots: dict[str, SourceRoot] = {}

    def _build_descriptor(self) -> SourceProviderDescriptor:
        capabilities: set[str] = {
            ProviderCapability.STABLE_LOCATOR.value,
            ProviderCapability.SNAPSHOT_TOKEN.value,
            ProviderCapability.OCCURRENCE_METADATA.value,
        }
        native = self._source_access.capabilities
        if native.stable_file_ids and native.symlink_lstat:
            capabilities.add(ProviderCapability.MUTATION_DETECTION.value)
        if self._source_access.mode.value == "strong" and native.strong_source_read:
            capabilities.add(ProviderCapability.SAFE_CONTENT_OPEN.value)
        assurance = ProviderAssurance.STRONG if capabilities == {item.value for item in ProviderCapability} else ProviderAssurance.REDUCED
        return SourceProviderDescriptor(
            provider_id=LOCAL_PROVIDER_ID,
            provider_version=LOCAL_PROVIDER_VERSION,
            api_version="1.0",
            capabilities=frozenset(capabilities),
            assurance=assurance,
            supported_locator_schemes=("file",),
            read_only=True,
            secret_reference_only=True,
        )

    @property
    def descriptor(self) -> SourceProviderDescriptor:
        return self._descriptor

    @property
    def source_access(self) -> SourceAccessService:
        """Expose the canonical read authority for composition-root diagnostics."""

        return self._source_access

    def register(self, root: SourceRootBinding) -> SourceProviderRegistration:
        if root.provider_id != LOCAL_PROVIDER_ID:
            raise SourceProviderError(
                ProviderErrorCode.INVALID_CONTRACT,
                "local provider can register only local_filesystem source roots",
            )
        try:
            policy = self._policy_from_binding(root)
            source_root = SourceRoot(
                source_root_id=root.source_root_id,
                provider_type=ArtifactSourceProvider.LOCAL_FILESYSTEM,
                normalized_locator=root.locator,
                allowed_root_policy=policy,
            )
        except (TypeError, ValueError, SourceAccessError) as exc:
            raise SourceProviderError(ProviderErrorCode.INVALID_LOCATOR, "local source-root binding is invalid") from exc
        if source_root.policy_digest != root.config_digest:
            raise SourceProviderError(
                ProviderErrorCode.INVALID_CONTRACT,
                "source-root configuration digest does not match the local policy",
            )
        decision = self._source_access.assess_source_root(source_root)
        if not decision.allowed:
            raise SourceProviderError(
                ProviderErrorCode.CAPABILITY_UNSUPPORTED,
                "local source-access capabilities do not satisfy the registered policy",
                details={"missing_capabilities": list(decision.missing_capabilities), "capabilities_digest": decision.capabilities_digest},
            )
        registration_id = registration_id_for(root, self.descriptor)
        existing = self._roots.get(registration_id)
        if existing is not None and existing.to_dict() != source_root.to_dict():
            raise SourceProviderError(ProviderErrorCode.INVALID_CONTRACT, "registration identity conflicts with an existing local root")
        self._roots[registration_id] = source_root
        return SourceProviderRegistration(
            registration_id=registration_id,
            descriptor_digest=self.descriptor.descriptor_digest,
            binding=root,
            assurance=self.descriptor.assurance,
        )

    def register_source_root(self, source_root: SourceRoot) -> SourceProviderRegistration:
        """Adapt the canonical local ``SourceRoot`` without changing its shape."""

        if source_root.provider_type != LOCAL_PROVIDER_ID:
            raise SourceProviderError(ProviderErrorCode.INVALID_CONTRACT, "source root is not local_filesystem")
        return self.register(SourceRootBinding.from_artifact_root(source_root))

    @staticmethod
    def _policy_from_binding(root: SourceRootBinding):
        from atlas.safety.source_access import SourceAccessPolicy

        configuration = dict(root.configuration)
        return SourceAccessPolicy(**configuration)

    def _root_for(self, registration: SourceProviderRegistration) -> SourceRoot:
        if registration.descriptor_digest != self.descriptor.descriptor_digest:
            raise SourceProviderError(ProviderErrorCode.INVALID_CONTRACT, "registration targets a different provider descriptor")
        if registration.binding.provider_id != LOCAL_PROVIDER_ID:
            raise SourceProviderError(ProviderErrorCode.INVALID_CONTRACT, "registration provider identity is not local_filesystem")
        try:
            return self._roots[registration.registration_id]
        except KeyError as exc:
            raise SourceProviderError(ProviderErrorCode.NOT_REGISTERED, "source root registration is not active") from exc

    @staticmethod
    def _root_stat(root: SourceRoot) -> os.stat_result:
        try:
            observed = os.lstat(root.normalized_locator)
        except FileNotFoundError as exc:
            raise SourceProviderError(ProviderErrorCode.SOURCE_UNAVAILABLE, "local source root is unavailable") from exc
        except OSError as exc:
            raise SourceProviderError(ProviderErrorCode.SOURCE_UNAVAILABLE, "local source root could not be observed") from exc
        if stat.S_ISLNK(observed.st_mode):
            raise SourceProviderError(ProviderErrorCode.SOURCE_CHANGED, "local source root became a symlink")
        if not stat.S_ISDIR(observed.st_mode):
            raise SourceProviderError(ProviderErrorCode.SOURCE_NOT_DIRECTORY, "local source root is not a directory")
        return observed

    def observe(
        self,
        registration: SourceProviderRegistration,
        *,
        cursor: str | None = None,
    ) -> SourceObservation:
        root = self._root_for(registration)
        if cursor is not None:
            raise SourceProviderError(
                ProviderErrorCode.CURSOR_UNSUPPORTED,
                "local observation is one complete root-state token and has no pagination cursor",
            )
        observed = self._root_stat(root)
        token = SourceObservationToken(
            provider_id=self.descriptor.provider_id,
            source_root_id=root.source_root_id,
            token=self._root_token(root, observed),
            captured_at=datetime.now(UTC),
            stable=True,
            semantics="directory_root_stat.v1",
        )
        return SourceObservation(
            registration_id=registration.registration_id,
            snapshot=token,
            complete=True,
            consistency="directory_root_state",
        )

    @staticmethod
    def _root_token(root: SourceRoot, observed: os.stat_result) -> str:
        return mutation_token_for(
            source_root_id=root.source_root_id,
            locator_key=root.normalized_locator,
            metadata={
                "device_id": observed.st_dev,
                "inode": observed.st_ino,
                "mode_bits": observed.st_mode & 0o177777,
                "size_bytes": observed.st_size,
                "modified_time_ns": observed.st_mtime_ns,
            },
            config_digest=root.policy_digest,
        )

    def describe_occurrence(self, registration: SourceProviderRegistration, occurrence: Any) -> SourceOccurrence:
        root = self._root_for(registration)
        if getattr(occurrence, "source_root_id", None) != root.source_root_id:
            raise SourceProviderError(ProviderErrorCode.OCCURRENCE_MISMATCH, "occurrence is bound to another source root")
        relative_path, path_key = normalize_relative_path(
            getattr(occurrence, "relative_path", ""),
            case_sensitive=root.allowed_root_policy.case_sensitive,
        )
        if relative_path != getattr(occurrence, "relative_path", None) or path_key != getattr(occurrence, "path_key", None):
            raise SourceProviderError(ProviderErrorCode.OCCURRENCE_MISMATCH, "occurrence locator is not normalized under the source policy")
        metadata = {
            "entry_type": getattr(occurrence, "entry_type", None),
            "size_bytes": getattr(occurrence, "size_bytes", None),
            "mode_bits": getattr(occurrence, "mode_bits", None),
            "modified_time_ns": getattr(occurrence, "modified_time_ns", None),
            "device_id": getattr(occurrence, "device_id", None),
            "inode": getattr(occurrence, "inode", None),
        }
        mutation_token = mutation_token_for(
            source_root_id=root.source_root_id,
            locator_key=path_key,
            metadata=metadata,
            config_digest=root.policy_digest,
        )
        return SourceOccurrence(
            registration_id=registration.registration_id,
            source_root_id=root.source_root_id,
            occurrence_locator=relative_path,
            locator_key=path_key,
            mutation_token=mutation_token,
            metadata=tuple(metadata.items()),
            observed_at=getattr(occurrence, "observed_at", datetime.now(UTC)),
        )

    def open_content(self, registration: SourceProviderRegistration, occurrence: Any):
        root = self._root_for(registration)
        if getattr(occurrence, "source_root_id", None) != root.source_root_id:
            raise SourceProviderError(ProviderErrorCode.OCCURRENCE_MISMATCH, "occurrence is bound to another source root")
        try:
            return self._source_access.open_occurrence(root, occurrence)
        except SourceAccessError as exc:
            code = {
                SourceAccessStatusCode.CAPABILITY_UNSUPPORTED: ProviderErrorCode.CAPABILITY_UNSUPPORTED,
                SourceAccessStatusCode.SOURCE_NOT_FOUND: ProviderErrorCode.SOURCE_UNAVAILABLE,
                SourceAccessStatusCode.SOURCE_CHANGED: ProviderErrorCode.SOURCE_CHANGED,
                SourceAccessStatusCode.OCCURRENCE_IDENTITY_MISMATCH: ProviderErrorCode.OCCURRENCE_MISMATCH,
                SourceAccessStatusCode.NOT_A_REGULAR_FILE: ProviderErrorCode.NOT_A_REGULAR_FILE,
            }.get(exc.code, ProviderErrorCode.READ_FAILED)
            raise SourceProviderError(code, exc.reason, details={"source_access_code": exc.code.value}) from exc

    def verify_mutation(
        self,
        registration: SourceProviderRegistration,
        occurrence: Any,
        observed: SourceOccurrence,
    ) -> SourceMutationCheck:
        root = self._root_for(registration)
        if observed.registration_id != registration.registration_id or observed.source_root_id != root.source_root_id:
            raise SourceProviderError(ProviderErrorCode.OCCURRENCE_MISMATCH, "provider occurrence evidence is bound to another registration")
        try:
            current_stat = self._source_access.stat_occurrence(root, occurrence)
        except SourceAccessError as exc:
            if exc.code is SourceAccessStatusCode.SOURCE_NOT_FOUND:
                state = SourceMutationState.MISSING
                code = ProviderErrorCode.SOURCE_UNAVAILABLE
            elif exc.code in {SourceAccessStatusCode.SOURCE_CHANGED, SourceAccessStatusCode.OCCURRENCE_IDENTITY_MISMATCH, SourceAccessStatusCode.SYMLINK_NOT_ALLOWED}:
                state = SourceMutationState.CHANGED
                code = ProviderErrorCode.SOURCE_CHANGED
            else:
                state = SourceMutationState.UNAVAILABLE
                code = ProviderErrorCode.READ_FAILED
            return SourceMutationCheck(
                state=state,
                observed_token=observed.mutation_token,
                reason=code.value,
            )
        metadata = dict(observed.metadata)
        metadata.update(
            {
                "size_bytes": current_stat.st_size,
                "mode_bits": current_stat.st_mode & 0o177777,
                "modified_time_ns": current_stat.st_mtime_ns,
                "device_id": current_stat.st_dev,
                "inode": current_stat.st_ino,
            }
        )
        current_token = mutation_token_for(
            source_root_id=root.source_root_id,
            locator_key=observed.locator_key,
            metadata=metadata,
            config_digest=root.policy_digest,
        )
        state = SourceMutationState.UNCHANGED if current_token == observed.mutation_token else SourceMutationState.CHANGED
        return SourceMutationCheck(
            state=state,
            observed_token=observed.mutation_token,
            current_token=current_token,
            reason="" if state is SourceMutationState.UNCHANGED else ProviderErrorCode.SOURCE_CHANGED.value,
        )


__all__ = ["LOCAL_PROVIDER_ID", "LocalFileSystemProvider"]
