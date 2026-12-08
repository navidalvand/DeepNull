"""Explicit synthetic archive demo, not a forecast or real-market test."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, make_url, text

from deepnull.domain.forecast import Direction
from deepnull.storage import fixture_archive as demo
from deepnull.storage import make_engine, read_fixture_latest
from deepnull.storage.forecast_ledger import (
    FixtureLedgerError,
    FixtureOutcomeReason,
    read_fixture_forecast_ledger,
    schedule_fixture_slot,
)
from deepnull.storage.postgres import FixtureBoundaryError, load_fixture

pytestmark = pytest.mark.integration
_ROOT = Path(__file__).resolve().parents[2]
_START = datetime(2000, 1, 1, tzinfo=UTC)
_END = _START + timedelta(hours=6)
_CUTOFFS = [_START + timedelta(hours=n) for n in (0, 2, 4)]
_SOURCE = "fixture:archive-demo:v1"


def _migrate(conn: Connection) -> None:
    config = Config(str(_ROOT / "alembic.ini"))
    config.attributes["connection"] = conn
    command.upgrade(config, "head")


@pytest.fixture(scope="module")
def databases() -> Iterator[tuple[Engine, Engine, Engine]]:
    names = (
        "DEEPNULL_TEST_DATABASE_URL",
        "DEEPNULL_TEST_WORKER_DATABASE_URL",
        "DEEPNULL_TEST_API_DATABASE_URL",
    )
    configured = [os.getenv(name) for name in names]
    if not all(configured):
        pytest.skip("Set dedicated fixture migrator, worker and API database URLs")
    admin_url, worker_url, api_url = [make_url(url) for url in configured if url is not None]
    if (
        not re.fullmatch(r"deepnull_test(?:_[a-z0-9_]+)?", admin_url.database or "")
        or any(
            url.database != admin_url.database
            or url.host not in ("db", "127.0.0.1", "::1", "localhost")
            for url in (admin_url, worker_url, api_url)
        )
        or [u.username for u in (admin_url, worker_url, api_url)]
        != ["deepnull_migrate", "deepnull_worker", "deepnull_api"]
    ):
        pytest.fail("Use only a disposable fixture database with three dedicated logins")
    admin, worker, api = (make_engine(url) for url in (admin_url, worker_url, api_url))
    try:
        with admin.begin() as conn:
            assert conn.execute(
                text("SELECT current_database()=:db AND public.dn_fixture_db()"),
                {"db": admin_url.database},
            ).scalar_one()
            _migrate(conn)
        yield admin, worker, api
    finally:
        for engine in (admin, worker, api):
            engine.dispose()


def _counts(engine: Engine) -> tuple[int, ...]:
    with engine.connect() as conn:
        return tuple(
            conn.execute(
                text("""
          WITH selected AS (
            SELECT slot_id FROM deepnull_private.forecast_slots
            WHERE grid_minutes=30 AND as_of = ANY(:cutoffs) AND asset_id='GOLD_18K_IRR_PER_GRAM'
          )
          SELECT
            (SELECT count(*) FROM public.source_groups WHERE group_id=:source),
            (SELECT count(*) FROM public.sources WHERE source_id=:source),
            (SELECT count(*) FROM public.ingest_runs WHERE source_id=:source),
            (SELECT count(*) FROM public.market_observations WHERE source_id=:source),
            (SELECT count(*) FROM deepnull_private.market_sessions WHERE source_id=:source),
            (SELECT count(*) FROM deepnull_private.market_calendar_versions WHERE calendar_version='archive-demo-v1'),
            (SELECT count(*) FROM selected),
            (SELECT count(*) FROM deepnull_private.forecasts JOIN selected USING(slot_id)),
            (SELECT count(*) FROM deepnull_private.outcomes JOIN deepnull_private.forecasts USING(forecast_id)
               JOIN selected USING(slot_id))
        """),
                {"source": _SOURCE, "cutoffs": _CUTOFFS},
            ).one()
        )


def test_rolls_back_partial_demo_then_seeds_only_once_with_concurrent_retries(
    databases: tuple[Engine, Engine, Engine],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin, worker, api = databases
    p01 = load_fixture(worker)
    assert p01["source_id"] == "fixture:p01"
    old_latest = read_fixture_latest(api)
    assert {q["source_id"] for q in old_latest} == {"fixture:p01"}
    assert _counts(admin) == (0,) * 9
    original_write = demo._write_demo

    def collide(conn: Connection) -> None:
        schedule_fixture_slot(conn, _CUTOFFS[0], grid_minutes=30)
        original_write(conn)

    with monkeypatch.context() as patch:
        patch.setattr(demo, "_write_demo", collide)
        with pytest.raises(FixtureLedgerError, match="already belong to another fixture archive"):
            demo.seed_fixture_archive(admin)
    assert _counts(admin) == (0,) * 9

    reached: list[int] = []
    real_outcome = demo.append_fixture_outcome

    def abort_after_outcome(
        conn: Connection,
        forecast_id: UUID,
        *,
        revision: int,
        target_quote_id: UUID | None = None,
        reason: FixtureOutcomeReason | None = None,
    ) -> UUID:
        result = real_outcome(
            conn,
            forecast_id,
            revision=revision,
            target_quote_id=target_quote_id,
            reason=reason,
        )
        reached.append(1)
        if len(reached) == 2:
            raise RuntimeError("QA injected interruption after final fixture outcome")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(demo, "append_fixture_outcome", abort_after_outcome)
        with pytest.raises(RuntimeError, match="QA injected interruption"):
            demo.seed_fixture_archive(admin)
    assert len(reached) == 2 and _counts(admin) == (0,) * 9
    assert not read_fixture_forecast_ledger(api, start_at=_START, end_at=_END, finalized_only=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: demo.seed_fixture_archive(admin), range(2)))
    assert sorted(result["created"] for result in results) == [False, True]
    assert results[0]["items"] == results[1]["items"]
    metadata = results[0]
    assert json.loads(json.dumps(metadata)) == metadata
    assert metadata["source_id"] == _SOURCE and metadata["data_mode"] == "FIXTURE"
    assert metadata["publication_mode"] == "COLLECT_ONLY"
    assert (metadata["as_of_from"], metadata["as_of_to_exclusive"]) == (
        "2000-01-01T00:00:00Z",
        "2000-01-01T06:00:00Z",
    )
    assert [item["outcome_state"] for item in metadata["items"]] == [
        "PENDING",
        "UNRESOLVED",
        "RESOLVED",
    ]
    assert _counts(admin) == (1, 1, 1, 2, 1, 1, 3, 3, 2)
    assert demo.seed_fixture_archive(admin)["items"] == metadata["items"]
    assert read_fixture_latest(api) == old_latest
    actual = read_fixture_forecast_ledger(api, start_at=_START, end_at=_END, finalized_only=True)
    assert len(actual) == 3 and all(record.forecast_status == "NO_SIGNAL" for record in actual)
    resolved = actual[0]
    assert resolved.as_of == _CUTOFFS[2] and resolved.target_at - resolved.as_of == timedelta(
        hours=1
    )
    assert resolved.label is Direction.UP and resolved.outcome_status == "RESOLVED"
    assert resolved.actual_base_price_irr == Decimal("100000.1250000000")
    assert resolved.actual_target_price_irr == Decimal("100405.5000000000")
    assert resolved.horizon_error_us == -12_000_000


def test_rejects_runtime_role_and_physically_authentic_database(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    _admin, worker, api = databases
    for engine in (worker, api):
        with pytest.raises(FixtureLedgerError, match="dedicated migrator"):
            demo.seed_fixture_archive(engine)
    url = os.getenv("DEEPNULL_TEST_AUTH_MIGRATE_DATABASE_URL")
    if not url:
        pytest.skip("Set DEEPNULL_TEST_AUTH_MIGRATE_DATABASE_URL for physical mode denial")
    parsed = make_url(url)
    if not re.fullmatch(
        r"deepnull_collectcheck_[a-z0-9_]+", parsed.database or ""
    ) or parsed.host not in ("db", "127.0.0.1", "::1", "localhost"):
        pytest.fail("Use only a dedicated authentic-shaped disposable database")
    authentic = make_engine(parsed)
    try:
        with authentic.begin() as conn:
            assert conn.execute(
                text("SELECT current_database()=:db"),
                {"db": parsed.database},
            ).scalar_one()
            _migrate(conn)
            assert conn.execute(text("SELECT public.dn_fixture_db()")).scalar_one() is False
        with pytest.raises(FixtureBoundaryError, match="dedicated fixture/test database"):
            demo.seed_fixture_archive(authentic)
        assert _counts(authentic) == (0,) * 9
    finally:
        authentic.dispose()


def test_synthetic_archive_prices_are_served_as_exact_fixture_points(
    databases: tuple[Engine, Engine, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from deepnull.api.main import app_from_env

    admin, _worker, api = databases
    seeded = demo.seed_fixture_archive(admin)
    token = "fixture-test-series-token-with-32-chars"
    monkeypatch.setenv("DEEPNULL_PROFILE", "test")
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "true")
    monkeypatch.setenv("DEEPNULL_DATABASE_URL", api.url.render_as_string(hide_password=False))
    monkeypatch.setenv("DEEPNULL_READ_TOKEN", token)
    headers = {"Authorization": "Bearer " + token}
    query = {
        "asset": "GOLD_18K_IRR_PER_GRAM",
        "from": seeded["as_of_from"],
        "to": seeded["as_of_to_exclusive"],
    }

    with TestClient(app_from_env()) as client:
        assert client.get("/health/ready").status_code == 200
        assert client.get("/v1/market/series", params=query).status_code == 401
        result = client.get("/v1/market/series", params=query, headers=headers)
        assert result.status_code == 200
        chart = result.json()
        assert chart["data_mode"] == "FIXTURE" and chart["source_id"] == seeded["source_id"]
        assert chart["series_type"] == "POINTS" and chart["status"] == "AVAILABLE"
        assert [x["price"] for x in chart["items"]] == ["100000.1250000000", "100405.5000000000"]
        assert chart["gaps"] == [] and chart["sessions"] == []
        bars = client.get("/v1/market/series", params={**query, "grid": "30"}, headers=headers)
        assert bars.status_code == 200
        assert not bars.json()["items"] and bars.json()["status"] == "GRID_UNAVAILABLE"
