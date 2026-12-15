"""Safe configuration loading, deterministic merging, and v1 digests."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import yaml

from atlas.config.models import PipelineDefinitionError, PipelineDefinitionV1
from atlas.config.phases import PhaseConfigError


MAX_DOCUMENT_BYTES = 256 * 1024
MAX_YAML_NODES = 4096
MAX_ALIAS_COUNT = 0
ENV_PREFIX = "ATLAS__"
SECRET_REF = re.compile(r"^\$\{(?:SECRET|ENV):([A-Za-z_][A-Za-z0-9_]*)\}$")
SENSITIVE_KEY = re.compile(r"(?:password|passwd|secret|token|private_key|api_key|credential)", re.IGNORECASE)


class ConfigurationError(ValueError):
    """Stable, redacted configuration diagnostic."""

    def __init__(self, code: str, message: str, *, source: str = "<input>", path: str = "<root>", expected: str = ""):
        self.code = code
        self.source = source
        self.path = path
        self.expected = expected
        super().__init__(message)

    def __str__(self) -> str:
        expected = f" expected={self.expected}" if self.expected else ""
        return f"{self.code} source={self.source} path={self.path}{expected}: {self.args[0]}"


class _UniqueSafeLoader(yaml.SafeLoader):
    """SafeLoader with duplicate-key, alias, and node-count bounds."""

    def __init__(self, stream):
        super().__init__(stream)
        self.node_count = 0

    def compose_node(self, parent, index):
        self.node_count += 1
        if self.node_count > MAX_YAML_NODES:
            raise yaml.YAMLError("document node limit exceeded")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in mapping:
                raise yaml.YAMLError(f"duplicate key {key!r}")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


@dataclass(frozen=True)
class ResolvedConfiguration:
    """Validated definition plus its stable, secret-free canonical digest."""

    definition: PipelineDefinitionV1
    canonical: dict[str, Any]
    digest: str
    source_path: str


def _json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _parse_document(path: Path) -> Mapping[str, Any]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ConfigurationError("E_SOURCE_READ", "unable to read configuration", source=str(path)) from exc
    if len(raw) > MAX_DOCUMENT_BYTES:
        raise ConfigurationError("E_DOCUMENT_TOO_LARGE", "configuration exceeds the document byte limit", source=str(path))
    try:
        if path.suffix.lower() == ".json":
            value = json.loads(raw.decode("utf-8"), object_pairs_hook=_json_pairs)
        elif path.suffix.lower() in {".yaml", ".yml"}:
            alias_count = raw.count(b"*")
            if alias_count > MAX_ALIAS_COUNT or b"!!python/" in raw or b"!<" in raw:
                raise ConfigurationError("E_UNSAFE_YAML", "aliases and explicit object tags are not permitted", source=str(path))
            value = yaml.load(raw.decode("utf-8"), Loader=_UniqueSafeLoader)
        else:
            raise ConfigurationError("E_FORMAT", "only JSON and YAML configuration files are supported", source=str(path), expected=".json/.yaml/.yml")
    except ConfigurationError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConfigurationError("E_PARSE", "configuration is not valid JSON", source=str(path)) from exc
    except ValueError as exc:
        code = "E_DUPLICATE_KEY" if "duplicate key" in str(exc) else "E_PARSE"
        raise ConfigurationError(code, "configuration could not be parsed", source=str(path)) from exc
    except yaml.YAMLError as exc:
        message = str(exc)
        code = "E_DUPLICATE_KEY" if "duplicate key" in message else "E_UNSAFE_YAML"
        raise ConfigurationError(code, "configuration could not be safely parsed", source=str(path)) from exc
    if not isinstance(value, Mapping):
        raise ConfigurationError("E_ROOT_TYPE", "configuration root must be an object", source=str(path), expected="object")
    return value


def load_raw_document(path: str | Path) -> Mapping[str, Any]:
    """Read one JSON/YAML document through the bounded safe parser.

    Callers that need to inspect the schema version before selecting a
    versioned resolver (for example the legacy migration adapter) use this
    function.  It deliberately does not merge environment or CLI overrides
    and does not create any runtime state.
    """

    return _parse_document(Path(path))


def _set_dotted(mapping: dict[str, Any], dotted_key: str, value: Any, *, source: str) -> None:
    parts = dotted_key.split(".")
    if any(not part for part in parts):
        raise ConfigurationError("E_OVERRIDE_PATH", "override path contains an empty segment", source=source, path=dotted_key)
    current = mapping
    for part in parts[:-1]:
        existing = current.get(part)
        if existing is None:
            existing = {}
            current[part] = existing
        if not isinstance(existing, dict):
            raise ConfigurationError("E_OVERRIDE_CONFLICT", "override crosses a scalar value", source=source, path=dotted_key)
        current = existing
    leaf = parts[-1]
    if leaf in current and isinstance(current[leaf], Mapping) != isinstance(value, Mapping):
        raise ConfigurationError("E_OVERRIDE_CONFLICT", "override changes a mapping into a scalar or vice versa", source=source, path=dotted_key)
    current[leaf] = value


def _deep_merge(base: dict[str, Any], overlay: Mapping[str, Any], *, source: str) -> dict[str, Any]:
    result = dict(base)
    for key, value in overlay.items():
        if key in result and isinstance(result[key], Mapping) and isinstance(value, Mapping):
            result[key] = _deep_merge(dict(result[key]), value, source=source)
        elif key in result and isinstance(result[key], Mapping) != isinstance(value, Mapping):
            raise ConfigurationError("E_OVERRIDE_CONFLICT", "configuration layers disagree on value shape", source=source, path=str(key))
        else:
            result[key] = value
    return result


def _coerce_env_value(value: str, *, path: str) -> Any:
    if value == "":
        raise ConfigurationError("E_EMPTY_OVERRIDE", "environment override is empty", source="environment", path=path)
    lowered = value.lower()
    if lowered in {"true", "false"}:
        return lowered == "true"
    if lowered in {"null", "none"}:
        return None
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def _environment_overrides(environment: Mapping[str, str], *, prefix: str = ENV_PREFIX) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    for name, value in sorted(environment.items()):
        if not name.startswith(prefix):
            continue
        path = name[len(prefix):].lower().replace("__", ".")
        _set_dotted(overrides, path, _coerce_env_value(value, path=path), source="environment")
    return overrides


def _canonicalize(value: Any, *, path: str = "") -> Any:
    if isinstance(value, Mapping):
        return {str(key): _canonicalize(nested, path=f"{path}.{key}".strip(".")) for key, nested in sorted(value.items(), key=lambda item: str(item[0]))}
    if isinstance(value, list):
        return [_canonicalize(nested, path=f"{path}[]") for nested in value]
    if isinstance(value, str):
        secret_match = SECRET_REF.fullmatch(value)
        if secret_match:
            return f"<SECRET_REF:{secret_match.group(1)}>"
        if SENSITIVE_KEY.search(path) and value:
            raise ConfigurationError("E_SECRET_VALUE", "secret-bearing values must use a reference", path=path)
        return value
    if value is None or isinstance(value, (bool, int, float)):
        return value
    raise ConfigurationError("E_VALUE_TYPE", "value is not JSON-compatible", path=path)


class ConfigurationResolver:
    """Resolve versioned configuration with defaults < file < env < CLI."""

    def __init__(self, *, environment: Mapping[str, str] | None = None, env_prefix: str = ENV_PREFIX):
        self.environment = dict(environment or {})
        self.env_prefix = env_prefix

    def resolve(
        self,
        path: str | Path,
        *,
        defaults: Mapping[str, Any] | None = None,
        environment: Mapping[str, str] | None = None,
        cli_overrides: Mapping[str, Any] | None = None,
    ) -> ResolvedConfiguration:
        config_path = Path(path)
        file_values = _parse_document(config_path)
        merged = _deep_merge(dict(defaults or {}), file_values, source=str(config_path))
        env_values = _environment_overrides(
            environment if environment is not None else self.environment,
            prefix=self.env_prefix,
        )
        merged = _deep_merge(merged, env_values, source="environment")
        cli_values: dict[str, Any] = {}
        for key, value in (cli_overrides or {}).items():
            _set_dotted(cli_values, key, value, source="cli")
        merged = _deep_merge(merged, cli_values, source="cli")
        try:
            canonical = _canonicalize(merged)
        except ConfigurationError as exc:
            raise ConfigurationError(
                exc.code,
                str(exc.args[0]),
                source=str(config_path),
                path=exc.path,
                expected=exc.expected,
            ) from exc
        try:
            definition = PipelineDefinitionV1.from_dict(canonical)
        except (PipelineDefinitionError, PhaseConfigError) as exc:
            raise ConfigurationError(
                "E_SCHEMA",
                f"configuration does not satisfy PipelineDefinitionV1: {exc}",
                source=str(config_path),
                expected="PipelineDefinitionV1",
            ) from exc
        definition_canonical = definition.to_dict()
        digest = hashlib.sha256(
            json.dumps(definition_canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return ResolvedConfiguration(
            definition=definition,
            canonical=definition_canonical,
            digest=digest,
            source_path=str(config_path),
        )
