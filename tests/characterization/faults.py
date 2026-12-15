"""Bounded fault injectors for characterization-only tests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class SyntheticProcessInterruption(RuntimeError):
    """A test-only interruption marker; never targets an operator process."""


@dataclass
class AsyncMethodFault(AbstractContextManager["AsyncMethodFault"]):
    """Replace one async instance method and fail at a bounded call count."""

    target: Any
    method_name: str
    exception_factory: Callable[[], BaseException]
    fail_on_call: int = 1
    fail_always: bool = False

    def __post_init__(self) -> None:
        self._original: Any = None
        self._calls = 0

    def __enter__(self) -> "AsyncMethodFault":
        self._original = getattr(self.target, self.method_name)

        async def faulty(*args: Any, **kwargs: Any) -> Any:
            self._calls += 1
            if self._calls == self.fail_on_call or (self.fail_always and self._calls >= self.fail_on_call):
                raise self.exception_factory()
            return await self._original(*args, **kwargs)

        setattr(self.target, self.method_name, faulty)
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        setattr(self.target, self.method_name, self._original)


class ControlledBlockingHandler:
    """A bounded phase handler for same-process control and fault tests."""

    def __init__(self, marker: Path, *, duration: float = 0.5):
        self.marker = marker
        self.duration = duration
        self.started = asyncio.Event()

    async def execute(self, job, config, phase_record) -> None:
        self.marker.write_text(job.job_id, encoding="utf-8")
        self.started.set()
        await asyncio.sleep(self.duration)


def ensure_relative_fixture_path(root: Path, relative_path: str) -> Path:
    """Resolve a fixture path and fail closed if it escapes its temp root."""

    candidate = (root / relative_path).resolve(strict=False)
    if not candidate.is_relative_to(root.resolve(strict=False)):
        raise ValueError(f"fixture path escapes root: {relative_path}")
    return candidate
