"""Canonical import surface for the ATLAS operation-semantics registry.

The immutable declaration and classification records live in
``atlas.recovery.semantics`` so they can be serialized together.  This module
provides the explicit registry boundary used by recovery callers and keeps the
public path stable as the registry grows.
"""

from .semantics import OperationSemanticsRegistry, SemanticsRegistryError

__all__ = ["OperationSemanticsRegistry", "SemanticsRegistryError"]
