"""Local daemon lifecycle, ownership, and fail-closed path tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from atlas.core.runtime import AtlasRuntime
from atlas.service.config import DaemonConfig, DaemonConfigError
from atlas.service.daemon import (
    AtlasDaemon,
    DaemonStartupError,
    DaemonState,
)
from atlas.service.ownership import OwnershipError


def _config(tmp_path: Path, *, state_dir: Path | None = None) -> DaemonConfig:
    return DaemonConfig(
        db_path=tmp_path / "state.sqlite3",
        state_dir=state_dir or (tmp_path / "service-state"),
        poll_interval_seconds=0.01,
        shutdown_timeout_seconds=0.2,
        drain_poll_interval_seconds=0.01,
    )


@pytest.mark.asyncio
async def test_daemon_readiness_requires_runtime_recovery_and_has_explicit_states(tmp_path: Path) -> None:
    daemon = AtlasDaemon(_config(tmp_path))
    assert daemon.state is DaemonState.STOPPED
    assert daemon.ready is False
    assert daemon.status().to_dict()["readiness"] is False

    started = await daemon.start()
    assert started.state is DaemonState.READY
    assert started.ready is True
    assert started.accepting_work is True
    assert started.transition_history[:4] == (
        "stopped",
        "starting",
        "recovering",
        "ready",
    )
    assert started.recovery_digest
    assert json.loads(json.dumps(started.to_dict()))["state"] == "ready"

    assert await daemon.shutdown(actor="test", reason="complete") is True
    assert daemon.state is DaemonState.STOPPED
    assert daemon.ready is False
    assert daemon.owner_id is None


@pytest.mark.asyncio
async def test_drain_stops_new_admission_and_allows_safe_completion(tmp_path: Path) -> None:
    daemon = AtlasDaemon(_config(tmp_path))
    await daemon.start()
    assert await daemon.acquire_work() is True

    drained = daemon.request_drain(actor="operator", reason="maintenance")
    assert drained.state is DaemonState.DRAINING
    assert drained.accepting_work is False
    assert await daemon.acquire_work() is False
    assert await daemon.drain(timeout=0.01) is False

    await daemon.release_work()
    assert await daemon.drain(timeout=0.2) is True
    assert await daemon.shutdown(actor="operator", reason="maintenance complete") is True


@pytest.mark.asyncio
async def test_competing_daemon_start_fails_closed_and_does_not_disturb_owner(tmp_path: Path) -> None:
    config = _config(tmp_path)
    owner = AtlasDaemon(config)
    contender = AtlasDaemon(config)
    await owner.start()

    with pytest.raises(DaemonStartupError, match="did not reach readiness"):
        await contender.start()
    assert contender.state is DaemonState.FAILED
    assert contender.ready is False
    assert contender.status().failure_code == "ownership.already_owned"
    assert owner.ready is True

    await owner.shutdown(actor="test", reason="release owner")
    assert await contender.shutdown(actor="test", reason="clean failed instance") is True
    assert contender.state is DaemonState.STOPPED


@pytest.mark.asyncio
async def test_competing_daemon_process_cannot_reach_ready(tmp_path: Path) -> None:
    config = _config(tmp_path)
    owner = AtlasDaemon(config)
    await owner.start()
    child_source = r'''
import asyncio
import json
import sys

from atlas.service.config import DaemonConfig
from atlas.service.daemon import AtlasDaemon, DaemonStartupError

async def main():
    database, state_dir = sys.argv[1:3]
    daemon = AtlasDaemon(DaemonConfig(db_path=database, state_dir=state_dir))
    try:
        await daemon.start()
    except DaemonStartupError:
        print(json.dumps(daemon.status().to_dict(), sort_keys=True), flush=True)
        return
    raise SystemExit("competing process unexpectedly became ready")

asyncio.run(main())
'''
    environment = os.environ.copy()
    repository_root = Path(__file__).resolve().parents[1]
    environment["PYTHONPATH"] = str(repository_root) + os.pathsep + environment.get("PYTHONPATH", "")
    result = subprocess.run(
        [sys.executable, "-c", child_source, str(config.db_path), str(config.state_dir)],
        cwd=repository_root,
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    child_status = json.loads(result.stdout)
    assert child_status["state"] == "failed"
    assert child_status["ready"] is False
    assert child_status["failure_code"] == "ownership.already_owned"
    await owner.shutdown(actor="test", reason="release owner")


@pytest.mark.asyncio
async def test_embedded_runtime_cannot_connect_while_daemon_holds_same_owner(tmp_path: Path) -> None:
    config = _config(tmp_path)
    daemon = AtlasDaemon(config)
    await daemon.start()

    embedded = AtlasRuntime(
        db_path=config.db_path,
        service_state_dir=config.state_dir,
        ownership_lock_path=config.lock_path,
    )
    with pytest.raises(OwnershipError, match="another local ATLAS owner"):
        await embedded.connect()
    await embedded.close()
    await daemon.shutdown(actor="test", reason="release owner")


class _FailingRuntime:
    def __init__(self) -> None:
        self.connected = False
        self.closed = False

    async def connect(self) -> None:
        raise RuntimeError("migration failed in fixture")

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_startup_failure_never_reports_ready_and_releases_owner(tmp_path: Path) -> None:
    runtime = _FailingRuntime()
    daemon = AtlasDaemon(_config(tmp_path), runtime=runtime)
    with pytest.raises(DaemonStartupError):
        await daemon.start()
    assert daemon.state is DaemonState.FAILED
    assert daemon.ready is False
    assert daemon.status().failure_code == "startup.runtimeerror"
    assert runtime.closed is True

    # The failed startup released the kernel lock; a fresh daemon can own the
    # service state after the operator has dealt with the failed runtime.
    recovered = AtlasDaemon(_config(tmp_path))
    await recovered.start()
    await recovered.shutdown(actor="test", reason="verified recovery")
    assert await daemon.shutdown(actor="test", reason="acknowledge failure") is True


def test_daemon_config_rejects_symlinked_and_world_writable_service_state(tmp_path: Path) -> None:
    target = tmp_path / "real-state"
    target.mkdir()
    symlink = tmp_path / "linked-state"
    symlink.symlink_to(target, target_is_directory=True)
    with pytest.raises(DaemonConfigError, match="symlink"):
        DaemonConfig(db_path=tmp_path / "state.sqlite3", state_dir=symlink).validate_paths()

    insecure = tmp_path / "world-state"
    insecure.mkdir()
    insecure.chmod(0o777)
    try:
        with pytest.raises(DaemonConfigError, match="writable"):
            DaemonConfig(db_path=tmp_path / "other.sqlite3", state_dir=insecure).validate_paths()
    finally:
        insecure.chmod(0o700)


def test_daemon_config_has_no_network_listener_by_default(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.validate_paths()
    document = config.to_dict()
    assert document["ipc_path"] is None
    assert document["network_listener"] is False
    assert document["db_path"] == str(tmp_path / "state.sqlite3")
