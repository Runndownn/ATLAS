"""Safe provider-relative paths for the local immutable content store.

The path authority is deliberately small.  Callers provide canonical content
identities or provider-issued staging identifiers; arbitrary source names and
caller-selected relative paths never participate in CAS path derivation.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from atlas.artifacts.models import canonical_content_id


STORE_PATHS_SCHEMA_VERSION = "1.0"
_STAGE_ID = re.compile(r"^[0-9a-f]{32}$")


class StorePathError(ValueError):
    """A local-store root, identity, or provider key is unsafe."""


def _absolute_root(value: str | Path) -> Path:
    raw = Path(value).expanduser()
    if not raw.is_absolute():
        raise StorePathError("local content-store root must be absolute")
    if raw.is_symlink():
        raise StorePathError("local content-store root may not be a symbolic link")
    return raw.resolve(strict=False)


def _digest_parts(content_id: str) -> tuple[str, str, str]:
    canonical = canonical_content_id(content_id)
    digest = canonical.removeprefix("sha256:")
    # Two bounded fan-out components keep a large store's directory entries
    # small while retaining a deterministic, provider-relative key.
    return "sha256", digest[:2], digest[2:4] + "/" + digest


def _stage_id(value: str) -> str:
    if not isinstance(value, str) or _STAGE_ID.fullmatch(value) is None:
        raise StorePathError("stage_id must be a provider-issued 32-hex token")
    return value


@dataclass(frozen=True)
class ContentStorePaths:
    """Bounded path derivation and layout authority for one local store."""

    root: Path
    blobs_root: Path = field(init=False)
    staging_root: Path = field(init=False)
    schema_version: str = STORE_PATHS_SCHEMA_VERSION

    def __post_init__(self) -> None:
        root = _absolute_root(self.root)
        if self.schema_version != STORE_PATHS_SCHEMA_VERSION:
            raise StorePathError(f"unsupported store-path schema version {self.schema_version!r}")
        object.__setattr__(self, "root", root)
        object.__setattr__(self, "blobs_root", root / "blobs")
        object.__setattr__(self, "staging_root", root / "staging")

    def ensure_layout(self) -> None:
        """Create or validate the private store roots with restrictive modes."""

        for directory in (self.root, self.blobs_root, self.staging_root):
            if directory.exists() and (directory.is_symlink() or not directory.is_dir()):
                raise StorePathError(f"store layout component is not a real directory: {directory}")
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            directory.chmod(0o700)

    def blob_relative_path(self, content_id: str) -> str:
        algorithm, first, tail = _digest_parts(content_id)
        return f"{algorithm}/{first}/{tail}"

    def blob_path(self, content_id: str) -> Path:
        return self.blobs_root.joinpath(*self.blob_relative_path(content_id).split("/"))

    def metadata_path(self, content_id: str) -> Path:
        return self.blob_path(content_id).with_name(self.blob_path(content_id).name + ".atlas-record.json")

    def staging_relative_path(self, stage_id: str) -> str:
        return f"{_stage_id(stage_id)}.part"

    def staging_path(self, stage_id: str) -> Path:
        return self.staging_root / self.staging_relative_path(stage_id)

    def staging_metadata_path(self, stage_id: str) -> Path:
        return self.staging_root / f"{_stage_id(stage_id)}.stage.json"

    def staging_receipt_path(self, stage_id: str) -> Path:
        return self.staging_root / f"{_stage_id(stage_id)}.receipt.json"

    def metadata_temp_path(self, content_id: str, token: str) -> Path:
        """Return a provider-generated metadata temporary path.

        ``token`` is never accepted from a source or plugin.  The local store
        supplies a UUID-derived hexadecimal token and validates it before use.
        """

        canonical = canonical_content_id(content_id)
        if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
            raise StorePathError("metadata temporary token is invalid")
        target = self.metadata_path(canonical)
        return target.with_name(f".{target.name}.{token}.tmp")

    def content_id_from_blob_path(self, path: Path) -> str | None:
        """Parse only a regular canonical blob filename under this layout."""

        try:
            relative = path.relative_to(self.blobs_root)
        except ValueError:
            return None
        parts = relative.parts
        if len(parts) != 4 or parts[0] != "sha256" or len(parts[1]) != 2 or len(parts[2]) != 2:
            return None
        digest = parts[3]
        if not re.fullmatch(r"[0-9a-f]{64}", digest) or parts[1] != digest[:2] or parts[2] != digest[2:4]:
            return None
        try:
            return canonical_content_id(f"sha256:{digest}")
        except ValueError:
            return None

    def is_supported_no_replace(self) -> bool:
        """Report whether this process has the required native primitives."""

        supports_dir_fd = getattr(os, "supports_dir_fd", set())
        return bool(
            getattr(os, "link", None) in supports_dir_fd
            and getattr(os, "unlink", None) in supports_dir_fd
            and hasattr(os, "O_DIRECTORY")
            and hasattr(os, "O_NOFOLLOW")
        )


__all__ = ["ContentStorePaths", "STORE_PATHS_SCHEMA_VERSION", "StorePathError"]
