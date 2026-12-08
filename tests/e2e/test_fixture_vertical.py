"""Real-PostgreSQL fixture ingest → read service smoke test."""

import os
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from deepnull.api.main import create_app
from deepnull.storage import is_ready, load_fixture, make_engine, read_fixture_latest

pytestmark = pytest.mark.integration
_READ_TOKEN = "test-token-for-fixture-vertical-slice-only"


def test_fixture_ingest_and_read_without_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    url = os.environ.get("DEEPNULL_TEST_DATABASE_URL")
    if not url:
        pytest.skip("set DEEPNULL_TEST_DATABASE_URL for real-PostgreSQL tests")
    monkeypatch.setenv("DEEPNULL_DATABASE_URL", url)
    command.upgrade(Config(str(Path("alembic.ini"))), "head")
    engine = make_engine(url)
    try:
        assert is_ready(engine)
        assert load_fixture(engine)["mode"] == "FIXTURE"
        assert load_fixture(engine)["inserted"] == 0
        with TestClient(
            create_app(
                ready=lambda: is_ready(engine),
                fixture_reader=lambda: read_fixture_latest(engine),
                fixture_mode=True,
                read_token=_READ_TOKEN,
            )
        ) as client:
            assert client.get("/health/live").status_code == 200
            assert client.get("/health/ready").status_code == 200
            assert client.get("/v1/market/latest").status_code == 401
            headers = {"Authorization": f"Bearer {_READ_TOKEN}"}
            market = client.get("/v1/market/latest", headers=headers)
            assert market.status_code == 200
            assert market.json()["data_mode"] == "FIXTURE"
            assert any(row["status"] == "FIXTURE" for row in market.json()["items"])
            forecast = client.get("/v1/forecast/latest", headers=headers)
            assert forecast.json()["current_state"] == "COLLECT_ONLY"
            assert forecast.json()["forecast"] is None
    finally:
        engine.dispose()
