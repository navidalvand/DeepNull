import hashlib
import os
from pathlib import Path

import pytest

from deepnull.storage.local_evidence import EvidenceFileRefused, read_pinned_report


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def test_private_report_only_reads_pinned_actual_bytes(tmp_path: Path) -> None:
    p = tmp_path / "report.json"
    payload = b'{"fixture":true}\n'
    p.write_bytes(payload)
    assert read_pinned_report(p, _sha(payload)) == payload
    with pytest.raises(EvidenceFileRefused, match="checksum"):
        read_pinned_report(p, _sha(payload.strip()))
    with pytest.raises(EvidenceFileRefused, match="required"):
        read_pinned_report(p, "not-a-digest")


def test_report_rejects_nonregular_or_linked_file_without_disclosing_path(
    tmp_path: Path,
) -> None:
    target, link, fifo = (tmp_path / name for name in ("local-secret-location", "link", "fifo"))
    target.write_bytes(b"fixture")
    link.symlink_to(target)
    os.mkfifo(fifo)
    with pytest.raises(EvidenceFileRefused, match="was not readable") as error:
        read_pinned_report(link, _sha(b"fixture"))
    assert str(tmp_path) not in str(error.value)
    for p in (fifo, tmp_path):
        with pytest.raises(EvidenceFileRefused, match="bounded regular file"):
            read_pinned_report(p, _sha(b"fixture"))


def test_report_size_limit_and_empty_files_fail_closed(tmp_path: Path) -> None:
    p = tmp_path / "report.json"
    for payload in (b"", b"x" * (1_048_576 + 1)):
        p.write_bytes(payload)
        with pytest.raises(EvidenceFileRefused, match="bounded regular file"):
            read_pinned_report(p, _sha(payload))
