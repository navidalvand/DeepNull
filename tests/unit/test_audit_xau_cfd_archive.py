from hashlib import sha256
from pathlib import Path
from runpy import run_path

import pytest

AUDIT = run_path(str(Path(__file__).resolve().parents[2] / "tools/audit_xau_cfd_archive.py"))[
    "audit_bytes"
]
HEADER = b"time,open,high,low,close,tick_volume,spread,real_volume\n"
A = b"2025-01-02 08:00:00,10,12,9,11,100,0,0\n"
B = b"2025-01-02 11:00:00,11,13,10,12,0,2,0\n"


def audit(data: bytes) -> dict[str, object]:
    return AUDIT(data, sha256(data).hexdigest())


def test_audit_counts_and_never_admits() -> None:
    result = audit(HEADER + A + B)
    assert result["rows"] == 2
    assert result["calendar_hours_absent"] == 2
    assert result["gap_intervals"] == 1
    assert result["max_spacing_hours"] == 3
    assert result["zero_tick_volume_rows"] == 1
    assert result["zero_spread_rows"] == 1
    assert result["availability"] == "UNKNOWN"
    assert result["eligible_training_rows"] == 0
    assert result["calendar_verified"] is False


@pytest.mark.parametrize(
    "data",
    [
        HEADER,
        HEADER + A + A,
        HEADER + B + A,
        HEADER + A.replace(b"08:00", b"08:05"),
        HEADER + A.replace(b",12,9,", b",8,9,"),
        HEADER + A.replace(b",0,0\n", b",0,1\n"),
        HEADER + A.replace(b",10,", b",NaN,"),
        b"wrong\n" + A,
    ],
)
def test_rejects_malformed(data: bytes) -> None:
    with pytest.raises(ValueError):
        audit(data)


def test_rejects_wrong_digest() -> None:
    with pytest.raises(ValueError):
        AUDIT(HEADER + A, "0" * 64)
