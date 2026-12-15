"""Bounded operating-system process supervision for isolated ATLAS plugins.

The supervisor is deliberately narrower than the execution backend.  It owns
only the child process, its pipes, its process-group lifecycle, and a small
set of redaction-safe observations.  Plugin identity, capability grants, and
result acceptance remain host/backend responsibilities.

On POSIX, every child is started in a new session and the supervisor kills the
whole process group during cancellation, timeout, protocol failure, or close.
Other platforms are reported as degraded and fail closed by default because a
single-process termination call is not evidence of tree termination.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

from atlas.models.contracts import bounded_text, sha256_digest

from .base import WorkSpec
from .limits import ProcessEnforcementPolicy, ProcessLimitPlan, ResourceUsageSnapshot
from .protocol import MAX_PROTOCOL_BUFFER_BYTES, MAX_PROTOCOL_FRAME_BYTES, ProtocolError, decode_frame


_SECRET_ENV_NAME = re.compile(r"(?i)(?:password|passwd|secret|token|api[_-]?key|credential|private[_-]?key|auth)")
_DENIED_ENV_NAMES = frozenset({
    "HOME",
    "PWD",
    "OLDPWD",
    "TMPDIR",
    "TEMP",
    "TMP",
    "VIRTUAL_ENV",
    "PYTHONPATH",
    "PYTHONHOME",
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "DYLD_INSERT_LIBRARIES",
})
_CONTROLLED_ENV_NAMES = frozenset({"PATH", "LANG", "LC_ALL", "LC_CTYPE", "PYTHONUNBUFFERED"})
_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,127}$")
_MAX_COMMAND_ARGUMENTS = 128
_MAX_ARGUMENT_LENGTH = 16 * 1024
_DEFAULT_GRACE_SECONDS = 0.25
_MAX_USAGE_SCAN_ENTRIES = 10_000
_MAX_USAGE_SCAN_BYTES = 256 * 1024 * 1024


def _proc_stat(pid: int) -> tuple[int, int, int] | None:
    """Read process-group, user-CPU, and system-CPU counters when available."""

    if os.name != "posix":
        return None
    try:
        content = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    except (OSError, UnicodeError):
        return None
    closing = content.rfind(")")
    if closing < 0:
        return None
    fields = content[closing + 2 :].split()
    if len(fields) < 13:
        return None
    try:
        # After the executable name: state=1, pgrp=3, utime=12, stime=13.
        return int(fields[2]), int(fields[11]), int(fields[12])
    except ValueError:
        return None


def _process_group_count(process_group_id: int | None) -> int:
    if os.name != "posix" or process_group_id is None:
        return 1
    count = 0
    try:
        process_ids = os.listdir("/proc")
    except OSError:
        return 1
    for item in process_ids:
        if not item.isdigit():
            continue
        observed = _proc_stat(int(item))
        if observed is not None and observed[0] == process_group_id:
            count += 1
            if count >= _MAX_USAGE_SCAN_ENTRIES:
                return count
    return max(1, count)


def _proc_usage(pid: int) -> tuple[float, int, int, int] | None:
    """Return CPU seconds, resident bytes, thread count, and fd count."""

    observed = _proc_stat(pid)
    if observed is None:
        return None
    try:
        clock_tick = int(os.sysconf("SC_CLK_TCK"))
    except (OSError, ValueError, AttributeError):
        clock_tick = 100
    memory_bytes = 0
    threads = 1
    try:
        for line in Path(f"/proc/{pid}/status").read_text(encoding="ascii").splitlines():
            if line.startswith("VmRSS:"):
                memory_bytes = int(line.split()[1]) * 1024
            elif line.startswith("Threads:"):
                threads = max(1, int(line.split()[1]))
    except (OSError, ValueError, IndexError, UnicodeError):
        pass
    try:
        file_descriptors = len(os.listdir(f"/proc/{pid}/fd"))
    except OSError:
        file_descriptors = 0
    return ((observed[1] + observed[2]) / max(1, clock_tick), memory_bytes, threads, file_descriptors)


def _directory_size(root: str, *, limit: int = _MAX_USAGE_SCAN_BYTES) -> int:
    """Bounded, symlink-free size observation for a supervisor-owned workspace."""

    total = 0
    entries = 0
    pending = [root]
    while pending and entries < _MAX_USAGE_SCAN_ENTRIES:
        current = pending.pop()
        try:
            children = os.scandir(current)
        except OSError:
            continue
        with children:
            for entry in children:
                entries += 1
                if entries > _MAX_USAGE_SCAN_ENTRIES or entry.is_symlink():
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
                if total > limit:
                    return total
    return total


def sanitize_environment(
    source: Mapping[str, str],
    *,
    safe_path: str,
    locale: str = "C.UTF-8",
    allowlist: tuple[str, ...] | list[str] = (),
) -> dict[str, str]:
    """Project an inherited environment into a small, non-secret allow-list.

    ``source`` is never copied wholesale.  Controlled variables are written by
    this function after filtering, and loader/Python injection variables remain
    denied even if an operator includes them in ``allowlist``.
    """

    if not isinstance(source, Mapping):
        raise TypeError("source environment must be a mapping")
    safe_path = bounded_text(safe_path, field_name="safe_path", maximum=4096)
    locale = bounded_text(locale, field_name="locale", maximum=128)
    result = {
        "PATH": safe_path,
        "LANG": locale,
        "LC_ALL": locale,
        "PYTHONUNBUFFERED": "1",
    }
    for key in allowlist:
        if (
            not isinstance(key, str)
            or not key
            or _SECRET_ENV_NAME.search(key)
            or key in _DENIED_ENV_NAMES
            or key in _CONTROLLED_ENV_NAMES
        ):
            continue
        value = source.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or "\x00" in value or any(ord(char) < 0x20 for char in value):
            continue
        result[key] = value[:4096]
    return result


class ProcessSupervisorError(RuntimeError):
    """Bounded process/transport failure with no raw child output."""

    def __init__(self, code: str, reason: str, *, protocol_error: bool = False) -> None:
        self.code = bounded_text(code, field_name="process_error_code", maximum=128)
        self.reason = bounded_text(reason, field_name="process_error_reason", maximum=512)
        self.protocol_error = bool(protocol_error)
        super().__init__(f"{self.code}: {self.reason}")


@dataclass(frozen=True)
class ProcessLaunchSpec:
    """Host-owned launch identity; it is never derived from ``WorkSpec`` text."""

    plugin_id: str
    plugin_version: str
    command: tuple[str, ...]
    descriptor_digest: str
    build_digest: str
    working_directory: str | None = None
    environment_allowlist: tuple[str, ...] = ()
    safe_path: str = "/usr/bin:/bin"
    locale: str = "C.UTF-8"
    executable_digest: str | None = None

    def __post_init__(self) -> None:
        plugin_id = bounded_text(self.plugin_id, field_name="plugin_id", maximum=128)
        if _TOKEN_RE.fullmatch(plugin_id) is None:
            raise ValueError("plugin_id must be a lowercase contract token")
        object.__setattr__(self, "plugin_id", plugin_id)
        object.__setattr__(self, "plugin_version", bounded_text(self.plugin_version, field_name="plugin_version", maximum=32))
        if isinstance(self.command, (str, bytes)) or not self.command:
            raise ValueError("command must be a non-empty argument tuple")
        if len(self.command) > _MAX_COMMAND_ARGUMENTS:
            raise ValueError("command exceeds its argument bound")
        normalized_command: list[str] = []
        for index, argument in enumerate(self.command):
            if not isinstance(argument, str) or not argument or "\x00" in argument:
                raise ValueError(f"command[{index}] must be non-empty text without NUL")
            if len(argument) > _MAX_ARGUMENT_LENGTH:
                raise ValueError(f"command[{index}] exceeds its byte bound")
            normalized_command.append(argument)
        executable = normalized_command[0]
        if not os.path.isabs(executable):
            raise ValueError("command executable must be an absolute path")
        object.__setattr__(self, "command", tuple(normalized_command))
        object.__setattr__(self, "descriptor_digest", sha256_digest(self.descriptor_digest, field_name="descriptor_digest"))
        object.__setattr__(self, "build_digest", sha256_digest(self.build_digest, field_name="build_digest"))
        if self.working_directory is not None:
            directory = bounded_text(self.working_directory, field_name="working_directory", maximum=4096)
            if not os.path.isabs(directory) or "\x00" in directory:
                raise ValueError("working_directory must be an absolute path")
            object.__setattr__(self, "working_directory", directory)
        normalized_allowlist = tuple(
            bounded_text(value, field_name="environment_allowlist[]", maximum=128)
            for value in self.environment_allowlist
        )
        object.__setattr__(self, "environment_allowlist", tuple(dict.fromkeys(normalized_allowlist)))
        object.__setattr__(self, "safe_path", bounded_text(self.safe_path, field_name="safe_path", maximum=4096))
        object.__setattr__(self, "locale", bounded_text(self.locale, field_name="locale", maximum=128))
        if self.executable_digest is not None:
            object.__setattr__(self, "executable_digest", sha256_digest(self.executable_digest, field_name="executable_digest"))


@dataclass(frozen=True)
class ProcessObservation:
    """Redaction-safe state used by startup reconciliation and diagnostics."""

    work_id: str
    attempt_id: str
    fencing_token: str
    pid: int
    process_group_id: int | None
    state: str
    ownership_proven: bool
    tree_termination_guaranteed: bool
    returncode: int | None = None
    stdout_bytes: int = 0
    stderr_bytes: int = 0
    controls: Mapping[str, Any] = field(default_factory=dict)

    def to_mapping(self) -> dict[str, Any]:
        return {
            "kind": "isolated_process",
            "work_id": self.work_id,
            "attempt_id": self.attempt_id,
            "fencing_token": self.fencing_token,
            "pid": self.pid,
            "process_group_id": self.process_group_id,
            "state": self.state,
            "ownership_proven": self.ownership_proven,
            "tree_termination_guaranteed": self.tree_termination_guaranteed,
            "returncode": self.returncode,
            "stdout_bytes": self.stdout_bytes,
            "stderr_bytes": self.stderr_bytes,
            "controls": dict(self.controls),
        }


@dataclass(frozen=True)
class ProcessTerminationReport:
    """Evidence that a supervisor-owned process was terminated and reaped."""

    work_id: str
    attempt_id: str
    pid: int
    process_group_id: int | None
    reason: str
    signal_sent: str | None
    escalated: bool
    reaped: bool
    tree_termination_guaranteed: bool
    controls: Mapping[str, Any] = field(default_factory=dict)

    def to_mapping(self) -> dict[str, Any]:
        return {
            "kind": "isolated_process_termination",
            "work_id": self.work_id,
            "attempt_id": self.attempt_id,
            "pid": self.pid,
            "process_group_id": self.process_group_id,
            "reason": self.reason,
            "signal_sent": self.signal_sent,
            "escalated": self.escalated,
            "reaped": self.reaped,
            "tree_termination_guaranteed": self.tree_termination_guaranteed,
            "controls": dict(self.controls),
        }


def tree_termination_capability() -> dict[str, Any]:
    """Return a truthful platform capability projection."""

    if os.name == "posix":
        return {
            "platform": sys.platform,
            "mechanism": "new_session_process_group",
            "tree_termination_guaranteed": True,
            "assurance": "enforced",
        }
    return {
        "platform": sys.platform,
        "mechanism": "single_process_fallback",
        "tree_termination_guaranteed": False,
        "assurance": "unavailable",
    }


class ProcessSupervisor:
    """Launch and own one isolated process group per fenced work attempt."""

    def __init__(
        self,
        launch_specs: Mapping[str, ProcessLaunchSpec],
        *,
        source_environment: Mapping[str, str] | None = None,
        require_tree_termination: bool = True,
        termination_grace_seconds: float = _DEFAULT_GRACE_SECONDS,
        enforcement_policy: ProcessEnforcementPolicy | None = None,
    ) -> None:
        if not isinstance(launch_specs, Mapping) or not launch_specs:
            raise ValueError("launch_specs must be a non-empty mapping")
        normalized: dict[str, ProcessLaunchSpec] = {}
        for plugin_id, launch in launch_specs.items():
            if not isinstance(launch, ProcessLaunchSpec) or plugin_id != launch.plugin_id:
                raise ValueError("launch_specs keys must match ProcessLaunchSpec.plugin_id")
            normalized[plugin_id] = launch
        if source_environment is not None and not isinstance(source_environment, Mapping):
            raise TypeError("source_environment must be a mapping")
        if termination_grace_seconds <= 0 or termination_grace_seconds > 30:
            raise ValueError("termination_grace_seconds must be between 0 and 30 seconds")
        capability = tree_termination_capability()
        if require_tree_termination and not capability["tree_termination_guaranteed"]:
            raise ProcessSupervisorError("tree_termination_unavailable", "platform cannot prove process-tree termination")
        self._launch_specs = normalized
        self._source_environment = dict(source_environment or os.environ)
        self._require_tree_termination = bool(require_tree_termination)
        self._termination_grace_seconds = float(termination_grace_seconds)
        self._enforcement_policy = enforcement_policy or ProcessEnforcementPolicy()
        self._owner_token = hashlib.sha256(f"{id(self)}:{datetime.now(UTC).isoformat()}".encode()).hexdigest()[:32]
        self._bindings: dict[str, tuple[str, str, str, ProcessLaunchSpec, ProcessLimitPlan]] = {}
        self._active: dict[str, ProcessChannel] = {}

    @property
    def owner_token(self) -> str:
        return self._owner_token

    @property
    def tree_termination_guaranteed(self) -> bool:
        return bool(tree_termination_capability()["tree_termination_guaranteed"])

    def assurance(self) -> dict[str, Any]:
        capability = tree_termination_capability()
        return {
            **capability,
            "require_tree_termination": self._require_tree_termination,
            "required_controls": sorted(self._enforcement_policy.required_controls),
            "allow_reduced_assurance": self._enforcement_policy.allow_reduced_assurance,
            "active_processes": len(self._active),
        }

    def prepare(self, spec: WorkSpec, descriptor: Any) -> None:
        """Bind a WorkSpec to a frozen descriptor before any child is launched."""

        self._prepare(spec, descriptor, trust_tier="approved_isolated")

    def prepare_with_policy(self, spec: WorkSpec, descriptor: Any, *, trust_tier: str) -> None:
        """Bind a WorkSpec while preserving the frozen trust-tier decision."""

        self._prepare(spec, descriptor, trust_tier=trust_tier)

    def _prepare(self, spec: WorkSpec, descriptor: Any, *, trust_tier: str) -> None:

        if not isinstance(spec, WorkSpec):
            raise TypeError("spec must be a WorkSpec")
        launch = self._launch_specs.get(spec.handler_id)
        if launch is None:
            raise ProcessSupervisorError("launch_spec_missing", "no host-owned launch specification exists for the handler")
        descriptor_plugin_id = getattr(descriptor, "plugin_id", None)
        descriptor_plugin_version = getattr(descriptor, "plugin_version", None)
        descriptor_digest = getattr(descriptor, "descriptor_digest", None)
        provenance = getattr(descriptor, "provenance", None)
        build_digest = getattr(provenance, "build_digest", None)
        if (descriptor_plugin_id, descriptor_plugin_version) != (launch.plugin_id, launch.plugin_version):
            raise ProcessSupervisorError("launch_identity_mismatch", "launch specification does not match the frozen plugin descriptor")
        if descriptor_digest != launch.descriptor_digest or build_digest != launch.build_digest:
            raise ProcessSupervisorError("launch_digest_mismatch", "launch digests do not match the frozen plugin descriptor")
        plan = self._enforcement_policy.plan(
            spec.resource_budget,
            declared_capabilities=getattr(descriptor, "capabilities", ()),
            trust_tier=trust_tier,
            tree_termination_enforced=self.tree_termination_guaranteed,
        )
        if not plan.admitted:
            unavailable = ",".join(plan.unavailable_required) or "required_control"
            raise ProcessSupervisorError("control_unavailable", f"required subprocess controls are unavailable: {unavailable}")
        existing = self._bindings.get(spec.work_id)
        binding = (spec.spec_digest, spec.attempt_id, spec.fencing_token, launch, plan)
        if existing is not None and existing[:3] != binding[:3]:
            raise ProcessSupervisorError("launch_binding_conflict", "work ID is already bound to another attempt")
        self._bindings[spec.work_id] = binding

    async def open(self, spec: WorkSpec) -> "ProcessChannel":
        """Launch a prepared child with strict pipes and a dedicated process group."""

        if not isinstance(spec, WorkSpec):
            raise TypeError("spec must be a WorkSpec")
        binding = self._bindings.pop(spec.work_id, None)
        if binding is None:
            raise ProcessSupervisorError("launch_binding_missing", "child launch was not prepared by the host")
        if binding[:3] != (spec.spec_digest, spec.attempt_id, spec.fencing_token):
            raise ProcessSupervisorError("launch_binding_mismatch", "child launch identity is not bound to the WorkSpec")
        if spec.work_id in self._active:
            raise ProcessSupervisorError("work_already_running", "one process is already active for this work ID")
        launch = binding[3]
        plan = binding[4]
        cwd_created = False
        cwd = launch.working_directory
        if cwd is not None:
            if not os.path.isdir(cwd):
                raise ProcessSupervisorError("working_directory_unavailable", "trusted launch working directory is unavailable")
            cwd = os.path.realpath(cwd)
        else:
            cwd = tempfile.mkdtemp(prefix="atlas-isolated-")
            cwd_created = True
        process: asyncio.subprocess.Process | None = None
        process_group_id: int | None = None
        try:
            self._verify_executable(launch)
            environment = sanitize_environment(
                self._source_environment,
                safe_path=launch.safe_path,
                locale=launch.locale,
                allowlist=launch.environment_allowlist,
            )
            kwargs: dict[str, Any] = {
                "stdin": asyncio.subprocess.PIPE,
                "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.PIPE,
                "cwd": cwd,
                "env": environment,
                "close_fds": True,
                "limit": MAX_PROTOCOL_BUFFER_BYTES,
            }
            if os.name == "posix":
                kwargs["start_new_session"] = True
            else:  # pragma: no cover - exercised only on Windows hosts
                kwargs["creationflags"] = getattr(__import__("subprocess"), "CREATE_NEW_PROCESS_GROUP", 0)
            process = await asyncio.create_subprocess_exec(*launch.command, **kwargs)
            if os.name == "posix":
                try:
                    process_group_id = os.getpgid(process.pid)
                except OSError as exc:
                    await self._terminate_raw(process, None, grace_seconds=0)
                    raise ProcessSupervisorError("process_group_unavailable", "child process group could not be verified") from exc
                if process_group_id != process.pid:
                    await self._terminate_raw(process, process_group_id, grace_seconds=0)
                    raise ProcessSupervisorError("process_group_mismatch", "child was not isolated in its own process group")
            channel = ProcessChannel(
                self,
                spec,
                process,
                process_group_id,
                cwd=cwd,
                cwd_created=cwd_created,
                max_output_bytes=spec.resource_budget.max_output_bytes,
                plan=plan,
            )
            self._active[spec.work_id] = channel
            return channel
        except ProcessSupervisorError:
            if process is not None and process.returncode is None:
                await self._terminate_raw(process, process_group_id, grace_seconds=0)
            if cwd_created:
                shutil.rmtree(cwd, ignore_errors=True)
            raise
        except (OSError, RuntimeError) as exc:
            if process is not None and process.returncode is None:
                await self._terminate_raw(process, process_group_id, grace_seconds=0)
            if cwd_created:
                shutil.rmtree(cwd, ignore_errors=True)
            raise ProcessSupervisorError("process_launch_failed", "isolated process could not be launched") from exc

    async def terminate(
        self,
        channel: "ProcessChannel",
        *,
        reason: str,
        grace_seconds: float | None = None,
    ) -> ProcessTerminationReport:
        """Terminate and reap one supervisor-owned process tree."""

        if not isinstance(channel, ProcessChannel) or channel.supervisor is not self:
            raise ProcessSupervisorError("process_ownership_mismatch", "termination target is not owned by this supervisor")
        report = await self._terminate_channel(channel, reason=reason, grace_seconds=grace_seconds)
        return report

    async def active_observations(self) -> tuple[dict[str, Any], ...]:
        """Return bounded observations suitable for startup reconciliation."""

        return tuple(channel.observation().to_mapping() for channel in self._active.values())

    async def shutdown(self) -> tuple[ProcessTerminationReport, ...]:
        """Terminate only supervisor-owned children and return their evidence."""

        reports: list[ProcessTerminationReport] = []
        for channel in tuple(self._active.values()):
            reports.append(await self._terminate_channel(channel, reason="supervisor_shutdown"))
            await self._finalize(channel)
        return tuple(reports)

    def _verify_executable(self, launch: ProcessLaunchSpec) -> None:
        executable = Path(launch.command[0])
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise ProcessSupervisorError("executable_unavailable", "trusted executable is unavailable")
        if launch.executable_digest is not None:
            try:
                digest = hashlib.sha256(executable.read_bytes()).hexdigest()
            except OSError as exc:
                raise ProcessSupervisorError("executable_unreadable", "trusted executable digest could not be measured") from exc
            if digest != launch.executable_digest:
                raise ProcessSupervisorError("executable_digest_mismatch", "trusted executable digest did not match the launch record")

    async def _terminate_channel(
        self,
        channel: "ProcessChannel",
        *,
        reason: str,
        grace_seconds: float | None = None,
    ) -> ProcessTerminationReport:
        process = channel.process
        grace = self._termination_grace_seconds if grace_seconds is None else max(0.0, min(float(grace_seconds), 30.0))
        signal_sent: str | None = None
        escalated = False
        if process.returncode is None:
            if os.name == "posix" and channel.process_group_id is not None:
                try:
                    os.killpg(channel.process_group_id, signal.SIGTERM)
                    signal_sent = "SIGTERM"
                except ProcessLookupError:
                    pass
            else:  # pragma: no cover - degraded platforms are rejected by default
                process.terminate()
                signal_sent = "terminate"
            try:
                await asyncio.wait_for(asyncio.shield(process.wait()), timeout=grace)
            except asyncio.TimeoutError:
                escalated = True
                if os.name == "posix" and channel.process_group_id is not None:
                    try:
                        os.killpg(channel.process_group_id, signal.SIGKILL)
                        signal_sent = "SIGKILL"
                    except ProcessLookupError:
                        pass
                else:  # pragma: no cover
                    process.kill()
                    signal_sent = "kill"
                await asyncio.shield(process.wait())
        else:
            await asyncio.shield(process.wait())
        return ProcessTerminationReport(
            work_id=channel.spec.work_id,
            attempt_id=channel.spec.attempt_id,
            pid=process.pid,
            process_group_id=channel.process_group_id,
            reason=bounded_text(reason, field_name="termination_reason", maximum=128),
            signal_sent=signal_sent,
            escalated=escalated,
            reaped=process.returncode is not None,
            tree_termination_guaranteed=self.tree_termination_guaranteed,
            controls=channel.control_report(),
        )

    async def _terminate_raw(self, process: asyncio.subprocess.Process, process_group_id: int | None, *, grace_seconds: float) -> None:
        if process.returncode is not None:
            return
        if os.name == "posix" and process_group_id is not None:
            try:
                os.killpg(process_group_id, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:  # pragma: no cover
            process.kill()
        await asyncio.shield(process.wait())

    async def _finalize(self, channel: "ProcessChannel") -> None:
        self._active.pop(channel.spec.work_id, None)
        if channel.stderr_task is not None and channel.stderr_task is not asyncio.current_task():
            channel.stderr_task.cancel()
            try:
                await channel.stderr_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        if channel.cwd_created:
            shutil.rmtree(channel.cwd, ignore_errors=True)


class ProcessChannel:
    """One framed stdin/stdout channel backed by a supervised child."""

    def __init__(
        self,
        supervisor: ProcessSupervisor,
        spec: WorkSpec,
        process: asyncio.subprocess.Process,
        process_group_id: int | None,
        *,
        cwd: str,
        cwd_created: bool,
        max_output_bytes: int,
        plan: ProcessLimitPlan,
    ) -> None:
        if process.stdin is None or process.stdout is None or process.stderr is None:
            raise ProcessSupervisorError("pipe_unavailable", "isolated process pipes were not created")
        self.supervisor = supervisor
        self.spec = spec
        self.process = process
        self.process_group_id = process_group_id
        self.cwd = cwd
        self.cwd_created = cwd_created
        self.max_output_bytes = max_output_bytes
        self.plan = plan
        self._started_monotonic = time.monotonic()
        self.stdin = process.stdin
        self.stdout = process.stdout
        self.stderr = process.stderr
        self.stderr_task: asyncio.Task[None] | None = asyncio.create_task(self._drain_stderr(), name=f"atlas:stderr:{spec.work_id}")
        self._stdout_bytes = 0
        self._stderr_bytes = 0
        self._error: ProcessSupervisorError | None = None
        self._closed = False
        self._last_usage = ResourceUsageSnapshot()

    def observation(self) -> ProcessObservation:
        controls = self.control_report()
        return ProcessObservation(
            work_id=self.spec.work_id,
            attempt_id=self.spec.attempt_id,
            fencing_token=self.spec.fencing_token,
            pid=self.process.pid,
            process_group_id=self.process_group_id,
            state="running" if self.process.returncode is None else "exited",
            ownership_proven=True,
            tree_termination_guaranteed=self.supervisor.tree_termination_guaranteed,
            returncode=self.process.returncode,
            stdout_bytes=self._stdout_bytes,
            stderr_bytes=self._stderr_bytes,
            controls=controls,
        )

    def usage(self) -> ResourceUsageSnapshot:
        observed = _proc_usage(self.process.pid)
        if observed is None:
            cpu_seconds = self._last_usage.cpu_seconds
            memory_bytes = self._last_usage.memory_bytes
            threads = self._last_usage.threads
            file_descriptors = self._last_usage.file_descriptors
        else:
            cpu_seconds, memory_bytes, threads, file_descriptors = observed
        usage = ResourceUsageSnapshot(
            wall_seconds=max(0.0, time.monotonic() - self._started_monotonic),
            cpu_seconds=cpu_seconds,
            memory_bytes=memory_bytes,
            output_bytes=self._stdout_bytes + self._stderr_bytes,
            temp_bytes=_directory_size(
                self.cwd,
                limit=max(
                    _MAX_USAGE_SCAN_BYTES,
                    int(self.plan.control("temp_bytes").limit or 0),
                ),
            ),
            processes=_process_group_count(self.process_group_id),
            threads=threads,
            file_descriptors=file_descriptors,
            opened_files=file_descriptors,
        )
        self._last_usage = usage
        return usage

    def control_report(self) -> dict[str, Any]:
        usage = self.usage()
        measured = usage.to_dict()
        # ``process_tree`` is a containment control, while the usage snapshot
        # reports the observed member count under that control.
        measured["process_tree"] = usage.processes
        controls: list[dict[str, Any]] = []
        for item in self.plan.controls:
            value = measured.get(item.name)
            exceeded = item.limit is not None and value is not None and value > item.limit
            controls.append({
                **item.to_dict(),
                "measured": value,
                "exceeded": bool(exceeded),
            })
        return {
            **self.plan.to_dict(),
            "controls": controls,
            "exceeded_controls": sorted(item["name"] for item in controls if item["exceeded"]),
            "usage": measured,
        }

    async def send(self, frame: bytes) -> None:
        if self._closed:
            raise ProcessSupervisorError("channel_closed", "isolated process channel is closed")
        if self._error is not None:
            raise self._error
        if not isinstance(frame, bytes):
            raise TypeError("frame must be bytes")
        if len(frame) < 4 or len(frame) > MAX_PROTOCOL_BUFFER_BYTES:
            raise ProcessSupervisorError("frame_invalid", "outbound protocol frame is outside its bound", protocol_error=True)
        try:
            decode_frame(frame)
            self.stdin.write(frame)
            await self.stdin.drain()
        except ProtocolError as exc:
            raise ProcessSupervisorError("frame_invalid", "outbound protocol frame failed validation", protocol_error=True) from exc
        except (BrokenPipeError, ConnectionError, OSError) as exc:
            raise ProcessSupervisorError("pipe_write_failed", "isolated process stdin is unavailable") from exc

    async def receive(self) -> bytes | None:
        if self._error is not None:
            raise self._error
        if self._closed:
            return None
        try:
            header = await self.stdout.readexactly(4)
        except asyncio.IncompleteReadError as exc:
            if exc.partial:
                await self._fail("protocol_truncated", "isolated process stdout ended inside a frame", protocol_error=True)
            if self._error is not None:
                raise self._error
            await asyncio.shield(self.process.wait())
            if self.process.returncode not in (None, 0):
                raise ProcessSupervisorError("process_exited", "isolated process exited before a terminal result")
            return None
        await self._reserve_output(len(header), stream="stdout")
        declared = int.from_bytes(header, "big")
        if declared > MAX_PROTOCOL_FRAME_BYTES:
            await self._fail("frame_too_large", "isolated process stdout declared an oversized frame", protocol_error=True)
        try:
            payload = await self.stdout.readexactly(declared)
        except asyncio.IncompleteReadError as exc:
            if exc.partial:
                await self._fail("protocol_truncated", "isolated process stdout ended inside a frame", protocol_error=True)
            await self._fail("stream_closed", "isolated process closed stdout before a complete frame", protocol_error=True)
        await self._reserve_output(len(payload), stream="stdout")
        frame = header + payload
        try:
            decode_frame(frame)
        except ProtocolError as exc:
            await self._fail("protocol_invalid", "isolated process stdout was not a valid framed message", protocol_error=True)
            raise AssertionError("_fail always raises") from exc
        return frame

    async def terminate(self, *, reason: str, grace_seconds: float | None = None) -> ProcessTerminationReport:
        return await self.supervisor.terminate(self, reason=reason, grace_seconds=grace_seconds)

    async def close(self) -> None:
        if self._closed:
            return
        try:
            if self.process.returncode is None:
                await self.supervisor._terminate_channel(self, reason="channel_close")
        finally:
            self._closed = True
            for stream in (self.stdin, self.stdout, self.stderr):
                try:
                    stream.close()
                except Exception:
                    pass
            await self.supervisor._finalize(self)

    async def _drain_stderr(self) -> None:
        try:
            while True:
                chunk = await self.stderr.read(8192)
                if not chunk:
                    return
                try:
                    await self._reserve_output(len(chunk), stream="stderr")
                except ProcessSupervisorError:
                    return
        except asyncio.CancelledError:
            raise
        except (OSError, RuntimeError):
            if self._error is None:
                self._error = ProcessSupervisorError("pipe_read_failed", "isolated process stderr is unavailable")
                await self.supervisor._terminate_channel(self, reason="stderr_read_failed", grace_seconds=0)

    async def _reserve_output(self, amount: int, *, stream: str) -> None:
        if amount < 0:
            raise ValueError("output amount must be non-negative")
        total = self._stdout_bytes + self._stderr_bytes + amount
        if total > self.max_output_bytes:
            await self._fail("output_limit_exceeded", "isolated process output exceeded the WorkSpec budget")
        if stream == "stdout":
            self._stdout_bytes += amount
        else:
            self._stderr_bytes += amount

    async def _fail(self, code: str, reason: str, *, protocol_error: bool = False) -> NoReturn:
        if self._error is None:
            self._error = ProcessSupervisorError(code, reason, protocol_error=protocol_error)
            await self.supervisor._terminate_channel(self, reason=code, grace_seconds=0)
        raise self._error


__all__ = [
    "ProcessChannel",
    "ProcessLaunchSpec",
    "ProcessObservation",
    "ProcessSupervisor",
    "ProcessSupervisorError",
    "ProcessTerminationReport",
    "sanitize_environment",
    "tree_termination_capability",
]
