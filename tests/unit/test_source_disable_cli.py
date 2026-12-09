"""Mock the source writer. Physical role and atomicity belong to PostgreSQL tests."""

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from types import ModuleType
from typing import Never

import pytest
from sqlalchemy import URL, make_url
from sqlalchemy.exc import OperationalError

from deepnull import cli, storage

_ENV = "DEEPNULL_SOURCE_OPS_DATABASE_URL"
_SECRET = "not-a-real-password-cli-only"
_DSN = f"postgresql+psycopg://deepnull_migrate:{_SECRET}@127.0.0.1/private_collect"
_SOURCE = "private-source.one"
_VERSION = "Opaque-V2:Unchanged"
_INCIDENT = "Incident:QA-private-abc123"
_DIGEST = "b" * 64
_RECORDED = datetime(2026, 12, 9, 17, 0, 0, 12000, tzinfo=UTC)
_ARGS = (
    "ops",
    "disable-source",
    "--source",
    _SOURCE,
    "--expect-config-version",
    _VERSION,
    "--reason",
    _INCIDENT,
    "--confirm",
)


class _SourceDisableError(ValueError):
    pass


class _SourceVersionMismatch(_SourceDisableError):
    pass


@dataclass(frozen=True)
class _Result:
    status: str = "DISABLED"
    source_id: str = _SOURCE
    config_version: str = _VERSION
    actor: str = "postgres:deepnull_migrate"
    event_sha256: str | None = _DIGEST
    recorded_at: datetime | None = _RECORDED
    changed: bool = True


def _forbidden(*args: object, **kwargs: object) -> Never:
    pytest.fail("must refuse before engine construction or writer")


@pytest.fixture
def isolated(monkeypatch: pytest.MonkeyPatch) -> Callable[[_Result | Exception], list[str]]:
    monkeypatch.setenv("DEEPNULL_PROFILE", "test")
    monkeypatch.setenv("DEEPNULL_MODE", "COLLECT_ONLY")
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "false")
    monkeypatch.setenv("DEEPNULL_API_REQUESTS_PER_MINUTE", "60")
    monkeypatch.setenv(
        "DEEPNULL_DATABASE_URL", "postgresql+psycopg://deepnull_worker@localhost/main"
    )
    monkeypatch.setenv(_ENV, _DSN)
    monkeypatch.setattr(storage, "make_engine", _forbidden)
    monkeypatch.setattr(cli, "public_probe", _forbidden)
    monkeypatch.setattr(cli, "load_catalog", _forbidden)

    writer = ModuleType("deepnull.operations.source_ops")
    writer.__dict__.update(
        SourceDisableError=_SourceDisableError,
        SourceVersionMismatch=_SourceVersionMismatch,
        disable_market_source=_forbidden,
    )
    monkeypatch.setitem(sys.modules, writer.__name__, writer)

    def install(value: _Result | Exception) -> list[str]:
        calls: list[str] = []

        class FakeEngine:
            def dispose(self) -> None:
                calls.append("dispose")

        engine = FakeEngine()

        def fake_engine(url: URL, *, dedicated: bool) -> FakeEngine:
            assert dedicated is True
            assert url == make_url(_DSN)
            calls.append("engine")
            return engine

        def fake_writer(bound: FakeEngine, **kwargs: object) -> _Result:
            assert bound is engine
            assert kwargs == {
                "source_id": _SOURCE,
                "expected_config_version": _VERSION,
                "reason_sha256": sha256(
                    b"deepnull.ops.disable-source\0" + _INCIDENT.encode("ascii")
                ).hexdigest(),
                "confirm": True,
            }
            calls.append("writer")
            if isinstance(value, Exception):
                raise value
            return value

        monkeypatch.setattr(storage, "make_engine", fake_engine)
        writer.__dict__["disable_market_source"] = fake_writer
        return calls

    return install


def test_source_disable_returns_only_its_audited_scope(
    isolated: Callable[[_Result | Exception], list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    calls = isolated(_Result())
    assert cli.main(list(_ARGS)) == 0
    receipt = capsys.readouterr()
    assert calls == ["engine", "writer", "dispose"]
    assert receipt.err == ""
    assert json.loads(receipt.out) == {
        "status": "DISABLED",
        "scope": "PRIVATE_SOURCE_DISABLE_ONLY",
        "source_id": _SOURCE,
        "config_version": _VERSION,
        "event_sha256": _DIGEST,
        "recorded_at": "2026-12-09T17:00:00.012000Z",
        "actor": "postgres:deepnull_migrate",
        "changed": True,
        "publication_mode_changed": False,
    }
    assert _INCIDENT not in receipt.out and _SECRET not in receipt.out
    assert sha256(_INCIDENT.encode()).hexdigest() not in receipt.out


def test_already_disabled_has_no_fabricated_new_audit_record(
    isolated: Callable[[_Result | Exception], list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    calls = isolated(
        _Result(status="ALREADY_DISABLED", changed=False, event_sha256=None, recorded_at=None)
    )
    assert cli.main(list(_ARGS)) == 0
    assert calls == ["engine", "writer", "dispose"]
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "ALREADY_DISABLED" and receipt["changed"] is False
    assert receipt["event_sha256"] is None and receipt["recorded_at"] is None
    assert receipt["publication_mode_changed"] is False


@pytest.mark.parametrize(
    "extra",
    [
        ["--source", "other-valid"],
        ["--reason", "Other-valid"],
        ["--expect-config-version", "Other-valid"],
        ["--confirm"],
    ],
)
def test_duplicate_argument_refuses_before_writer_or_engine(
    isolated: object, capsys: pytest.CaptureFixture[str], extra: list[str]
) -> None:
    assert cli.main([*_ARGS, *extra]) == 2
    receipt = capsys.readouterr()
    assert receipt.out == "" and _INCIDENT not in receipt.err


@pytest.mark.parametrize(
    ("flag", "bad"),
    [
        ("--source", "fixture:p01"),
        ("--source", "synthetic_qa"),
        ("--source", "test"),
        ("--source", "mock-one"),
        ("--source", "UpperCase"),
        ("--source", "tést"),
        ("--source", "x" * 129),
        ("--expect-config-version", "v_bad private token"),
        ("--expect-config-version", "\u202ev2"),
        ("--expect-config-version", "V" * 129),
        ("--reason", "secret not an incident ID"),
        ("--reason", "a" * 97),
    ],
)
def test_invalid_arguments_are_not_echoed_and_refuse_before_io(
    isolated: object,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flag: str,
    bad: str,
) -> None:
    monkeypatch.setattr(cli, "load_deployment", _forbidden)
    args = list(_ARGS)
    args[args.index(flag) + 1] = bad
    assert cli.main(args) == 2
    receipt = capsys.readouterr()
    assert receipt.out == "" and bad not in receipt.err and _INCIDENT not in receipt.err


def test_missing_or_abbreviated_confirmation_does_not_authorize(
    isolated: object, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(list(_ARGS[:-1])) == 2
    assert "requires --confirm" in capsys.readouterr().err
    with pytest.raises(SystemExit) as exc:
        cli.main([*_ARGS[:-1], "--conf"])
    assert exc.value.code == 2 and _INCIDENT not in capsys.readouterr().err


@pytest.mark.parametrize(
    "args",
    [
        [*_ARGS, "--mistyped-reason", _INCIDENT],  # Leftovers reported by the root parser.
        [*_ARGS[:-1], f"--confirm={_INCIDENT}"],  # Invalid argument on a subparser action.
        [*_ARGS[:7], "--confirm"],  # Missing required action value, also in the subparser.
        [*_ARGS, "--", _INCIDENT],  # Bare leftovers must not appear either.
    ],
)
def test_source_disable_argparse_errors_do_not_echo_any_argv(
    isolated: object,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
) -> None:
    monkeypatch.setattr(cli, "load_deployment", _forbidden)
    monkeypatch.setattr(sys, "argv", ["deepnull", *args])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "deepnull: invalid source disable arguments; see 'deepnull ops disable-source --help'\n"
    )


def test_source_disable_help_and_other_cli_errors_keep_standard_behavior(
    isolated: object, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as help_exit:
        cli.main(["ops", "disable-source", "--help"])
    assert help_exit.value.code == 0
    help_result = capsys.readouterr()
    assert "--expect-config-version" in help_result.out and help_result.err == ""

    with pytest.raises(SystemExit) as other_exit:
        cli.main(["ops", "disk-budget", "--unrelated"])
    assert other_exit.value.code == 2
    other_result = capsys.readouterr()
    assert "the following arguments are required: --artifact-root" in other_result.err


@pytest.mark.parametrize(
    "dsn",
    [
        None,
        "",
        "bad url",
        "http://user@localhost/private_collect",
        _DSN.replace("deepnull_migrate:", "deepnull_api:"),
        _DSN.replace("/private_collect", "/"),
        _DSN.replace("/private_collect", "/postgres"),
        _DSN.replace("/private_collect", "/deepnull_test_other"),
        _DSN.replace("/private_collect", "/deepnull_fixture"),
    ],
)
def test_refuses_missing_nondedicated_or_fixture_dsn_without_fallback(
    isolated: object,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dsn: str | None,
) -> None:
    if dsn is None:
        monkeypatch.delenv(_ENV)
    else:
        monkeypatch.setenv(_ENV, dsn)
    monkeypatch.setenv("DEEPNULL_DATABASE_URL", _DSN)
    assert cli.main(list(_ARGS)) == 2
    receipt = capsys.readouterr()
    assert receipt.out == ""
    assert (
        receipt.err
        == "deepnull: source disable requires an explicitly configured private migrator\n"
    )


def test_logical_fixture_mode_refuses_otherwise_valid_dedicated_url(
    isolated: object, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "true")
    assert cli.main(list(_ARGS)) == 2
    assert "explicitly configured private migrator" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("failure", "redacted"),
    [
        (_SourceVersionMismatch(_DSN), "source configuration version changed"),
        (_SourceDisableError(_INCIDENT), "source disable not verified"),
        (OperationalError(_DSN, {}, Exception(_INCIDENT)), "source disable not verified"),
        (replace(_Result(), status="ENABLED"), "source disable not verified"),
        (replace(_Result(), source_id=_INCIDENT), "source disable not verified"),
        (replace(_Result(), actor=_SECRET), "source disable not verified"),
        (replace(_Result(), event_sha256=None), "source disable not verified"),
        (
            replace(_Result(), recorded_at=_RECORDED.replace(tzinfo=None)),
            "source disable not verified",
        ),
    ],
)
def test_writer_failures_and_unattested_receipts_are_redacted_after_disposal(
    isolated: Callable[[_Result | Exception], list[str]],
    capsys: pytest.CaptureFixture[str],
    failure: _Result | Exception,
    redacted: str,
) -> None:
    calls = isolated(failure)
    assert cli.main(list(_ARGS)) == 2
    assert calls == ["engine", "writer", "dispose"]
    receipt = capsys.readouterr()
    assert receipt.out == "" and redacted in receipt.err
    assert _INCIDENT not in receipt.err and _SECRET not in receipt.err
