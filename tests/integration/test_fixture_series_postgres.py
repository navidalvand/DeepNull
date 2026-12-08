"""Authenticated fixture series on real PostgreSQL, no provider traffic."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, make_url, text
from sqlalchemy.exc import DBAPIError

from deepnull.domain.assets import Asset, Unit
from deepnull.storage import make_engine
from deepnull.storage.fixture_archive import seed_fixture_archive
from deepnull.storage.fixture_series import (
    FixtureNativeBar,
    FixtureSeriesError,
    FixtureSeriesPoint,
    read_fixture_market_series,
)
from deepnull.storage.postgres import SCHEMA_REVISION, is_api_ready

pytestmark = pytest.mark.integration
_ROOT = Path(__file__).resolve().parents[2]
# Keep synthetic series older than the separate P01 latest-price sample.
_T = datetime(1998, 1, 1, 8, tzinfo=UTC)
_M = timedelta(minutes=1)
_H = timedelta(hours=1)
_GOLD = Asset.GOLD_18K_IRR_PER_GRAM
_SOURCE = "fixture:p01"
_VIEWS = ("api_fixture_series_sources", "api_fixture_series_points", "api_fixture_series_bars")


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
                text("SELECT current_database()=:db AND public.dn_fixture_db()"),
                {"db": admin_url.database},
            ).scalar_one()
            command.upgrade(_config(conn), "head")
        yield admin, worker, api
    finally:
        for engine in (admin, worker, api):
            engine.dispose()


def _run(conn: Connection, source: str = _SOURCE) -> UUID:
    run = uuid4()
    conn.execute(
        text("""
      INSERT INTO public.ingest_runs (run_id,source_id,started_at,finished_at,status)
      VALUES (:run,:source,:at,:at,'SUCCESS')
    """),
        {"run": run, "source": source, "at": _T},
    )
    return run


def _point(
    conn: Connection,
    run_id: UUID,
    key: str,
    event: datetime,
    price: str,
    *,
    source: str = _SOURCE,
    revision: int = 1,
    available: datetime | None = None,
    ingested: datetime | None = None,
    quality: str = "VALID",
    basis: str = "LIVE_OBSERVED",
    kind: str = "QUOTE",
) -> None:
    quote_id = uuid4()
    visible_at = available if available is not None else event
    conn.execute(
        text("""
      INSERT INTO public.market_observations
        (observation_id,source_id,asset_id,run_id,event_key,revision,event_at,available_at,
         ingested_at,availability_basis,raw_value,raw_unit,price,price_unit,kind,payload_hash,quality)
      VALUES (:id,:source,:asset,:run,:key,:rev,:event,:available,:ingested,
         :basis,:price,'IRR_PER_GRAM',:price,'IRR_PER_GRAM',:kind,:sha,:quality)
    """),
        {
            "id": quote_id,
            "source": source,
            "asset": _GOLD.value,
            "run": run_id,
            "key": key,
            "rev": revision,
            "event": event,
            "available": visible_at,
            "ingested": ingested if ingested is not None else visible_at,
            "basis": basis,
            "kind": kind,
            "price": Decimal(price),
            "sha": hashlib.sha256(quote_id.bytes).hexdigest(),
            "quality": quality,
        },
    )


def _read(api: Engine, at: datetime, *, cutoff: datetime | None = None, limit: int = 2001):
    return read_fixture_market_series(
        api, asset=_GOLD, source_id=_SOURCE, from_at=at, to_at=at + _H, as_of=cutoff, limit=limit
    )


def _values(items: tuple[FixtureSeriesPoint | FixtureNativeBar, ...]) -> dict[datetime, Decimal]:
    return {p.event_at: p.price for p in items if isinstance(p, FixtureSeriesPoint)}


def test_point_revision_is_resolved_before_range_quality_and_receipt_filter(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, _worker, api = databases
    group = uuid4().hex
    with admin.begin() as conn:
        run = _run(conn)
        _point(conn, run, group + "-moved", _T + _M, "100")
        _point(conn, run, group + "-moved", _T - _M, "101", revision=2, available=_T + 30 * _M)
        _point(conn, run, group + "-revoked", _T + 2 * _M, "200")
        _point(
            conn,
            run,
            group + "-revoked",
            _T + 2 * _M,
            "201",
            revision=2,
            available=_T + 25 * _M,
            quality="QUARANTINED",
        )
        _point(conn, run, group + "-unknown", _T + 3 * _M, "300")
        _point(
            conn,
            run,
            group + "-unknown",
            _T + 3 * _M,
            "301",
            revision=2,
            available=_T + _M,
            ingested=_T + 40 * _M,
            basis="UNKNOWN",
        )
        _point(
            conn, run, group + "-late-old", _T + 4 * _M, "400", revision=1, available=_T + 50 * _M
        )
        _point(
            conn, run, group + "-late-old", _T + 4 * _M, "401", revision=2, available=_T + 5 * _M
        )
        _point(conn, run, group + "-equal", _T + 5 * _M, "501", revision=1, available=_T + 6 * _M)
        _point(conn, run, group + "-equal", _T + 5 * _M, "502", revision=2, available=_T + 6 * _M)
        _point(
            conn,
            run,
            group + "-impossible-release",
            _T + 7 * _M,
            "601",
            available=_T + _M,
            basis="PROVIDER_RELEASE",
        )
    early = _read(api, _T, cutoff=_T + 20 * _M)
    assert early.status == "AVAILABLE" and early.unit is Unit.IRR_PER_GRAM
    assert _values(early.items) == {
        _T + _M: Decimal(100),
        _T + 2 * _M: Decimal(200),
        _T + 3 * _M: Decimal(300),
        _T + 4 * _M: Decimal(401),
        _T + 5 * _M: Decimal(502),
    }
    cutoff = _T + 25 * _M
    assert _T + 2 * _M not in _values(_read(api, _T, cutoff=cutoff).items)
    assert _T + 3 * _M in _values(_read(api, _T, cutoff=_T + 39 * _M).items)
    assert _T + 3 * _M not in _values(_read(api, _T, cutoff=_T + 40 * _M).items)
    assert _values(_read(api, _T).items) == {_T + 4 * _M: Decimal(401), _T + 5 * _M: Decimal(502)}


def test_one_exact_price_per_time_no_mix_and_bounded_half_open_page(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, _worker, api = databases
    now = _T + timedelta(days=1)
    group = uuid4().hex
    with admin.begin() as conn:
        run = _run(conn)
        _point(conn, run, group + "-conflict-a", now + _M, "100")
        _point(conn, run, group + "-conflict-b", now + _M, "110")
        _point(conn, run, group + "-same-quote", now + 2 * _M, "123.4567890123")
        _point(conn, run, group + "-same-trade", now + 2 * _M, "123.4567890123", kind="TRADE")
        _point(conn, run, group + "-exact-end", now + _H, "99")
        _point(conn, run, group + "-ordinary", now + 3 * _M, "120.0100000001", kind="TRADE")
        alien = f"fixture:unused-{uuid4().hex}"
        conn.execute(
            text("""
          INSERT INTO public.source_groups(group_id,name,lineage_notes) VALUES (:id,'QA not in series','test') 
        """),
            {"id": alien},
        )
        conn.execute(
            text("""
          INSERT INTO public.sources(source_id,group_id,name,config_version,enabled,rights_status,origin_kind)
          VALUES (:id,:id,'QA not in series','v1',true,'FIXTURE','FIXTURE')
        """),
            {"id": alien},
        )
        _point(conn, _run(conn, alien), group + "-ineligible-source", now, "50", source=alien)
    one = _read(api, now, limit=1)
    assert len(one.items) == 1 and isinstance(one.items[0], FixtureSeriesPoint)
    assert one.items[0].kind == "QUOTE" and one.items[0].price == Decimal("123.4567890123")
    full = _read(api, now)
    assert _values(full.items) == {
        now + 2 * _M: Decimal("123.4567890123"),
        now + 3 * _M: Decimal("120.0100000001"),
    }
    with api.connect() as conn:
        admitted = (
            conn.execute(text("SELECT source_id FROM api_fixture_series_sources")).scalars().all()
        )
        assert alien not in admitted
        assert not conn.execute(
            text("SELECT price FROM api_fixture_series_points WHERE source_id=:id"), {"id": alien}
        ).first()


def _add_native_bar(
    conn: Connection,
    run_id: UUID,
    symbol: str,
    start: datetime,
    *,
    revision: int = 1,
    complete: bool = True,
    volume: Decimal | None = None,
    available_at: datetime | None = None,
) -> None:
    end = start + 5 * _M
    bar_id = uuid4()
    conn.execute(
        text("""
      INSERT INTO deepnull_private.market_bars
        (bar_id,source_id,asset_id,price_unit,run_id,provider_symbol,mapping_version,
         grid_minutes,starts_at,ends_at,ingested_at,available_at,revision,
         open_price,high_price,low_price,close_price,volume,volume_unit,volume_basis,
         kind,completeness,coverage_starts_at,coverage_ends_at,payload_hash)
      VALUES (:id,:source,:asset,'IRR_PER_GRAM',:run,:symbol,'fixture-v1',
        5,:start,:end,:end,:available,:revision,
        101.0100000001,110.12,95.20,100.40,:volume,:volunit,:basis,
        'PROVIDER_BAR',:complete,:start,:covered,:sha)
    """),
        {
            "id": bar_id,
            "source": _SOURCE,
            "asset": _GOLD.value,
            "run": run_id,
            "symbol": symbol,
            "start": start,
            "end": end,
            "available": available_at if available_at is not None else end,
            "revision": revision,
            "complete": "COMPLETE" if complete else "PARTIAL",
            "covered": end if complete else end - _M,
            "volume": volume,
            "basis": "PROVIDER_REPORTED" if volume is not None else None,
            "volunit": "GRAM" if volume is not None else None,
            "sha": hashlib.sha256(bar_id.bytes).hexdigest(),
        },
    )


def test_native_bars_exclude_later_incomplete_overlap_and_never_aggregate_points(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, _worker, api = databases
    at = _T + timedelta(days=2)
    symbol = f"QA-NATIVE-{uuid4().hex}"
    with admin.begin() as conn:
        conn.execute(
            text("""
          INSERT INTO public.source_symbols
            (id,source_id,asset_id,provider_symbol,provider_unit,valid_from,mapping_version)
          VALUES (:id,:source,:asset,:sym,'IRR_PER_GRAM',:at,'fixture-v1')
        """),
            {"id": uuid4(), "source": _SOURCE, "asset": _GOLD.value, "sym": symbol, "at": at},
        )
        run = _run(conn)
        _add_native_bar(conn, run, symbol, at)
        _add_native_bar(
            conn, run, symbol, at, revision=2, complete=False, available_at=at + 15 * _M
        )
        _add_native_bar(conn, run, symbol, at + 5 * _M, volume=Decimal("0"))
        _add_native_bar(conn, run, symbol, at + 20 * _M)
        _add_native_bar(conn, run, symbol, at + 23 * _M)
        _point(conn, run, symbol + "-nonbar", at + 40 * _M, "123")
    params = {"asset": _GOLD, "source_id": _SOURCE, "from_at": at, "to_at": at + _H, "grid": "5"}
    early = read_fixture_market_series(api, as_of=at + 10 * _M, **params)
    assert len(early.items) == 2
    assert isinstance(early.items[0], FixtureNativeBar) and early.items[0].volume is None
    assert isinstance(early.items[1], FixtureNativeBar) and early.items[1].volume == Decimal(0)
    assert early.items[1].volume_unit == "GRAM"
    expected = read_fixture_market_series(api, **params)
    assert len(expected.items) == 1 and isinstance(expected.items[0], FixtureNativeBar)
    row = expected.items[0]
    assert (
        row.starts_at == at + 5 * _M
        and row.ends_at == at + 10 * _M
        and row.open == Decimal("101.0100000001")
    )
    assert row.available_at == row.ends_at and row.kind == "NATIVE_BAR"
    fallback = read_fixture_market_series(api, **(params | {"grid": "30"}))
    assert fallback.status == "GRID_UNAVAILABLE" and not fallback.items


def test_separately_seeded_demo_uses_exact_fixture_id_not_p01_or_a_candle(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, _worker, api = databases
    seed_fixture_archive(admin)
    start = datetime(2000, 1, 1, tzinfo=UTC)
    rows = read_fixture_market_series(
        api, asset=_GOLD, source_id="fixture:archive-demo:v1", from_at=start, to_at=start + 6 * _H
    )
    assert rows.source_id == "fixture:archive-demo:v1" and rows.data_mode == "FIXTURE"
    assert list(_values(rows.items).values()) == [
        Decimal("100000.1250000000"),
        Decimal("100405.5000000000"),
    ]
    bars = read_fixture_market_series(
        api,
        asset=_GOLD,
        source_id="fixture:archive-demo:v1",
        from_at=start,
        to_at=start + 6 * _H,
        grid="30",
    )
    assert bars.status == "GRID_UNAVAILABLE" and not bars.items


def test_typed_bounds_timezone_order_and_role_fail_closed(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, worker, api = databases
    for engine in (worker, admin):
        with pytest.raises(FixtureSeriesError, match="authenticated fixture reader"):
            _read(engine, _T)
    for lower, upper, cutoff, limit in (
        (_T, _T, None, 1),
        (_T, _T + timedelta(days=91), None, 10),
        (_T, _T + _H, None, 2002),
        (_T, _T + _H, _T - _M, 1),
        (_T, _T + _H, _T + 2 * _H, 1),
    ):
        with pytest.raises(FixtureSeriesError):
            read_fixture_market_series(
                api,
                asset=_GOLD,
                source_id=_SOURCE,
                from_at=lower,
                to_at=upper,
                as_of=cutoff,
                limit=limit,
            )
    with pytest.raises(FixtureSeriesError, match="cannot be in the future"):
        _read(api, datetime(2099, 1, 1, tzinfo=UTC))
    zone = timezone(timedelta(hours=3, minutes=30))
    empty = _read(api, (_T - timedelta(days=5)).astimezone(zone), limit=2001)
    assert empty.status == "NO_OBSERVATIONS" and empty.source_id == _SOURCE


def test_exact_projection_privileges_and_authentic_view_never_exposes_rows(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, worker, api = databases
    assert is_api_ready(api, fixture_mode=True)
    for view in _VIEWS:
        with api.connect() as conn:
            assert conn.execute(
                text("SELECT has_table_privilege(current_user,:v,'SELECT')"), {"v": view}
            ).scalar_one()
            assert not conn.execute(
                text("SELECT has_table_privilege(current_user,:v,'INSERT,UPDATE,DELETE')"),
                {"v": view},
            ).scalar_one()
        with pytest.raises(DBAPIError) as error, worker.connect() as conn:
            conn.execute(text(f"SELECT count(*) FROM public.{view}"))
        assert getattr(error.value.orig, "sqlstate", None) == "42501"
    for table in ("public.market_observations", "deepnull_private.market_bars", "public.sources"):
        with pytest.raises(DBAPIError) as error, api.connect() as conn:
            conn.execute(text(f"SELECT count(*) FROM {table}"))
        assert getattr(error.value.orig, "sqlstate", None) == "42501"
    with admin.begin() as conn:
        conn.execute(text("REVOKE SELECT ON public.api_fixture_series_bars FROM deepnull_api"))
    try:
        assert not is_api_ready(api, fixture_mode=True)
    finally:
        with admin.begin() as conn:
            conn.execute(text("GRANT SELECT ON public.api_fixture_series_bars TO deepnull_api"))
    for grant, revoke in (
        (
            "GRANT SELECT ON deepnull_private.market_bars TO deepnull_api",
            "REVOKE SELECT ON deepnull_private.market_bars FROM deepnull_api",
        ),
        (
            "GRANT USAGE ON SCHEMA deepnull_private TO deepnull_api",
            "REVOKE USAGE ON SCHEMA deepnull_private FROM deepnull_api",
        ),
    ):
        with admin.begin() as conn:
            conn.execute(text(grant))
        try:
            assert not is_api_ready(api, fixture_mode=True)
            with pytest.raises(FixtureSeriesError, match="authenticated fixture reader"):
                _read(api, _T)
        finally:
            with admin.begin() as conn:
                conn.execute(text(revoke))
    assert is_api_ready(api, fixture_mode=True)
    auth_url = os.getenv("DEEPNULL_TEST_AUTH_MIGRATE_DATABASE_URL")
    if not auth_url:
        pytest.skip("Set the isolated authentic-shaped migrator DSN for no-leak checks")
    parsed = make_url(auth_url)
    if not re.fullmatch(
        r"deepnull_collectcheck_[a-z0-9_]+", parsed.database or ""
    ) or parsed.host not in (
        "db",
        "127.0.0.1",
        "::1",
        "localhost",
    ):
        pytest.fail("Use only an isolated authentic-shaped disposable DB")
    auth_admin = make_engine(parsed)
    auth_api = make_engine(api.url.set(database=parsed.database))
    try:
        with auth_admin.begin() as conn:
            command.upgrade(_config(conn), "head")
        assert is_api_ready(auth_api, fixture_mode=False)
        with auth_api.connect() as conn:
            for view in _VIEWS:
                assert conn.execute(text(f"SELECT count(*) FROM public.{view}")).scalar_one() == 0
        with pytest.raises(FixtureSeriesError, match="authenticated fixture reader"):
            _read(auth_api, _T)
        with pytest.raises(DBAPIError, match="Downgrade restricted"), auth_admin.begin() as conn:
            command.downgrade(_config(conn), "p08_0007")
    finally:
        auth_admin.dispose()
        auth_api.dispose()


def test_upgrade_from_p08_registry_and_fixture_rollback_only(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, _worker, _api = databases
    with admin.connect() as conn, conn.begin() as txn:
        config = _config(conn)
        command.downgrade(config, "p08_0007")
        assert (
            conn.execute(text("SELECT version_num FROM api_schema_status")).scalar_one()
            == "p08_0007"
        )
        assert conn.execute(
            text("SELECT to_regclass('public.api_fixture_series_points') IS NULL")
        ).scalar_one()
        command.upgrade(config, "head")
        assert (
            conn.execute(text("SELECT version_num FROM api_schema_status")).scalar_one()
            == SCHEMA_REVISION
        )
        assert conn.execute(
            text("SELECT to_regclass('public.api_fixture_series_points') IS NOT NULL")
        ).scalar_one()
        txn.rollback()


def test_unusable_claimed_timing_cannot_erase_a_chart_point_before_receipt(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, _worker, api = databases
    start = _T + timedelta(days=3)
    group = uuid4().hex
    with admin.begin() as conn:
        run = _run(conn)
        _point(conn, run, group + "-malformed", start + 2 * _M, "101")
        _point(
            conn,
            run,
            group + "-malformed",
            start + 2 * _M,
            "102",
            revision=2,
            basis="PROVIDER_RELEASE",
            available=start + _M,
            ingested=start + 40 * _M,
        )
        _point(conn, run, group + "-estimated", start + 3 * _M, "201")
        _point(
            conn,
            run,
            group + "-estimated",
            start + 3 * _M,
            "202",
            revision=2,
            basis="CONSERVATIVE_ESTIMATE",
            available=start + 6 * _M,
            ingested=start + 45 * _M,
        )
    before = _values(_read(api, start, cutoff=start + 39 * _M).items)
    assert before == {start + 2 * _M: Decimal("101"), start + 3 * _M: Decimal("201")}
    following = _values(_read(api, start, cutoff=start + 40 * _M).items)
    assert following == {start + 3 * _M: Decimal("201")}
    assert not _read(api, start, cutoff=start + 45 * _M).items
