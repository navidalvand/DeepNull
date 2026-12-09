import hashlib
import io
import json
import socket
import sys
from pathlib import Path
from typing import Never

import pytest
from sqlalchemy.engine import Engine

from deepnull import cli
from deepnull.evaluation.fixture_prospective import MAX_FIXTURE_AUDIT_BYTES

_COMMAND = ["fixtures", "audit-prospective"]
_REFUSED = "deepnull: fixture prospective audit refused; provide bounded fixture JSON on stdin\n"
_SLOT = "00000000-0000-4000-8000-000000000101"
_SESSION = "00000000-0000-4000-8000-000000000201"
_FORECAST = "00000000-0000-4000-8000-000000000301"
_EXAMPLE = {
    "schema": "deepnull.fixture-prospective-input.v1",
    "cohort": "FIXTURE",
    "frozen_at": "2025-01-01T00:00:00Z",
    "as_of": "2025-01-01T03:00:00Z",
    "policy": {"issue_delay_us": 30_000_000, "target_tolerance_us": 300_000_000, "lateness_us": 0},
    "slots": [{"slot_id": _SLOT, "session_id": _SESSION, "cutoff": "2025-01-01T01:00:00Z"}],
    "results": [
        {
            "slot_id": _SLOT,
            "cutoff": "2025-01-01T01:00:00Z",
            "target_at": "2025-01-01T02:00:00Z",
            "issuance": "ABSTAINED",
            "decision_at": "2025-01-01T01:00:10Z",
            "forecast_id": _FORECAST,
            "reasons": ["NO_APPROVED_MODEL"],
        }
    ],
}


def _forbidden(*args: object, **kwargs: object) -> Never:
    pytest.fail("fixture audit attempted external access or read stdin before validating arguments")


def _raw(**overrides: object) -> bytes:
    return json.dumps(_EXAMPLE | overrides, sort_keys=True).encode()


def _run(monkeypatch: pytest.MonkeyPatch, raw: bytes, *, digest: str | None = None) -> int:
    source = io.TextIOWrapper(io.BytesIO(raw))
    monkeypatch.setattr(sys, "stdin", source)
    return cli.main([*_COMMAND, "--expected-sha256", digest or hashlib.sha256(raw).hexdigest()])


def test_fixture_prospective_cli_is_deterministic_offline_fixture_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEEPNULL_PROFILE", "not-a-deployment-profile")
    monkeypatch.setattr(cli, "load_deployment", _forbidden)
    monkeypatch.setattr(cli, "load_config", _forbidden)
    monkeypatch.setattr(cli, "load_catalog", _forbidden)
    monkeypatch.setattr(socket.socket, "connect", _forbidden)
    monkeypatch.setattr(Engine, "connect", _forbidden)

    assert _run(monkeypatch, _raw()) == 0
    result = capsys.readouterr()
    report = json.loads(result.out)
    assert result.err == "" and len(result.out.splitlines()) == 1
    assert _run(monkeypatch, _raw()) == 0
    assert capsys.readouterr() == result
    assert not list(tmp_path.iterdir())
    assert report["schema"] == "deepnull.fixture-prospective-audit.v1"
    assert report["status"] == "FIXTURE_QA"
    assert report["cohort"] == "FIXTURE" and report["publication_mode"] == "COLLECT_ONLY"
    assert report["admission_granted"] is False
    assert report["input_sha256"] == hashlib.sha256(_raw()).hexdigest()
    audit = report["audit"]
    assert audit["eligible_sessions"] == audit["eligible_origins"] == audit["abstained"] == 1
    assert audit["issued"] == audit["matured"] == audit["nonoverlapping_matured"] == 0
    assert audit["label_coverage_on_matured_forecasts"] is None
    assert "sample_counts_floor_met" not in audit


@pytest.mark.parametrize(
    ("raw", "digest"),
    [
        (_raw(), "0" * 64),
        (_raw(cohort="AUTHENTIC_SHADOW"), None),
        (_raw(internal_notes="not-for-terminal-output"), None),
        (b"{" * 10, None),
        (b" " * (MAX_FIXTURE_AUDIT_BYTES + 1), None),
    ],
)
def test_untrusted_prospective_input_is_refused_without_echo(
    raw: bytes,
    digest: str | None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _run(monkeypatch, raw, digest=digest) == 2
    result = capsys.readouterr()
    assert result.out == "" and result.err == _REFUSED


def test_prospective_command_refuses_bad_duplicate_options_and_terminal_stdin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Unreadable:
        @property
        def buffer(self) -> Never:
            return _forbidden()

        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", Unreadable())
    assert cli.main([*_COMMAND, "--expected-sha256", "do-not-echo-this"]) == 2
    assert capsys.readouterr().err == _REFUSED
    assert cli.main([*_COMMAND, "--expected-sha256", "a" * 64, "--expected-sha256", "b" * 64]) == 2
    assert capsys.readouterr().err == _REFUSED
    assert cli.main([*_COMMAND, "--expected-sha256", "a" * 64]) == 2
    assert capsys.readouterr().err == _REFUSED
    with pytest.raises(SystemExit) as invalid:
        cli.main([*_COMMAND, "--expected-sha256", "a" * 64, "--input", "private-path"])
    assert invalid.value.code == 2
    assert "private-path" not in capsys.readouterr().err
