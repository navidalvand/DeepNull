"""Load exact bytes from an explicitly supplied private local evidence file."""

import hashlib
import hmac
import os
import re
import stat
from pathlib import Path

_MAX_REPORT_BYTES = 1_048_576


class EvidenceFileRefused(ValueError):
    """Fixed diagnostic. Never include a path or an original OS error."""


def read_pinned_report(path: Path, expected_sha256: str) -> bytes:
    """A local operator supplies the SHA. Accept one bounded regular file, no symlinks."""
    if not isinstance(expected_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_sha256):
        raise EvidenceFileRefused("a lowercase report SHA-256 is required")
    # Nonblocking open and fstat prevent a FIFO/device from hanging the CLI.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            attributes = os.fstat(fd)
            if (
                not stat.S_ISREG(attributes.st_mode)
                or not 1 <= attributes.st_size <= _MAX_REPORT_BYTES
            ):
                raise EvidenceFileRefused("evidence must be a nonempty bounded regular file")
            with os.fdopen(fd, "rb", closefd=False) as report:
                payload = report.read(_MAX_REPORT_BYTES + 1)
        finally:
            os.close(fd)
    except OSError:
        raise EvidenceFileRefused("evidence file was not readable") from None
    if len(payload) != attributes.st_size or not hmac.compare_digest(
        hashlib.sha256(payload).hexdigest(), expected_sha256
    ):
        raise EvidenceFileRefused("evidence checksum or measured size did not match")
    return payload
