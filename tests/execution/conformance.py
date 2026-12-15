"""Reusable backend-conformance target runner.

The target builder is the only backend-specific input. Every assertion is
delegated to ``atlas.execution.testing`` and therefore remains unchanged for
future subprocess, pooled, or remote implementations.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from atlas.execution import ExecutionBackend, WorkSpec
from atlas.execution.testing import BackendConformanceReport, run_backend_conformance


BackendFixtureBuilder = Callable[[], tuple[ExecutionBackend, WorkSpec]]


@dataclass(frozen=True)
class ConformanceTarget:
    name: str
    build: BackendFixtureBuilder


async def run_target(target: ConformanceTarget) -> BackendConformanceReport:
    backend, spec = target.build()
    return await run_backend_conformance(backend, spec)


__all__ = ["BackendFixtureBuilder", "ConformanceTarget", "run_target"]
