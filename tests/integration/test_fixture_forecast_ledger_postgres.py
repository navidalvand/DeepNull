"""Private forecasting ledgers on disposable PostgreSQL; every input is QA-only."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, make_url, text
from sqlalchemy.exc import DBAPIError

from deepnull.domain.forecast import Direction
from deepnull.storage import make_engine
from deepnull.storage.forecast_ledger import (
    FixtureLedgerError,
    FixtureOutcomeReason,
    FixtureSlotFence,
    append_fixture_outcome,
    claim_fixture_slot,
    finalize_fixture_no_signal,
    read_fixture_forecast_ledger,
    schedule_fixture_slot,
)
from deepnull.storage.postgres import SCHEMA_REVISION, is_api_ready

pytestmark = pytest.mark.integration
_ROOT = Path(__file__).resolve().parents[2]
_T = datetime(2001, 1, 1, 8, 30, tzinfo=UTC)
_H = timedelta(hours=1)
_ASSET = "GOLD_18K_IRR_PER_GRAM"
_FIXTURE = "fixture:p01"

_DIRECT_FORECAST = text("""
  INSERT INTO deepnull_private.forecasts
    (forecast_id,slot_id,asset_id,as_of,target_at,grid_minutes,generation,lease_owner,
     status,reference_quote_id,session_id,reasons)
  SELECT :id,s.slot_id,s.asset_id,s.as_of,s.target_at,s.grid_minutes,s.generation,s.owner,
    :status,:ref,:session,ARRAY['NO_APPROVED_MODEL'] FROM deepnull_private.forecast_slots s
  WHERE s.slot_id=:slot
""")


def _config(conn: Connection) -> Config:
    config = Config(str(_ROOT / "alembic.ini"))
    config.attributes["connection"] = conn
    return config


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
                text("SELECT current_database()=:db"),
                {"db": admin_url.database},
            ).scalar_one()
            command.upgrade(_config(conn), "head")
            assert conn.execute(text("SELECT public.dn_fixture_db()")).scalar_one() is True
        yield admin, worker, api
    finally:
        for engine in (admin, worker, api):
            engine.dispose()


def _state(error: pytest.ExceptionInfo[DBAPIError], expected: str) -> None:
    assert getattr(error.value.orig, "sqlstate", None) == expected


def _sealed_calendar(
    conn: Connection,
    cutoff: datetime,
    *,
    known_at: datetime | None = None,
    opening: str = "OPEN",
) -> UUID:
    version = f"qa-{uuid4().hex}"
    session = uuid4()
    conn.execute(
        text("""
      INSERT INTO deepnull_private.market_calendar_versions(calendar_version,origin_kind,known_at,calendar_sha256)
      VALUES (:v,'FIXTURE',:at,:hash)
    """),
        {
            "v": version,
            "at": known_at if known_at is not None else cutoff - _H,
            "hash": hashlib.sha256(version.encode()).hexdigest(),
        },
    )
    conn.execute(
        text("""
      INSERT INTO deepnull_private.market_sessions (session_id,asset_id,source_id,starts_at,ends_at,calendar_version,state)
      VALUES (:id,:asset,:source,:start,:end,:v,:state)
    """),
        {
            "id": session,
            "asset": _ASSET,
            "source": _FIXTURE,
            "start": cutoff - _H,
            "end": cutoff + 2 * _H,
            "v": version,
            "state": opening,
        },
    )
    conn.execute(
        text("""
      UPDATE deepnull_private.market_calendar_versions SET sealed_at=clock_timestamp() WHERE calendar_version=:v
    """),
        {"v": version},
    )
    return session


def _fixture_run(conn: Connection, at: datetime) -> UUID:
    run = uuid4()
    conn.execute(
        text("""
      INSERT INTO public.ingest_runs (run_id,source_id,started_at,finished_at,status)
      VALUES (:run,:source,:at,:at,'SUCCESS')
    """),
        {"run": run, "source": _FIXTURE, "at": at},
    )
    return run


def _quote(
    conn: Connection,
    run: UUID,
    event: datetime,
    price: str,
    *,
    key: str | None = None,
    available: datetime | None = None,
    revision: int = 1,
    quality: str = "VALID",
) -> UUID:
    quote_id = uuid4()
    conn.execute(
        text("""
      INSERT INTO public.market_observations
        (observation_id,source_id,asset_id,run_id,event_key,revision,event_at,available_at,
         ingested_at,availability_basis,raw_value,raw_unit,price,price_unit,kind,payload_hash,quality)
      VALUES (:id,:source,:asset,:run,:key,:rev,:event,:available,:available,
         'LIVE_OBSERVED',:price,'IRR_PER_GRAM',:price,'IRR_PER_GRAM','QUOTE',:sha,:quality)
    """),
        {
            "id": quote_id,
            "source": _FIXTURE,
            "asset": _ASSET,
            "run": run,
            "key": key if key is not None else quote_id.hex,
            "rev": revision,
            "event": event,
            "available": available if available is not None else event,
            "price": Decimal(price),
            "sha": hashlib.sha256(quote_id.bytes).hexdigest(),
            "quality": quality,
        },
    )
    return quote_id


def _forecast(admin: Engine, at: datetime) -> tuple[UUID, UUID]:
    with admin.begin() as conn:
        slot = schedule_fixture_slot(conn, at, grid_minutes=60)
        fence = claim_fixture_slot(conn, slot, uuid4(), lease_seconds=10)
        assert fence
        forecast = finalize_fixture_no_signal(conn, fence)
    return slot, forecast


def test_pending_and_unresolved_are_distinct_and_idempotent(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, _worker, api = databases
    slot, forecast = _forecast(admin, _T)
    pending = read_fixture_forecast_ledger(api, slot_id=slot)[0]
    assert pending.forecast_id == forecast and pending.forecast_status == "NO_SIGNAL"
    assert pending.target_at - pending.as_of == _H and pending.data_mode == "FIXTURE"
    assert pending.outcome_status == "PENDING" and pending.label is None
    with admin.begin() as conn:
        assert schedule_fixture_slot(conn, _T, grid_minutes=60) == slot
        assert claim_fixture_slot(conn, slot, uuid4(), lease_seconds=10) is None
        append_fixture_outcome(
            conn, forecast, revision=1, reason=FixtureOutcomeReason.BASE_UNAVAILABLE
        )
    unresolved = read_fixture_forecast_ledger(api, slot_id=slot)[0]
    assert unresolved.outcome_status == "UNRESOLVED" and unresolved.outcome_revision == 1
    assert unresolved.outcome_reason is FixtureOutcomeReason.BASE_UNAVAILABLE
    assert unresolved.label is None and unresolved.actual_return is None
    assert unresolved.horizon_error_us is None


def test_fixture_outcome_uses_true_bound_ids_and_frozen_maturity(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, _worker, api = databases
    origin = _T + timedelta(days=1)
    target = origin + _H
    key = f"qa-target:{uuid4().hex}"
    with admin.begin() as conn:
        session_id = _sealed_calendar(conn, origin)
        run = _fixture_run(conn, origin)
        base = _quote(conn, run, origin - timedelta(seconds=10), "100")
        before = _quote(conn, run, target - timedelta(microseconds=500000), "101", key=key)
        after = _quote(conn, run, target + timedelta(microseconds=500000), "200")
        corrected = _quote(
            conn,
            run,
            target - timedelta(microseconds=500000),
            "99",
            key=key,
            revision=2,
            available=target + timedelta(minutes=6),
        )
        slot = schedule_fixture_slot(conn, origin, grid_minutes=60)
        fence = claim_fixture_slot(conn, slot, uuid4(), lease_seconds=10)
        assert fence
        forecast = finalize_fixture_no_signal(
            conn, fence, reference_quote_id=base, session_id=session_id
        )
    for wrong in (after, base, corrected):
        with pytest.raises(DBAPIError, match="eligible benchmark") as error, admin.begin() as conn:
            append_fixture_outcome(conn, forecast, revision=1, target_quote_id=wrong)
        _state(error, "23514")
    with admin.begin() as conn:
        append_fixture_outcome(conn, forecast, revision=1, target_quote_id=before)
    first = read_fixture_forecast_ledger(api, slot_id=slot)[0]
    assert first.outcome_status == "RESOLVED" and first.label is Direction.UP
    assert first.actual_return == pytest.approx(0.009950330853168)
    assert first.horizon_error_us == -500000 and first.outcome_revision == 1
    assert first.reference_price_irr == first.actual_base_price_irr == Decimal("100")
    assert first.actual_target_price_irr == Decimal("101")
    assert first.actual_base_quote_at == first.reference_quote_at == origin - timedelta(seconds=10)
    assert first.actual_target_quote_at == target - timedelta(microseconds=500000)

    with admin.begin() as conn:
        append_fixture_outcome(conn, forecast, revision=2, target_quote_id=corrected)
    revised = read_fixture_forecast_ledger(api, slot_id=slot)[0]
    assert revised.label is Direction.DOWN and revised.outcome_revision == 2
    assert revised.forecast_id == first.forecast_id and revised.as_of == first.as_of
    with admin.connect() as conn:
        evidence = conn.execute(
            text("""
          SELECT base_quote_id,target_quote_id,evidence_cutoff FROM deepnull_private.outcomes
          WHERE forecast_id=:id ORDER BY revision
        """),
            {"id": forecast},
        ).all()
    assert evidence[0] == (base, before, target + timedelta(minutes=5))
    assert (
        evidence[1][0:2] == (base, corrected)
        and evidence[1].evidence_cutoff > evidence[0].evidence_cutoff
    )


def test_reference_must_have_been_known_and_later_calendar_can_close(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, _worker, api = databases
    origin = _T + timedelta(days=2)
    with admin.begin() as conn:
        session_id = _sealed_calendar(conn, origin)
        run = _fixture_run(conn, origin)
        base = _quote(conn, run, origin - timedelta(seconds=5), "100")
        late_base = _quote(conn, run, origin, "250", available=origin + timedelta(seconds=30))
        target = _quote(conn, run, origin + _H, "101")
        _sealed_calendar(conn, origin, known_at=origin + timedelta(seconds=2), opening="CLOSED")
        slot = schedule_fixture_slot(conn, origin, grid_minutes=60)
        fence = claim_fixture_slot(conn, slot, uuid4(), lease_seconds=10)
        assert fence
        with (
            pytest.raises(DBAPIError, match="reference is not usable") as error,
            conn.begin_nested(),
        ):
            finalize_fixture_no_signal(
                conn, fence, reference_quote_id=late_base, session_id=session_id
            )
        _state(error, "23514")
        forecast = finalize_fixture_no_signal(
            conn, fence, reference_quote_id=base, session_id=session_id
        )
    with pytest.raises(DBAPIError, match="eligible benchmark") as error, admin.begin() as conn:
        append_fixture_outcome(conn, forecast, revision=1, target_quote_id=target)
    _state(error, "23514")
    with admin.begin() as conn:
        append_fixture_outcome(
            conn, forecast, revision=1, reason=FixtureOutcomeReason.MARKET_CLOSED
        )
    assert (
        read_fixture_forecast_ledger(api, slot_id=slot)[0].outcome_reason
        is FixtureOutcomeReason.MARKET_CLOSED
    )


def test_slot_claim_race_expiry_and_stale_generation(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, _worker, api = databases
    with admin.begin() as conn:
        slot = schedule_fixture_slot(conn, _T + timedelta(days=3), grid_minutes=60)

    def contender(_: int) -> FixtureSlotFence | None:
        with admin.begin() as conn:
            return claim_fixture_slot(conn, slot, uuid4(), lease_seconds=1)

    with ThreadPoolExecutor(max_workers=2) as pool:
        acquired = [f for f in pool.map(contender, range(2)) if f is not None]
    assert len(acquired) == 1
    first = acquired[0]
    with admin.connect() as conn:
        conn.execute(text("SELECT pg_sleep(1.05)"))
    with admin.begin() as conn:
        second = claim_fixture_slot(conn, slot, uuid4(), lease_seconds=10)
        assert second and second.generation == 2
    for stale in (first, replace(second, owner=uuid4())):
        with pytest.raises(DBAPIError, match="lease is stale") as error, admin.begin() as conn:
            finalize_fixture_no_signal(conn, stale)
        _state(error, "P0002")
    with admin.begin() as conn:
        finalize_fixture_no_signal(conn, second)
    assert read_fixture_forecast_ledger(api, slot_id=slot)[0].slot_state == "FINAL"


def test_late_commit_rolls_back_both_forecast_and_slot(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, _worker, api = databases
    with admin.begin() as conn:
        slot = schedule_fixture_slot(conn, _T + timedelta(days=4), grid_minutes=60)
    with (
        pytest.raises(DBAPIError, match="same valid lease transaction") as error,
        admin.begin() as conn,
    ):
        fence = claim_fixture_slot(conn, slot, uuid4(), lease_seconds=1)
        assert fence
        finalize_fixture_no_signal(conn, fence)
        conn.execute(text("SELECT pg_sleep(1.1)"))
    _state(error, "P0002")
    row = read_fixture_forecast_ledger(api, slot_id=slot)[0]
    assert row.slot_state == "SCHEDULED" and row.forecast_id is None and row.outcome_status is None


def test_direct_signal_and_partial_finalize_are_rejected(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, _worker, api = databases
    with admin.begin() as conn:
        slot = schedule_fixture_slot(conn, _T + timedelta(days=5), grid_minutes=60)
    for status, state in (("SIGNAL", "23514"), ("NO_SIGNAL", "P0002")):
        with pytest.raises(DBAPIError) as error, admin.begin() as conn:
            assert claim_fixture_slot(conn, slot, uuid4(), lease_seconds=10)
            conn.execute(
                _DIRECT_FORECAST,
                {"id": uuid4(), "slot": slot, "status": status, "ref": None, "session": None},
            )
        _state(error, state)
    assert read_fixture_forecast_ledger(api, slot_id=slot)[0].forecast_id is None


def test_forged_returns_immature_outcomes_and_mutation_fail_closed(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, _worker, _api = databases
    with admin.connect() as conn:
        now = conn.execute(text("SELECT date_trunc('minute',clock_timestamp())")).scalar_one()
    _slot, immature = _forecast(admin, now)
    with pytest.raises(DBAPIError, match="immature") as error, admin.begin() as conn:
        append_fixture_outcome(
            conn, immature, revision=1, reason=FixtureOutcomeReason.TARGET_UNAVAILABLE
        )
    _state(error, "23514")
    slot, forecast = _forecast(admin, _T + timedelta(days=6))
    with (
        pytest.raises(DBAPIError, match="derived from its quote IDs") as error,
        admin.begin() as conn,
    ):
        conn.execute(
            text("""
            INSERT INTO deepnull_private.outcomes(outcome_id,forecast_id,revision,status,actual_return)
            VALUES (:id,:forecast,1,'RESOLVED',0.005)
        """),
            {"id": uuid4(), "forecast": forecast},
        )
    _state(error, "23514")
    with admin.begin() as conn:
        outcome = append_fixture_outcome(
            conn, forecast, revision=1, reason=FixtureOutcomeReason.BASE_UNAVAILABLE
        )
    for statement, params in (
        (
            "UPDATE deepnull_private.forecasts SET reasons=reasons WHERE forecast_id=:id",
            {"id": forecast},
        ),
        ("DELETE FROM deepnull_private.outcomes WHERE outcome_id=:id", {"id": outcome}),
        (
            "UPDATE deepnull_private.forecast_slots SET as_of=as_of+interval '1 minute' WHERE slot_id=:id",
            {"id": slot},
        ),
    ):
        with pytest.raises(DBAPIError) as error, admin.begin() as conn:
            conn.execute(text(statement), params)
        _state(error, "55000")


def test_fixture_view_is_read_only_and_authentic_view_never_projects(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, worker, api = databases
    for engine, stmt in (
        (api, "SELECT * FROM deepnull_private.forecasts"),
        (worker, "SELECT * FROM deepnull_private.outcomes"),
        (worker, "SELECT * FROM api_fixture_forecast_ledger"),
        (api, "DELETE FROM api_fixture_forecast_ledger WHERE false"),
    ):
        with pytest.raises(DBAPIError) as error, engine.begin() as conn:
            conn.execute(text(stmt))
        # Non-updatable security-barrier view may reject DELETE at rewrite or permissions stage.
        assert getattr(error.value.orig, "sqlstate", None) in ("42501", "55000")
    for engine in (worker, admin):
        with pytest.raises(FixtureLedgerError, match="authenticated fixture reader"):
            read_fixture_forecast_ledger(engine)
    assert is_api_ready(api, fixture_mode=True) and not is_api_ready(api, fixture_mode=False)
    auth_url = os.getenv("DEEPNULL_TEST_AUTH_MIGRATE_DATABASE_URL")
    if not auth_url:
        pytest.skip("Set DEEPNULL_TEST_AUTH_MIGRATE_DATABASE_URL for authentic scope guard")
    auth_admin_url = make_url(auth_url)
    if not re.fullmatch(
        r"deepnull_collectcheck_[a-z0-9_]+", auth_admin_url.database or ""
    ) or auth_admin_url.host not in (
        "db",
        "127.0.0.1",
        "::1",
        "localhost",
    ):
        pytest.fail("Use only an isolated authentic-shaped disposable DB")
    auth_admin = make_engine(auth_admin_url)
    auth_api = make_engine(api.url.set(database=auth_admin_url.database))
    try:
        with auth_admin.begin() as conn:
            command.upgrade(_config(conn), "head")
        assert is_api_ready(auth_api, fixture_mode=False)
        with auth_api.connect() as conn:
            assert (
                conn.execute(text("SELECT count(*) FROM api_fixture_forecast_ledger")).scalar_one()
                == 0
            )
        with pytest.raises(FixtureLedgerError, match="authenticated fixture reader"):
            read_fixture_forecast_ledger(auth_api)
        with (
            pytest.raises(DBAPIError, match="Authentic forecast slots") as error,
            auth_admin.begin() as conn,
        ):
            conn.execute(
                text("""
              INSERT INTO deepnull_private.forecast_slots(slot_id,asset_id,as_of,target_at,grid_minutes,state)
              VALUES (:id,:asset,:at,:target,60,'SCHEDULED')
            """),
                {"id": uuid4(), "asset": _ASSET, "at": _T, "target": _T + _H},
            )
        _state(error, "42501")
        with pytest.raises(DBAPIError, match="Downgrade restricted"), auth_admin.begin() as conn:
            command.downgrade(_config(conn), "p08_0005")
    finally:
        auth_admin.dispose()
        auth_api.dispose()


def test_upgrade_from_p08_and_fixture_only_rollback_are_transactional(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, _worker, _api = databases
    with admin.connect() as conn, conn.begin() as txn:
        config = _config(conn)
        command.downgrade(config, "p08_0005")
        assert (
            conn.execute(text("SELECT version_num FROM api_schema_status")).scalar_one()
            == "p08_0005"
        )
        assert conn.execute(
            text("SELECT to_regclass('public.api_fixture_forecast_ledger') IS NULL")
        ).scalar_one()
        command.upgrade(config, "head")
        assert (
            conn.execute(text("SELECT version_num FROM api_schema_status")).scalar_one()
            == SCHEMA_REVISION
        )
        assert conn.execute(
            text("SELECT to_regclass('public.api_fixture_forecast_ledger') IS NOT NULL")
        ).scalar_one()
        txn.rollback()


def test_fixture_history_window_detail_and_total_keyset_order(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, _worker, api = databases
    origin = _T + timedelta(days=8)
    forecasts: list[UUID] = []
    with admin.begin() as conn:
        for grid in (30, 60):
            slot = schedule_fixture_slot(conn, origin, grid_minutes=grid)
            fence = claim_fixture_slot(conn, slot, uuid4(), lease_seconds=10)
            assert fence
            forecasts.append(finalize_fixture_no_signal(conn, fence))
        schedule_fixture_slot(conn, origin, grid_minutes=5)
        schedule_fixture_slot(conn, origin + _H, grid_minutes=60)
    exact = read_fixture_forecast_ledger(api, forecast_id=forecasts[0], limit=1)
    assert len(exact) == 1 and exact[0].forecast_id == forecasts[0]
    params = {"start_at": origin, "end_at": origin + _H, "finalized_only": True, "limit": 1}
    first = read_fixture_forecast_ledger(api, **params)[0]
    assert first.forecast_id == max(forecasts)
    rest = read_fixture_forecast_ledger(api, after=(first.as_of, max(forecasts)), **params)
    assert len(rest) == 1 and rest[0].forecast_id == min(forecasts)
    assert not read_fixture_forecast_ledger(api, after=(first.as_of, min(forecasts)), **params)


def test_outcome_state_filter_is_applied_before_pagination(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, _worker, api = databases
    origin = _T + timedelta(days=9)
    _, older = _forecast(admin, origin)
    _, newer = _forecast(admin, origin + _H)
    with admin.begin() as conn:
        append_fixture_outcome(
            conn, older, revision=1, reason=FixtureOutcomeReason.BASE_UNAVAILABLE
        )
    filters = {"start_at": origin, "end_at": origin + 2 * _H, "finalized_only": True}
    most_recent = read_fixture_forecast_ledger(api, limit=1, **filters)
    assert most_recent[0].forecast_id == newer and most_recent[0].outcome_status == "PENDING"
    selected = read_fixture_forecast_ledger(api, limit=1, outcome_state="UNRESOLVED", **filters)
    assert selected[0].forecast_id == older
    assert len(read_fixture_forecast_ledger(api, limit=201, **filters)) == 2


def test_fixture_ledger_through_composed_private_api(
    databases: tuple[Engine, Engine, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from deepnull.api.main import app_from_env
    from deepnull.clock import utc_iso

    admin, _worker, api = databases
    origin = _T + timedelta(days=12)
    _, older = _forecast(admin, origin)
    _, newer = _forecast(admin, origin + _H)
    with admin.begin() as conn:
        append_fixture_outcome(
            conn, older, revision=1, reason=FixtureOutcomeReason.BASE_UNAVAILABLE
        )

    token = "fixture-test-read-token-with-32-chars"
    monkeypatch.setenv("DEEPNULL_PROFILE", "test")
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "true")
    monkeypatch.setenv("DEEPNULL_DATABASE_URL", api.url.render_as_string(hide_password=False))
    monkeypatch.setenv("DEEPNULL_READ_TOKEN", token)
    monkeypatch.setenv("DEEPNULL_CURSOR_KEY", "d" * 64)
    monkeypatch.delenv("DEEPNULL_OPS_TOKEN", raising=False)
    headers = {"Authorization": "Bearer " + token}
    params = {"from": utc_iso(origin), "to": utc_iso(origin + 2 * _H), "limit": 1}

    with TestClient(app_from_env()) as client:
        assert client.get("/health/ready").status_code == 200
        assert client.get("/v1/forecasts", params=params).status_code == 401
        result = client.get("/v1/forecasts", params=params, headers=headers)
        assert result.status_code == 200
        first = result.json()
        assert first["data_mode"] == "FIXTURE" and first["next_cursor"]
        assert first["items"][0]["forecast_id"] == str(newer)
        assert first["items"][0]["outcome_state"] == "PENDING"
        assert first["items"][0]["direction"] is None
        next_page = client.get(
            "/v1/forecasts", params={**params, "cursor": first["next_cursor"]}, headers=headers
        )
        assert next_page.status_code == 200 and next_page.json()["next_cursor"] is None
        assert next_page.json()["items"][0]["outcome_state"] == "UNRESOLVED"
        detail = client.get(f"/v1/forecasts/{older}", headers=headers)
        assert detail.status_code == 200
        assert detail.json()["forecast"]["status"] == "NO_SIGNAL"
        assert detail.json()["outcome"]["reason_codes"] == ["BASE_UNAVAILABLE"]
        assert detail.json()["outcome"]["actual_direction"] is None


def test_fixture_label_keeps_decimal_precision_at_the_flat_boundary(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, _worker, api = databases
    # Adjacent NUMERIC(30,10) ticks straddle ln(target / base)=0.002
    # by about 10^-30. A double may report both returns as 0.002 but
    # their class must be derived before that lossy display conversion.
    for day, price, expected in (
        (10, "50100100066700013337.7790479365", Direction.FLAT),
        (11, "50100100066700013337.7790479366", Direction.UP),
    ):
        origin = _T + timedelta(days=day)
        with admin.begin() as conn:
            session = _sealed_calendar(conn, origin)
            run = _fixture_run(conn, origin)
            base = _quote(conn, run, origin, "50000000000000000000.0000000000")
            target = _quote(conn, run, origin + _H, price)
            slot = schedule_fixture_slot(conn, origin, grid_minutes=60)
            fence = claim_fixture_slot(conn, slot, uuid4(), lease_seconds=10)
            assert fence
            forecast = finalize_fixture_no_signal(
                conn, fence, reference_quote_id=base, session_id=session
            )
            append_fixture_outcome(conn, forecast, revision=1, target_quote_id=target)
        assert read_fixture_forecast_ledger(api, forecast_id=forecast)[0].label is expected
