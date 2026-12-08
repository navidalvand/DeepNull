"""Synthetic signature tests; OpenSSH keys are generated privately and discarded."""

import base64
import hashlib
import json
import os
import subprocess
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from deepnull.models.registry_policy import Actor, Role
from deepnull.operations import signed_receipts as receipts
from deepnull.operations.signed_receipts import (
    ReceiptKey,
    ReceiptPurpose,
    ReceiptRefused,
    ReceiptTrust,
    VerifiedReceipt,
    canonical_statement,
    key_fingerprint,
    verify_receipt,
)

_KEYGEN = Path("/usr/bin/ssh-keygen")
_SIGNED = datetime(2026, 8, 14, 12, 0, 0, tzinfo=UTC)
_AT = _SIGNED + timedelta(hours=1)


def _json(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=True, sort_keys=True).encode(
        "ascii"
    )


def _hash(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _statement(purpose: ReceiptPurpose) -> dict[str, object]:
    fields: dict[str, object] = {"schema": purpose.value, "signed_at": "2026-08-14T12:00:00Z"}
    match purpose:
        case ReceiptPurpose.PREREGISTER:
            return fields | {
                "asset_id": "GOLD_18K_IRR_PER_GRAM",
                "horizon_minutes": 60,
                "grid_minutes": 30,
                "track": "MARKET_ONLY",
                "dataset_sha256": "1" * 64,
                "split_sha256": "2" * 64,
                "acceptance_sha256": "3" * 64,
                "min_eligible_sessions": 30,
                "min_nonoverlapping_matured": 200,
            }
        case ReceiptPurpose.APPROVE:
            return fields | {"bundle_sha256": "1" * 64, "prospective_sha256": "2" * 64}
        case _:
            fields |= {
                "bundle_sha256": "1" * 64,
                "report_sha256": "2" * 64,
                "input_sha256": "3" * 64,
                "passed": True,
                "created_at": "2026-08-14T11:00:00.123456Z",
            }
            if purpose is ReceiptPurpose.HOLDOUT_REVIEW:
                fields |= {
                    "access_id": "d271f55c-af03-4a6f-bab4-b81a42ef3878",
                    "holdout_cohort_sha256": "4" * 64,
                }
            return fields


@pytest.fixture(scope="module")
def signers() -> Iterator[tuple[Path, Path, ReceiptTrust]]:
    if not _KEYGEN.is_file():
        pytest.skip("optional protected OpenSSH ssh-keygen unavailable")
    with TemporaryDirectory(prefix="deepnull-synthetic-signers-", dir="/tmp") as directory:
        root = Path(directory)
        roles = (Role.OWNER, Role.REVIEWER)
        keys: list[ReceiptKey] = []
        paths: list[Path] = []
        for index, role in enumerate(roles):
            path = root / f"synthetic-{index}"
            subprocess.run(
                [str(_KEYGEN), "-q", "-t", "ed25519", "-N", "", "-f", str(path)],
                env={"HOME": directory, "LC_ALL": "C"},
                cwd=root,
                capture_output=True,
                check=True,
                timeout=3,
            )
            parts = path.with_suffix(".pub").read_text(encoding="ascii").split()
            public_key = " ".join(parts[:2])
            keys.append(
                ReceiptKey(
                    actor=Actor(subject=f"test.synthetic.{index}", role=role),
                    public_key=public_key,
                    key_sha256=key_fingerprint(public_key),
                    purposes=frozenset(
                        purpose for purpose in ReceiptPurpose if purpose.role is role
                    ),
                    valid_from=_SIGNED - timedelta(days=1),
                    valid_until=_SIGNED + timedelta(days=1),
                )
            )
            paths.append(path)
        yield paths[0], paths[1], ReceiptTrust(keys=tuple(keys))


def _signature(path: Path, namespace: str, message: bytes) -> str:
    signature = subprocess.run(
        [str(_KEYGEN), "-Y", "sign", "-f", str(path), "-n", namespace],
        env={"HOME": str(path.parent), "LC_ALL": "C"},
        cwd=path.parent,
        input=message,
        capture_output=True,
        timeout=3,
        check=True,
    ).stdout.decode("ascii")
    lines = signature.strip().splitlines()
    assert lines[0] == "-----BEGIN SSH SIGNATURE-----"
    assert lines[-1] == "-----END SSH SIGNATURE-----"
    return "".join(lines[1:-1])


def _envelope(
    statement: Mapping[str, object], key: ReceiptKey, signature: str = "WA=="
) -> dict[str, object]:
    return {
        "schema": "deepnull.signed-receipt.v1",
        "key_sha256": key.key_sha256,
        "signature": signature,
        "statement": dict(statement),
    }


def _check(raw: bytes, purpose: ReceiptPurpose, trust: ReceiptTrust) -> VerifiedReceipt:
    return verify_receipt(raw, expected_sha256=_hash(raw), purpose=purpose, trust=trust, at=_AT)


@pytest.mark.parametrize("purpose", list(ReceiptPurpose))
def test_verifies_actual_ssh_ed25519_for_each_purpose_and_returns_only_trusted_actor(
    signers: tuple[Path, Path, ReceiptTrust], purpose: ReceiptPurpose
) -> None:
    owner, reviewer, trust = signers
    selected = 0 if purpose.role is Role.OWNER else 1
    statement = _statement(purpose)
    normalized = canonical_statement(statement, purpose)
    assert normalized == _json(statement)
    signature = _signature((owner, reviewer)[selected], purpose.value, normalized)
    payload = _json(_envelope(statement, trust.keys[selected], signature))
    result = _check(payload, purpose, trust)
    assert result.receipt_sha256 == _hash(payload)
    assert result.key_sha256 == trust.keys[selected].key_sha256
    assert result.actor == trust.keys[selected].actor
    assert result.signed_at == _SIGNED and result.statement == statement
    assert result.purpose is purpose
    with pytest.raises(TypeError):
        result.statement["signed_at"] = "2026-08-15T12:00:00Z"


@pytest.mark.parametrize("variant", ["signed-content", "wrong-key", "namespace", "bytes"])
def test_tampering_is_refused_even_when_outer_digest_is_recomputed(
    signers: tuple[Path, Path, ReceiptTrust], variant: str
) -> None:
    owner, reviewer, trust = signers
    purpose = ReceiptPurpose.APPROVE
    fields = _statement(purpose)
    signature = _signature(
        reviewer if variant == "wrong-key" else owner,
        ReceiptPurpose.PREREGISTER.value if variant == "namespace" else purpose.value,
        canonical_statement(fields, purpose),
    )
    if variant == "signed-content":
        fields["bundle_sha256"] = "a" * 64
    elif variant == "bytes":
        data = bytearray(base64.b64decode(signature))
        data[-1] ^= 1
        signature = base64.b64encode(data).decode("ascii")
    with pytest.raises(ReceiptRefused, match="signature failed"):
        _check(_json(_envelope(fields, trust.keys[0], signature)), purpose, trust)


def test_sha_expected_purpose_and_signed_time_must_match_trusted_context(
    signers: tuple[Path, Path, ReceiptTrust],
) -> None:
    _, reviewer, trust = signers
    purpose = ReceiptPurpose.PROSPECTIVE_REVIEW
    fields = _statement(purpose)
    signature = _signature(reviewer, purpose.value, canonical_statement(fields, purpose))
    payload = _json(_envelope(fields, trust.keys[1], signature))
    with pytest.raises(ReceiptRefused, match="expected digest"):
        verify_receipt(payload, expected_sha256="1" * 64, purpose=purpose, trust=trust, at=_AT)
    with pytest.raises(ReceiptRefused, match="purpose"):
        _check(payload, ReceiptPurpose.HOLDOUT_REVIEW, trust)
    with pytest.raises(ReceiptRefused, match="future"):
        verify_receipt(
            payload,
            expected_sha256=_hash(payload),
            purpose=purpose,
            trust=trust,
            at=_SIGNED - timedelta(microseconds=1),
        )
    assert (
        verify_receipt(
            payload,
            expected_sha256=_hash(payload),
            purpose=purpose,
            trust=trust,
            at=_SIGNED + timedelta(days=3),
        ).actor
        == trust.keys[1].actor
    )  # Expiry affects signing time, not historical verification.


@pytest.mark.parametrize("variant", ["revoked", "future-start", "end-exclusive", "unknown-key"])
def test_revocation_exact_validity_and_role_are_enforced(
    signers: tuple[Path, Path, ReceiptTrust], variant: str
) -> None:
    _, reviewer, trust = signers
    purpose = ReceiptPurpose.PROSPECTIVE_REVIEW
    fields = _statement(purpose)
    signature = _signature(reviewer, purpose.value, canonical_statement(fields, purpose))
    owner_enrollment, reviewer_enrollment = trust.keys
    payload = _json(_envelope(fields, reviewer_enrollment, signature))
    if variant == "revoked":
        enrollments = (owner_enrollment, replace(reviewer_enrollment, revoked=True))
    elif variant == "future-start":
        enrollments = (
            owner_enrollment,
            replace(reviewer_enrollment, valid_from=_SIGNED + timedelta(microseconds=1)),
        )
    elif variant == "end-exclusive":
        enrollments = (owner_enrollment, replace(reviewer_enrollment, valid_until=_SIGNED))
    else:
        enrollments = (owner_enrollment,)
    with pytest.raises(ReceiptRefused, match="signer is not authorized"):
        _check(payload, purpose, ReceiptTrust(keys=enrollments))


def test_conflicting_signers_fail_before_receipt_consumption(
    signers: tuple[Path, Path, ReceiptTrust],
) -> None:
    _, _, trust = signers
    owner, reviewer = trust.keys
    with pytest.raises(ReceiptRefused, match="independent"):
        ReceiptTrust(keys=(owner, owner))
    with pytest.raises(ReceiptRefused, match="independent"):
        ReceiptTrust(
            keys=(
                owner,
                replace(reviewer, actor=replace(reviewer.actor, subject=owner.actor.subject)),
            )
        )
    with pytest.raises(ReceiptRefused, match="independent"):
        ReceiptTrust(
            keys=(
                owner,
                replace(reviewer, public_key=owner.public_key, key_sha256=owner.key_sha256),
            )
        )
    with pytest.raises(ReceiptRefused, match="enrollment"):
        replace(owner, purposes=frozenset({ReceiptPurpose.HOLDOUT_REVIEW}))
    with pytest.raises(ReceiptRefused, match="enrollment"):
        replace(owner, key_sha256="0" * 64)
    with pytest.raises(ReceiptRefused, match="key set"):
        ReceiptTrust(keys=())
    with pytest.raises(ReceiptRefused, match="invalid encoded"):
        key_fingerprint(owner.public_key + " untrusted-comment")
    with pytest.raises(ReceiptRefused, match="Ed25519"):
        key_fingerprint("ssh-rsa AAAA")


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("signed_at", "2026-08-14T12:00:00+00:00"),
        ("signed_at", "2026-08-14T12:00:00.0Z"),
        ("signed_at", "2026-13-14T12:00:00Z"),
        ("signed_at", 123),
        ("track", "PUBLISHED"),
        ("horizon_minutes", 61),
        ("asset_id", "XAUUSD"),
        ("grid_minutes", "30"),
        ("grid_minutes", True),
        ("min_eligible_sessions", 29),
        ("min_nonoverlapping_matured", 199),
        ("min_nonoverlapping_matured", (1 << 63)),
        ("acceptance_sha256", "A" * 64),
        ("role", "OWNER"),
        ("subject", "test.synthetic.0"),
    ],
)
def test_preregistration_strict_shape(field: str, invalid: object) -> None:
    purpose = ReceiptPurpose.PREREGISTER
    with pytest.raises(ReceiptRefused):
        canonical_statement(_statement(purpose) | {field: invalid}, purpose)


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("passed", 1),
        ("created_at", "2026-08-14T13:00:00Z"),
        ("access_id", "00000000-0000-0000-0000-000000000000"),
        ("access_id", "D271F55C-AF03-4A6F-BAB4-B81A42EF3878"),
        ("access_id", "g271f55c-af03-4a6f-bab4-b81a42ef3878"),
        ("holdout_cohort_sha256", "derived-later"),
    ],
)
def test_holdout_binds_exact_access_verdict_and_review_chronology(
    field: str, invalid: object
) -> None:
    purpose = ReceiptPurpose.HOLDOUT_REVIEW
    with pytest.raises(ReceiptRefused):
        canonical_statement(_statement(purpose) | {field: invalid}, purpose)
    # Negative verdicts can be authentic, but not be mistaken for admission.
    assert b'"passed":false' in canonical_statement(
        _statement(purpose) | {"passed": False}, purpose
    )


@pytest.mark.parametrize(
    ("mutate", "error"),
    [
        (lambda data: b" " + data, "not canonical"),
        (lambda data: data[:-1] + b',"statement":{}}', "unique"),
        (lambda data: data[:-2] + b',"signed_at":"duplicate"}}', "unique"),
        (lambda data: data.replace(b":60,", b":60.0,"), "non-integer"),
        (lambda data: data.replace(b":60,", b":6e1,"), "non-integer"),
        (lambda data: data.replace(b":60,", b":NaN,"), "non-integer"),
        (lambda data: data.replace(b":60,", b":18446744073709551616,"), "bounds"),
        (lambda data: data[:-1], "not canonical"),
        (
            lambda data: _json(json.loads(data) | {"statement": []}),
            "invalid private receipt statement",
        ),
        (lambda data: _json(json.loads(data) | {"role": "OWNER"}), "private receipt envelope"),
        (lambda data: data + b"\x00", "not canonical"),
        (lambda data: b"\xff" + data, "not canonical"),
        (lambda _: b"[" * 1500 + b"]" * 1500, "not canonical"),
        (lambda _: b"[]", "not canonical"),
        (lambda _: b"x" * 8193, "bounded receipt"),
    ],
)
def test_malformed_envelopes_fail_before_external_verification(
    signers: tuple[Path, Path, ReceiptTrust],
    mutate: Callable[[bytes], bytes],
    error: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, trust = signers
    purpose = ReceiptPurpose.PREREGISTER
    monkeypatch.setattr(receipts, "_verify_signature", lambda **KW: pytest.fail(str(KW.keys())))
    with pytest.raises(ReceiptRefused, match=error):
        _check(mutate(_json(_envelope(_statement(purpose), trust.keys[0]))), purpose, trust)


def test_missing_or_unprotected_verifier_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(receipts, "_VERIFIER", Path("/usr/bin/deepnull-test-binary-not-installed"))
    with pytest.raises(ReceiptRefused, match="protected host receipt verifier"):
        receipts._protected_host_verifier()
    replacement = tmp_path / "binary"
    replacement.write_bytes(b"not an authorized verifier")
    replacement.chmod(0o777)
    monkeypatch.setattr(receipts, "_VERIFIER", replacement)
    with pytest.raises(ReceiptRefused, match="protected host receipt verifier"):
        receipts._protected_host_verifier()


def test_protected_adapter_timeout_sanitizes_failure(
    signers: tuple[Path, Path, ReceiptTrust], monkeypatch: pytest.MonkeyPatch
) -> None:
    owner, _, trust = signers
    purpose = ReceiptPurpose.APPROVE
    statement = _statement(purpose)
    signature = _signature(owner, purpose.value, canonical_statement(statement, purpose))
    payload = _json(_envelope(statement, trust.keys[0], signature))

    def timeout(*_: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        assert kwargs["timeout"] == 3.0
        raise subprocess.TimeoutExpired("do-not-expose-this-internal-path", 3)

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(ReceiptRefused, match=r"^protected host receipt verifier is unavailable$"):
        _check(payload, purpose, trust)


@pytest.mark.parametrize("signature", ["not base64", "TR==", "WA==", "YQ" * 1400])
def test_signature_format_is_bounded_and_canonical(
    signers: tuple[Path, Path, ReceiptTrust], signature: str
) -> None:
    _, _, trust = signers
    purpose = ReceiptPurpose.APPROVE
    payload = _json(_envelope(_statement(purpose), trust.keys[0], signature))
    with pytest.raises(ReceiptRefused, match=r"(encoded receipt material|expected a version-one)"):
        _check(payload, purpose, trust)


def test_receipt_requires_a_trusted_verification_time(
    signers: tuple[Path, Path, ReceiptTrust],
) -> None:
    _, _, trust = signers
    purpose = ReceiptPurpose.APPROVE
    payload = _json(_envelope(_statement(purpose), trust.keys[0]))
    with pytest.raises(ReceiptRefused, match="trusted UTC instant"):
        verify_receipt(
            payload,
            expected_sha256=_hash(payload),
            purpose=purpose,
            trust=trust,
            at=_AT.replace(tzinfo=None),
        )


def test_verifier_inputs_are_sealed_and_released() -> None:
    with receipts._anonymous_input("synthetic-seal-test", b"public material only") as fd:
        assert os.read(fd, 100) == b"public material only"
        with pytest.raises(OSError):
            os.pwrite(fd, b"tampering", 0)
        with pytest.raises(OSError):
            os.ftruncate(fd, 0)
    with pytest.raises(OSError):
        os.fstat(fd)


def test_verifier_does_not_trust_a_different_unprivileged_path_owner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    replacement = tmp_path / "other-user-executable"
    replacement.write_bytes(b"not a host-controlled executable")
    replacement.chmod(0o755)
    owner = replacement.stat().st_uid
    if owner == 0:
        pytest.skip("regression uses an unprivileged worktree owner")
    monkeypatch.setattr(receipts, "_VERIFIER", replacement)
    monkeypatch.setattr(os, "geteuid", lambda: owner + 1)
    monkeypatch.setattr(os, "access", lambda *a, **kw: False)
    with pytest.raises(ReceiptRefused, match="protected host receipt verifier"):
        receipts._protected_host_verifier()
