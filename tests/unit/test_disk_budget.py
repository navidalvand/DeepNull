"""Deterministic NFR06 threshold and harmless explicit local-volume tests."""

import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import cast

import pytest

from deepnull.operations.disk_budget import (
    DiskBudget,
    DiskPressure,
    DiskUnknownReason,
    LedgerAdvice,
    OptionalWorkAdvice,
    classify_disk_capacity,
    probe_artifact_volume,
)


@pytest.mark.parametrize(
    ("unavailable", "pressure", "optional", "ledger"),
    [
        (
            0,
            DiskPressure.NORMAL,
            OptionalWorkAdvice.NO_DISK_BACKPRESSURE,
            LedgerAdvice.PRESERVE_LEDGER,
        ),
        (
            6999,
            DiskPressure.NORMAL,
            OptionalWorkAdvice.NO_DISK_BACKPRESSURE,
            LedgerAdvice.PRESERVE_LEDGER,
        ),
        (
            7000,
            DiskPressure.WARNING,
            OptionalWorkAdvice.DEFER_OPTIONAL_WORK,
            LedgerAdvice.PRESERVE_LEDGER,
        ),
        (
            8499,
            DiskPressure.WARNING,
            OptionalWorkAdvice.DEFER_OPTIONAL_WORK,
            LedgerAdvice.PRESERVE_LEDGER,
        ),
        (
            8500,
            DiskPressure.CRITICAL,
            OptionalWorkAdvice.SUSPEND_OPTIONAL_WORK,
            LedgerAdvice.PRESERVE_LEDGER_AND_CHECK_CAPACITY,
        ),
        (
            10_000,
            DiskPressure.CRITICAL,
            OptionalWorkAdvice.SUSPEND_OPTIONAL_WORK,
            LedgerAdvice.PRESERVE_LEDGER_AND_CHECK_CAPACITY,
        ),
    ],
)
def test_exact_thresholds_and_preservation_recommendations(
    unavailable: int, pressure: DiskPressure, optional: OptionalWorkAdvice, ledger: LedgerAdvice
) -> None:
    free = 10_000 - unavailable
    got = classify_disk_capacity(
        total_blocks=10_000, free_blocks=free, available_blocks=free, fragment_bytes=4096
    )
    assert got.pressure is pressure
    assert got.optional_work is optional
    assert got.ledger is ledger
    assert got.unavailable_basis_points == unavailable
    assert got.total_bytes == 10_000 * 4096
    assert got.occupied_bytes == unavailable * 4096
    assert got.available_bytes == free * 4096
    assert got.unknown_reason is None


@pytest.mark.parametrize("threshold", [70, 85])
def test_uses_integer_classification_even_when_float_would_round_up(threshold: int) -> None:
    large = 10**16
    exact = large * (100 - threshold) // 100
    before = classify_disk_capacity(
        total_blocks=large, free_blocks=exact + 1, available_blocks=exact + 1, fragment_bytes=1
    )
    at = classify_disk_capacity(
        total_blocks=large, free_blocks=exact, available_blocks=exact, fragment_bytes=1
    )
    assert before.unavailable_basis_points == threshold * 100 - 1
    assert at.unavailable_basis_points == threshold * 100
    expected = (
        (DiskPressure.NORMAL, DiskPressure.WARNING)
        if threshold == 70
        else (DiskPressure.WARNING, DiskPressure.CRITICAL)
    )
    assert (before.pressure, at.pressure) == expected


def test_reserved_capacity_is_separate_from_physical_occupation() -> None:
    got = classify_disk_capacity(
        total_blocks=100, free_blocks=50, available_blocks=15, fragment_bytes=1024
    )
    assert got.total_bytes == 102_400
    assert got.occupied_bytes == 51_200  # actual blocks used, not 85% physically occupied
    assert got.available_bytes == 15_360
    assert got.unavailable_basis_points == 8500
    assert got.pressure is DiskPressure.CRITICAL


@pytest.mark.parametrize(
    ("blocks", "free", "available", "fragment"),
    [
        (0, 0, 0, 1),
        (1, 0, 0, 0),
        (1, 0, 0, -1),
        (1, -1, 0, 1),
        (1, 1, -1, 1),
        (1, 0, 1, 1),
        (1, 2, 1, 1),
        (1 << 64, 0, 0, 1),
        (1 << 63, 0, 0, 2),
        (True, 1, 1, 1),
        (1, True, 1, 1),
        (1, 1, True, 1),
        (1, 1, 1, False),
        (10.0, 3, 1, 1),
        (None, 0, 0, 1),
    ],
)
def test_zero_undefined_or_invalid_counts_fail_closed(
    blocks: object, free: object, available: object, fragment: object
) -> None:
    result = classify_disk_capacity(
        total_blocks=cast(int, blocks),
        free_blocks=cast(int, free),
        available_blocks=cast(int, available),
        fragment_bytes=cast(int, fragment),
    )
    assert result == DiskBudget(
        pressure=DiskPressure.UNKNOWN,
        optional_work=OptionalWorkAdvice.SUSPEND_OPTIONAL_WORK,
        ledger=LedgerAdvice.PRESERVE_LEDGER_AND_CHECK_CAPACITY,
        unknown_reason=DiskUnknownReason.INVALID_CAPACITY,
    )


def test_real_local_directory_read_only_without_names_in_result(tmp_path: Path) -> None:
    volume = tmp_path / "sensitive-local-volume-name"
    volume.mkdir(mode=0o700)
    canary = volume / "keep-existing-bytes"
    canary.write_bytes(b"not an artifact, no writes by the probe")
    original = canary.stat()
    result = probe_artifact_volume(volume)
    assert set(volume.iterdir()) == {canary}
    assert canary.stat().st_ino == original.st_ino
    assert canary.stat().st_mtime_ns == original.st_mtime_ns
    assert canary.read_bytes() == b"not an artifact, no writes by the probe"
    assert result.pressure is not DiskPressure.UNKNOWN
    assert result.total_bytes is not None and result.available_bytes is not None
    assert result.total_bytes >= result.available_bytes >= 0
    assert (
        result.unavailable_basis_points is not None
        and 0 <= result.unavailable_basis_points <= 10_000
    )
    assert not any(str(volume) in str(value) for value in asdict(result).values())
    assert "sensitive-local-volume-name" not in repr(result)


@pytest.mark.parametrize(
    "reference",
    [
        Path("untrusted-relative"),
        Path("/"),
        Path("//foreign/path"),
        Path("/tmp/../untrusted"),
        Path("/tmp/\0bad"),
        Path("/" + "/".join(["x"] * 64)),
    ],
)
def test_unsafe_path_is_refused_without_os_access(
    reference: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "open", lambda *_a, **_kw: pytest.fail("unexpected filesystem open"))
    result = probe_artifact_volume(reference)
    assert result.unknown_reason is DiskUnknownReason.UNSAFE_VOLUME_REFERENCE
    assert result.optional_work is OptionalWorkAdvice.SUSPEND_OPTIONAL_WORK


def test_unsupported_platform_skips_os_access(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "open", lambda *_a, **_kw: pytest.fail("unexpected filesystem open"))
    assert probe_artifact_volume(tmp_path).unknown_reason is DiskUnknownReason.UNSUPPORTED_PLATFORM


@pytest.mark.parametrize("variant", ["leaf-symlink", "parent-symlink", "regular-file", "missing"])
def test_unavailable_or_indirect_directory_is_not_created_or_fallback_probed(
    tmp_path: Path, variant: str
) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (real / "leaf").mkdir()
    alternate = tmp_path / "alternate"
    if variant in ("leaf-symlink", "parent-symlink"):
        alternate.symlink_to(real, target_is_directory=True)
    elif variant == "regular-file":
        alternate.write_bytes(b"not directory")
    if variant == "parent-symlink":
        alternate /= "leaf"
    got = probe_artifact_volume(alternate)
    assert (
        got.pressure is DiskPressure.UNKNOWN
        and got.unknown_reason is DiskUnknownReason.VOLUME_STAT_UNAVAILABLE
    )
    assert got.total_bytes is None and got.ledger is LedgerAdvice.PRESERVE_LEDGER_AND_CHECK_CAPACITY
    if variant == "missing":
        assert not alternate.exists()


def test_failure_sanitizes_error_and_closes_the_held_descriptor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: list[int] = []

    def fail(fd: int) -> os.statvfs_result:
        seen.append(fd)
        raise OSError("private-storage-reference-do-not-echo")

    monkeypatch.setattr(os, "fstatvfs", fail)
    result = probe_artifact_volume(tmp_path)
    assert result.unknown_reason is DiskUnknownReason.VOLUME_STAT_UNAVAILABLE
    assert "private-storage-reference" not in repr(result)
    assert len(seen) == 1
    with pytest.raises(OSError):
        os.fstat(seen[0])


def test_parent_substitution_cannot_retarget_held_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    original = tmp_path / "current"
    replacement = tmp_path / "alternative"
    original.mkdir()
    replacement.mkdir()
    (original / "selected").mkdir()
    (replacement / "selected").mkdir()
    first_inode = (original / "selected").stat().st_ino
    other_inode = (replacement / "selected").stat().st_ino
    original_open = os.open
    seen: list[int] = []

    def swap(path: str | bytes, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if path == "selected":
            original.rename(tmp_path / "detached-original")
            replacement.rename(original)
        return original_open(path, flags, mode, dir_fd=dir_fd)

    def sample(fd: int) -> os.statvfs_result:
        inode = os.fstat(fd).st_ino
        seen.append(inode)
        assert inode == first_inode and inode != other_inode
        return os.statvfs_result((4096, 4096, 100, 25, 25, 10, 5, 5, 0, 255))

    monkeypatch.setattr(os, "open", swap)
    monkeypatch.setattr(os, "fstatvfs", sample)
    result = probe_artifact_volume(original / "selected")
    assert result.pressure is DiskPressure.WARNING and result.unavailable_basis_points == 7500
    assert seen == [first_inode]


def test_zero_reported_fragment_does_not_infer_fallback_block_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        os, "fstatvfs", lambda _fd: os.statvfs_result((4096, 0, 100, 25, 25, 10, 5, 5, 0, 255))
    )
    assert probe_artifact_volume(tmp_path).unknown_reason is DiskUnknownReason.INVALID_CAPACITY


def test_known_read_only_mount_suspends_optional_work_despite_nominal_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        os,
        "fstatvfs",
        lambda _fd: os.statvfs_result((4096, 4096, 100, 99, 99, 10, 5, 5, os.ST_RDONLY, 255)),
    )
    result = probe_artifact_volume(tmp_path)
    assert result.pressure is DiskPressure.UNKNOWN
    assert result.unknown_reason is DiskUnknownReason.READ_ONLY_VOLUME
    assert result.optional_work is OptionalWorkAdvice.SUSPEND_OPTIONAL_WORK
    assert result.ledger is LedgerAdvice.PRESERVE_LEDGER_AND_CHECK_CAPACITY
