"""T22.1.2 process lifecycle, framing, and hostile-child tests."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

from atlas.execution import (
    ArtifactAccessBroker,
    CancelRequest,
    ProcessLaunchSpec,
    ProcessSupervisor,
    ProcessSupervisorError,
    ProtocolMessage,
    SubprocessBackend,
    WorkResultStatus,
    WorkSpec,
    encode_frame,
)

from .hostile_plugins.child import SUPPORTED_BEHAVIORS
from .test_subprocess import _descriptor, _registry, _spec


CHILD = Path(__file__).with_name("hostile_plugins") / "child.py"


def _supervisor(behavior: str, *, source_environment: dict[str, str] | None = None) -> tuple[ProcessSupervisor, WorkSpec, object]:
    registry, descriptor = _registry()
    spec = _spec(registry)
    launch = ProcessLaunchSpec(
        plugin_id=descriptor.plugin_id,
        plugin_version=descriptor.plugin_version,
        command=(sys.executable, str(CHILD), behavior),
        descriptor_digest=descriptor.descriptor_digest,
        build_digest=descriptor.provenance.build_digest,
        environment_allowlist=("ATLAS_TEST_FLAG", "ATLAS_TEST_SECRET"),
    )
    supervisor = ProcessSupervisor(
        {descriptor.plugin_id: launch},
        source_environment=source_environment or {},
        termination_grace_seconds=0.05,
    )
    supervisor.prepare(spec, descriptor)
    return supervisor, spec, descriptor


async def _wait_for_file(path: Path) -> None:
    for _ in range(100):
        if path.exists():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"child did not create {path}")


def _pid_is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.exists():
        try:
            return proc_stat.read_text(encoding="ascii").split()[2] != "Z"
        except (OSError, IndexError):
            return True
    return True


@pytest.mark.asyncio
async def test_echo_channel_is_strictly_framed_and_reaped() -> None:
    supervisor, spec, _ = _supervisor("echo")
    channel = await supervisor.open(spec)
    frame = encode_frame(ProtocolMessage("host_hello", 0, {
        "backend_id": "isolated_process",
        "backend_version": "1.0",
        "supported_protocols": [{"major": 1, "minor": 0}],
        "supported_spec_versions": ["1.0"],
        "supported_result_versions": ["1.0"],
        "supported_operation_versions": ["1.0"],
    }))
    await channel.send(frame)
    assert await channel.receive() == frame
    await channel.close()
    assert channel.process.returncode is not None
    assert await supervisor.active_observations() == ()


@pytest.mark.asyncio
async def test_process_receipt_contains_control_matrix_and_measured_usage() -> None:
    supervisor, spec, _ = _supervisor("hang")
    channel = await supervisor.open(spec)
    try:
        await asyncio.sleep(0.03)
        observation = channel.observation()
        controls = observation.controls
        assert controls["schema_version"] == "1.0"
        assert {item["name"] for item in controls["controls"]} == {
            "wall_seconds",
            "cpu_seconds",
            "memory_bytes",
            "processes",
            "threads",
            "file_descriptors",
            "opened_files",
            "output_bytes",
            "temp_bytes",
            "process_tree",
            "network_isolation",
            "tool_isolation",
            "secret_channel",
        }
        assert controls["usage"]["wall_seconds"] > 0
        assert controls["usage"]["processes"] >= 1
        assert controls["usage"]["file_descriptors"] >= 3
        assert controls["usage"]["opened_files"] >= 3
        report = await channel.terminate(reason="receipt_test", grace_seconds=0.05)
        assert report.controls["usage"]["output_bytes"] == 0
    finally:
        await channel.close()


def test_hostile_fixture_catalog_is_explicit_and_bounded() -> None:
    assert SUPPORTED_BEHAVIORS == (
        "crash",
        "noise",
        "echo",
        "forged_hello",
        "valid_hang",
        "stderr_flood",
        "stdout_flood",
        "fork",
        "ignore_term",
        "hang",
        "memory_flood",
        "temp_flood",
        "network_probe",
        "secret_probe",
    )


@pytest.mark.asyncio
async def test_memory_and_temp_probes_report_exhaustion_without_unbounded_runner_use() -> None:
    memory_supervisor, memory_spec, _ = _supervisor("memory_flood")
    memory_channel = await memory_supervisor.open(memory_spec)
    try:
        await asyncio.sleep(0.1)
        memory_receipt = memory_channel.control_report()
        assert memory_receipt["usage"]["memory_bytes"] > memory_spec.resource_budget.max_memory_bytes
        assert any(item["name"] == "memory_bytes" and item["exceeded"] for item in memory_receipt["controls"])
    finally:
        await memory_channel.close()

    temp_supervisor, temp_spec, _ = _supervisor("temp_flood")
    temp_channel = await temp_supervisor.open(temp_spec)
    try:
        await _wait_for_file(Path(temp_channel.cwd) / "bounded-temp.bin")
        temp_receipt = temp_channel.control_report()
        assert temp_receipt["usage"]["temp_bytes"] >= 4096
        assert any(item["name"] == "temp_bytes" and item["exceeded"] for item in temp_receipt["controls"])
    finally:
        await temp_channel.close()


@pytest.mark.asyncio
async def test_secret_probe_does_not_receive_a_synthetic_secret_from_environment() -> None:
    supervisor, spec, _ = _supervisor("secret_probe", source_environment={"ATLAS_TEST_SECRET": "synthetic-only"})
    channel = await supervisor.open(spec)
    try:
        assert await channel.receive() is None
        assert channel.process.returncode == 0
    finally:
        await channel.close()


@pytest.mark.asyncio
async def test_stdout_noise_is_rejected_without_raw_output_leakage() -> None:
    supervisor, spec, _ = _supervisor("noise")
    channel = await supervisor.open(spec)
    try:
        with pytest.raises(ProcessSupervisorError) as raised:
            await channel.receive()
        assert raised.value.code in {"frame_too_large", "protocol_invalid"}
        assert raised.value.protocol_error is True
        assert "stdout-noise" not in str(raised.value)
    finally:
        await channel.close()


@pytest.mark.asyncio
async def test_crash_is_observed_as_a_reaped_process_failure() -> None:
    supervisor, spec, _ = _supervisor("crash")
    channel = await supervisor.open(spec)
    try:
        with pytest.raises(ProcessSupervisorError) as raised:
            await channel.receive()
        assert raised.value.code == "process_exited"
        assert channel.process.returncode == 17
    finally:
        await channel.close()


@pytest.mark.asyncio
async def test_timeout_terminates_and_reaps_the_entire_process_group(tmp_path: Path) -> None:
    supervisor, spec, _ = _supervisor("fork")
    # The child writes its PID into the supervisor-owned temporary test path;
    # the path is a trusted launch argument, not a WorkSpec input.
    launch = supervisor._launch_specs[spec.handler_id]  # noqa: SLF001 - test binds a synthetic launch
    supervisor._launch_specs[spec.handler_id] = ProcessLaunchSpec(  # noqa: SLF001
        plugin_id=launch.plugin_id,
        plugin_version=launch.plugin_version,
        command=(*launch.command, str(tmp_path / "child.pid")),
        descriptor_digest=launch.descriptor_digest,
        build_digest=launch.build_digest,
        environment_allowlist=launch.environment_allowlist,
    )
    supervisor.prepare(spec, _descriptor())
    channel = await supervisor.open(spec)
    await _wait_for_file(tmp_path / "child.pid")
    child_pid = int((tmp_path / "child.pid").read_text(encoding="ascii"))
    report = await channel.terminate(reason="deadline_exceeded", grace_seconds=0.05)
    assert report.reaped is True
    assert report.tree_termination_guaranteed is True
    for _ in range(100):
        if not _pid_is_running(child_pid):
            break
        await asyncio.sleep(0.01)
    assert not _pid_is_running(child_pid)
    await channel.close()


@pytest.mark.asyncio
async def test_termination_escalates_for_a_child_ignoring_sigterm() -> None:
    supervisor, spec, _ = _supervisor("ignore_term")
    channel = await supervisor.open(spec)
    # Give the synthetic child time to install its SIGTERM handler before the
    # deliberately short escalation window begins.
    await asyncio.sleep(0.1)
    report = await channel.terminate(reason="cancel_requested", grace_seconds=0.01)
    assert report.reaped is True
    assert report.escalated is True
    assert report.signal_sent == "SIGKILL"
    await channel.close()


@pytest.mark.asyncio
async def test_stderr_flood_is_bounded_and_terminates_the_child() -> None:
    supervisor, spec, _ = _supervisor("stderr_flood")
    channel = await supervisor.open(spec)
    try:
        with pytest.raises(ProcessSupervisorError) as raised:
            await channel.receive()
        assert raised.value.code == "output_limit_exceeded"
        assert "xxxx" not in str(raised.value)
    finally:
        await channel.close()


def test_preparation_rejects_a_forged_descriptor_or_build_identity() -> None:
    supervisor, spec, descriptor = _supervisor("hang")
    forged = _descriptor()
    assert forged == descriptor
    launch = supervisor._launch_specs[spec.handler_id]  # noqa: SLF001
    supervisor._launch_specs[spec.handler_id] = ProcessLaunchSpec(  # noqa: SLF001
        plugin_id=launch.plugin_id,
        plugin_version=launch.plugin_version,
        command=launch.command,
        descriptor_digest=launch.descriptor_digest,
        build_digest="b" * 64,
    )
    with pytest.raises(ProcessSupervisorError) as raised:
        supervisor.prepare(spec, descriptor)
    assert raised.value.code == "launch_digest_mismatch"


@pytest.mark.asyncio
async def test_backend_uses_the_supervisor_and_rejects_forged_plugin_identity() -> None:
    registry, descriptor = _registry()
    spec = _spec(registry)
    launch = ProcessLaunchSpec(
        plugin_id=descriptor.plugin_id,
        plugin_version=descriptor.plugin_version,
        command=(sys.executable, str(CHILD), "forged_hello"),
        descriptor_digest=descriptor.descriptor_digest,
        build_digest=descriptor.provenance.build_digest,
    )
    supervisor = ProcessSupervisor({descriptor.plugin_id: launch}, source_environment={})

    async def reader(reference_id: str, limit: int) -> bytes:
        del reference_id
        return b"input"[:limit]

    backend = SubprocessBackend(
        registry,
        transport=supervisor,
        artifact_broker=ArtifactAccessBroker(reader=reader),
    )
    result = await backend.submit(spec)
    assert result.status == WorkResultStatus.REJECTED.value
    assert result.error_code == "protocol_plugin_identity_mismatch"
    assert await supervisor.active_observations() == ()
    health = await backend.health()
    assert health.details["os_process_supervisor"]["tree_termination_guaranteed"] is True


@pytest.mark.asyncio
async def test_backend_cancel_maps_supervisor_tree_termination_to_one_fenced_outcome() -> None:
    registry, descriptor = _registry()
    spec = _spec(registry)
    launch = ProcessLaunchSpec(
        plugin_id=descriptor.plugin_id,
        plugin_version=descriptor.plugin_version,
        command=(
            sys.executable,
            str(CHILD),
            "valid_hang",
            descriptor.plugin_id,
            descriptor.plugin_version,
            descriptor.descriptor_digest,
        ),
        descriptor_digest=descriptor.descriptor_digest,
        build_digest=descriptor.provenance.build_digest,
    )
    supervisor = ProcessSupervisor({descriptor.plugin_id: launch}, source_environment={})

    async def reader(reference_id: str, limit: int) -> bytes:
        del reference_id
        return b"input"[:limit]

    backend = SubprocessBackend(
        registry,
        transport=supervisor,
        artifact_broker=ArtifactAccessBroker(reader=reader),
    )
    submission = asyncio.create_task(backend.submit(spec))
    for _ in range(100):
        if await supervisor.active_observations():
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)
    cancellation = await backend.cancel(CancelRequest(
        work_id=spec.work_id,
        spec_digest=spec.spec_digest,
        fencing_token=spec.fencing_token,
        reason="operator_cancel",
        idempotency_key="cancel:one",
    ))
    assert cancellation.status == "accepted"
    result = await asyncio.wait_for(submission, timeout=2)
    assert result.status == WorkResultStatus.CANCELLED.value
    assert await supervisor.active_observations() == ()
