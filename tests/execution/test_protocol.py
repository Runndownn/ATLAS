"""T22.1.1 strict framing, schema, and handshake tests."""

from __future__ import annotations

import struct

import pytest
from hypothesis import given, strategies as st

from atlas.execution.protocol import (
    FrameDecoder,
    HostHello,
    ProtocolError,
    ProtocolMessage,
    ProtocolRole,
    ProtocolSession,
    ProtocolVersion,
    SUPPORTED_PROTOCOL_VERSION,
    decode_frame,
    encode_frame,
    negotiate_protocol_version,
)


def test_host_hello_has_stable_canonical_golden_bytes() -> None:
    message = ProtocolMessage("host_hello", 0, HostHello("isolated_process", "1.0").to_payload())
    frame = encode_frame(message)
    expected_body = (
        b'{"payload":{"backend_id":"isolated_process","backend_version":"1.0",'
        b'"supported_operation_versions":["1.0"],"supported_protocols":[{"major":1,"minor":0}],'
        b'"supported_result_versions":["1.0"],"supported_spec_versions":["1.0"]},'
        b'"protocol":{"major":1,"minor":0},"sequence":0,"type":"host_hello"}'
    )
    assert frame == struct.pack("!I", len(expected_body)) + expected_body
    assert decode_frame(frame) == message


def test_incremental_decoder_accepts_split_frames_and_rejects_truncation() -> None:
    frame = encode_frame(ProtocolMessage("host_hello", 0, HostHello("isolated_process", "1.0").to_payload()))
    decoder = FrameDecoder()
    assert decoder.feed(frame[:2]) == ()
    assert decoder.feed(frame[2:7]) == ()
    assert decoder.feed(frame[7:]) == (decode_frame(frame),)
    decoder.finish()

    truncated = FrameDecoder()
    truncated.feed(frame[:-1])
    with pytest.raises(ProtocolError, match="truncated_frame"):
        truncated.finish()


def test_duplicate_unknown_and_oversized_fields_fail_closed() -> None:
    hello = HostHello("isolated_process", "1.0").to_payload()
    valid = ProtocolMessage("host_hello", 0, hello)
    raw = encode_frame(valid)
    body = raw[4:].replace(b'"sequence":0', b'"sequence":0,"sequence":0', 1)
    with pytest.raises(ProtocolError, match="duplicate_field"):
        decode_frame(struct.pack("!I", len(body)) + body)

    with pytest.raises(ProtocolError, match="unknown_fields"):
        ProtocolMessage("host_hello", 0, {**hello, "undeclared_path": "/etc/shadow"})

    with pytest.raises(ProtocolError, match="frame_too_large"):
        decode_frame(struct.pack("!I", 4 * 1024 * 1024 + 1) + b"x")


def test_protocol_session_rejects_noise_wrong_order_and_sequence_reuse() -> None:
    session = ProtocolSession(role=ProtocolRole.HOST)
    with pytest.raises(ProtocolError):
        session.incoming(b"stdout noise")

    with pytest.raises(ProtocolError, match="unexpected_message_order"):
        session.outgoing("request", {})

    session.outgoing("host_hello", HostHello("isolated_process", "1.0").to_payload())
    plugin_hello = ProtocolMessage(
        "plugin_hello",
        0,
        {
            "plugin_id": "external.analyzer",
            "plugin_version": "1.0.0",
            "descriptor_digest": "a" * 64,
            "supported_protocols": [SUPPORTED_PROTOCOL_VERSION.to_dict()],
            "supported_operations": ["analyze"],
            "declared_capabilities": [],
        },
    )
    session.incoming(plugin_hello)
    session.outgoing(
        "accept",
        {
            "selected_protocol": SUPPORTED_PROTOCOL_VERSION.to_dict(),
            "plugin_id": "external.analyzer",
            "plugin_version": "1.0.0",
            "descriptor_digest": "a" * 64,
            "work_id": "work-1",
            "spec_digest": "b" * 64,
            "operation_id": "analyze",
            "operation_version": "1.0",
            "accepted_capabilities": [],
        },
    )
    with pytest.raises(ProtocolError, match="sequence_mismatch"):
        session.incoming(ProtocolMessage("progress", 2, {
            "work_id": "work-1",
            "spec_digest": "b" * 64,
            "attempt_id": "attempt-1",
            "fencing_token": "fence-1",
            "processed": 0,
            "total": 1,
        }))


def test_protocol_negotiation_requires_an_explicit_common_version() -> None:
    assert negotiate_protocol_version((ProtocolVersion(1, 0),)).text == "1.0"
    with pytest.raises(ProtocolError, match="protocol_version_mismatch"):
        negotiate_protocol_version((ProtocolVersion(2, 0),))


@given(st.binary(max_size=256))
def test_bounded_arbitrary_bytes_only_produce_bounded_protocol_rejections(data: bytes) -> None:
    decoder = FrameDecoder()
    try:
        decoder.feed(data)
    except ProtocolError:
        return
    try:
        decoder.finish()
    except ProtocolError:
        return
