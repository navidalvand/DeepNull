"""Exercise the explicit audit CLI against verifier-owned synthetic test inputs only."""

import json
import os
import stat
from collections.abc import Callable
from pathlib import Path
from shutil import copytree
from typing import Any

import pytest
from test_registry_audit import _Context
from test_registry_audit import context as context
from test_registry_rehydrate import _hash
from test_registry_rehydrate import case as case
from test_registry_rehydrate import signers as signers
from test_registry_sidecars import evidence_store as evidence_store

from deepnull import cli, storage
from deepnull.clock import utc_iso
from deepnull.operations import registry_audit, rollback_preflight


def _json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "ascii"
    )


def _member(root: Path, name: str, raw: bytes) -> Path:
    target = root / name
    if target.exists():
        target.chmod(0o600)
    target.write_bytes(raw)
    target.chmod(0o440)
    return target


def _command(context: _Context) -> list[str]:
    return [
        "registry",
        "audit-sidecars",
        "--bundle",
        context.preflight.requested_bundle_sha256,
        "--expect-generation",
        str(context.store.snapshot.pointer_generation),
    ]


@pytest.fixture
def carrier(tmp_path: Path, context: _Context, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Use actual held-FD reads; simulate trusted system ancestors above pytest's root only."""
    host = tmp_path / "synthetic-admin"
    host.mkdir(mode=0o750)
    host.chmod(0o750)
    inputs = context.inputs
    info = inputs.prospective
    _member(
        host,
        "carrier.json",
        _json(
            {
                "schema": "deepnull.registry-audit-carrier.v1",
                "evidence_root": str(inputs.evidence_root),
                "preregistration_receipt_sha256": inputs.preregistration_receipt_sha256,
                "prospective": {
                    "shadow_ledger_sha256": info.shadow_ledger_sha256,
                    "first_origin": utc_iso(info.first_origin),
                    "last_matured_origin": utc_iso(info.last_matured_origin),
                    "eligible_sessions": info.eligible_sessions,
                    "eligible_origins": info.eligible_origins,
                    "matured": info.matured,
                    "nonoverlapping_matured": info.nonoverlapping_matured,
                },
            }
        ),
    )
    _member(host, "current-trust.sha256", f"{inputs.expected_trust_sha256}\n".encode("ascii"))
    _member(host, "public-trust.json", inputs.public_trust_bytes)
    _member(host, "frozen-split.json", inputs.frozen_split_bytes)

    monkeypatch.setattr(cli, "_REGISTRY_AUDIT_CARRIER", host)
    monkeypatch.setattr(storage, "make_engine", lambda *_a, **_kw: context.engine)
    monkeypatch.setattr(
        rollback_preflight, "inspect_registry_rollback", lambda *_a, **_kw: context.preflight
    )
    owner = os.geteuid()
    monkeypatch.setattr(cli, "_REGISTRY_AUDIT_ADMIN_UID", owner)
    ancestors = {(_dir.stat().st_dev, _dir.stat().st_ino) for _dir in tmp_path.parents}
    original_fstat = os.fstat

    def substitute_system_protection(fd: int) -> os.stat_result:
        f = original_fstat(fd)
        if (f.st_dev, f.st_ino) not in ancestors:
            return f
        # This is deliberately limited to the preexisting shared ancestors;
        # the configured carrier, its test parents, and all member checks are physical.
        values = list(f)
        values[stat.ST_UID] = owner
        values[stat.ST_MODE] = f.st_mode & ~0o022
        return os.stat_result(values)

    monkeypatch.setattr(os, "fstat", substitute_system_protection)
    monkeypatch.setenv("DEEPNULL_MODE", "COLLECT_ONLY")
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "false")
    monkeypatch.setenv("DEEPNULL_PROFILE", "staging")
    monkeypatch.setenv(
        "DEEPNULL_DATABASE_URL",
        "postgresql+psycopg://deepnull_migrate@127.0.0.1:1/deepnull_collectcheck_mock_only",
    )
    return host


def test_exact_cli_runs_real_offline_signatures_with_protected_synthetic_carrier(
    carrier: Path,
    context: _Context,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    picked: list[bool] = []

    def bridge(url: str, *, dedicated: bool):
        assert "127.0.0.1:1" in url
        picked.append(dedicated)
        return context.engine

    monkeypatch.setattr(storage, "make_engine", bridge)
    monkeypatch.setenv("DEEPNULL_REGISTRY_AUDIT_CARRIER", "/arbitrary/environment/override")
    monkeypatch.setenv("DEEPNULL_REGISTRY_TRUST_SHA256", "a" * 64)
    before = {path.name for path in carrier.iterdir()}
    assert cli.main(_command(context)) == 0
    capture = capsys.readouterr()
    result = json.loads(capture.out)
    assert not capture.err and picked == [True]
    assert result["mode"] == "READ_ONLY_OFFLINE_AUDIT"
    assert result["status"] == "REPLAY_VERIFIED_OFFLINE"
    assert result["replayed_head_sha256"] == context.store.snapshot.approved_head_sha256
    assert result["frozen_split_sha256"] == context.store.snapshot.catalog.split_sha256
    assert (
        result["changed"]
        is result["publication_mode_changed"]
        is result["rollback_authorized"]
        is False
    )
    assert "UNVERIFIED_HOLDOUT_UNLOCK_AUTHORIZATION" in result["blockers"]
    assert "NO_FRESH_VERIFIED_BUNDLE_HEALTH" in result["blockers"]
    assert str(carrier) not in capture.out
    assert context.inputs.expected_trust_sha256 not in capture.out
    assert "127.0.0.1" not in capture.out
    assert {path.name for path in carrier.iterdir()} == before


def test_blocked_preflight_returns_nonzero_with_safe_read_only_json(
    carrier: Path,
    context: _Context,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from dataclasses import replace

    monkeypatch.setattr(storage, "make_engine", lambda *_a, **_kw: context.engine)
    monkeypatch.setattr(
        rollback_preflight,
        "inspect_registry_rollback",
        lambda *_a, **_kw: replace(context.preflight, status="GENERATION_MISMATCH"),
    )
    monkeypatch.setattr(cli, "_REGISTRY_AUDIT_CARRIER", carrier.parent / "missing-carrier")
    monkeypatch.setattr(
        cli, "_load_registry_audit_inputs", lambda: pytest.fail("ineligible preview opened carrier")
    )
    assert cli.main(_command(context)) == 2
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "PREFLIGHT_BLOCKED"
    assert payload["preflight_status"] == "GENERATION_MISMATCH"
    assert payload["replayed_head_sha256"] is None
    assert not payload["rollback_authorized"] and not captured.err


@pytest.mark.parametrize(
    "unsafe",
    [
        "missing",
        "absolute-symlink",
        "ancestor-symlink",
        "directory-mode",
        "parent-writable",
        "public-mode",
        "member-symlink",
        "hardlink",
        "fifo",
        "larger",
        "wrong-mode-pin",
        "missing-pin",
    ],
)
def test_unsafe_admin_carrier_is_refused_before_any_sidecar_audit(
    carrier: Path,
    context: _Context,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    unsafe: str,
) -> None:
    monkeypatch.setattr(
        registry_audit,
        "audit_registry_rollback",
        lambda *_a, **_kw: pytest.fail("unsafe carrier reached sidecar audit"),
    )
    member = carrier / "carrier.json"
    match unsafe:
        case "missing":
            monkeypatch.setattr(cli, "_REGISTRY_AUDIT_CARRIER", carrier.parent / "missing")
        case "absolute-symlink":
            alias = carrier.parent / "alias"
            alias.symlink_to(carrier, target_is_directory=True)
            monkeypatch.setattr(cli, "_REGISTRY_AUDIT_CARRIER", alias)
        case "ancestor-symlink":
            alias = carrier.parent / "alias"
            alias.symlink_to(carrier.parent, target_is_directory=True)
            monkeypatch.setattr(cli, "_REGISTRY_AUDIT_CARRIER", alias / carrier.name)
        case "directory-mode":
            carrier.chmod(0o755)
        case "parent-writable":
            carrier.parent.chmod(0o777)
        case "public-mode":
            member.chmod(0o444)
        case "member-symlink":
            member.rename(carrier / "outside-member.json")
            member.symlink_to(carrier / "outside-member.json")
        case "hardlink":
            (carrier / "outside-member.json").hardlink_to(member)
        case "fifo":
            member.unlink()
            os.mkfifo(member, mode=0o440)
        case "larger":
            _member(carrier, "carrier.json", b"x" * 4097)
        case "wrong-mode-pin":
            (carrier / "current-trust.sha256").chmod(0o640)
        case "missing-pin":
            (carrier / "current-trust.sha256").unlink()
    try:
        assert cli.main(_command(context)) == 2
        captured = capsys.readouterr()
        assert not captured.out and "registry audit" in captured.err
        assert str(carrier) not in captured.err
    finally:
        if unsafe == "parent-writable":
            carrier.parent.chmod(0o700)


@pytest.mark.parametrize(
    "edit",
    [
        lambda plan: plan.update(evidence_root="relative/root"),
        lambda plan: plan.update(evidence_root="/tmp/../escapes"),
        lambda plan: plan.update(evidence_root="/"),
        lambda plan: plan.update(trust_pin="misleading-local-authority"),
        lambda plan: plan.update(preregistration_receipt_sha256="not-a-sha"),
        lambda plan: plan["prospective"].update(eligible_sessions=True),
        lambda plan: plan["prospective"].update(first_origin="2026-03-02T00:00:00+00:00"),
    ],
)
def test_invalid_carrier_geometry_and_untrusted_embedded_pins_are_denied(
    carrier: Path,
    context: _Context,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    edit: Callable[[dict[str, Any]], object],
) -> None:
    monkeypatch.setattr(
        registry_audit,
        "audit_registry_rollback",
        lambda *_a, **_kw: pytest.fail("invalid inputs reached sidecar audit"),
    )
    plan: dict[str, Any] = json.loads((carrier / "carrier.json").read_bytes())
    edit(plan)
    _member(carrier, "carrier.json", _json(plan))
    assert cli.main(_command(context)) == 2
    got = capsys.readouterr()
    assert not got.out and "registry audit" in got.err
    assert "misleading-local-authority" not in got.err


def test_named_member_replaced_at_open_is_refused_even_for_identical_bytes(
    carrier: Path,
    context: _Context,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    original = os.open
    swapped = False

    def race(path: str | bytes, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        nonlocal swapped
        if path == "carrier.json" and not swapped:
            swapped = True
            (carrier / "carrier.json").rename(carrier / "old-carrier")
            _member(carrier, "carrier.json", (carrier / "old-carrier").read_bytes())
        return original(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", race)
    monkeypatch.setattr(
        registry_audit,
        "audit_registry_rollback",
        lambda *_a, **_kw: pytest.fail("race reached audit"),
    )
    assert cli.main(_command(context)) == 2
    assert swapped and "changed during verified read" in capsys.readouterr().err


def test_independent_current_pin_cannot_be_substituted_by_old_or_modified_public_config(
    carrier: Path,
    context: _Context,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _member(carrier, "current-trust.sha256", ("a" * 64 + "\n").encode("ascii"))
    monkeypatch.setattr(storage, "make_engine", lambda *_a, **_kw: context.engine)
    assert cli.main(_command(context)) == 2
    output = capsys.readouterr()
    assert not output.out
    assert "trust or frozen split bytes did not verify" in output.err
    assert str(carrier) not in output.err


def test_fixture_profile_default_configuration_and_cli_flags_cannot_open_carrier(
    carrier: Path,
    context: _Context,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        cli, "_load_registry_audit_inputs", lambda: pytest.fail("unexpected carrier read")
    )
    assert cli.main(["config-check"]) == 0
    assert json.loads(capsys.readouterr().out) == {"mode": "COLLECT_ONLY", "fixture": False}
    with pytest.raises(SystemExit) as invalid:
        cli.main([*_command(context), "--trust-config", "untrusted-old-config.json"])
    assert invalid.value.code == 2
    capsys.readouterr()
    monkeypatch.setenv("DEEPNULL_PROFILE", "test")
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "true")
    assert cli.main(_command(context)) == 2
    assert "explicitly configured authentic migrator" in capsys.readouterr().err
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "false")
    monkeypatch.delenv("DEEPNULL_DATABASE_URL")
    assert cli.main(_command(context)) == 2
    assert "explicitly configured authentic migrator" in capsys.readouterr().err
    assert not (carrier / _hash(b"something")).exists()


@pytest.mark.parametrize("rotate", ["directory", "pin"])
def test_rotation_after_receipt_checks_cannot_emit_old_verified_trust(
    carrier: Path,
    context: _Context,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    rotate: str,
) -> None:
    original_audit = registry_audit.audit_registry_rollback

    def race(*args: object, **kwargs: object):
        result = original_audit(*args, **kwargs)  # type: ignore[arg-type]
        assert result.status == "REPLAY_VERIFIED_OFFLINE"
        if rotate == "directory":
            moved = carrier.with_name("retired-administrator-carrier")
            carrier.rename(moved)
            copytree(moved, carrier)
        else:
            _member(carrier, "current-trust.sha256", ("b" * 64 + "\n").encode("ascii"))
        return result

    monkeypatch.setattr(registry_audit, "audit_registry_rollback", race)
    assert cli.main(_command(context)) == 2
    got = capsys.readouterr()
    assert not got.out and "carrier or trust pin changed" in got.err
    assert str(carrier) not in got.err


def test_refused_protected_preflight_cannot_open_carrier(
    carrier: Path,
    context: _Context,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def wrong_role(*_a: object, **_kw: object):
        raise rollback_preflight.RollbackPreflightError(
            "rollback preflight requires the dedicated authentic migrator"
        )

    monkeypatch.setattr(rollback_preflight, "inspect_registry_rollback", wrong_role)
    monkeypatch.setattr(
        cli, "_load_registry_audit_inputs", lambda: pytest.fail("refused preflight opened carrier")
    )
    assert cli.main(_command(context)) == 2
    result = capsys.readouterr()
    assert not result.out and "dedicated authentic migrator" in result.err
    assert str(carrier) not in result.err
