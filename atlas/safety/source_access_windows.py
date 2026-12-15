"""Windows source-access backend boundary.

The reference Python runtime does not expose a portable descriptor-relative,
no-follow implementation equivalent to the POSIX backend. This module keeps
the platform boundary explicit and fails closed until a Windows-specific
handle implementation supplies the same contract.
"""

from __future__ import annotations

from typing import Any

from atlas.safety.source_access import (
    SourceAccessDecision,
    SourceAccessError,
    SourceAccessPolicy,
    SourceAccessStatusCode,
)


class WindowsSourceAccessBackend:
    """Capability-specific Windows adapter placeholder with fail-closed behavior."""

    def open_occurrence(
        self,
        root_locator: str,
        relative_path: str,
        occurrence: Any,
        policy: SourceAccessPolicy,
        decision: SourceAccessDecision,
    ) -> Any:
        del root_locator, relative_path, occurrence, policy, decision
        raise SourceAccessError(
            SourceAccessStatusCode.CAPABILITY_UNSUPPORTED,
            "windows_handle_relative_no_follow_backend_unavailable",
        )


__all__ = ["WindowsSourceAccessBackend"]
