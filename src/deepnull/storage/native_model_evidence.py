"""Offline checksum evidence for an original CatBoost CBM, not native model loading.

The caller authenticates the operator, private root, immutable manifest and
independent catalog commitments *before* calling. This port cannot prove
producer signatures, genuine training data, artifact structure, feature or
calibration compatibility, approval, health, or eligibility to serve. It
never discovers files, opens datasets, loads a model, or authorizes rollback.

Layout: ``native-models/{fixture|authentic}/<bundle_sha>/<model_sha>.cbm``
under one explicitly configured private root. Directory and inode rules are
identical to the offline registry evidence store. The verifier EUID and local
root are trusted; compromised privileged principals and externally mutable
storage are not within this boundary.
"""

import hashlib
import hmac
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final, Literal

from deepnull.domain.observations import DataOrigin
from deepnull.models.registry_policy import BundleManifest, Scope
from deepnull.storage.registry_evidence import (
    _DIR_FLAGS,
    _FILE_FLAGS,
    _ancestor,
    _identity,
    _private_dir,
)

_MAX_BYTES: Final = 64 * 1024 * 1024  # Match the bounded CatBoost native serialization contract.
_CHUNK: Final = 64 * 1024
_MAGIC: Final = b"CBM1"  # Observed from pinned CatBoost 1.2.10 save_model(format="cbm").
_SHA = re.compile(r"[a-f0-9]{64}")


class NativeModelEvidenceRefused(ValueError):
    """Fixed offline denial; no path, digest, body or original OS error."""


class NativeModelRole(StrEnum):
    ORIGINAL_CATBOOST_CBM = "native-models"


def _sha(value: object) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


@dataclass(frozen=True, slots=True, kw_only=True)
class NativeModelCommitment:
    """Independently authenticated catalog expectations, not claims from the file."""

    role: NativeModelRole
    scope: Scope
    origin: DataOrigin
    bundle_sha256: str
    model_sha256: str

    def __post_init__(self) -> None:
        if (
            self.role is not NativeModelRole.ORIGINAL_CATBOOST_CBM
            or type(self.scope) is not Scope
            or not isinstance(self.origin, DataOrigin)
            or not _sha(self.bundle_sha256)
            or not _sha(self.model_sha256)
        ):
            raise NativeModelEvidenceRefused(
                "exact model role, candidate scope and digests required"
            )


@dataclass(frozen=True, slots=True, kw_only=True)
class NativeModelEvidence:
    commitment: NativeModelCommitment
    size_bytes: int
    status: Literal["PINNED_BYTES_MATCH_CBM1_PREFIX"] = "PINNED_BYTES_MATCH_CBM1_PREFIX"
    deserialized: Literal[False] = False


@contextmanager
def _directory(root: Path, expected: NativeModelCommitment, owner: int) -> Iterator[int]:
    directory = os.open("/", _DIR_FLAGS)

    def descend(name: str) -> None:
        nonlocal directory
        parent, directory = directory, os.open(name, _DIR_FLAGS, dir_fd=directory)
        os.close(parent)

    try:
        _ancestor(directory, owner)
        for part in root.parts[1:-1]:
            descend(part)
            _ancestor(directory, owner)
        lane = "fixture" if expected.origin is DataOrigin.FIXTURE else "authentic"
        for part in (root.name, expected.role.value, lane, expected.bundle_sha256):
            descend(part)
            _private_dir(directory, owner)
        yield directory
    finally:
        os.close(directory)


def _match_file(directory: int, expected_sha256: str, owner: int) -> int:
    name = f"{expected_sha256}.cbm"
    initial = os.stat(name, dir_fd=directory, follow_symlinks=False)
    identity = _identity(initial, owner, _MAX_BYTES)
    size = initial.st_size
    if size < 8:
        raise NativeModelEvidenceRefused("native model file is too short for a CBM prefix")
    fd = os.open(name, _FILE_FLAGS, dir_fd=directory)
    try:
        if _identity(os.fstat(fd), owner, _MAX_BYTES) != identity:
            raise NativeModelEvidenceRefused("native model object changed before verification")
        prefix = os.read(fd, len(_MAGIC))
        if prefix != _MAGIC:
            raise NativeModelEvidenceRefused("native model file does not have the CBM1 prefix")
        checksum = hashlib.sha256(prefix)
        remaining = size - len(prefix)
        while remaining:
            part = os.read(fd, min(_CHUNK, remaining))
            if not part:
                raise NativeModelEvidenceRefused("native model object changed while verifying")
            checksum.update(part)
            remaining -= len(part)
        if (
            os.read(fd, 1)
            or _identity(os.fstat(fd), owner, _MAX_BYTES) != identity
            or _identity(os.stat(name, dir_fd=directory, follow_symlinks=False), owner, _MAX_BYTES)
            != identity
        ):
            raise NativeModelEvidenceRefused("native model object changed while verifying")
        if not hmac.compare_digest(checksum.hexdigest(), expected_sha256):
            raise NativeModelEvidenceRefused(
                "native model digest does not match the pinned commitment"
            )
        return size
    finally:
        os.close(fd)


def inspect_native_model(
    root: Path, *, manifest: BundleManifest, expected: NativeModelCommitment
) -> NativeModelEvidence:
    """Compare only fixed metadata and exact bytes from one no-follow inode.

    Successful evidence does not deserialize the format or certify the model's
    structure, class axis, schema, compatibility, training, or authenticity.
    Calling with a digest derived from the untrusted file defeats this contract.
    """
    if (
        not isinstance(root, Path)
        or root.anchor != "/"
        or not 2 <= len(root.parts) <= 64
        or ".." in root.parts
        or type(manifest) is not BundleManifest
        or type(expected) is not NativeModelCommitment
    ):
        raise NativeModelEvidenceRefused(
            "explicit private root, manifest and native commitment required"
        )
    if (
        manifest.scope != expected.scope
        or manifest.origin is not expected.origin
        or manifest.model_sha256 != expected.model_sha256
        or manifest.sha256 != expected.bundle_sha256
    ):
        raise NativeModelEvidenceRefused(
            "native model commitment does not match the exact bundle scope"
        )
    try:
        owner = os.geteuid()
        with _directory(root, expected, owner) as directory:
            size = _match_file(directory, expected.model_sha256, owner)
    except NativeModelEvidenceRefused:
        raise
    except (OSError, ValueError):
        raise NativeModelEvidenceRefused(
            "private native model object is missing or unsafe"
        ) from None
    return NativeModelEvidence(commitment=expected, size_bytes=size)
