import json
from pathlib import Path

import httpx
import pytest

from deepnull import cli


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://example.com",
        "http://u:p@localhost",
        "http://localhost/other",
        "http://localhost:notaport",
        "http://@localhost",
    ],
)
def test_serve_check_rejects_nonlocal_root(
    endpoint: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["serve-check", "--url", endpoint]) == 2
    assert "use a local root API URL" in capsys.readouterr().err


@pytest.mark.parametrize(("ready", "expected"), [(200, 0), (503, 1), (None, 1)])
def test_serve_check_reports_independent_status(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    ready: int | None,
    expected: int,
) -> None:
    client = httpx.Client

    def fake_client(**kwargs: object) -> httpx.Client:
        def reply(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/health/live":
                return httpx.Response(200)
            if ready is None:
                raise httpx.ConnectError("db readiness not reachable", request=request)
            return httpx.Response(ready)

        return client(transport=httpx.MockTransport(reply), base_url="http://localhost")

    monkeypatch.setattr(cli.httpx, "Client", fake_client)
    assert cli.main(["serve-check"]) == expected
    assert json.loads(capsys.readouterr().out) == {
        "checks": {"live": 200, "ready": ready if ready is not None else "connection_error"}
    }


def test_check_config_cli(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["config-check", "--config", "configs/defaults.yaml"]) == 0
    assert json.loads(capsys.readouterr().out) == {"mode": "COLLECT_ONLY", "fixture": False}


@pytest.mark.parametrize(
    ("suite", "split", "fixture", "reason"),
    [
        ("core", "dev", False, "AUTHENTIC_DATA_NOT_ADMITTED"),
        ("news", "dev", False, "AUTHENTIC_DATA_NOT_ADMITTED"),
        ("news", "holdout", True, "HOLDOUT_LOCKED"),
        ("foundation", "dev", True, "FOUNDATION_SUITE_NOT_VERIFIED"),
        ("core", "holdout", True, "HOLDOUT_LOCKED"),
    ],
)
def test_unavailable_benchmark_fails_without_reading_artifact(
    suite: str, split: str, fixture: bool, reason: str, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["benchmark", "run", "--suite", suite, "--split", split, "--artifact-root", "/missing"]
    assert cli.main(args + (["--fixture"] if fixture else [])) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "BLOCKED"
    assert report["reason"] == reason
    assert report["publication_mode"] == "COLLECT_ONLY"
    assert report["holdout_scored"] is False


@pytest.mark.parametrize("suite", ["core", "news"])
def test_fixture_benchmark_requires_explicit_pinned_input(
    suite: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    args = ["benchmark", "run", "--suite", suite, "--split", "dev", "--fixture"]
    assert cli.main(args) == 2
    assert "--dataset-id" in capsys.readouterr().err
    assert (
        cli.main([*args, "--artifact-root", "/missing", "--dataset-id", "0", "--code-commit", "0"])
        == 2
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "check fixture artifact" in captured.err
    assert "/missing" not in captured.err


@pytest.mark.parametrize("suite", ["core", "news"])
def test_fixture_benchmark_output_is_canonical_json(
    suite: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from deepnull.training import benchmark_fixture, benchmark_news_fixture

    def run(root: Path, dataset_id: str, *, code_commit: str) -> dict[str, object]:
        assert root == tmp_path
        assert dataset_id == "a" * 64
        assert code_commit == "b" * 40
        return {"status": "RESEARCH_ONLY", "data_mode": "FIXTURE"}

    if suite == "news":
        monkeypatch.setattr(benchmark_news_fixture, "run_news_fixture_benchmark", run)
    else:
        monkeypatch.setattr(benchmark_fixture, "run_fixture_benchmark", run)
    assert (
        cli.main(
            [
                "benchmark",
                "run",
                "--suite",
                suite,
                "--split",
                "dev",
                "--fixture",
                "--artifact-root",
                str(tmp_path),
                "--dataset-id",
                "a" * 64,
                "--code-commit",
                "b" * 40,
            ]
        )
        == 0
    )
    assert capsys.readouterr().out == '{"data_mode":"FIXTURE","status":"RESEARCH_ONLY"}\n'


def test_fixture_archive_demo_refuses_without_explicit_scope(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "false")
    monkeypatch.delenv("DEEPNULL_DATABASE_URL", raising=False)
    assert cli.main(["fixtures", "archive-demo"]) == 2
    assert "explicit fixture profile" in capsys.readouterr().err


def test_calibration_defaults_to_blocked_without_opening_a_report(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["calibrate", "--run-id", "0" * 64, "--report", "/missing"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result == {"status": "BLOCKED", "reason": "AUTHENTIC_DATA_NOT_ADMITTED"}


def test_fixture_calibration_refuses_unpinned_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report = tmp_path / "report.json"
    report.write_text("{}\n")
    code = cli.main(
        [
            "calibrate",
            "--fixture",
            "--run-id",
            "0" * 64,
            "--report",
            str(report),
            "--artifact-root",
            str(tmp_path),
            "--dataset-id",
            "0" * 64,
            "--code-commit",
            "0" * 40,
        ]
    )
    assert code == 2
    message = capsys.readouterr().err
    assert "fixture calibration refused" in message and str(tmp_path) not in message


def test_registry_pause_requires_explicit_confirmation_before_db(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DEEPNULL_DATABASE_URL", raising=False)
    args = ["ops", "pause", "--reason", "incident-demo", "--expect-generation", "0"]
    assert cli.main(args) == 2 and "--confirm" in capsys.readouterr().err
    assert cli.main([*args, "--confirm"]) == 2
    assert "private migrator" in capsys.readouterr().err


def test_replay_does_not_read_an_unapproved_authentic_bundle(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["replay", "--bundle", "unknown", "--report", "/missing"]) == 2
    assert json.loads(capsys.readouterr().out) == {
        "status": "BLOCKED",
        "reason": "NO_APPROVED_REPLAY_BUNDLE",
    }


def test_rollback_preflight_refuses_invalid_or_fixture_scope(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "false")
    monkeypatch.delenv("DEEPNULL_DATABASE_URL", raising=False)
    base = ["registry", "rollback-preflight", "--expect-generation", "0", "--bundle"]
    assert cli.main([*base, "bad"]) == 2
    assert "exact previous bundle SHA-256" in capsys.readouterr().err
    assert cli.main([*base, "0" * 64]) == 2
    assert "private migrator" in capsys.readouterr().err
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "true")
    monkeypatch.setenv("DEEPNULL_PROFILE", "test")
    monkeypatch.setenv(
        "DEEPNULL_DATABASE_URL", "postgresql+psycopg://deepnull_migrate@127.0.0.1/deepnull_test"
    )
    assert cli.main([*base, "0" * 64]) == 2
    assert "private migrator" in capsys.readouterr().err
