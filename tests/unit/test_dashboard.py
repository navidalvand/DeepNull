from pathlib import Path

import httpx
import pytest


def test_fixture_warning_survives_status_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    streamlit_testing = pytest.importorskip("streamlit.testing.v1")
    original_client = httpx.Client

    def fake_client(**kwargs: object) -> httpx.Client:
        def reply(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/status":
                return httpx.Response(503)
            return httpx.Response(
                200,
                json={
                    "data_mode": "FIXTURE",
                    "items": [
                        {
                            "asset_id": "GOLD_18K_IRR_PER_GRAM",
                            "status": "FIXTURE",
                            "origin_kind": "FIXTURE",
                            "price": "120",
                            "unit": "IRR_PER_GRAM",
                        }
                    ],
                },
            )

        return original_client(base_url="http://localhost", transport=httpx.MockTransport(reply))

    monkeypatch.setenv("DEEPNULL_READ_TOKEN", "test-token-not-a-credential")
    monkeypatch.setattr(httpx, "Client", fake_client)
    dashboard = streamlit_testing.AppTest.from_file(
        Path(__file__).resolve().parents[2] / "src/deepnull/dashboard/main.py"
    ).run()
    assert not dashboard.exception
    assert any("دادهٔ آزمایشی" in warning.value for warning in dashboard.warning)
    assert "120 IRR_PER_GRAM" in dashboard.code[0].value
