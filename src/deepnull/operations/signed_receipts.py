"""Private offline SSHSIG receipt verification; never a registry decision by itself.

Enrollment is out of band: the trusted host supplies key/subject/role bindings
and the expected digest from separately authenticated state. A signed timestamp
is a claim, not a trusted timestamp; the caller must check durable chronology,
source rights, report contents and current state. This module signs nothing and
never reads a home directory or contacts a service. Hosts opting in need a
protected OpenSSH ssh-keygen with Ed25519 SSHSIG at /usr/bin/ssh-keygen and
Linux sealed anonymous files through genuine procfs. The host must control
the mount namespace and backing of the read-only verifier paths.
"""

import base64
import binascii
import fcntl
import hashlib
import hmac
import json
import os
import re
import stat
import subprocess
import sys
import textwrap
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Final, cast
from uuid import UUID

from deepnull.clock import as_utc, utc_iso
from deepnull.models.registry_policy import Actor, Role

_ENVELOPE: Final = "deepnull.signed-receipt.v1"
_MAX_BYTES: Final = 8192
_MAX_KEYS: Final = 32
_MAX_GENERATION: Final = (1 << 63) - 1
_MAX_SIGNATURE: Final = 2048
_VERIFIER: Final = Path("/usr/bin/ssh-keygen")
_VERIFY_TIMEOUT_SECONDS: Final = 3.0
# Linux UAPI asm-generic/fcntl.h and linux/fcntl.h; some Python builds do not
# export memfd seal constants. Never use these values on a non-Linux kernel.
_LINUX_F_ADD_SEALS: Final = 1024 + 9
_ALL_MEMFD_SEALS: Final = 0x0001 | 0x0002 | 0x0004 | 0x0008  # seal/shrink/grow/write
_SHA = re.compile(r"[a-f0-9]{64}")
# Standard OpenSSH wire prefix: uint32 length, algorithm, uint32 key length.
_ED25519_PREFIX: Final = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"
type Field = str | int | bool


class ReceiptRefused(ValueError):
    """Fixed offline receipt error; never contains a key, path or receipt content."""


class ReceiptPurpose(StrEnum):
    PREREGISTER = "deepnull.owner-preregistration.v1"
    HOLDOUT_REVIEW = "deepnull.locked-holdout-review.v1"
    PROSPECTIVE_REVIEW = "deepnull.prospective-shadow-review.v1"
    APPROVE = "deepnull.owner-approval-receipt.v1"

    @property
    def role(self) -> Role:
        return (
            Role.OWNER
            if self in (ReceiptPurpose.PREREGISTER, ReceiptPurpose.APPROVE)
            else Role.REVIEWER
        )


_COMMON = frozenset({"schema", "signed_at"})
_REVIEW = frozenset({"bundle_sha256", "report_sha256", "input_sha256", "created_at", "passed"})
_FIELDS: Final = MappingProxyType(
    {
        ReceiptPurpose.PREREGISTER: _COMMON
        | {
            "asset_id",
            "horizon_minutes",
            "grid_minutes",
            "track",
            "dataset_sha256",
            "split_sha256",
            "acceptance_sha256",
            "min_eligible_sessions",
            "min_nonoverlapping_matured",
        },
        ReceiptPurpose.HOLDOUT_REVIEW: _COMMON | _REVIEW | {"access_id", "holdout_cohort_sha256"},
        ReceiptPurpose.PROSPECTIVE_REVIEW: _COMMON | _REVIEW,
        ReceiptPurpose.APPROVE: _COMMON | {"bundle_sha256", "prospective_sha256"},
    }
)


def _sha(value: object) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def _count(value: object, minimum: int) -> bool:
    return type(value) is int and minimum <= value <= _MAX_GENERATION


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode(
        "ascii"
    )


def _b64(value: object, *, cap: int) -> bytes:
    if not isinstance(value, str) or not 1 <= len(value) <= 4 * ((cap + 2) // 3):
        raise ReceiptRefused("invalid encoded receipt material")
    try:
        decoded = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        raise ReceiptRefused("invalid encoded receipt material") from None
    if not 1 <= len(decoded) <= cap or base64.b64encode(decoded).decode("ascii") != value:
        raise ReceiptRefused("invalid encoded receipt material")
    return decoded


def _instant(value: object) -> datetime:
    if not isinstance(value, str) or not 20 <= len(value) <= 27 or not value.endswith("Z"):
        raise ReceiptRefused("receipt time must use canonical UTC")
    try:
        instant = datetime.fromisoformat(value)
        if utc_iso(instant) == value:
            return instant
    except (OverflowError, ValueError):
        pass
    raise ReceiptRefused("receipt time must use canonical UTC")


def key_fingerprint(public_key: str) -> str:
    """Lowercase SHA-256 hex of the canonical raw OpenSSH Ed25519 public key blob."""
    if not isinstance(public_key, str) or not public_key.startswith("ssh-ed25519 "):
        raise ReceiptRefused("an exact Ed25519 public key is required")
    decoded = _b64(public_key.removeprefix("ssh-ed25519 "), cap=len(_ED25519_PREFIX) + 32)
    if len(decoded) != len(_ED25519_PREFIX) + 32 or not decoded.startswith(_ED25519_PREFIX):
        raise ReceiptRefused("an exact Ed25519 public key is required")
    return hashlib.sha256(decoded).hexdigest()


@dataclass(frozen=True, slots=True, kw_only=True)
class ReceiptKey:
    """One host-enrolled signing key; these fields never come from receipt bytes."""

    actor: Actor
    public_key: str
    key_sha256: str
    purposes: frozenset[ReceiptPurpose]
    valid_from: datetime
    valid_until: datetime
    revoked: bool = False

    def __post_init__(self) -> None:
        a, b = as_utc(self.valid_from), as_utc(self.valid_until)
        if (
            not isinstance(self.actor, Actor)
            or type(self.purposes) is not frozenset
            or not self.purposes
            or any(
                not isinstance(purpose, ReceiptPurpose) or purpose.role is not self.actor.role
                for purpose in self.purposes
            )
            or not _sha(self.key_sha256)
            or self.key_sha256 != key_fingerprint(self.public_key)
            or a >= b
            or type(self.revoked) is not bool
        ):
            raise ReceiptRefused("invalid trusted receipt key enrollment")
        object.__setattr__(self, "valid_from", a)
        object.__setattr__(self, "valid_until", b)


@dataclass(frozen=True, slots=True, kw_only=True)
class ReceiptTrust:
    keys: tuple[ReceiptKey, ...]

    def __post_init__(self) -> None:
        if type(self.keys) is not tuple or not 1 <= len(self.keys) <= _MAX_KEYS:
            raise ReceiptRefused("invalid trusted receipt key set")
        subjects: dict[str, Role] = {}
        fingerprints = set[str]()
        for key in self.keys:
            if (
                not isinstance(key, ReceiptKey)
                or key.key_sha256 in fingerprints
                or subjects.get(key.actor.subject, key.actor.role) is not key.actor.role
            ):
                raise ReceiptRefused("trusted owner and reviewer identities must be independent")
            fingerprints.add(key.key_sha256)
            subjects[key.actor.subject] = key.actor.role

    def resolve(self, fingerprint: str, purpose: ReceiptPurpose, signed_at: datetime) -> ReceiptKey:
        for key in self.keys:
            if (
                key.key_sha256 == fingerprint
                and purpose in key.purposes
                and key.valid_from <= signed_at < key.valid_until
                and not key.revoked
            ):
                return key
        raise ReceiptRefused("receipt signer is not authorized for this purpose or time")


@dataclass(frozen=True, slots=True, kw_only=True)
class VerifiedReceipt:
    purpose: ReceiptPurpose
    actor: Actor
    key_sha256: str
    receipt_sha256: str
    signed_at: datetime
    statement: Mapping[str, Field]


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    unique: dict[str, object] = {}
    for key, value in pairs:
        if key in unique:
            raise ReceiptRefused("receipt JSON keys must be unique")
        unique[key] = value
    return unique


def _no_noninteger(_: str) -> object:
    raise ReceiptRefused("non-integer receipt numbers are forbidden")


def _integer(value: str) -> int:
    if len(value) > 19:
        raise ReceiptRefused("receipt integer is out of bounds")
    return int(value)


def _read(raw: bytes) -> dict[str, object]:
    try:
        decoded: object = json.loads(
            raw.decode("ascii"),
            object_pairs_hook=_unique,
            parse_int=_integer,
            parse_float=_no_noninteger,
            parse_constant=_no_noninteger,
        )
        if isinstance(decoded, dict) and _canonical(decoded) == raw:
            return cast(dict[str, object], decoded)
    except (UnicodeError, RecursionError, json.JSONDecodeError):
        pass
    raise ReceiptRefused("receipt is not canonical JSON")


def _validate_statement(statement: Mapping[str, object], purpose: ReceiptPurpose) -> datetime:
    if (
        not isinstance(purpose, ReceiptPurpose)
        or statement.keys() != _FIELDS[purpose]
        or statement["schema"] != purpose.value
        or any(key.endswith("_sha256") and not _sha(value) for key, value in statement.items())
    ):
        raise ReceiptRefused("receipt has an invalid purpose or statement fields")
    signed_at = _instant(statement["signed_at"])
    if purpose is ReceiptPurpose.PREREGISTER:
        if (
            statement["asset_id"] != "GOLD_18K_IRR_PER_GRAM"
            or type(statement["horizon_minutes"]) is not int
            or statement["horizon_minutes"] != 60
            or type(statement["grid_minutes"]) is not int
            or statement["grid_minutes"] not in (5, 10, 15, 30, 60)
            or statement["track"] not in ("MARKET_ONLY", "AUGMENTED")
            or not _count(statement["min_eligible_sessions"], 30)
            or not _count(statement["min_nonoverlapping_matured"], 200)
        ):
            raise ReceiptRefused("invalid preregistration scope or minimum evidence")
    elif purpose in (ReceiptPurpose.HOLDOUT_REVIEW, ReceiptPurpose.PROSPECTIVE_REVIEW) and (
        type(statement["passed"]) is not bool or _instant(statement["created_at"]) > signed_at
    ):
        raise ReceiptRefused("invalid review verdict or report chronology")
    if purpose is ReceiptPurpose.HOLDOUT_REVIEW:
        access_id = statement["access_id"]
        try:
            if isinstance(access_id, str) and len(access_id) == 36:
                parsed = UUID(access_id)
                if parsed.int and str(parsed) == access_id:
                    return signed_at
        except ValueError:
            pass
        raise ReceiptRefused("canonical nonzero holdout access ID is required")
    return signed_at


def canonical_statement(statement: Mapping[str, object], purpose: ReceiptPurpose) -> bytes:
    """Canonical message bytes for the named receipt purpose; signs nothing."""
    snapshot = dict(statement)
    _validate_statement(snapshot, purpose)
    return _canonical(snapshot)


def _protected_host_verifier() -> None:
    """No PATH lookup, symlink override, or verifier writable by this unprivileged user."""
    euid = os.geteuid()
    try:
        for path in (*reversed(_VERIFIER.parents), _VERIFIER):
            info = path.lstat()
            executable = path == _VERIFIER
            expected_type = stat.S_ISREG if executable else stat.S_ISDIR
            if not expected_type(info.st_mode) or info.st_mode & (0o7022 if executable else 0o022):
                raise ReceiptRefused("protected host receipt verifier is unavailable")
            if (
                (info.st_uid != 0 or (euid != 0 and os.access(path, os.W_OK, effective_ids=True)))
                # UID-mapped protected mounts are common in rootless containers.
                and not (os.statvfs(path).f_flag & os.ST_RDONLY)
            ):
                raise ReceiptRefused("protected host receipt verifier is unavailable")
    except OSError:
        raise ReceiptRefused("protected host receipt verifier is unavailable") from None


@contextmanager
def _anonymous_input(name: str, data: bytes) -> Iterator[int]:
    if sys.platform != "linux":
        raise ReceiptRefused("protected host receipt verifier is unavailable")
    fd = os.memfd_create(name, os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(data)
        os.lseek(fd, 0, os.SEEK_SET)
        fcntl.fcntl(fd, _LINUX_F_ADD_SEALS, _ALL_MEMFD_SEALS)
        yield fd
    finally:
        os.close(fd)


def _verify_signature(
    *, key: ReceiptKey, purpose: ReceiptPurpose, statement: bytes, signed_blob: bytes
) -> None:
    _protected_host_verifier()
    signature = base64.b64encode(signed_blob).decode("ascii")
    armored = (
        "-----BEGIN SSH SIGNATURE-----\n"
        + "\n".join(textwrap.wrap(signature, 70))
        + "\n-----END SSH SIGNATURE-----\n"
    )
    # No pathname controlled by a shared temp directory. The authorized line is
    # entirely checked trust-map data, and frozen with the detached signature.
    allowed = f"{key.actor.subject} {key.public_key}\n".encode("ascii")
    try:
        with (
            _anonymous_input("deepnull-allowed-signers", allowed) as allowed_fd,
            _anonymous_input("deepnull-sshsig", armored.encode("ascii")) as signature_fd,
        ):
            outcome = subprocess.run(
                (
                    str(_VERIFIER),
                    "-Y",
                    "verify",
                    "-f",
                    f"/proc/self/fd/{allowed_fd}",
                    "-I",
                    key.actor.subject,
                    "-n",
                    purpose.value,
                    "-s",
                    f"/proc/self/fd/{signature_fd}",
                ),
                cwd="/",
                env={"HOME": "/proc/self/fd", "LC_ALL": "C"},
                pass_fds=(allowed_fd, signature_fd),
                input=statement,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=_VERIFY_TIMEOUT_SECONDS,
                check=False,
            )
    except (OSError, AttributeError, subprocess.SubprocessError):
        raise ReceiptRefused("protected host receipt verifier is unavailable") from None
    if outcome.returncode != 0:
        raise ReceiptRefused("receipt signature failed verification")


def verify_receipt(
    raw: bytes,
    *,
    expected_sha256: str,
    purpose: ReceiptPurpose,
    trust: ReceiptTrust,
    at: datetime,
) -> VerifiedReceipt:
    """Check named authorization, digest, scope of signature, and trusted actor mapping.

    ``expected_sha256``, ``purpose``, ``at`` and ``trust`` come from independently
    authenticated context, not the receipt. Verify concrete bundle/cohort hashes
    against that context before using the result. No validity after revocation;
    historical signatures within an expired key's validity may still be verified.
    """
    if (
        not isinstance(raw, bytes)
        or not 1 <= len(raw) <= _MAX_BYTES
        or not _sha(expected_sha256)
        or not isinstance(purpose, ReceiptPurpose)
        or not isinstance(trust, ReceiptTrust)
    ):
        raise ReceiptRefused("bounded receipt and trusted context are required")
    if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_sha256):
        raise ReceiptRefused("receipt bytes do not match the expected digest")
    envelope = _read(raw)
    if envelope.keys() != {"schema", "key_sha256", "statement", "signature"} or (
        envelope["schema"] != _ENVELOPE or not _sha(envelope["key_sha256"])
    ):
        raise ReceiptRefused("invalid private receipt envelope")
    statement = envelope["statement"]
    if not isinstance(statement, dict):
        raise ReceiptRefused("invalid private receipt statement")
    fields = cast(dict[str, Field], statement)
    signed_at = _validate_statement(fields, purpose)
    try:
        verified_at = as_utc(at)
    except (ValueError, OverflowError):
        raise ReceiptRefused("receipt verification requires a trusted UTC instant") from None
    if signed_at > verified_at:
        raise ReceiptRefused("receipt timestamp is in the future")
    key = trust.resolve(cast(str, envelope["key_sha256"]), purpose, signed_at)
    signed_blob = _b64(envelope["signature"], cap=_MAX_SIGNATURE)
    if not signed_blob.startswith(b"SSHSIG\x00\x00\x00\x01"):
        raise ReceiptRefused("expected a version-one SSHSIG signature")
    _verify_signature(
        key=key, purpose=purpose, statement=_canonical(fields), signed_blob=signed_blob
    )
    return VerifiedReceipt(
        purpose=purpose,
        actor=key.actor,
        key_sha256=key.key_sha256,
        receipt_sha256=expected_sha256,
        signed_at=signed_at,
        statement=MappingProxyType(fields),
    )
