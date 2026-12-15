"""Temporary compatibility adapters for pre-intake phase callers.

The composed ATLAS runtime never constructs these adapters. They exist only
for legacy direct phase callers and characterization fixtures that still pass
source paths instead of an accepted intake generation. Migration of those
callers is the removal gate for this module.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from atlas.safety.filesystem_discovery import FileInfo, FilesystemDiscovery


@dataclass(frozen=True)
class LegacyFileReference:
    """Explicit compatibility projection for callers that still pass paths."""

    path: str
    name: str
    extension: str
    size: int


class LegacyFilesystemDiscoveryAdapter:
    """Expose the old discovery projection without granting phase authority."""

    def __init__(self) -> None:
        self._discovery = FilesystemDiscovery()

    def files_for(self, source_path: str) -> list[FileInfo]:
        """Return the legacy file projection for an explicitly legacy caller."""

        return self._discovery.discover(source_path).files

    def reference_for(self, file_path: str) -> LegacyFileReference:
        """Capture legacy metadata inside the compatibility boundary only."""

        path = Path(file_path)
        try:
            metadata = path.stat(follow_symlinks=False)
            size = metadata.st_size if path.is_file() and not path.is_symlink() else 0
        except OSError:
            size = 0
        return LegacyFileReference(
            path=str(path),
            name=path.name,
            extension=path.suffix.lower(),
            size=size,
        )


__all__ = ["LegacyFileReference", "LegacyFilesystemDiscoveryAdapter"]
