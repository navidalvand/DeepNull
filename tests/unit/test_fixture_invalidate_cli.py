"""Mock the writer and engine. Physical fixture authorization is a storage test."""

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from types import ModuleType
from typing import Final, Never
from uuid import UUID

import pytest
from sqlalchemy import URL
from sqlalchemy.exc import OperationalError

from deepnull import cli, storage
from deepnull.storage.forecast_ledger import FixtureLedgerError

_FORECAST = UUID("12345678-4321-5432-9876-123456abcdef")
_EVENT = UUID(int=456)
_TIME = datetime(2026, 12, 9, 17, 0, 0, 123000, tzinfo=UTC)
_SECRET = "not-an-actual-dsn-secret"
_DSN = f"postgresql+psycopg://deepnull_migrate:{_SECRET}@localhost/deepnull_fixture"
_ARGS: Final = (
    "fixtures",
    "invalidate",
    "--forecast",
    str(_FORECAST),
    "--reason",
    "DATA_STALE",
    "--confirm",
)


class _Reason(StrEnum):
    SOURCE_CONFLICT = "SOURCE_CONFLICT"
    DATA_STALE = "DATA_STALE"
    MODE_CHANGED = "MODE_CHANGED"
    MODEL_REVOKED = "MODEL_REVOKED"


@dataclass(frozen=True)
class _Invalidation:
    invalidated_at: datetime = _TIME
    reason: _Reason = _Reason.DATA_STALE


@dataclass(frozen=True)
class _Write:
    event_id: UUID = _EVENT
    forecast_id: UUID = _FORECAST
    status: str = "APPENDED"
    invalidation: _Invalidation = _Invalidation()


def _forbidden(*args: object, **kwargs: object) -> Never:
    pytest.fail("must refuse before engine construction or writer")


@pytest.fixture
def isolated(monkeypatch: pytest.MonkeyPatch) -> Callable[[object], list[object]]:
    monkeypatch.setenv("DEEPNULL_PROFILE", "test")
    monkeypatch.setenv("DEEPNULL_MODE", "COLLECT_ONLY")
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "true")
    monkeypatch.setenv("DEEPNULL_API_REQUESTS_PER_MINUTE", "60")
    monkeypatch.setenv("DEEPNULL_DATABASE_URL", _DSN)
    for name in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(storage, "make_engine", _forbidden)

    writer = ModuleType("deepnull.storage.forecast_invalidations")
    writer.__dict__.update(
        FixtureInvalidationReason=_Reason,
        FixtureInvalidationRow=_Invalidation,
        FixtureInvalidationWrite=_Write,
        append_fixture_forecast_invalidation=_forbidden,
    )
    monkeypatch.setitem(sys.modules, writer.__name__, writer)

    def install(value: object) -> list[object]:
        calls: list[object] = []

        class FakeEngine:
            def dispose(self) -> None:
                calls.append("dispose")

        engine = FakeEngine()

        def fake_engine(url: URL, *, dedicated: bool) -> FakeEngine:
            assert dedicated is True
            assert url.username == "deepnull_migrate" and not url.query
            calls.append(("engine", url.host, url.port, url.database))
            return engine

        def fake_writer(bound: FakeEngine, *, forecast_id: UUID, reason: _Reason) -> object:
            assert bound is engine and reason is _Reason(reason.value)
            calls.append(("writer", forecast_id, reason))
            if isinstance(value, Exception):
                raise value
            return value

        monkeypatch.setattr(storage, "make_engine", fake_engine)
        writer.__dict__["append_fixture_forecast_invalidation"] = fake_writer
        return calls

    return install


@pytest.mark.parametrize("reason", list(_Reason))
def test_exact_reason_and_receipt_are_minimal(
    isolated: Callable[[object], list[object]], capsys: pytest.CaptureFixture[str], reason: _Reason
) -> None:
    calls = isolated(_Write(invalidation=_Invalidation(reason=reason)))
    args = list(_ARGS)
    args[5] = reason.value
    assert cli.main(args) == 0
    assert calls == [
        ("engine", "127.0.0.1", 5432, "deepnull_fixture"),
        ("writer", _FORECAST, reason),
        "dispose",
    ]
    receipt = capsys.readouterr()
    assert receipt.err == ""
    assert json.loads(receipt.out) == {
        "status": "APPENDED",
        "recorded_at": "2026-12-09T17:00:00.123000Z",
        "forecast_id": str(_FORECAST),
        "reason": reason.value,
    }
    assert str(_EVENT) not in receipt.out and _SECRET not in receipt.out


@pytest.mark.parametrize(
    ("address", "host", "port", "database"),
    [
        ("localhost:5437/deepnull_fixture", "127.0.0.1", 5437, "deepnull_fixture"),
        ("127.0.0.1:55400/deepnull_test", "127.0.0.1", 55400, "deepnull_test"),
        ("[::1]:55402/deepnull_test_n2", "::1", 55402, "deepnull_test_n2"),
    ],
)
def test_dedicated_fixture_targets_only_and_no_new_receipt_on_exact_retry(
    isolated: Callable[[object], list[object]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    address: str,
    host: str,
    port: int,
    database: str,
) -> None:
    monkeypatch.setenv("DEEPNULL_DATABASE_URL", f"postgresql://deepnull_migrate@{address}")
    calls = isolated(_Write(status="ALREADY_PRESENT"))
    assert cli.main(list(_ARGS)) == 0
    assert calls == [
        ("engine", host, port, database),
        ("writer", _FORECAST, _Reason.DATA_STALE),
        "dispose",
    ]
    receipt = json.loads(capsys.readouterr().out)
    assert (
        receipt["status"] == "ALREADY_PRESENT"
        and receipt["recorded_at"] == "2026-12-09T17:00:00.123000Z"
    )


@pytest.mark.parametrize(
    "target",
    [
        "",
        "bad dsn",
        _DSN.replace("localhost", "remote.invalid"),
        _DSN.replace("localhost", "db"),
        _DSN.replace("localhost", "localhost:65536"),
        _DSN.replace("localhost", "localhost:0"),
        _DSN.replace("deepnull_fixture", "deepnull"),
        _DSN.replace("deepnull_fixture", "deepnull_test_"),
        _DSN.replace("deepnull_fixture", "deepnull_fixture_elsewhere"),
        _DSN.replace("deepnull_fixture", "deepnull_test_" + "x" * 60),
        _DSN.replace("deepnull_migrate", "deepnull_worker"),
        _DSN.replace("deepnull_migrate", "deepnull_api"),
        _DSN.replace("postgresql+psycopg", "sqlite"),
        "postgresql://deepnull_migrate@/deepnull_fixture",
        _DSN + "?host=remote.invalid",
        _DSN + "?hostaddr=198.51.100.27",
        _DSN + "?service=other",
    ],
)
def test_invalid_or_remote_dsn_never_constructs_engine(
    isolated: object,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target: str,
) -> None:
    monkeypatch.setenv("DEEPNULL_DATABASE_URL", target)
    monkeypatch.setenv("DEEPNULL_TEST_DATABASE_URL", _DSN)
    assert cli.main(list(_ARGS)) == 2
    receipt = capsys.readouterr()
    assert receipt.out == "" and _SECRET not in receipt.err
    assert (
        receipt.err
        == "deepnull: fixture invalidation requires explicit fixture mode and a local dedicated migrator URL\n"
    )


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("DEEPNULL_FIXTURE_MODE", "false"),
        ("DEEPNULL_PROFILE", "production"),
        ("PGHOSTADDR", "198.51.100.27"),
        ("PGSERVICE", "external"),
        ("PGSERVICEFILE", "/tmp/private-service-test.conf"),
    ],
)
def test_wrong_profile_or_ambient_route_refuses_before_factory(
    isolated: object,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    value: str,
) -> None:
    monkeypatch.setenv(name, value)
    assert cli.main(list(_ARGS)) == 2
    err = capsys.readouterr().err
    assert _SECRET not in err and value not in err


@pytest.mark.parametrize(
    "args",
    [
        [*_ARGS[:-1]],
        [*_ARGS, "--confirm"],
        [*_ARGS, "--reason", "DATA_STALE"],
        [*_ARGS, "--forecast", str(_FORECAST)],
        [*_ARGS[:3], "private-id-not-a-uuid-test-only", *_ARGS[4:]],
        [*_ARGS[:3], str(UUID(int=0)), *_ARGS[4:]],
        [*_ARGS[:3], str(_FORECAST).upper(), *_ARGS[4:]],
    ],
)
def test_malformed_identity_or_confirmation_refuses_before_configuration(
    isolated: object,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
) -> None:
    monkeypatch.setattr(cli, "load_deployment", _forbidden)
    assert cli.main(args) == 2
    assert (
        "requires one canonical forecast UUID, a reason code and --confirm"
        in capsys.readouterr().err
    )


@pytest.mark.parametrize(
    "args",
    [
        [*_ARGS[:5], _SECRET, "--confirm"],
        [*_ARGS, "--unrecognized", _SECRET],
        [*_ARGS[:-1], f"--confirm={_SECRET}"],
        [*_ARGS[:5], "--confirm"],
    ],
)
def test_parse_errors_do_not_echo_raw_arguments(
    isolated: object,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
) -> None:
    monkeypatch.setattr(sys, "argv", ["deepnull", *args])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    receipt = capsys.readouterr()
    assert receipt.out == "" and receipt.err == (
        "deepnull: invalid fixture invalidate arguments; see 'deepnull fixtures invalidate --help'\n"
    )


@pytest.mark.parametrize(
    "bad",
    [
        FixtureLedgerError(_SECRET),
        OperationalError(_DSN, {}, Exception(_SECRET)),
        None,
        replace(_Write(), forecast_id=UUID(int=913)),
        replace(_Write(), invalidation=_Invalidation(reason=_Reason.MODE_CHANGED)),
        replace(_Write(), invalidation=_Invalidation(invalidated_at=_TIME.replace(tzinfo=None))),
        replace(_Write(), status=_SECRET),
    ],
)
def test_nonverified_writer_output_is_redacted_and_disposed(
    isolated: Callable[[object], list[object]],
    capsys: pytest.CaptureFixture[str],
    bad: object,
) -> None:
    calls = isolated(bad)
    assert cli.main(list(_ARGS)) == 2
    assert calls[-1] == "dispose"
    failure = capsys.readouterr()
    assert failure.out == "" and failure.err == (
        "deepnull: fixture invalidation not verified; check fixture history before retrying\n"
    )


def test_help_exposes_only_four_reason_choices_without_db(
    isolated: object, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["fixtures", "invalidate", "--help"])
    assert exc.value.code == 0
    help_result = capsys.readouterr()
    assert help_result.err == "" and all(reason.value in help_result.out for reason in _Reason)
    assert "--database-url" not in help_result.out
