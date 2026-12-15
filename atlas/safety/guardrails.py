"""Static filesystem-authority guardrails for built-in phases.

The guard is intentionally narrow: low-level filesystem implementations live
in safety, persistence, or compatibility adapters.  Built-in phase modules may
compose those services but may not reopen, walk, or mutate filesystem paths
directly.  Diagnostics contain relative source filenames and symbols only.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

_BANNED_IMPORTS = frozenset({"os", "shutil", "tarfile", "tempfile", "zipfile"})
_BANNED_CALL_ATTRIBUTES = frozenset(
    {
        "absolute",
        "exists",
        "glob",
        "is_dir",
        "is_file",
        "iterdir",
        "lstat",
        "makedirs",
        "mkdir",
        "open",
        "read_bytes",
        "read_text",
        "rename",
        "replace",
        "resolve",
        "rglob",
        "stat",
        "unlink",
        "walk",
        "write_bytes",
        "write_text",
    }
)

# This is the only phase-level exception.  It is a deliberately isolated
# adapter for pre-intake direct callers and is not constructed by AtlasRuntime.
_APPROVED_EXCEPTIONS: dict[str, frozenset[str]] = {
    "legacy_compat.py": frozenset({"stat", "is_file", "is_symlink"}),
}


@dataclass(frozen=True)
class FilesystemAuthorityViolation:
    """One unapproved static filesystem-authority use."""

    path: str
    line: int
    symbol: str
    reason: str


@dataclass(frozen=True)
class FilesystemAuthorityReport:
    """Bounded static scan result."""

    scanned_files: tuple[str, ...]
    violations: tuple[FilesystemAuthorityViolation, ...]
    approved_exceptions: tuple[FilesystemAuthorityViolation, ...]

    @property
    def passed(self) -> bool:
        return not self.violations


class FilesystemAuthorityError(RuntimeError):
    """Raised when a built-in phase bypasses the canonical services."""

    def __init__(self, report: FilesystemAuthorityReport) -> None:
        self.report = report
        summary = ", ".join(f"{item.path}:{item.line}:{item.symbol}" for item in report.violations)
        super().__init__(f"unapproved filesystem authority: {summary}")


def _attribute_chain(node: ast.Attribute | ast.Name | ast.Call) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Call):
        return _attribute_chain(node.func)
    if isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name):
        return f"{node.value.func.id}.{node.attr}"
    return f"{_attribute_chain(node.value)}.{node.attr}" if isinstance(node.value, (ast.Attribute, ast.Name, ast.Call)) else node.attr


class FilesystemAuthorityGuard:
    """Scan phase Python modules for low-level filesystem operations."""

    def scan(self, phase_root: str | Path = "atlas/phases") -> FilesystemAuthorityReport:
        root = Path(phase_root).resolve()
        files = tuple(sorted(root.glob("*.py")))
        violations: list[FilesystemAuthorityViolation] = []
        approved: list[FilesystemAuthorityViolation] = []
        for path in files:
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            except (OSError, SyntaxError) as exc:
                violations.append(
                    FilesystemAuthorityViolation(
                        path=path.name,
                        line=1,
                        symbol="<parse>",
                        reason=f"phase module cannot be parsed: {type(exc).__name__}",
                    )
                )
                continue
            approved_symbols = _APPROVED_EXCEPTIONS.get(path.name, frozenset())
            for node in ast.walk(tree):
                candidate: str | None = None
                reason: str | None = None
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.split(".", 1)[0] in _BANNED_IMPORTS:
                            candidate = alias.name
                            reason = "low-level filesystem module must be owned by a safety service"
                            break
                elif isinstance(node, ast.ImportFrom) and node.module:
                    if node.module.split(".", 1)[0] in _BANNED_IMPORTS:
                        candidate = node.module
                        reason = "low-level filesystem module must be owned by a safety service"
                elif isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Name) and node.func.id == "open":
                        candidate = "open"
                        reason = "direct open must use a mediated access service"
                    elif isinstance(node.func, ast.Attribute) and node.func.attr in _BANNED_CALL_ATTRIBUTES:
                        candidate = _attribute_chain(node.func)
                        reason = "direct filesystem operation must use a mediated access service"
                if candidate is None or reason is None:
                    continue
                item = FilesystemAuthorityViolation(path=path.name, line=node.lineno, symbol=candidate, reason=reason)
                if candidate.rsplit(".", 1)[-1] in approved_symbols:
                    approved.append(item)
                else:
                    violations.append(item)
        return FilesystemAuthorityReport(
            scanned_files=tuple(path.name for path in files),
            violations=tuple(violations),
            approved_exceptions=tuple(approved),
        )

    def assert_clean(self, phase_root: str | Path = "atlas/phases") -> FilesystemAuthorityReport:
        report = self.scan(phase_root)
        if not report.passed:
            raise FilesystemAuthorityError(report)
        return report


def scan_builtin_phases(phase_root: str | Path = "atlas/phases") -> FilesystemAuthorityReport:
    """Run the canonical built-in phase guard."""

    return FilesystemAuthorityGuard().assert_clean(phase_root)


__all__ = [
    "FilesystemAuthorityError",
    "FilesystemAuthorityGuard",
    "FilesystemAuthorityReport",
    "FilesystemAuthorityViolation",
    "scan_builtin_phases",
]
