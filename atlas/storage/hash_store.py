# Systems: ATLAS / Storage
# Provenance: Authored for the ATLAS storage compatibility boundary
# Tag confidence: High

"""Compatibility facade for legacy hashing and persistent content identity.

The synchronous methods remain for legacy callers but are explicitly
non-authoritative. Canonical runtime callers use the asynchronous
``ContentIdentityService`` boundary backed by ``StateStore``.
"""

from __future__ import annotations

import hashlib
import logging
import warnings
from dataclasses import dataclass
from pathlib import Path

from atlas.artifacts import ArtifactOccurrence, SourceRoot
from atlas.artifacts.identity import ContentIdentityService, ContentLookupResult, ContentReadOutcome, StreamingHashPolicy
from atlas.persistence.base import StateStore
from atlas.resources import ResourceBudgetHandle

logger = logging.getLogger("atlas.storage.hashing")

# Default chunk size for streaming (1 MiB)
DEFAULT_CHUNK_SIZE = 1024 * 1024

# Supported hash algorithms
SUPPORTED_ALGORITHMS = frozenset({"sha256", "sha384", "sha512", "blake3"})

# Try to import blake3
try:
    import blake3  # type: ignore
    _HAS_BLAKE3 = True
except ImportError:
    _HAS_BLAKE3 = False
    logger.debug("blake3 not available; SHA-256 fallback will be used")


@dataclass
class HashResult:
    """Result of a hashing operation."""

    sha256: str
    blake3: str | None = None
    size_bytes: int = 0
    algorithm: str = "sha256"
    chunk_count: int = 0
    duration_seconds: float = 0.0


class HashStore:
    """Legacy facade with an optional durable identity delegate.

    Computes SHA-256 (always) and BLAKE3 (when available) for files
    using streaming I/O to handle large files without loading into memory.

    An unconfigured instance retains the historical synchronous observation
    methods. A StateStore-backed instance routes authoritative answers through
    the async content repository and refuses unsafe synchronous fallbacks.
    """

    def __init__(
        self,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        prefer_blake3: bool = True,
        state_store: StateStore | None = None,
    ):
        self.chunk_size = chunk_size
        self.prefer_blake3 = prefer_blake3 and _HAS_BLAKE3
        self._state_store = state_store
        self._identity_service = ContentIdentityService(state_store) if state_store is not None else None
        # This manifest is retained only for the unconfigured legacy facade.
        # A StateStore-backed instance never consults it for identity answers.
        self._manifest: dict[str, HashResult] = {}

    @property
    def persistent(self) -> bool:
        """Whether this facade is bound to the durable identity authority."""

        return self._state_store is not None

    def hash_file(self, path: str | Path) -> HashResult:
        """Compute hashes for a file using streaming I/O.

        Returns a legacy observation. It does not persist occurrence identity;
        callers with a StateStore must use ``hash_occurrence`` instead.
        """
        if self.persistent:
            raise RuntimeError(
                "persistent HashStore cannot hash an unbound path; use async hash_occurrence with an accepted occurrence"
            )
        warnings.warn(
            "HashStore.hash_file is a legacy non-authoritative observation; use ContentIdentityService for durable identity",
            DeprecationWarning,
            stacklevel=2,
        )
        import time

        path_obj = Path(path)
        if not path_obj.exists():
            raise FileNotFoundError(f"File not found: {path}")

        if not path_obj.is_file():
            raise ValueError(f"Path is not a file: {path}")

        start = time.monotonic()
        sha256_hasher = hashlib.sha256()
        blake3_hasher = blake3.blake3() if self.prefer_blake3 else None

        size = 0
        chunk_count = 0

        with open(path_obj, "rb") as f:
            while True:
                chunk = f.read(self.chunk_size)
                if not chunk:
                    break
                sha256_hasher.update(chunk)
                if blake3_hasher:
                    blake3_hasher.update(chunk)
                size += len(chunk)
                chunk_count += 1

        duration = time.monotonic() - start
        sha256_hex = sha256_hasher.hexdigest()
        blake3_hex = blake3_hasher.hexdigest() if blake3_hasher else None

        result = HashResult(
            sha256=sha256_hex,
            blake3=blake3_hex,
            size_bytes=size,
            algorithm="blake3" if blake3_hex else "sha256",
            chunk_count=chunk_count,
            duration_seconds=round(duration, 6),
        )

        # Cache in manifest for dedup — store under both raw digest and
        # content_id format so has_content() works regardless of caller
        self._manifest[sha256_hex] = result
        self._manifest[f"sha256:{sha256_hex}"] = result
        if blake3_hex:
            self._manifest[blake3_hex] = result
            self._manifest[f"blake3:{blake3_hex}"] = result

        logger.debug(
            "hashed_file path=%s sha256=%s size=%d chunks=%d duration=%.3fs",
            path_obj,
            sha256_hex,
            size,
            chunk_count,
            duration,
        )

        return result

    def hash_bytes(self, data: bytes, algorithm: str = "sha256") -> str:
        """Compute hash of in-memory bytes."""
        if algorithm == "blake3" and _HAS_BLAKE3:
            return blake3.blake3(data).hexdigest()
        hasher = hashlib.new(algorithm)
        hasher.update(data)
        return hasher.hexdigest()

    def has_content(self, content_hash: str) -> bool:
        """Check if content with this hash was previously hashed.

        Legacy synchronous lookup is retained only for unconfigured callers.
        A persistent facade refuses to turn an async-store cache miss into an
        identity answer; use ``async_has_content`` instead.
        """
        if self.persistent:
            raise RuntimeError("persistent HashStore requires async_has_content to consult StateStore")
        warnings.warn(
            "HashStore.has_content is a legacy process-local hint; use async_has_content for durable identity",
            DeprecationWarning,
            stacklevel=2,
        )
        return content_hash in self._manifest

    def get_content(self, content_hash: str) -> HashResult | None:
        """Retrieve a previously computed hash result by content hash."""
        if self.persistent:
            raise RuntimeError("persistent HashStore requires async_get_content to consult StateStore")
        warnings.warn(
            "HashStore.get_content is a legacy process-local hint; use async_get_content for durable identity",
            DeprecationWarning,
            stacklevel=2,
        )
        return self._manifest.get(content_hash)

    async def hash_occurrence(
        self,
        source_root: SourceRoot,
        occurrence: ArtifactOccurrence,
        *,
        attempt_id: str,
        config_digest: str,
        policy: StreamingHashPolicy | None = None,
        progress=None,
        budget_handle: ResourceBudgetHandle | None = None,
        budget_idempotency_key: str | None = None,
    ) -> ContentReadOutcome:
        """Delegate an accepted-occurrence read to the durable identity service."""

        if self._identity_service is None:
            raise RuntimeError("hash_occurrence requires a StateStore-backed HashStore")
        return await self._identity_service.hash_occurrence(
            source_root,
            occurrence,
            attempt_id=attempt_id,
            config_digest=config_digest,
            policy=policy,
            progress=progress,
            budget_handle=budget_handle,
            budget_idempotency_key=budget_idempotency_key,
        )

    async def async_has_content(self, content_hash: str) -> bool:
        """Check durable identity only; this never claims managed bytes exist."""

        if self._state_store is None:
            raise RuntimeError("async_has_content requires a StateStore-backed HashStore")
        content_id = content_hash if content_hash.startswith("sha256:") else f"sha256:{content_hash}"
        identity = await self._state_store.content.get_identity(content_id)
        return identity is not None and identity.integrity_status == "verified"

    async def async_get_content(self, content_hash: str) -> HashResult | None:
        """Project a compatibility hash result from identity, not a blob open."""

        if self._state_store is None:
            raise RuntimeError("async_get_content requires a StateStore-backed HashStore")
        content_id = content_hash if content_hash.startswith("sha256:") else f"sha256:{content_hash}"
        identity = await self._state_store.content.get_identity(content_id)
        if identity is None:
            return None
        return HashResult(
            sha256=identity.digest,
            size_bytes=identity.size_bytes,
            algorithm=identity.algorithm,
        )

    async def async_lookup_content(self, **kwargs) -> ContentLookupResult:
        """Expose bounded durable lookup without exposing raw storage access."""

        if self._identity_service is None:
            raise RuntimeError("async_lookup_content requires a StateStore-backed HashStore")
        return await self._identity_service.lookup_content(**kwargs)

    @staticmethod
    def get_content_id(sha256: str) -> str:
        """Generate a content identifier from a SHA-256 hash."""
        return f"sha256:{sha256}"
