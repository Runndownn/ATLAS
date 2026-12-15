"""Policy and platform-contract tests for canonical source access."""

from __future__ import annotations

import pytest
from hypothesis import given, strategies as st

from atlas.artifacts import SourceProvider, SourceRoot
from atlas.intake.service import IntakeError, IntakeErrorCode, build_intake_generation
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.safety.source_access import (
    SourceAccessCapabilities,
    SourceAccessMode,
    SourceAccessPolicy,
    SourceAccessStatusCode,
    normalize_local_locator,
    normalize_relative_path,
    probe_platform_capabilities,
)


def _capabilities(**overrides: bool) -> SourceAccessCapabilities:
    values = {
        "platform": "test",
        "handle_relative_open": True,
        "no_follow_open": True,
        "directory_descriptors": True,
        "stable_file_ids": True,
        "mount_ids": True,
        "no_replace_commit": False,
        "symlink_lstat": True,
        "special_file_classification": True,
        "case_sensitive": True,
    }
    values.update(overrides)
    return SourceAccessCapabilities(**values)


def test_policy_is_owned_by_safety_and_preserves_serialized_shape() -> None:
    policy = SourceAccessPolicy(case_sensitive=False, max_entries=16, max_bytes=4096)

    assert policy.contract()["authority"] == "source_read"
    assert policy.to_dict() == {
        "follow_symlinks": False,
        "cross_mounts": False,
        "allow_special_files": False,
        "case_sensitive": False,
        "max_depth": 32,
        "max_entries": 16,
        "max_bytes": 4096,
        "max_path_length": 4096,
    }
    assert policy.assess_capabilities(_capabilities()).allowed is True


def test_normalization_has_stable_codes_and_canonical_unicode() -> None:
    normalized, key = normalize_relative_path("Å/file.txt", case_sensitive=False)
    assert normalized == "Å/file.txt"
    assert key == "å/file.txt"
    assert normalize_local_locator("/tmp/atlas-source/./") == "/tmp/atlas-source"

    with pytest.raises(ValueError) as traversal:
        normalize_relative_path("../escape")
    assert traversal.value.code is SourceAccessStatusCode.PARENT_TRAVERSAL

    with pytest.raises(ValueError) as drive:
        normalize_relative_path("C:\\escape")
    assert drive.value.code is SourceAccessStatusCode.DRIVE_PATH_FORBIDDEN


def test_strong_mode_fails_closed_and_reduced_mode_is_explicit() -> None:
    policy = SourceAccessPolicy()
    missing = _capabilities(no_follow_open=False)

    strong = policy.assess_capabilities(missing)
    assert strong.allowed is False
    assert strong.status_code is SourceAccessStatusCode.CAPABILITY_UNSUPPORTED
    assert "no_follow_open" in strong.missing_capabilities

    reduced = policy.assess_capabilities(missing, mode=SourceAccessMode.REDUCED)
    assert reduced.allowed is True
    assert reduced.mode is SourceAccessMode.REDUCED


def test_runtime_probe_reports_a_versioned_contract() -> None:
    capabilities = probe_platform_capabilities()
    document = capabilities.to_dict()
    assert document["probe_version"] == "1.0"
    assert document["platform"]
    assert len(capabilities.digest) == 64


@given(
    st.lists(
        st.from_regex(r"[A-Za-z0-9_-]{1,12}", fullmatch=True),
        min_size=0,
        max_size=12,
    )
)
def test_relative_normalization_is_idempotent_for_safe_components(components: list[str]) -> None:
    candidate = "/".join(components) or "."
    normalized, key = normalize_relative_path(candidate, case_sensitive=False)
    again, again_key = normalize_relative_path(normalized, case_sensitive=False)

    assert again == normalized
    assert again_key == key
    assert not normalized == ".."
    assert not normalized.startswith("../")


@pytest.mark.asyncio
async def test_intake_rejects_unsupported_capabilities_before_registration(tmp_path) -> None:
    store = SQLiteStateStore(tmp_path / "source-access.sqlite3")
    await store.connect()
    source_root = SourceRoot(
        source_root_id="unsupported-root",
        provider_type=SourceProvider.LOCAL_FILESYSTEM,
        normalized_locator=str(tmp_path),
    )

    with pytest.raises(IntakeError) as failure:
        await build_intake_generation(
            store,
            source_root,
            capabilities=_capabilities(no_follow_open=False),
        )

    assert failure.value.code is IntakeErrorCode.SOURCE_ACCESS_CAPABILITY_UNSUPPORTED
    assert await store.intake.get_source_root(source_root.source_root_id) is None
    await store.close()
