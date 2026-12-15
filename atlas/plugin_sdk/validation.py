"""Static, fail-closed plugin contract validation for SDK authors and CI."""

from __future__ import annotations

import ast
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any

from atlas.compat import CompatibilityCatalog, DEFAULT_COMPATIBILITY_CATALOG
from atlas.models.contracts import bounded_text, document_digest, redact_text
from atlas.plugin_sdk.fixtures import build_fixture_manifest
from atlas.plugins import PluginBackend, PluginCapability, PluginDescriptor


PLUGIN_SDK_SCHEMA_VERSION = "1.0"
MAX_DESCRIPTOR_FILE_BYTES = 256 * 1024
MAX_MODULE_FILE_BYTES = 512 * 1024
_BLOCKED_IMPORT_PREFIXES = (
    "atlas.persistence",
    "atlas.core",
    "atlas.service",
    "atlas.storage",
    "atlas.review",
    "atlas.status",
    "atlas.execution",
    "atlas.compat",
    "atlas.plugins.contracts",
    "atlas.plugins.discovery",
    "atlas.plugins.policy",
    "atlas.plugins.registry",
)
_DIRECT_RESOURCE_MODULES = {"socket", "subprocess", "requests", "httpx", "urllib", "pathlib"}
_DIRECT_RESOURCE_CALLS = {"open", "eval", "exec", "compile", "__import__"}
_HIGH_RISK_CAPABILITIES = {
    PluginCapability.FILESYSTEM_WRITE.value,
    PluginCapability.NETWORK.value,
    PluginCapability.SUBPROCESS.value,
    PluginCapability.TOOL.value,
    PluginCapability.ACTIVE_CONTENT.value,
    PluginCapability.MODEL_INFERENCE.value,
    PluginCapability.SECRET_REFERENCE.value,
}


@dataclass(frozen=True)
class PluginValidationIssue:
    """One bounded section-specific remediation item."""

    section: str
    code: str
    message: str
    action: str
    severity: str = "error"

    def __post_init__(self) -> None:
        for field_name in ("section", "code"):
            value = bounded_text(getattr(self, field_name), field_name=field_name, maximum=128)
            if any(character not in "abcdefghijklmnopqrstuvwxyz0123456789._:-" for character in value):
                raise ValueError(f"{field_name} must be a lowercase token")
            object.__setattr__(self, field_name, value)
        object.__setattr__(self, "message", redact_text(self.message, field_name="validation_message", maximum=512))
        object.__setattr__(self, "action", redact_text(self.action, field_name="validation_action", maximum=512))
        if self.severity not in {"error", "warning", "info"}:
            raise ValueError("unsupported validation severity")

    def to_dict(self) -> dict[str, str]:
        return {
            "section": self.section,
            "code": self.code,
            "message": self.message,
            "action": self.action,
            "severity": self.severity,
        }


@dataclass(frozen=True)
class StaticModuleReport:
    """AST-only module inspection; the module is never imported or executed."""

    path_name: str
    imported_modules: tuple[str, ...] = ()
    blocked_imports: tuple[str, ...] = ()
    direct_resource_calls: tuple[str, ...] = ()
    has_descriptor_symbol: bool = False
    has_analyze_symbol: bool = False
    syntax_valid: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "path_name": self.path_name,
            "imported_modules": list(self.imported_modules),
            "blocked_imports": list(self.blocked_imports),
            "direct_resource_calls": list(self.direct_resource_calls),
            "has_descriptor_symbol": self.has_descriptor_symbol,
            "has_analyze_symbol": self.has_analyze_symbol,
            "syntax_valid": self.syntax_valid,
        }


@dataclass(frozen=True)
class PluginValidationReport:
    """Machine-readable descriptor/static contract validation result."""

    valid: bool
    plugin_id: str | None
    descriptor_digest: str | None
    issues: tuple[PluginValidationIssue, ...]
    checks: tuple[str, ...] = ()
    compatibility: tuple[dict[str, Any], ...] = ()
    static_module: StaticModuleReport | None = None
    sdk_schema_version: str = PLUGIN_SDK_SCHEMA_VERSION
    report_digest: str = field(init=False)

    def __post_init__(self) -> None:
        if self.plugin_id is not None:
            object.__setattr__(self, "plugin_id", bounded_text(self.plugin_id, field_name="plugin_id", maximum=128))
        if self.descriptor_digest is not None:
            object.__setattr__(self, "descriptor_digest", bounded_text(self.descriptor_digest, field_name="descriptor_digest", maximum=64))
        if len(self.issues) > 256:
            raise ValueError("validation issues are bounded")
        if any(not isinstance(item, PluginValidationIssue) for item in self.issues):
            raise TypeError("issues must contain PluginValidationIssue records")
        object.__setattr__(self, "issues", tuple(self.issues))
        object.__setattr__(self, "checks", tuple(sorted(set(bounded_text(item, field_name="check", maximum=128) for item in self.checks))))
        if len(self.compatibility) > 64:
            raise ValueError("compatibility results are bounded")
        object.__setattr__(self, "compatibility", tuple(dict(item) for item in self.compatibility))
        if self.static_module is not None and not isinstance(self.static_module, StaticModuleReport):
            raise TypeError("static_module must be a StaticModuleReport or None")
        if self.sdk_schema_version != PLUGIN_SDK_SCHEMA_VERSION:
            raise ValueError("unsupported plugin SDK report schema")
        object.__setattr__(self, "report_digest", document_digest(self._unsigned_dict()))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "sdk_schema_version": self.sdk_schema_version,
            "valid": self.valid,
            "plugin_id": self.plugin_id,
            "descriptor_digest": self.descriptor_digest,
            "issues": [item.to_dict() for item in self.issues],
            "checks": list(self.checks),
            "compatibility": list(self.compatibility),
            "static_module": self.static_module.to_dict() if self.static_module else None,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "report_digest": self.report_digest}


def _issue(section: str, code: str, message: str, action: str, *, severity: str = "error") -> PluginValidationIssue:
    return PluginValidationIssue(section, code, message, action, severity)


def _report(
    descriptor: PluginDescriptor | None,
    issues: Iterable[PluginValidationIssue],
    *,
    checks: Iterable[str] = (),
    compatibility: Iterable[dict[str, Any]] = (),
    static_module: StaticModuleReport | None = None,
) -> PluginValidationReport:
    issue_tuple = tuple(issues)
    return PluginValidationReport(
        valid=not any(item.severity == "error" for item in issue_tuple),
        plugin_id=None if descriptor is None else descriptor.plugin_id,
        descriptor_digest=None if descriptor is None else descriptor.descriptor_digest,
        issues=issue_tuple,
        checks=tuple(checks),
        compatibility=tuple(compatibility),
        static_module=static_module,
    )


def validate_descriptor(
    descriptor: PluginDescriptor | Mapping[str, Any],
    *,
    catalog: CompatibilityCatalog = DEFAULT_COMPATIBILITY_CATALOG,
    available_backends: Iterable[str] = ("in_process", "isolated_process"),
    allowed_capabilities: Iterable[str] | None = None,
) -> PluginValidationReport:
    """Validate a descriptor without instantiating or executing plugin code."""

    issues: list[PluginValidationIssue] = []
    checks: list[str] = ["descriptor_shape", "descriptor_round_trip", "compatibility", "resources", "capabilities", "backend"]
    parsed: PluginDescriptor | None = None
    if isinstance(descriptor, Mapping):
        try:
            parsed = PluginDescriptor.from_dict(descriptor)
        except (TypeError, ValueError, KeyError) as exc:
            issues.append(_issue("descriptor", "descriptor_invalid", type(exc).__name__, "Fix the exact descriptor field and validate again."))
    elif isinstance(descriptor, PluginDescriptor):
        parsed = descriptor
    else:
        issues.append(_issue("descriptor", "descriptor_type", "descriptor must be a PluginDescriptor or JSON object", "Supply the public typed descriptor or its strict JSON form."))
    if parsed is None:
        return _report(None, issues, checks=checks)

    try:
        restored = PluginDescriptor.from_dict(parsed.to_dict())
        if restored != parsed:
            raise ValueError("descriptor round-trip changed its value")
    except (TypeError, ValueError, KeyError) as exc:
        issues.append(_issue("schema", "round_trip_failed", type(exc).__name__, "Use only fields supported by the public SDK descriptor."))

    try:
        plugin_negotiation = catalog.negotiate_plugin(parsed)
        compatibility = (plugin_negotiation.to_dict(),)
        if not plugin_negotiation.accepted:
            for failure in plugin_negotiation.failures:
                issues.append(_issue("compatibility", "negotiation_failed", failure, "Align the plugin API/output versions or register an explicit translator."))
    except (KeyError, TypeError, ValueError) as exc:
        compatibility = ()
        issues.append(_issue("compatibility", "catalog_rejected", type(exc).__name__, "Use a cataloged API and output schema version."))

    known_backends = {item.value for item in PluginBackend}
    available = set(available_backends)
    unknown_backends = sorted(set(parsed.supported_backends) - known_backends)
    if unknown_backends:
        issues.append(_issue("backend", "backend_unknown", str(unknown_backends), "Declare a backend from the public SDK contract."))
    if not available.intersection(parsed.supported_backends):
        issues.append(_issue("backend", "backend_unavailable", "no declared backend is available to this validator", "Run with an available isolated backend or change the descriptor."))

    allowed = None if allowed_capabilities is None else set(allowed_capabilities)
    known_capabilities = {item.value for item in PluginCapability}
    for capability in sorted(parsed.capabilities):
        if capability not in known_capabilities:
            issues.append(_issue(f"capability.{capability}", "capability_unknown", "capability is not in the public capability enum", "Declare only explicit SDK capabilities."))
        if allowed is not None and capability not in allowed:
            issues.append(_issue(f"capability.{capability}", "capability_denied", "capability is not allowed by this validation policy", "Remove the capability or request an explicit reviewed policy grant."))
        if capability in _HIGH_RISK_CAPABILITIES and "isolated_process" not in parsed.supported_backends:
            issues.append(_issue(f"capability.{capability}", "capability_requires_isolation", "high-risk capability has no isolated backend", "Declare isolated_process and a bounded resource budget."))
    if parsed.resources.timeout_seconds > 24 * 60 * 60:
        issues.append(_issue("resources.timeout_seconds", "timeout_too_large", "declared timeout exceeds the SDK validation ceiling", "Use a bounded timeout no greater than 24 hours."))
    if parsed.resources.max_memory_bytes > 16 * 1024 * 1024 * 1024:
        issues.append(_issue("resources.max_memory_bytes", "memory_limit_too_large", "declared memory ceiling exceeds the SDK validation ceiling", "Lower the memory budget or obtain a separately reviewed deployment policy."))
    return _report(parsed, issues, checks=checks, compatibility=compatibility)


def _module_static_report(path: str | Path) -> tuple[StaticModuleReport | None, tuple[PluginValidationIssue, ...]]:
    module_path = Path(path)
    issues: list[PluginValidationIssue] = []
    if module_path.is_symlink() or not module_path.is_file():
        return None, (_issue("module", "module_unavailable", "module path is not a regular file", "Provide a regular local Python source file; validation never imports it."),)
    if module_path.stat().st_size > MAX_MODULE_FILE_BYTES:
        return None, (_issue("module", "module_too_large", "module exceeds the static validation size bound", "Keep the validation source below 512 KiB or validate a reviewed package manifest."),)
    try:
        source = module_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=module_path.name)
    except (OSError, UnicodeDecodeError, SyntaxError) as exc:
        return None, (_issue("module", "module_syntax_invalid", type(exc).__name__, "Fix the source syntax/encoding before validation."),)
    imported: set[str] = set()
    blocked: set[str] = set()
    direct_calls: set[str] = set()
    has_descriptor = False
    has_analyze = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        else:
            names = []
        for name in names:
            imported.add(name)
            if name.startswith(_BLOCKED_IMPORT_PREFIXES):
                blocked.add(name)
            if name.split(".", 1)[0] in _DIRECT_RESOURCE_MODULES:
                direct_calls.add(name)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "analyze":
            has_analyze = True
        if isinstance(node, ast.Name) and node.id == "descriptor":
            has_descriptor = True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _DIRECT_RESOURCE_CALLS:
            direct_calls.add(node.func.id)
    report = StaticModuleReport(
        path_name=module_path.name,
        imported_modules=tuple(sorted(imported)),
        blocked_imports=tuple(sorted(blocked)),
        direct_resource_calls=tuple(sorted(direct_calls)),
        has_descriptor_symbol=has_descriptor,
        has_analyze_symbol=has_analyze,
        syntax_valid=True,
    )
    if blocked:
        issues.append(_issue("module.imports", "private_import", str(sorted(blocked)), "Import only from atlas.plugin_sdk; lifecycle and persistence APIs are not plugin authority."))
    if direct_calls:
        issues.append(_issue("module.resources", "direct_resource_access", str(sorted(direct_calls)), "Use mediated AnalysisContext operations and declare only the required capability."))
    if not has_descriptor:
        issues.append(_issue("module.shape", "descriptor_missing", "module does not expose a descriptor symbol", "Expose a validated public PluginDescriptor."))
    if not has_analyze:
        issues.append(_issue("module.shape", "analyze_missing", "module does not define async analyze", "Implement async analyze(context) using the public Analyzer contract."))
    return report, tuple(issues)


def validate_plugin(
    descriptor: PluginDescriptor | Mapping[str, Any],
    *,
    module_path: str | Path | None = None,
    catalog: CompatibilityCatalog = DEFAULT_COMPATIBILITY_CATALOG,
    available_backends: Iterable[str] = ("in_process", "isolated_process"),
    allowed_capabilities: Iterable[str] | None = None,
) -> PluginValidationReport:
    report = validate_descriptor(
        descriptor,
        catalog=catalog,
        available_backends=available_backends,
        allowed_capabilities=allowed_capabilities,
    )
    if module_path is None:
        return report
    static, issues = _module_static_report(module_path)
    return _report(
        None if report.plugin_id is None else PluginDescriptor.from_dict(descriptor) if isinstance(descriptor, Mapping) else descriptor,
        (*report.issues, *issues),
        checks=(*report.checks, "static_module"),
        compatibility=report.compatibility,
        static_module=static,
    )


def validate_runtime_plugin(
    plugin: object,
    *,
    descriptor: PluginDescriptor | Mapping[str, Any] | None = None,
    catalog: CompatibilityCatalog = DEFAULT_COMPATIBILITY_CATALOG,
    available_backends: Iterable[str] = ("in_process", "isolated_process"),
) -> PluginValidationReport:
    """Inspect a trusted test instance without invoking its ``analyze`` method.

    This helper is for registry/backend conformance harnesses. Untrusted CLI
    validation uses AST inspection instead and never calls this function.
    """

    expected = descriptor if descriptor is not None else getattr(plugin, "descriptor", None)
    report = validate_descriptor(expected, catalog=catalog, available_backends=available_backends)
    issues = list(report.issues)
    runtime_descriptor = getattr(plugin, "descriptor", None)
    if not isinstance(runtime_descriptor, PluginDescriptor):
        issues.append(_issue("runtime", "runtime_descriptor_missing", "plugin instance does not expose a typed descriptor", "Expose the same public PluginDescriptor used for admission."))
    elif report.descriptor_digest is not None and runtime_descriptor.descriptor_digest != report.descriptor_digest:
        issues.append(_issue("runtime", "runtime_descriptor_mismatch", "runtime descriptor digest differs from the admission descriptor", "Build and test the exact descriptor that will be registered."))
    if not callable(getattr(plugin, "analyze", None)):
        issues.append(_issue("runtime", "analyze_missing", "plugin instance does not expose callable analyze", "Implement async analyze(context) using the public Analyzer contract."))
    return _report(
        runtime_descriptor if isinstance(runtime_descriptor, PluginDescriptor) else None,
        issues,
        checks=(*report.checks, "runtime_identity"),
        compatibility=report.compatibility,
    )


def _read_json(path: str | Path) -> Mapping[str, Any]:
    file_path = Path(path)
    if file_path.is_symlink() or not file_path.is_file():
        raise ValueError("descriptor path must be a regular file")
    if file_path.stat().st_size > MAX_DESCRIPTOR_FILE_BYTES:
        raise ValueError("descriptor file exceeds the 256 KiB bound")
    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate descriptor field {key!r}")
            result[key] = value
        return result
    value = json.loads(file_path.read_text(encoding="utf-8"), object_pairs_hook=reject_duplicates)
    if not isinstance(value, Mapping):
        raise ValueError("descriptor JSON root must be an object")
    return value


def validate_descriptor_file(path: str | Path, **kwargs: Any) -> PluginValidationReport:
    try:
        return validate_descriptor(_read_json(path), **kwargs)
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
        return _report(None, (_issue("descriptor", "descriptor_file_invalid", type(exc).__name__, "Provide one strict JSON PluginDescriptor document."),), checks=("descriptor_file",))


def validate_module_file(descriptor_path: str | Path, module_path: str | Path, **kwargs: Any) -> PluginValidationReport:
    try:
        descriptor = _read_json(descriptor_path)
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
        return _report(None, (_issue("descriptor", "descriptor_file_invalid", type(exc).__name__, "Provide one strict JSON PluginDescriptor document."),), checks=("descriptor_file",))
    return validate_plugin(descriptor, module_path=module_path, **kwargs)


def fixture_contract_report() -> dict[str, Any]:
    """Run bounded fixture serialization checks without importing a plugin."""

    fixtures = build_fixture_manifest()
    return {
        "valid": all(item.fixture_digest == document_digest(item._unsigned_dict()) for item in fixtures),
        "fixture_count": len(fixtures),
        "fixture_types": [item.fixture_type for item in fixtures],
        "fixture_digests": [item.fixture_digest for item in fixtures],
    }


__all__ = [
    "MAX_DESCRIPTOR_FILE_BYTES",
    "MAX_MODULE_FILE_BYTES",
    "PLUGIN_SDK_SCHEMA_VERSION",
    "PluginValidationIssue",
    "PluginValidationReport",
    "StaticModuleReport",
    "fixture_contract_report",
    "validate_descriptor",
    "validate_descriptor_file",
    "validate_module_file",
    "validate_plugin",
    "validate_runtime_plugin",
]
