"""Read exact offline registry evidence from an explicitly trusted private root.

The caller authenticates the operator, configured root and expected catalog
commitments. A matching digest grants no right to read an object and proves no
signature, factual claim or model approval. This loader never opens datasets,
searches for files, parses content, creates directories or reaches the network.

Layout at the configured root: ``receipts/<sha256>`` and ``summaries/<sha256>``.
The store and namespaces are owned by the verifier EUID, mode 0700 or 0500;
objects are private regular single-link files owned by that EUID, mode 0400.
Root and verifier EUID are trusted local principals; hostile root, compromised
verifier account, or externally mutable storage backing are outside this port.
"""

import hashlib
import hmac
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Final

_DIR_FLAGS: Final = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY | os.O_CLOEXEC
_FILE_FLAGS: Final = os.O_NOFOLLOW | os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOCTTY
_SHA = re.compile(r"[a-f0-9]{64}")
_CHUNK: Final = 64 * 1024


class RegistryEvidenceRefused(ValueError):
    """Fixed offline error; does not expose a path, digest or content."""


class RegistryEvidenceRole(StrEnum):
    RECEIPT = "receipts"
    EVALUATION_SUMMARY = "summaries"


# These are wire/storage bounds, kept in parity with the offline consumers by
# a contract regression; storage imports neither consumer nor verification code.
_CAPS: Final = MappingProxyType(
    {RegistryEvidenceRole.RECEIPT: 8192, RegistryEvidenceRole.EVALUATION_SUMMARY: 1_048_576}
)


def _ancestor(fd: int, owner: int) -> None:
    info = os.fstat(fd)
    mode = stat.S_IMODE(info.st_mode)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, owner):
        raise RegistryEvidenceRefused("evidence parent is not controlled by a trusted local owner")
    # A root-owned sticky shared ancestor (e.g. /tmp) is safe because each
    # child is separately opened without links and must have a trusted owner.
    if mode & 0o022 and not (info.st_uid == 0 and mode & stat.S_ISVTX):
        raise RegistryEvidenceRefused("evidence parent permits untrusted modification")


def _private_dir(fd: int, owner: int) -> None:
    info = os.fstat(fd)
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != owner
        or stat.S_IMODE(info.st_mode) not in (0o500, 0o700)
    ):
        raise RegistryEvidenceRefused("evidence directories must be private and owner-controlled")


@contextmanager
def _namespace(root: Path, role: RegistryEvidenceRole, owner: int) -> Iterator[int]:
    # Walk from the filesystem root. No absolute pathname containing an
    # unchecked ancestor is ever used to open the store or an object.
    directory = os.open("/", _DIR_FLAGS)
    try:
        _ancestor(directory, owner)
        for part in root.parts[1:-1]:
            child = os.open(part, _DIR_FLAGS, dir_fd=directory)
            os.close(directory)
            directory = child
            _ancestor(directory, owner)
        store = os.open(root.name, _DIR_FLAGS, dir_fd=directory)
        try:
            _private_dir(store, owner)
            namespace = os.open(role.value, _DIR_FLAGS, dir_fd=store)
            try:
                _private_dir(namespace, owner)
                yield namespace
            finally:
                os.close(namespace)
        finally:
            os.close(store)
    finally:
        os.close(directory)


def _identity(info: os.stat_result, owner: int, cap: int) -> tuple[int, ...]:
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != owner
        or stat.S_IMODE(info.st_mode) != 0o400
        or info.st_nlink != 1
        or not 1 <= info.st_size <= cap
    ):
        raise RegistryEvidenceRefused("evidence must be a bounded private regular object")
    # Exclude atime because the read itself can advance it. Include status
    # change and modification time to reject transient mutation/relinking.
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _exact_read(directory: int, name: str, owner: int, cap: int) -> bytes:
    # Screen out known devices/FIFOs before opening. The open itself is
    # nonblocking/no-follow, and the same descriptor is checked and read.
    entry = os.stat(name, dir_fd=directory, follow_symlinks=False)
    before = _identity(entry, owner, cap)
    fd = os.open(name, _FILE_FLAGS, dir_fd=directory)
    try:
        if _identity(os.fstat(fd), owner, cap) != before:
            raise RegistryEvidenceRefused("evidence object changed before reading")
        payload = bytearray()
        size = entry.st_size
        while len(payload) <= size:
            block = os.read(fd, min(_CHUNK, size + 1 - len(payload)))
            if not block:
                break
            payload.extend(block)
        if (
            len(payload) != size
            or _identity(os.fstat(fd), owner, cap) != before
            or _identity(os.stat(name, dir_fd=directory, follow_symlinks=False), owner, cap)
            != before
        ):
            raise RegistryEvidenceRefused("evidence object changed while reading")
        if not hmac.compare_digest(hashlib.sha256(payload).hexdigest(), name):
            raise RegistryEvidenceRefused("evidence object checksum disagrees with its commitment")
        return bytes(payload)
    finally:
        os.close(fd)


def read_registry_evidence(
    root: Path, *, role: RegistryEvidenceRole, expected_sha256: str
) -> bytes:
    """Return bounded exact bytes behind one independently authorized SHA-256 reference."""
    if (
        not isinstance(root, Path)
        or root.anchor != "/"
        or not 2 <= len(root.parts) <= 64
        or ".." in root.parts
        or not isinstance(role, RegistryEvidenceRole)
        or not isinstance(expected_sha256, str)
        or _SHA.fullmatch(expected_sha256) is None
    ):
        raise RegistryEvidenceRefused(
            "an explicit private root, role and lowercase digest are required"
        )
    try:
        owner = os.geteuid()
        with _namespace(root, role, owner) as directory:
            return _exact_read(directory, expected_sha256, owner, _CAPS[role])
    except (OSError, ValueError) as exc:
        if isinstance(exc, RegistryEvidenceRefused):
            raise
        raise RegistryEvidenceRefused("private evidence object is missing or unsafe") from None
