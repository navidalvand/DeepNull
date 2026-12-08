"""Parse an explicitly pinned offline public receipt enrollment document.

The expected SHA-256 must come independently from the trusted deployment
operator's current enrollment pin, not from a receipt, the document, or a
caller's choice of historical pin. A caller who controls both bytes and digest
controls enrollment. This parser does not grant authorization, discover config
files, provision keys, or select a default trust source.

Wire v1: canonical ASCII JSON, keys sorted by public-key SHA-256, each purposes
array sorted by exact SSHSIG namespace. Validity is UTC and signing-time based;
revoked keys remain identifiable but fail every subsequent verification.
"""

import hashlib
import hmac
from typing import Final, cast

from deepnull.models.registry_policy import Actor, Role
from deepnull.operations.signed_receipts import (
    _MAX_KEYS,
    ReceiptKey,
    ReceiptPurpose,
    ReceiptTrust,
    _instant,
    _read,
    _sha,
)

_SCHEMA: Final = "deepnull.registry-receipt-trust.v1"
_MAX_CONFIG_BYTES: Final = 24 * 1024
_MAX_CONFIG_DEPTH: Final = 4  # document -> keys array -> key -> purposes array
_KEY_FIELDS: Final = frozenset(
    {
        "subject",
        "role",
        "public_key",
        "key_sha256",
        "purposes",
        "valid_from",
        "valid_until",
        "revoked",
    }
)


class RegistryTrustConfigRefused(ValueError):
    """Fixed offline enrollment error; no keys, paths, or identities disclosed."""


def _limit_depth(raw: bytes) -> None:
    # Bound even the initial recursive JSON parser; bracket-like characters
    # inside (including escaped) quoted strings are not structure.
    depth = 0
    quoted = escaped = False
    for token in raw:
        if quoted:
            if escaped:
                escaped = False
            elif token == 92:  # backslash
                escaped = True
            elif token == 34:  # quote
                quoted = False
        elif token == 34:
            quoted = True
        elif token in (91, 123):  # [ or {
            depth += 1
            if depth > _MAX_CONFIG_DEPTH:
                raise RegistryTrustConfigRefused(
                    "public enrollment JSON exceeds the wire depth bound"
                )
        elif token in (93, 125):  # ] or }
            depth -= 1
            if depth < 0:
                raise RegistryTrustConfigRefused("public enrollment is not canonical JSON")


def _key(row: object) -> ReceiptKey:
    if not isinstance(row, dict) or row.keys() != _KEY_FIELDS:
        raise RegistryTrustConfigRefused("public enrollment key has unexpected fields")
    fields = cast(dict[str, object], row)
    role = fields["role"]
    subject, public_key, fingerprint = fields["subject"], fields["public_key"], fields["key_sha256"]
    purposes, revoked = fields["purposes"], fields["revoked"]
    if (
        not isinstance(role, str)
        or role not in (Role.OWNER.value, Role.REVIEWER.value)
        or not isinstance(subject, str)
        or not isinstance(public_key, str)
        or not isinstance(fingerprint, str)
        or type(revoked) is not bool
        or not isinstance(purposes, list)
        or not 1 <= len(purposes) <= len(ReceiptPurpose)
        or not all(isinstance(purpose, str) for purpose in purposes)
        or purposes != sorted(set(purposes))
    ):
        raise RegistryTrustConfigRefused("public enrollment key metadata is invalid")
    return ReceiptKey(
        actor=Actor(subject=subject, role=Role(role)),
        public_key=public_key,
        key_sha256=fingerprint,
        purposes=frozenset(ReceiptPurpose(purpose) for purpose in purposes),
        valid_from=_instant(fields["valid_from"]),
        valid_until=_instant(fields["valid_until"]),
        revoked=revoked,
    )


def parse_registry_trust_config(raw: bytes, *, expected_sha256: str) -> ReceiptTrust:
    """Validate protected explicit enrollment bytes against an independent pinned hash."""
    if (
        not isinstance(raw, bytes)
        or not 1 <= len(raw) <= _MAX_CONFIG_BYTES
        or not _sha(expected_sha256)
    ):
        raise RegistryTrustConfigRefused(
            "bounded public enrollment and an independent digest are required"
        )
    if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_sha256):
        raise RegistryTrustConfigRefused("public enrollment does not match the independent digest")
    _limit_depth(raw)
    try:
        doc = _read(
            raw
        )  # shares strict canonical/duplicate-key and numeric wire behavior with receipts
        if doc.keys() != {"schema", "keys"} or doc["schema"] != _SCHEMA:
            raise RegistryTrustConfigRefused("unsupported public enrollment schema")
        rows = doc["keys"]
        if not isinstance(rows, list) or not 1 <= len(rows) <= _MAX_KEYS:
            raise RegistryTrustConfigRefused("public enrollment must contain a bounded key list")
        keys = tuple(map(_key, rows))
        fingerprints = tuple(key.key_sha256 for key in keys)
        if fingerprints != tuple(sorted(fingerprints)):
            raise RegistryTrustConfigRefused("public enrollment keys must be in canonical order")
        return ReceiptTrust(keys=keys)
    except RegistryTrustConfigRefused:
        raise
    except (ValueError, TypeError, OverflowError):
        raise RegistryTrustConfigRefused(
            "canonical public receipt enrollment failed validation"
        ) from None
