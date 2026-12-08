"""Fixture CLI → real PostgreSQL → deployed read factory smoke test."""

import json
import os
import re
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy.engine import make_url

from deepnull.api.main import app_from_env
from deepnull.cli import main
from deepnull.storage import make_engine

pytestmark = pytest.mark.integration
_READ_TOKEN = "test-token-for-fixture-vertical-slice-only"


def _disposable_pg(url: str) -> str:
    parsed = make_url(url)
    name = parsed.database or ""
    if parsed.get_backend_name() != "postgresql" or not re.fullmatch(
        r"deepnull_(?:fixture|test(?:_[a-z0-9_]+)?)", name
    ):
        pytest.fail("fixture checks require a named disposable PostgreSQL database")
    return name


def test_fixture_ingest_and_read_without_signal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    url = os.environ.get("DEEPNULL_TEST_DATABASE_URL")
    if not url:
        pytest.skip("set DEEPNULL_TEST_DATABASE_URL for real-PostgreSQL tests")
    name = _disposable_pg(url)
    read_url = os.environ.get("DEEPNULL_TEST_API_DATABASE_URL")
    worker_url = os.environ.get("DEEPNULL_TEST_WORKER_DATABASE_URL")
    if not read_url or not worker_url:
        pytest.skip("set both separate test API and worker database URLs")
    assert _disposable_pg(read_url) == _disposable_pg(worker_url) == name
    assert {make_url(u).username for u in (read_url, worker_url)} == {
        "deepnull_api",
        "deepnull_worker",
    }
    monkeypatch.setenv("DEEPNULL_PROFILE", "test")
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "true")
    monkeypatch.setenv("DEEPNULL_READ_TOKEN", _READ_TOKEN)
    monkeypatch.setenv("DEEPNULL_DATABASE_URL", url)
    command.upgrade(Config(str(Path("alembic.ini"))), "head")
    monkeypatch.setenv("DEEPNULL_DATABASE_URL", worker_url)
    assert main(["fixtures", "ingest"]) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "FIXTURE"
    assert main(["fixtures", "ingest"]) == 0
    assert json.loads(capsys.readouterr().out)["inserted"] == 0
    monkeypatch.setenv("DEEPNULL_DATABASE_URL", read_url)
    with TestClient(app_from_env()) as client:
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
    engine = make_engine(read_url)
    try:
        with engine.connect() as conn:
            assert not conn.exec_driver_sql(
                "SELECT has_table_privilege(current_user, 'market_observations', 'INSERT')"
            ).scalar_one()
    finally:
        engine.dispose()

    for wrong_url, fixture_mode in ((worker_url, "true"), (read_url, "false")):
        monkeypatch.setenv("DEEPNULL_DATABASE_URL", wrong_url)
        monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", fixture_mode)
        with TestClient(app_from_env()) as client:
            assert client.get("/health/live").status_code == 200
            assert client.get("/health/ready").status_code == 503
            assert client.get("/v1/status", headers=headers).status_code == 503
