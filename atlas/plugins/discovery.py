"""Approved, deterministic plugin discovery sources.

Discovery returns metadata-bearing candidates.  Pipeline definitions never
name arbitrary Python modules; built-ins are supplied by the composition root
and external candidates come only from the installed ``atlas.plugins`` entry
point group.  Loading and descriptor validation are owned by
``PluginRegistry`` so unavailable candidates remain observable instead of
being silently dropped.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import Enum
from importlib import metadata as importlib_metadata
from typing import Any

from atlas.models.contracts import bounded_text, optional_bounded_text
from atlas.plugins.contracts import PluginDescriptor


PLUGIN_ENTRY_POINT_GROUP = "atlas.plugins"
_PROVIDER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$")


class DiscoverySource(str, Enum):
    """Sources ordered by the registry before provider identity."""

    BUILTIN = "builtin"
    ENTRY_POINT = "entry_point"


CandidateLoader = Callable[[], object]
CandidateFactory = Callable[[], object]
EntryPointProvider = Callable[[], object]


def _provider_id(value: object, *, field_name: str = "provider_id") -> str:
    normalized = bounded_text(value, field_name=field_name, maximum=256)
    if _PROVIDER_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field_name} contains unsafe provider characters")
    return normalized


@dataclass(frozen=True)
class PluginCandidate:
    """One approved or policy-filtered candidate before registry validation."""

    provider_id: str
    source: DiscoverySource | str = DiscoverySource.BUILTIN
    descriptor: PluginDescriptor | None = None
    factory: CandidateFactory | None = field(default=None, repr=False, compare=False)
    loader: CandidateLoader | None = field(default=None, repr=False, compare=False)
    declared_plugin_id: str | None = None
    distribution_name: str | None = None
    distribution_version: str | None = None
    approved: bool = True
    approval_reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "provider_id", _provider_id(self.provider_id))
        source = getattr(self.source, "value", self.source)
        if source not in {item.value for item in DiscoverySource}:
            raise ValueError(f"unsupported plugin discovery source {source!r}")
        object.__setattr__(self, "source", source)
        if self.descriptor is not None and not isinstance(self.descriptor, PluginDescriptor):
            raise TypeError("descriptor must be a PluginDescriptor")
        if self.factory is not None and not callable(self.factory):
            raise TypeError("factory must be callable")
        if self.loader is not None and not callable(self.loader):
            raise TypeError("loader must be callable")
        if self.descriptor is None and self.factory is None and self.loader is None:
            raise ValueError("candidate requires a descriptor/factory or a loader")
        if self.declared_plugin_id is not None:
            object.__setattr__(self, "declared_plugin_id", bounded_text(self.declared_plugin_id, field_name="declared_plugin_id", maximum=256))
        object.__setattr__(self, "distribution_name", optional_bounded_text(self.distribution_name, field_name="distribution_name", maximum=256))
        object.__setattr__(self, "distribution_version", optional_bounded_text(self.distribution_version, field_name="distribution_version", maximum=64))
        if not isinstance(self.approved, bool):
            raise TypeError("approved must be a boolean")
        object.__setattr__(self, "approval_reason", optional_bounded_text(self.approval_reason, field_name="approval_reason", maximum=256))

    @classmethod
    def builtin(
        cls,
        descriptor: PluginDescriptor,
        factory: CandidateFactory,
        *,
        provider_id: str | None = None,
    ) -> "PluginCandidate":
        """Create an explicitly composed built-in candidate."""

        if not isinstance(descriptor, PluginDescriptor):
            raise TypeError("descriptor must be a PluginDescriptor")
        return cls(
            provider_id=provider_id or f"builtin.{descriptor.plugin_id}",
            source=DiscoverySource.BUILTIN,
            descriptor=descriptor,
            factory=factory,
            declared_plugin_id=descriptor.plugin_id,
        )

    def resolve(self) -> tuple[PluginDescriptor, CandidateFactory]:
        """Resolve a candidate to a descriptor and factory.

        This method is called only by registry construction, never from an
        untrusted pipeline definition.  The registry catches loader/factory
        failures and records an ``unavailable`` state without exposing raw
        exception text.
        """

        if self.descriptor is not None:
            if self.factory is None:
                raise ValueError("descriptor candidate has no factory")
            return self.descriptor, self.factory
        if self.loader is None and self.factory is None:
            raise ValueError("candidate has no loader or factory")
        loaded: object = self.loader() if self.loader is not None else self.factory
        if callable(loaded) and not isinstance(loaded, PluginDescriptor):
            factory = loaded
            probe = factory()
        else:
            probe = loaded

            def factory(probe: object = probe) -> object:
                return probe
        descriptor = getattr(probe, "descriptor", None)
        if not isinstance(descriptor, PluginDescriptor):
            descriptor = getattr(loaded, "descriptor", None)
        if not isinstance(descriptor, PluginDescriptor):
            raise TypeError("loaded plugin does not expose a PluginDescriptor")
        return descriptor, factory


class PluginDiscovery:
    """Discover built-ins and optionally approved installed entry points."""

    def __init__(
        self,
        *,
        builtins: Iterable[PluginCandidate] = (),
        entry_point_group: str = PLUGIN_ENTRY_POINT_GROUP,
        include_entry_points: bool = False,
        approved_distributions: Iterable[str] | None = None,
        entry_points_provider: EntryPointProvider | None = None,
    ) -> None:
        self._builtins = tuple(builtins)
        if any(not isinstance(candidate, PluginCandidate) for candidate in self._builtins):
            raise TypeError("builtins must contain PluginCandidate records")
        self._entry_point_group = bounded_text(entry_point_group, field_name="entry_point_group", maximum=128)
        self._include_entry_points = bool(include_entry_points)
        self._approved_distributions = None if approved_distributions is None else frozenset(
            bounded_text(value, field_name="approved_distribution", maximum=256)
            for value in approved_distributions
        )
        self._entry_points_provider = entry_points_provider

    @classmethod
    def from_entry_points(
        cls,
        *,
        approved_distributions: Iterable[str],
        entry_point_group: str = PLUGIN_ENTRY_POINT_GROUP,
        entry_points_provider: EntryPointProvider | None = None,
    ) -> "PluginDiscovery":
        """Build a discovery source with an explicit distribution allow-list."""

        return cls(
            entry_point_group=entry_point_group,
            include_entry_points=True,
            approved_distributions=approved_distributions,
            entry_points_provider=entry_points_provider,
        )

    def _entry_points(self) -> tuple[Any, ...]:
        provider = self._entry_points_provider
        raw = provider() if provider is not None else importlib_metadata.entry_points()
        if hasattr(raw, "select"):
            selected = raw.select(group=self._entry_point_group)
        elif isinstance(raw, dict):
            selected = raw.get(self._entry_point_group, ())
        else:
            selected = tuple(
                item for item in raw
                if getattr(item, "group", None) == self._entry_point_group
            )
        return tuple(selected)

    def _entry_point_candidates(self) -> tuple[PluginCandidate, ...]:
        candidates: list[PluginCandidate] = []
        for entry_point in self._entry_points():
            name = bounded_text(getattr(entry_point, "name", "unknown"), field_name="entry_point_name", maximum=128)
            distribution = getattr(getattr(entry_point, "dist", None), "name", None)
            distribution_name = optional_bounded_text(distribution, field_name="distribution_name", maximum=256)
            distribution_version = optional_bounded_text(
                getattr(getattr(entry_point, "dist", None), "version", None),
                field_name="distribution_version",
                maximum=64,
            )
            provider_prefix = distribution_name or "unknown_distribution"
            provider_id = _provider_id(f"entry_point.{provider_prefix}.{name}".replace("/", "_"), field_name="entry_point_provider")
            approved = self._approved_distributions is None or distribution_name in self._approved_distributions
            candidates.append(
                PluginCandidate(
                    provider_id=provider_id,
                    source=DiscoverySource.ENTRY_POINT,
                    loader=entry_point.load,
                    distribution_name=distribution_name,
                    distribution_version=distribution_version,
                    approved=approved,
                    approval_reason=None if approved else "distribution_not_approved",
                )
            )
        return tuple(candidates)

    def discover(self) -> tuple[PluginCandidate, ...]:
        """Return candidates in a stable source/provider order."""

        candidates = list(self._builtins)
        if self._include_entry_points:
            candidates.extend(self._entry_point_candidates())
        return tuple(sorted(candidates, key=lambda item: (item.source, item.provider_id, item.distribution_version or "")))


__all__ = [
    "DiscoverySource",
    "PLUGIN_ENTRY_POINT_GROUP",
    "PluginCandidate",
    "PluginDiscovery",
]
