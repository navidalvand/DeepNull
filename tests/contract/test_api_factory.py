"""Imports and executes the same composition entrypoint used by Docker/uvicorn."""

import pytest
from fastapi.testclient import TestClient

from deepnull.api.main import app_from_env
from deepnull.config import ConfigError


def test_production_entrypoint_can_be_live_but_unready_without_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = "only-for-private-api-test-token-value"
    monkeypatch.setenv("DEEPNULL_PROFILE", "production")
    monkeypatch.setenv("DEEPNULL_READ_TOKEN", token)
    for name in ("MODE", "DATABASE_URL", "FIXTURE_MODE", "OPS_TOKEN"):
        monkeypatch.delenv(f"DEEPNULL_{name}", raising=False)
    with TestClient(app_from_env()) as client:
        assert client.get("/health/live").status_code == 200
        assert client.get("/health/ready").status_code == 503
        assert client.get("/v1/market/latest").status_code == 401
        assert (
            client.get(
                "/v1/forecast/latest", headers={"Authorization": "Bearer " + token}
            ).status_code
            == 503
        )


def test_factory_forbids_production_fixtures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPNULL_PROFILE", "production")
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "true")
    monkeypatch.setenv("DEEPNULL_MODE", "COLLECT_ONLY")
    with pytest.raises(ConfigError):
        app_from_env()
