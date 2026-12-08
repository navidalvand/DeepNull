import json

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
