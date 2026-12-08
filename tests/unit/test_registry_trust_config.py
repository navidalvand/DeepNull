"""Synthetic public enrollment and ephemeral Ed25519 signatures only."""

import hashlib
import json
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from test_signed_receipts import _AT, _SIGNED, _envelope, _signature, _statement
from test_signed_receipts import signers as signers

from deepnull.clock import utc_iso
from deepnull.models.registry_policy import Role
from deepnull.operations.registry_trust_config import (
    RegistryTrustConfigRefused,
    parse_registry_trust_config,
)
from deepnull.operations.signed_receipts import (
    ReceiptPurpose,
    ReceiptRefused,
    ReceiptTrust,
    canonical_statement,
    verify_receipt,
)


def _hash(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "ascii"
    )


def _key_rows(trust: ReceiptTrust) -> list[dict[str, Any]]:
    return [
        {
            "key_sha256": key.key_sha256,
            "public_key": key.public_key,
            "subject": key.actor.subject,
            "role": key.actor.role.value,
            "purposes": sorted(purpose.value for purpose in key.purposes),
            "valid_from": utc_iso(key.valid_from),
            "valid_until": utc_iso(key.valid_until),
            "revoked": key.revoked,
        }
        for key in sorted(trust.keys, key=lambda k: k.key_sha256)
    ]


def _doc(rows: list[dict[str, Any]]) -> bytes:
    return _json({"schema": "deepnull.registry-receipt-trust.v1", "keys": rows})


def _parse(raw: bytes) -> ReceiptTrust:
    return parse_registry_trust_config(raw, expected_sha256=_hash(raw))


@pytest.mark.parametrize("purpose", list(ReceiptPurpose))
def test_exact_pinned_public_enrollment_resolves_genuine_ephemeral_signatures(
    signers: tuple[Path, Path, ReceiptTrust], purpose: ReceiptPurpose
) -> None:
    owner, reviewer, original = signers
    trust = _parse(_doc(_key_rows(original)))
    assert sorted(trust.keys, key=lambda k: k.key_sha256) == sorted(
        original.keys, key=lambda k: k.key_sha256
    )
    index = 0 if purpose.role is Role.OWNER else 1
    statement = _statement(purpose)
    signature = _signature(
        (owner, reviewer)[index], purpose.value, canonical_statement(statement, purpose)
    )
    raw = _json(_envelope(statement, original.keys[index], signature))
    verified = verify_receipt(raw, expected_sha256=_hash(raw), purpose=purpose, trust=trust, at=_AT)
    assert verified.actor == original.keys[index].actor


def test_expected_digest_is_independent_not_taken_from_document(
    signers: tuple[Path, Path, ReceiptTrust],
) -> None:
    rows = _key_rows(signers[2])
    valid = _doc(rows)
    rows[0]["revoked"] = True
    changed = _doc(rows)
    for wrong in ("", "A" * 64, "0" * 63):
        with pytest.raises(RegistryTrustConfigRefused, match="independent digest"):
            parse_registry_trust_config(valid, expected_sha256=wrong)
    with pytest.raises(RegistryTrustConfigRefused, match="does not match"):
        parse_registry_trust_config(changed, expected_sha256=_hash(valid))
    injected = _json(
        {
            "schema": "deepnull.registry-receipt-trust.v1",
            "keys": rows,
            "expected_sha256": _hash(valid),
        }
    )
    with pytest.raises(RegistryTrustConfigRefused, match="schema"):
        _parse(injected)


def test_exact_validity_and_revocation_are_inherited_from_receipt_trust(
    signers: tuple[Path, Path, ReceiptTrust],
) -> None:
    _, _, original = signers
    rows = _key_rows(original)
    row = next(item for item in rows if item["role"] == "OWNER")
    row["valid_from"] = utc_iso(_SIGNED)
    row["valid_until"] = utc_iso(_AT)
    active = _parse(_doc(rows))
    fingerprint = original.keys[0].key_sha256
    assert (
        active.resolve(fingerprint, ReceiptPurpose.PREREGISTER, _SIGNED).actor
        == original.keys[0].actor
    )
    for outside in (_SIGNED - timedelta(microseconds=1), _AT):
        with pytest.raises(ReceiptRefused, match="not authorized"):
            active.resolve(fingerprint, ReceiptPurpose.PREREGISTER, outside)
    with pytest.raises(ReceiptRefused, match="not authorized"):
        active.resolve(fingerprint, ReceiptPurpose.HOLDOUT_REVIEW, _SIGNED)
    row["revoked"] = True
    revoked = _parse(_doc(rows))
    assert next(key for key in revoked.keys if key.key_sha256 == fingerprint).revoked
    with pytest.raises(ReceiptRefused, match="not authorized"):
        revoked.resolve(fingerprint, ReceiptPurpose.PREREGISTER, _SIGNED)


@pytest.mark.parametrize("alias", ["subject", "public-key", "fingerprint", "sorted-duplicate"])
def test_owner_reviewer_aliases_and_duplicate_key_enrollments_fail_closed(
    signers: tuple[Path, Path, ReceiptTrust], alias: str
) -> None:
    rows = _key_rows(signers[2])
    first, second = rows
    match alias:
        case "subject":
            second["subject"] = first["subject"]
        case "public-key":
            second["public_key"] = first["public_key"]
        case "fingerprint":
            second["public_key"] = first["public_key"]
            second["key_sha256"] = first["key_sha256"]
        case "sorted-duplicate":
            rows.insert(1, dict(first))
    with pytest.raises(RegistryTrustConfigRefused, match="failed validation"):
        _parse(_doc(rows))


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("role", "OPERATOR"),
        ("role", "ENGINEER"),
        ("role", "owner"),
        ("subject", "Display User"),
        ("subject", ["owner"]),
        ("subject", "synthetic.*"),
        # Build the hostile marker at runtime; it intentionally contains no key bytes.
        ("public_key", "".join(("-----BEGIN OPENSSH ", "PRIVATE KEY-----"))),
        ("public_key", "ssh-rsa AAAA"),
        ("public_key", "ssh-ed25519-cert-v01@openssh.com AAAA"),
        ("public_key", "ssh-ed25519 zzzz opaque-comment"),
        ("key_sha256", "a" * 64),
        ("key_sha256", "B" * 64),
        ("valid_from", "2026-08-14T12:00:00+00:00"),
        ("valid_from", "2026-08-14T12:00:00.0Z"),
        ("valid_from", "2026-08-14T12:00:00-03:00"),
        ("valid_from", "2026-08-32T12:00:00Z"),
        ("valid_from", "2026-09-10T12:00:00Z"),
        ("valid_until", "2026-08-13T12:00:00Z"),
        ("revoked", 0),
        ("revoked", "false"),
        ("purposes", []),
        ("purposes", "deepnull.owner-preregistration.v1"),
        ("purposes", [True]),
        ("purposes", ["deepnull.owner-preregistration.v1"] * 2),
        ("purposes", ["deepnull.owner-preregistration.v1", "deepnull.owner-approval-receipt.v1"]),
        ("purposes", ["deepnull.locked-holdout-review.v1"]),  # reviewer purpose not owner
        ("purposes", ["deepnull.registry-activate.v1"]),
        ("private_key", "synthetic-should-not-be-reflected"),
        ("role_claim", "OWNER"),
    ],
)
def test_exact_public_key_roles_time_purposes_and_fields(
    signers: tuple[Path, Path, ReceiptTrust], field: str, invalid: object
) -> None:
    rows = _key_rows(signers[2])
    owner = next(item for item in rows if item["role"] == "OWNER")
    owner[field] = invalid
    with pytest.raises(RegistryTrustConfigRefused) as exc:
        _parse(_doc(rows))
    assert "should-not-be-reflected" not in str(exc.value)
    assert signers[2].keys[0].public_key not in str(exc.value)


@pytest.mark.parametrize(
    ("change", "diagnostic"),
    [
        (lambda raw: b" " + raw, "failed validation"),
        (lambda raw: raw + b"\n", "failed validation"),
        (lambda raw: b'{"schema":"duplicate",' + raw[1:], "failed validation"),
        (
            lambda raw: raw.replace(b'"revoked":false', b'"revoked":false,"revoked":false', 1),
            "failed validation",
        ),
        (lambda raw: raw.replace(b'"revoked":false', b'"revoked":0e0', 1), "failed validation"),
        (lambda raw: raw.replace(b"trust.v1", b"trust.v2"), "unsupported"),
        (lambda raw: raw.replace(b'"keys"', b'"new_keys"', 1), "unsupported"),
        (lambda raw: b"\xfe" + raw, "failed validation"),
        (lambda _: b"[" * 5500 + b"]" * 5500, "depth"),
        (lambda _: b"]", "canonical JSON"),
        (lambda _: b"x" * (24 * 1024 + 1), "bounded"),
        (lambda _: b"", "bounded"),
    ],
)
def test_wire_length_depth_canonical_encoding_and_exact_schema(
    signers: tuple[Path, Path, ReceiptTrust], change: Callable[[bytes], bytes], diagnostic: str
) -> None:
    with pytest.raises(RegistryTrustConfigRefused, match=diagnostic):
        _parse(change(_doc(_key_rows(signers[2]))))


def test_key_limit_and_canonical_array_order(signers: tuple[Path, Path, ReceiptTrust]) -> None:
    rows = _key_rows(signers[2])
    with pytest.raises(RegistryTrustConfigRefused, match="canonical order"):
        _parse(_doc(list(reversed(rows))))
    with pytest.raises(RegistryTrustConfigRefused, match="bounded key list"):
        _parse(_doc(rows * 17))
    with pytest.raises(RegistryTrustConfigRefused, match="bounded key list"):
        _parse(_doc([]))
