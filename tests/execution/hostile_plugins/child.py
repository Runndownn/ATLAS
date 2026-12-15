"""Small dependency-free child behaviors for supervisor negative tests."""

from __future__ import annotations

import json
import os
import signal
import socket
import struct
import sys
import time


SUPPORTED_BEHAVIORS = (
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


def _read_frame() -> bytes:
    header = sys.stdin.buffer.read(4)
    if len(header) != 4:
        return b""
    length = struct.unpack("!I", header)[0]
    return header + sys.stdin.buffer.read(length)


def _read_document() -> dict[str, object] | None:
    frame = _read_frame()
    if len(frame) < 4:
        return None
    return json.loads(frame[4:].decode("utf-8"))


def _write_document(document: dict[str, object]) -> None:
    payload = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    os.write(1, struct.pack("!I", len(payload)) + payload)


def _sleep_forever() -> None:
    while True:
        time.sleep(60)


def main() -> int:
    behavior = sys.argv[1]
    if behavior == "crash":
        return 17
    if behavior == "noise":
        os.write(1, b"stdout-noise")
        return 0
    if behavior == "echo":
        frame = _read_frame()
        if frame:
            os.write(1, frame)
        return 0
    if behavior == "forged_hello":
        _read_document()
        _write_document({
            "protocol": {"major": 1, "minor": 0},
            "type": "plugin_hello",
            "sequence": 0,
            "payload": {
                "plugin_id": "forged.plugin",
                "plugin_version": "9.9.9",
                "descriptor_digest": "b" * 64,
                "supported_protocols": [{"major": 1, "minor": 0}],
                "supported_operations": ["analyze"],
                "declared_capabilities": ["filesystem_read"],
            },
        })
        _sleep_forever()
    if behavior == "valid_hang":
        plugin_id, plugin_version, descriptor_digest = sys.argv[2:5]
        _read_document()
        _write_document({
            "protocol": {"major": 1, "minor": 0},
            "type": "plugin_hello",
            "sequence": 0,
            "payload": {
                "plugin_id": plugin_id,
                "plugin_version": plugin_version,
                "descriptor_digest": descriptor_digest,
                "supported_protocols": [{"major": 1, "minor": 0}],
                "supported_operations": ["analyze"],
                "declared_capabilities": ["filesystem_read"],
            },
        })
        _read_document()
        _read_document()
        _sleep_forever()
    if behavior == "stderr_flood":
        while True:
            os.write(2, b"x" * 8192)
    if behavior == "stdout_flood":
        while True:
            os.write(1, b"x" * 8192)
    if behavior == "fork":
        pid_path = sys.argv[2]
        child_pid = os.fork()
        if child_pid == 0:
            with open(pid_path, "w", encoding="ascii") as handle:
                handle.write(str(os.getpid()))
                handle.flush()
            _sleep_forever()
        _sleep_forever()
    if behavior == "ignore_term":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        _sleep_forever()
    if behavior == "hang":
        _sleep_forever()
    if behavior == "memory_flood":
        size = min(max(int(sys.argv[2]) if len(sys.argv) > 2 else 8 * 1024 * 1024, 1), 16 * 1024 * 1024)
        payload = bytearray(size)
        for index in range(0, len(payload), 4096):
            payload[index] = 1
        _sleep_forever()
    if behavior == "temp_flood":
        with open(os.path.join(os.getcwd(), "bounded-temp.bin"), "wb") as handle:
            handle.write(b"T" * 4096)
            handle.flush()
        _sleep_forever()
    if behavior == "network_probe":
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.settimeout(0.05)
        try:
            probe.connect_ex(("127.0.0.1", 9))
        finally:
            probe.close()
        _sleep_forever()
    if behavior == "secret_probe":
        # The parent must remove this synthetic secret before launch. The
        # fixture returns success only when the secret was not inherited.
        return 0 if "ATLAS_TEST_SECRET" not in os.environ else 41
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
