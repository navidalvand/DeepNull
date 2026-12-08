"""Read-only disk-capacity evidence and advisory backpressure for NFR06.

The caller designates an approved local artifact directory/mount; this does
not discover mounts or attest locality, quotas, inodes or write success. A
known read-only mount suspends optional work regardless of nominal space. This
module never creates, deletes, pauses, or authorizes anything. The optional
work advice is not a permission; immutable ledgers are always preserved.
"""

import os
import sys
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final

_WARNING_PERCENT: Final = 70
_CRITICAL_PERCENT: Final = 85
_MAX_COUNTER: Final = (1 << 64) - 1
_MAX_PATH_PARTS: Final = 64


class DiskPressure(StrEnum):
    NORMAL = "NORMAL"
    WARNING = "WARNING"
    CRITICAL = "CRITICAL"
    UNKNOWN = "UNKNOWN"


class OptionalWorkAdvice(StrEnum):
    NO_DISK_BACKPRESSURE = "NO_DISK_BACKPRESSURE"
    DEFER_OPTIONAL_WORK = "DEFER_OPTIONAL_WORK"
    SUSPEND_OPTIONAL_WORK = "SUSPEND_OPTIONAL_WORK"


class LedgerAdvice(StrEnum):
    PRESERVE_LEDGER = "PRESERVE_LEDGER"
    PRESERVE_LEDGER_AND_CHECK_CAPACITY = "PRESERVE_LEDGER_AND_CHECK_CAPACITY"


class DiskUnknownReason(StrEnum):
    UNSUPPORTED_PLATFORM = "UNSUPPORTED_PLATFORM"
    UNSAFE_VOLUME_REFERENCE = "UNSAFE_VOLUME_REFERENCE"
    VOLUME_STAT_UNAVAILABLE = "VOLUME_STAT_UNAVAILABLE"
    READ_ONLY_VOLUME = "READ_ONLY_VOLUME"
    INVALID_CAPACITY = "INVALID_CAPACITY"


@dataclass(frozen=True, slots=True, kw_only=True)
class DiskBudget:
    pressure: DiskPressure
    optional_work: OptionalWorkAdvice
    ledger: LedgerAdvice
    unavailable_basis_points: int | None = None
    total_bytes: int | None = None
    occupied_bytes: int | None = None
    available_bytes: int | None = None
    unknown_reason: DiskUnknownReason | None = None


def _unknown(reason: DiskUnknownReason) -> DiskBudget:
    return DiskBudget(
        pressure=DiskPressure.UNKNOWN,
        optional_work=OptionalWorkAdvice.SUSPEND_OPTIONAL_WORK,
        ledger=LedgerAdvice.PRESERVE_LEDGER_AND_CHECK_CAPACITY,
        unknown_reason=reason,
    )


def _counter(value: object) -> bool:
    return type(value) is int and 0 <= value <= _MAX_COUNTER


def classify_disk_capacity(
    *, total_blocks: int, free_blocks: int, available_blocks: int, fragment_bytes: int
) -> DiskBudget:
    """Classify exact statvfs counts; reserved blocks are unavailable to service work.

    Compare (total - available)/total directly to 70/100 and 85/100. Report
    basis points rounded down for display only, and keep physical occupation
    (total - free) separate. Undefined or implausible geometry fails closed.
    """
    if (
        not all(_counter(v) for v in (total_blocks, free_blocks, available_blocks, fragment_bytes))
        or total_blocks < 1
        or fragment_bytes < 1
        or not available_blocks <= free_blocks <= total_blocks
        or total_blocks > _MAX_COUNTER // fragment_bytes
    ):
        return _unknown(DiskUnknownReason.INVALID_CAPACITY)

    unavailable = total_blocks - available_blocks
    scaled = unavailable * 100
    if scaled >= _CRITICAL_PERCENT * total_blocks:
        pressure, optional, ledger = (
            DiskPressure.CRITICAL,
            OptionalWorkAdvice.SUSPEND_OPTIONAL_WORK,
            LedgerAdvice.PRESERVE_LEDGER_AND_CHECK_CAPACITY,
        )
    elif scaled >= _WARNING_PERCENT * total_blocks:
        pressure, optional, ledger = (
            DiskPressure.WARNING,
            OptionalWorkAdvice.DEFER_OPTIONAL_WORK,
            LedgerAdvice.PRESERVE_LEDGER,
        )
    else:
        pressure, optional, ledger = (
            DiskPressure.NORMAL,
            OptionalWorkAdvice.NO_DISK_BACKPRESSURE,
            LedgerAdvice.PRESERVE_LEDGER,
        )
    return DiskBudget(
        pressure=pressure,
        optional_work=optional,
        ledger=ledger,
        unavailable_basis_points=unavailable * 10_000 // total_blocks,
        total_bytes=total_blocks * fragment_bytes,
        occupied_bytes=(total_blocks - free_blocks) * fragment_bytes,
        available_bytes=available_blocks * fragment_bytes,
    )


def probe_artifact_volume(root: Path) -> DiskBudget:
    """Sample only the authorized explicit local directory through a held Linux FD."""
    if sys.platform != "linux":
        return _unknown(DiskUnknownReason.UNSUPPORTED_PLATFORM)
    if (
        not isinstance(root, Path)
        or root.anchor != "/"
        or not 2 <= len(root.parts) <= _MAX_PATH_PARTS
        or ".." in root.parts
        or "\0" in str(root)
    ):
        return _unknown(DiskUnknownReason.UNSAFE_VOLUME_REFERENCE)
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_RDONLY
    try:
        fd = os.open("/", flags)
        try:
            for name in root.parts[1:]:
                parent = fd
                fd = os.open(name, flags, dir_fd=parent)
                os.close(parent)
            sample = os.fstatvfs(fd)
        finally:
            os.close(fd)
    except (OSError, ValueError, OverflowError):
        return _unknown(DiskUnknownReason.VOLUME_STAT_UNAVAILABLE)
    if sample.f_flag & os.ST_RDONLY:
        return _unknown(DiskUnknownReason.READ_ONLY_VOLUME)
    return classify_disk_capacity(
        total_blocks=sample.f_blocks,
        free_blocks=sample.f_bfree,
        available_blocks=sample.f_bavail,
        fragment_bytes=sample.f_frsize,
    )
