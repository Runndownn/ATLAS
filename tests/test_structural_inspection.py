"""Adversarial and contract tests for cumulative structural inspection."""

from __future__ import annotations

from io import BytesIO
import struct
import tarfile
import zipfile

from hypothesis import given, settings, strategies as st

from atlas.artifacts.structural_inspection import canonical_member_path
from atlas.safety.archive_safety import ArchiveBudgetController, ArchiveBudgetLimits, ArchiveSafetyService


def _zip_bytes(*members: tuple[str, bytes]) -> bytes:
    output = BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, payload in members:
            archive.writestr(name, payload)
    return output.getvalue()


def _write_zip(path, *members: tuple[str, bytes]) -> None:
    path.write_bytes(_zip_bytes(*members))


def _nested_chain(depth: int) -> bytes:
    payload = _zip_bytes(("leaf.txt", b"leaf"))
    for index in range(depth):
        payload = _zip_bytes((f"nested-{index}.zip", payload))
    return payload


def test_nested_zip_report_is_complete_and_lineage_bound(tmp_path):
    inner = _zip_bytes(("inside.txt", b"inside"))
    archive_path = tmp_path / "outer.zip"
    _write_zip(archive_path, ("inner.zip", inner), ("root.txt", b"root"))

    report = ArchiveSafetyService().inspect_archive(archive_path)

    assert report.safe is True
    assert report.complete is True
    assert report.unknown is False
    assert report.partial is False
    assert report.nested_archive_count == 1
    assert report.budget.max_observed_depth == 1
    assert {item.reason for item in report.decisions} == {"nested_container", "regular_member"}
    nested = next(item for item in report.decisions if item.is_container)
    child = next(item for item in report.decisions if item.parent_decision_id == nested.decision_id)
    assert child.depth == nested.depth + 1
    assert child.parent_decision_id == nested.decision_id


def test_nested_inspection_disabled_is_unknown_and_cannot_authorize(tmp_path):
    archive_path = tmp_path / "outer.zip"
    _write_zip(archive_path, ("inner.zip", _zip_bytes(("inside.txt", b"inside"))))

    report = ArchiveSafetyService().inspect_archive(archive_path, inspect_nested=False)

    assert report.safe is False
    assert report.complete is False
    assert report.unknown is True
    assert report.partial is True
    assert report.nested_archive_count == 1
    assert "depth_limit" in report.warnings
    assert any(item.reason == "depth_limit" and item.decision == "unknown" for item in report.decisions)


def test_cumulative_member_budget_stops_at_first_overflow(tmp_path):
    archive_path = tmp_path / "many.zip"
    _write_zip(archive_path, ("one.txt", b"1"), ("two.txt", b"2"), ("three.txt", b"3"))

    report = ArchiveSafetyService(max_members=2).inspect_archive(archive_path)

    assert report.safe is False
    assert report.unknown is True
    assert report.partial is True
    assert report.budget.members == 3
    assert report.decisions[-1].reason == "member_limit"
    assert report.decisions[-1].decision == "unknown"


def test_cumulative_declared_byte_budget_stops_before_more_members(tmp_path):
    archive_path = tmp_path / "declared-limit.zip"
    _write_zip(archive_path, ("file.txt", b"payload"))

    report = ArchiveSafetyService(max_uncompressed_bytes=4).inspect_archive(archive_path)

    assert report.safe is False
    assert report.error == "declared_bytes_limit"
    assert report.decisions[-1].reason == "declared_bytes_limit"


def test_nested_queue_budget_is_cumulative_and_fail_closed(tmp_path):
    archive_path = tmp_path / "queue-limit.zip"
    inner = _zip_bytes(("inside.txt", b"inside"))
    _write_zip(archive_path, ("first.zip", inner), ("second.zip", inner))

    report = ArchiveSafetyService(max_inspection_queue=1).inspect_archive(archive_path)

    assert report.safe is False
    assert report.error == "queue_limit"
    assert report.unknown is True
    assert report.budget.queue_peak == 1


def test_declared_ratio_budget_is_recorded_as_a_stable_rejection(tmp_path):
    archive_path = tmp_path / "ratio.zip"
    output = BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("repetitive.txt", b"A" * 4096)
    archive_path.write_bytes(output.getvalue())

    report = ArchiveSafetyService(max_compression_ratio=1.0).inspect_archive(archive_path)

    assert report.safe is False
    assert report.complete is True
    assert report.unknown is False
    assert any(item.reason == "ratio_limit" and item.decision == "rejected" for item in report.decisions)


def test_nested_payload_temp_budget_is_enforced_before_unbounded_read(tmp_path):
    archive_path = tmp_path / "nested.zip"
    _write_zip(archive_path, ("inner.zip", _zip_bytes(("inside.txt", b"payload" * 100))))

    report = ArchiveSafetyService(max_temp_bytes=8, max_actual_bytes=8).inspect_archive(archive_path)

    assert report.safe is False
    assert report.unknown is True
    assert report.error == "temp_bytes_limit"
    assert report.budget.temp_bytes_peak == 0


def test_actual_byte_budget_does_not_read_past_the_cumulative_ceiling(tmp_path):
    archive_path = tmp_path / "actual-limit.zip"
    _write_zip(archive_path, ("inner.zip", _zip_bytes(("inside.txt", b"payload" * 100))))

    report = ArchiveSafetyService(max_actual_bytes=8, max_temp_bytes=1 << 20).inspect_archive(archive_path)

    assert report.safe is False
    assert report.error == "actual_bytes_limit"
    assert report.budget.actual_bytes == 8


def test_cpu_budget_is_separate_from_wall_clock_budget(tmp_path):
    archive_path = tmp_path / "cpu-limit.zip"
    _write_zip(archive_path, ("file.txt", b"payload"))

    report = ArchiveSafetyService(max_inspection_seconds=10, max_cpu_seconds=0).inspect_archive(archive_path)

    assert report.safe is False
    assert report.error == "cpu_limit"
    assert report.budget.max_cpu_seconds == 0


def test_path_devices_and_duplicate_members_are_rejected(tmp_path):
    archive_path = tmp_path / "unsafe.zip"
    output = BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("../escape.txt", b"bad")
        archive.writestr("CON.txt", b"device")
        archive.writestr("same.txt", b"first")
        archive.writestr("same.txt", b"second")
    archive_path.write_bytes(output.getvalue())

    report = ArchiveSafetyService().inspect_archive(archive_path)
    reasons = {item.reason for item in report.decisions}

    assert report.safe is False
    assert "parent_traversal" in reasons
    assert "reserved_member_component" in reasons
    assert "duplicate_member" in reasons
    assert report.complete is True
    assert report.unknown is False


def test_malformed_nested_content_is_unknown(tmp_path):
    archive_path = tmp_path / "malformed.zip"
    _write_zip(archive_path, ("claimed.zip", b"not a zip or tar"))

    report = ArchiveSafetyService().inspect_archive(archive_path)

    assert report.safe is False
    assert report.unknown is True
    assert report.partial is True
    assert report.error == "content_type_unknown"


def test_encrypted_member_is_unknown_without_attempting_decryption(tmp_path):
    output = bytearray(_zip_bytes(("secret.txt", b"secret")))
    cursor = 0
    while True:
        cursor = output.find(b"PK\x03\x04", cursor)
        if cursor < 0:
            break
        struct.pack_into("<H", output, cursor + 6, 1)
        cursor += 4
    cursor = 0
    while True:
        cursor = output.find(b"PK\x01\x02", cursor)
        if cursor < 0:
            break
        struct.pack_into("<H", output, cursor + 8, 1)
        cursor += 4
    archive_path = tmp_path / "encrypted.zip"
    archive_path.write_bytes(output)

    report = ArchiveSafetyService().inspect_archive(archive_path)

    assert report.safe is False
    assert report.error == "encrypted_member"
    assert report.unknown is True


def test_unsupported_and_truncated_inputs_are_unknown():
    controller = ArchiveBudgetController()
    unsupported = controller.inspect(BytesIO(b"plain bytes"), display_name="input.bin")
    assert unsupported.safe is False
    assert unsupported.error == "unsupported_format"
    assert unsupported.unknown is True

    truncated = ArchiveBudgetController().inspect(BytesIO(b"PK\x03\x04"), display_name="truncated.zip")
    assert truncated.safe is False
    assert truncated.unknown is True


def test_zero_time_budget_terminates_fail_closed(tmp_path):
    archive_path = tmp_path / "timed.zip"
    _write_zip(archive_path, ("file.txt", b"payload"))

    report = ArchiveSafetyService(max_inspection_seconds=0).inspect_archive(archive_path)

    assert report.safe is False
    assert report.unknown is True
    assert report.partial is True
    assert report.error == "time_limit"


def test_tar_container_uses_the_same_cumulative_contract(tmp_path):
    inner = BytesIO()
    with tarfile.open(fileobj=inner, mode="w") as archive:
        info = tarfile.TarInfo("inside.txt")
        payload = b"inside"
        info.size = len(payload)
        archive.addfile(info, BytesIO(payload))

    outer_path = tmp_path / "outer.tar"
    with tarfile.open(outer_path, "w") as archive:
        info = tarfile.TarInfo("inner.tar")
        payload = inner.getvalue()
        info.size = len(payload)
        archive.addfile(info, BytesIO(payload))

    report = ArchiveSafetyService().inspect_archive(outer_path)

    assert report.safe is True
    assert report.nested_archive_count == 1
    assert any(item.parent_decision_id for item in report.decisions if item.depth == 1)


def test_canonical_member_path_is_cross_platform_and_bounded():
    assert canonical_member_path("C:/absolute.txt")[1] == "absolute_member_path"
    assert canonical_member_path("\\\\server\\share\\file.txt")[1] == "absolute_member_path"
    assert canonical_member_path("folder/../file.txt")[1] == "parent_traversal"
    assert canonical_member_path("NUL.log")[1] == "reserved_member_component"
    assert canonical_member_path("folder/file.txt") == ("folder/file.txt", None)


@settings(max_examples=20, deadline=1000)
@given(
    chain_depth=st.integers(min_value=0, max_value=8),
    allowed_depth=st.integers(min_value=0, max_value=8),
)
def test_generated_nested_containers_terminate_and_fail_closed(chain_depth, allowed_depth):
    controller = ArchiveBudgetController(
        limits=ArchiveBudgetLimits(
            max_depth=allowed_depth,
            max_members=32,
            max_declared_bytes=1 << 20,
            max_actual_bytes=1 << 20,
            max_compressed_bytes=1 << 20,
            max_compression_ratio=100.0,
            max_elapsed_seconds=1.0,
            max_temp_bytes=1 << 20,
            max_queue=32,
        )
    )
    report = controller.inspect(BytesIO(_nested_chain(chain_depth)), display_name="generated.zip")

    assert report.budget.elapsed_seconds < 1.0
    assert report.complete is (chain_depth <= allowed_depth)
    assert report.safe is (chain_depth <= allowed_depth)
    if chain_depth > allowed_depth:
        assert report.unknown is True
        assert "depth_limit" in report.warnings
