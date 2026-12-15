"""Deterministic, inert execution fixtures for backend conformance tests."""

from .inprocess import (
    BUILD_DIGEST,
    DeterministicAnalyzer,
    FaultAnalyzer,
    SlowAnalyzer,
    build_registry,
    build_spec,
    descriptor,
    policy,
)

__all__ = [
    "BUILD_DIGEST",
    "DeterministicAnalyzer",
    "FaultAnalyzer",
    "SlowAnalyzer",
    "build_registry",
    "build_spec",
    "descriptor",
    "policy",
]
