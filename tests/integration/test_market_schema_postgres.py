"""Private DN-010 schema contracts on real PostgreSQL, using synthetic QA only."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, make_url, text
from sqlalchemy.exc import DBAPIError

from deepnull.storage import make_engine
from deepnull.storage.postgres import SCHEMA_REVISION

pytestmark = pytest.mark.integration
_ROOT = Path(__file__).resolve().parents[2]
_T = datetime(2000, 1, 1, 8, tzinfo=UTC)
_H = timedelta(hours=1)
_ASSET = "GOLD_18K_IRR_PER_GRAM"
_FIXTURE = "fixture:p01"

_VERSION = text("""
    INSERT INTO deepnull_private.market_calendar_versions
      (calendar_version,origin_kind,known_at,calendar_sha256)
    VALUES (:version,:mode,:known,:hash)
""")
_SESSION = text("""
    INSERT INTO deepnull_private.market_sessions
      (session_id,asset_id,source_id,starts_at,ends_at,calendar_version,state)
    VALUES (:id,:asset,:source,:start,:end,:version,:state)
""")
_BAR = text("""
    INSERT INTO deepnull_private.market_bars
      (bar_id,source_id,asset_id,price_unit,run_id,provider_symbol,mapping_version,
       grid_minutes,starts_at,ends_at,ingested_at,available_at,revision,
       open_price,high_price,low_price,close_price,volume,volume_unit,volume_basis,
       observation_count,kind,completeness,coverage_starts_at,coverage_ends_at,payload_hash)
    VALUES (:id,:source,:asset,:unit,:run,:symbol,:version,
      :grid,:start,:end,:receipt,:available,:revision,
      :open,:high,:low,:close,:volume,:volunit,:basis,
      :count,:kind,:coverage,:cover_start,:cover_end,:hash)
""")


def _config(conn: Connection) -> Config:
    config = Config(str(_ROOT / "alembic.ini"))
    config.attributes["connection"] = conn
    return config


@contextmanager
def _rollback(engine: Engine) -> Iterator[Connection]:
    with engine.connect() as conn, conn.begin() as txn:
        try:
            yield conn
        finally:
            txn.rollback()


@pytest.fixture(scope="module")
def fixture_db() -> Iterator[Engine]:
    url = os.getenv("DEEPNULL_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set DEEPNULL_TEST_DATABASE_URL for market schema integration")
    if not re.fullmatch(r"deepnull_test(?:_[a-z0-9_]+)?", make_url(url).database or ""):
        pytest.fail("Use only a disposable deepnull_test database")
    engine = make_engine(url)
    try:
        with engine.begin() as conn:
            assert conn.execute(
                text("SELECT current_database()=:db"), {"db": engine.url.database}
            ).scalar_one()
            command.upgrade(_config(conn), "head")
        yield engine
    finally:
        engine.dispose()


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _version(conn: Connection, date: datetime = _T, mode: str = "FIXTURE") -> str:
    version = f"qa-{uuid4().hex}"
    conn.execute(_VERSION, {"version": version, "mode": mode, "known": date, "hash": _sha(version)})
    return version


def _session(conn: Connection, calendar_version: str, **overrides: object) -> None:
    params = {
        "id": uuid4(),
        "asset": _ASSET,
        "source": None,
        "start": _T,
        "end": _T + _H,
        "version": calendar_version,
        "state": "OPEN",
    } | overrides
    conn.execute(_SESSION, params)


def _mapping_and_run(conn: Connection) -> tuple[str, UUID]:
    symbol = f"SYNTHETIC_BAR_QA_{uuid4().hex}"
    run = uuid4()
    conn.execute(
        text("""
      INSERT INTO public.source_symbols
        (id,source_id,asset_id,provider_symbol,provider_unit,valid_from,valid_until,mapping_version)
      VALUES (:id,:source,:asset,:symbol,'IRR_PER_GRAM',:start,:until,'qa-v1')
    """),
        {
            "id": uuid4(),
            "source": _FIXTURE,
            "asset": _ASSET,
            "symbol": symbol,
            "start": _T,
            "until": _T + _H,
        },
    )
    conn.execute(
        text("""
        INSERT INTO public.ingest_runs (run_id,source_id,started_at,finished_at,status)
        VALUES (:run,:source,:start,:end,'SUCCESS')
    """),
        {"run": run, "source": _FIXTURE, "start": _T, "end": _T + _H},
    )
    return symbol, run


def _bar_values(symbol: str, run: UUID, /, **overrides: object) -> dict[str, object]:
    return {
        "id": uuid4(),
        "source": _FIXTURE,
        "asset": _ASSET,
        "unit": "IRR_PER_GRAM",
        "run": run,
        "symbol": symbol,
        "version": "qa-v1",
        "grid": 60,
        "start": _T,
        "end": _T + _H,
        "receipt": _T + _H,
        "available": _T + _H + timedelta(seconds=30),
        "revision": 1,
        "open": Decimal("100.0100000001"),
        "high": Decimal("102.1"),
        "low": Decimal("97.5"),
        "close": Decimal("100.1"),
        "volume": None,
        "volunit": None,
        "basis": None,
        "count": None,
        "kind": "PROVIDER_BAR",
        "coverage": "COMPLETE",
        "cover_start": _T,
        "cover_end": _T + _H,
        "hash": _sha("native-fixture:" + symbol),
    } | overrides


def _state(error: pytest.ExceptionInfo[DBAPIError], expected: str) -> None:
    assert getattr(error.value.orig, "sqlstate", None) == expected


def test_sealed_calendars_have_point_in_time_version_and_exact_scope(fixture_db: Engine) -> None:
    with _rollback(fixture_db) as conn:
        query = text("""
            SELECT calendar_version FROM deepnull_private.market_calendar_versions
            WHERE sealed_at IS NOT NULL AND origin_kind='FIXTURE' AND known_at<=:at
            ORDER BY known_at DESC LIMIT 1
        """)
        cutoff = _T + timedelta(minutes=10)
        previously_visible = conn.execute(query, {"at": cutoff}).scalar_one_or_none()
        # Older than the slot, but after the explicitly dated QA demo calendar.
        old = _version(conn, _T - timedelta(hours=2))
        later = _version(conn, _T + timedelta(minutes=30))
        _session(conn, old)
        _session(conn, old, start=_T + _H, end=_T + 2 * _H, state="UNKNOWN")
        _session(conn, old, source=_FIXTURE, state="CLOSED")
        _session(conn, later, state="CLOSED")
        # Another fixture suite may already have sealed an older demo version.
        # This version must not change point-in-time selection until it seals.
        assert conn.execute(query, {"at": cutoff}).scalar_one_or_none() == previously_visible
        conn.execute(
            text("""
            UPDATE deepnull_private.market_calendar_versions SET sealed_at=clock_timestamp()
            WHERE calendar_version IN (:old,:new)
        """),
            {"old": old, "new": later},
        )
        assert conn.execute(query, {"at": cutoff}).scalar_one() == old
        assert conn.execute(query, {"at": _T + _H}).scalar_one() == later
        query = text("""
            SELECT state FROM deepnull_private.market_sessions
            WHERE calendar_version=:v AND asset_id=:asset AND source_id IS NOT DISTINCT FROM :source
              AND starts_at<=:at AND :at<ends_at
        """)
        assert (
            conn.execute(
                query, {"v": old, "asset": _ASSET, "source": None, "at": _T + _H}
            ).scalar_one()
            == "UNKNOWN"
        )
        assert (
            conn.execute(
                query, {"v": old, "asset": _ASSET, "source": _FIXTURE, "at": _T}
            ).scalar_one()
            == "CLOSED"
        )
        assert (
            conn.execute(query, {"v": old, "asset": _ASSET, "source": None, "at": _T}).scalar_one()
            == "OPEN"
        )


@pytest.mark.parametrize("source", [None, _FIXTURE])
def test_overlaps_are_rejected_in_same_scope_and_version(
    fixture_db: Engine, source: str | None
) -> None:
    with _rollback(fixture_db) as conn:
        version = _version(conn)
        _session(conn, version, source=source)
        with pytest.raises(DBAPIError) as error:
            _session(conn, version, source=source, start=_T + timedelta(minutes=5), state="CLOSED")
        _state(error, "23P01")


@pytest.mark.parametrize(
    ("overrides", "state"),
    [
        ({"end": _T}, "23514"),
        ({"state": "ASSUMED_OPEN"}, "23514"),
        ({"asset": "bogus"}, "23503"),
        ({"source": "qa:unknown"}, "23503"),
        ({"version": "missing-version"}, "23503"),
    ],
)
def test_session_constraints(fixture_db: Engine, overrides: dict[str, object], state: str) -> None:
    with _rollback(fixture_db) as conn:
        version = _version(conn)
        with pytest.raises(DBAPIError) as error:
            _session(conn, version, **overrides)
        _state(error, state)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE deepnull_private.market_calendar_versions SET known_at=clock_timestamp() WHERE calendar_version=:v",
        "UPDATE deepnull_private.market_calendar_versions SET sealed_at=NULL WHERE calendar_version=:v",
        "DELETE FROM deepnull_private.market_calendar_versions WHERE calendar_version=:v",
        "UPDATE deepnull_private.market_sessions SET state='CLOSED' WHERE calendar_version=:v",
        "DELETE FROM deepnull_private.market_sessions WHERE calendar_version=:v",
    ],
)
def test_calendar_and_session_history_are_immutable(fixture_db: Engine, statement: str) -> None:
    with _rollback(fixture_db) as conn:
        version = _version(conn)
        _session(conn, version)
        conn.execute(
            text("""
          UPDATE deepnull_private.market_calendar_versions SET sealed_at=clock_timestamp() WHERE calendar_version=:v
        """),
            {"v": version},
        )
        with pytest.raises(DBAPIError) as error:
            conn.execute(text(statement), {"v": version})
        _state(error, "55000")


def test_sealed_snapshot_rejects_late_interval(fixture_db: Engine) -> None:
    with _rollback(fixture_db) as conn:
        version = _version(conn)
        _session(conn, version)
        conn.execute(
            text("""
          UPDATE deepnull_private.market_calendar_versions SET sealed_at=clock_timestamp() WHERE calendar_version=:v
        """),
            {"v": version},
        )
        with pytest.raises(DBAPIError, match="sealed calendar") as error:
            _session(conn, version, start=_T + _H, end=_T + 2 * _H)
        _state(error, "55000")


def test_calendar_modes_and_future_knowledge_do_not_seed_fixture_scope(fixture_db: Engine) -> None:
    for mode, date in (("AUTHENTIC", _T), ("FIXTURE", datetime(2099, 1, 1, tzinfo=UTC))):
        with _rollback(fixture_db) as conn, pytest.raises(DBAPIError) as error:
            _version(conn, date, mode)
        _state(error, "23514")


def test_native_fixture_bar_is_exact_and_unknowns_are_null(fixture_db: Engine) -> None:
    with _rollback(fixture_db) as conn:
        symbol, run = _mapping_and_run(conn)
        params = _bar_values(symbol, run)
        conn.execute(_BAR, params)
        row = conn.execute(
            text("""
          SELECT open_price,ends_at,ingested_at,available_at,volume,observation_count
          FROM deepnull_private.market_bars WHERE bar_id=:id
        """),
            {"id": params["id"]},
        ).one()
        assert row.open_price == Decimal("100.0100000001")
        assert row.ends_at == row.ingested_at == _T + _H < row.available_at
        assert row.volume is None and row.observation_count is None


@pytest.mark.parametrize(
    ("overrides", "state"),
    [
        ({"open": Decimal("NaN")}, "23514"),
        ({"high": Decimal("NaN")}, "23514"),
        ({"low": Decimal("-1")}, "23514"),
        ({"close": Decimal("102.2")}, "23514"),
        ({"close": Decimal("90")}, "23514"),
        ({"grid": 30}, "23514"),
        ({"revision": 0}, "23514"),
        ({"available": _T + _H - timedelta(minutes=1)}, "23514"),
        ({"receipt": _T + _H - timedelta(microseconds=1)}, "23514"),
        ({"available": datetime(2099, 1, 1, tzinfo=UTC)}, "23514"),
        ({"volume": Decimal("1")}, "23514"),
        ({"volume": Decimal("-1"), "basis": "PROVIDER_REPORTED", "volunit": "GRAM"}, "23514"),
        ({"volume": Decimal("NaN"), "basis": "PROVIDER_REPORTED", "volunit": "GRAM"}, "23514"),
        ({"count": 0}, "23514"),
        ({"cover_start": None}, "23514"),
        ({"coverage": "UNKNOWN"}, "23514"),
        ({"coverage": "PARTIAL"}, "23514"),
        ({"kind": "DERIVED_FROM_ARCHIVE"}, "23514"),
        ({"symbol": "UNKNOWN"}, "23514"),
        ({"asset": "USD_IRR_FREE", "unit": "IRR_PER_USD"}, "23514"),
        ({"unit": "IRR_PER_USD"}, "23503"),
        ({"run": UUID(int=0)}, "23503"),
    ],
)
def test_bad_native_bar_is_refused(
    fixture_db: Engine,
    overrides: dict[str, object],
    state: str,
) -> None:
    with _rollback(fixture_db) as conn:
        symbol, run = _mapping_and_run(conn)
        with pytest.raises(DBAPIError) as error:
            conn.execute(_BAR, _bar_values(symbol, run, **overrides))
        _state(error, state)


def test_native_bar_revisions_are_distinct_and_not_updates(fixture_db: Engine) -> None:
    with _rollback(fixture_db) as conn:
        symbol, run = _mapping_and_run(conn)
        original = _bar_values(symbol, run)
        conn.execute(_BAR, original)
        correction = _bar_values(
            symbol,
            run,
            revision=2,
            volume=Decimal("0"),
            volunit="GRAM",
            basis="PROVIDER_REPORTED",
            count=2,
            coverage="PARTIAL",
            cover_end=_T + timedelta(minutes=45),
            hash=_sha("qa-provider-bar-correction"),
            available=_T + _H + timedelta(minutes=2),
        )
        conn.execute(_BAR, correction)
        rows = conn.execute(
            text("""
          SELECT revision,completeness,volume FROM deepnull_private.market_bars
          WHERE source_id=:source AND provider_symbol=:symbol ORDER BY revision
        """),
            {"source": _FIXTURE, "symbol": symbol},
        ).all()
        assert rows == [(1, "COMPLETE", None), (2, "PARTIAL", Decimal("0"))]
        with pytest.raises(DBAPIError, match="immutable ledger") as error:
            conn.execute(
                text(
                    "UPDATE deepnull_private.market_bars SET close_price=open_price WHERE bar_id=:id"
                ),
                {"id": original["id"]},
            )
        _state(error, "55000")


def test_p02_forward_upgrade_and_test_only_rollback(fixture_db: Engine) -> None:
    with _rollback(fixture_db) as conn:
        config = _config(conn)
        command.downgrade(config, "p02_0002")
        assert (
            conn.execute(text("SELECT version_num FROM public.api_schema_status")).scalar_one()
            == "p02_0002"
        )
        assert conn.execute(
            text("SELECT to_regclass('deepnull_private.market_sessions') IS NULL")
        ).scalar_one()
        command.upgrade(config, "head")
        assert (
            conn.execute(text("SELECT version_num FROM public.api_schema_status")).scalar_one()
            == SCHEMA_REVISION
        )
        assert conn.execute(
            text("SELECT to_regclass('deepnull_private.market_sessions') IS NOT NULL")
        ).scalar_one()


@pytest.mark.parametrize(
    "env", ["DEEPNULL_TEST_WORKER_DATABASE_URL", "DEEPNULL_TEST_API_DATABASE_URL"]
)
def test_worker_and_api_cannot_read_or_write_private_market_metadata(
    fixture_db: Engine,
    env: str,
) -> None:
    url = os.getenv(env)
    if not url:
        pytest.skip(f"Set {env} for direct private schema privilege checks")
    assert make_url(url).database == fixture_db.url.database
    runtime = make_engine(url)
    try:
        for stmt in (
            "SELECT 1 FROM deepnull_private.market_calendar_versions",
            "SELECT 1 FROM deepnull_private.market_sessions",
            "SELECT 1 FROM deepnull_private.market_bars",
            "INSERT INTO deepnull_private.market_bars DEFAULT VALUES",
        ):
            with pytest.raises(DBAPIError) as error, runtime.begin() as conn:
                conn.execute(text(stmt))
            _state(error, "42501")
    finally:
        runtime.dispose()


def test_authentic_database_refuses_even_migrator_bar_writes_and_downgrade() -> None:
    url = os.getenv("DEEPNULL_TEST_AUTH_MIGRATE_DATABASE_URL")
    if not url:
        pytest.skip(
            "Set DEEPNULL_TEST_AUTH_MIGRATE_DATABASE_URL for authentic scope refusal checks"
        )
    parsed = make_url(url)
    if not re.fullmatch(
        r"deepnull_collectcheck_[a-z0-9_]+", parsed.database or ""
    ) or parsed.host not in (
        "db",
        "127.0.0.1",
        "::1",
        "localhost",
    ):
        pytest.fail("Use only a dedicated authentic-shaped disposable database")
    engine = make_engine(url)
    try:
        with engine.begin() as conn:
            assert conn.execute(
                text("SELECT current_database()=:db AND NOT public.dn_fixture_db()"),
                {"db": parsed.database},
            ).scalar_one()
            command.upgrade(_config(conn), "head")
        with _rollback(engine) as conn:
            v = _version(conn, mode="AUTHENTIC")
            _session(conn, v)
            with pytest.raises(DBAPIError, match="Authentic market bars are not admitted") as error:
                conn.execute(_BAR, _bar_values("UNADMITTED", uuid4(), source="qa:not-a-provider"))
            _state(error, "42501")
        with _rollback(engine) as conn, pytest.raises(DBAPIError, match="Downgrade restricted"):
            command.downgrade(_config(conn), "p02_0002")
    finally:
        engine.dispose()


def test_bar_revision_must_be_contiguous_without_backdating(fixture_db: Engine) -> None:
    with _rollback(fixture_db) as conn:
        symbol, run = _mapping_and_run(conn)
        with (
            pytest.raises(DBAPIError, match="revision or availability") as error,
            conn.begin_nested(),
        ):
            conn.execute(_BAR, _bar_values(symbol, run, revision=2))
        _state(error, "23514")
        conn.execute(_BAR, _bar_values(symbol, run))
        for changes in (
            {"revision": 3, "available": _T + _H + timedelta(minutes=1)},
            {"revision": 2, "available": _T + _H + timedelta(seconds=30)},
        ):
            with (
                pytest.raises(DBAPIError, match="revision or availability") as error,
                conn.begin_nested(),
            ):
                conn.execute(
                    _BAR, _bar_values(symbol, run, hash=_sha("other-bar-content"), **changes)
                )
            _state(error, "23514")
