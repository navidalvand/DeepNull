"""Bounded, typed reads from physically isolated fixture series projections."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final, Literal

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import SQLAlchemyError

from deepnull.clock import as_utc
from deepnull.domain.assets import Asset, Unit, canonical_unit
from deepnull.storage.postgres import _check_fixture, _is_api_connection_ready

type FixtureSeriesSource = Literal["fixture:p01", "fixture:archive-demo:v1"]
type SeriesGrid = Literal["native", "5", "10", "15", "30", "60"]
type NominalMinutes = Literal[5, 10, 15, 30, 60]
type SeriesStatus = Literal[
    "AVAILABLE", "NO_ADMITTED_SOURCE", "NO_OBSERVATIONS", "GRID_UNAVAILABLE"
]

_SOURCES: Final = ("fixture:p01", "fixture:archive-demo:v1")
_GRIDS: Final = ("native", "5", "10", "15", "30", "60")
_BOUND: Final = timedelta(days=90)


class FixtureSeriesError(ValueError):
    """Invalid or unauthorized fixture series read."""


@dataclass(frozen=True, slots=True)
class FixtureSeriesPoint:
    kind: Literal["QUOTE", "TRADE"]
    event_at: datetime
    available_at: datetime
    price: Decimal


@dataclass(frozen=True, slots=True)
class FixtureNativeBar:
    kind: Literal["NATIVE_BAR"]
    grid_minutes: NominalMinutes
    starts_at: datetime
    ends_at: datetime
    available_at: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal | None
    volume_unit: str | None


@dataclass(frozen=True, slots=True)
class FixtureSeries:
    status: SeriesStatus
    source_id: FixtureSeriesSource | None
    asset: Asset
    unit: Unit
    items: tuple[FixtureSeriesPoint | FixtureNativeBar, ...]
    data_mode: Literal["FIXTURE"] = "FIXTURE"


_POINTS = text("""
  WITH scoped AS (
    SELECT kind,event_at,available_at,price FROM public.api_fixture_series_points
    WHERE source_id=:source AND asset_id=:asset AND unit=:unit
      AND event_at>=:start AND event_at<:end AND valid_from<=:cutoff
      AND (valid_until IS NULL OR :cutoff<valid_until)
  ), agreeable AS (
    -- Distinct logical events must not pick an arbitrary winner at one instant.
    SELECT event_at FROM scoped GROUP BY event_at HAVING min(price)=max(price)
  )
  SELECT DISTINCT ON (scoped.event_at) kind,scoped.event_at,available_at,price
  FROM scoped JOIN agreeable USING(event_at)
  ORDER BY scoped.event_at, CASE WHEN kind='QUOTE' THEN 0 ELSE 1 END,available_at
  LIMIT :limit
""")

_BARS = text("""
  WITH scoped AS (
    SELECT starts_at,ends_at,available_at,grid_minutes,open_price,high_price,low_price,
      close_price,volume,volume_unit,
      lag(ends_at) OVER (ORDER BY starts_at) AS prior_end,
      lead(starts_at) OVER (ORDER BY starts_at) AS next_start
    FROM public.api_fixture_series_bars
    WHERE source_id=:source AND asset_id=:asset AND unit=:unit AND grid_minutes=:minutes
      AND starts_at<:end AND ends_at>:start AND valid_from<=:cutoff
      AND (valid_until IS NULL OR :cutoff<valid_until)
  )
  SELECT * FROM scoped
  WHERE starts_at>=:start AND ends_at<=:end
    AND (prior_end IS NULL OR prior_end<=starts_at)
    AND (next_start IS NULL OR ends_at<=next_start)
  ORDER BY starts_at LIMIT :limit
""")


def _assert_reader(conn: Connection, cutoff: datetime) -> None:
    try:
        trusted = _is_api_connection_ready(conn, fixture_mode=True)
    except SQLAlchemyError as exc:
        raise FixtureSeriesError("Series requires the authenticated fixture reader") from exc
    if not trusted:
        raise FixtureSeriesError("Series requires the authenticated fixture reader")
    _check_fixture(conn)
    timely: bool = conn.execute(
        text("SELECT CAST(:cutoff AS timestamptz)<=statement_timestamp()"),
        {"cutoff": cutoff},
    ).scalar_one()
    if timely is not True:
        raise FixtureSeriesError("Chart availability cutoff cannot be in the future")


def read_fixture_market_series(
    engine: Engine,
    *,
    asset: Asset,
    source_id: FixtureSeriesSource,
    from_at: datetime,
    to_at: datetime,
    as_of: datetime | None = None,
    grid: SeriesGrid = "native",
    limit: int = 2001,
) -> FixtureSeries:
    """Read one narrow fixture source, one shape, and a half-open chart window.

    The availability cutoff is inclusive (defaults to to_at). The API may
    request a single lookahead row beyond its public 2000-point chart cap.
    No quote aggregation, gap filling, session inference or external reads.
    """
    if (
        not isinstance(asset, Asset)
        or source_id not in _SOURCES
        or grid not in _GRIDS
        or type(limit) is not int
        or not 1 <= limit <= 2001
    ):
        raise FixtureSeriesError("Invalid fixture chart scope or result bound")
    start, end = as_utc(from_at), as_utc(to_at)
    cutoff = as_utc(as_of) if as_of is not None else end
    if not timedelta() < end - start <= _BOUND or not start <= cutoff <= end:
        raise FixtureSeriesError(
            "Chart window must be positive and at most 90 days with an in-window cutoff"
        )
    unit = canonical_unit(asset)
    params = {
        "source": source_id,
        "asset": asset.value,
        "unit": unit.value,
        "start": start,
        "end": end,
        "cutoff": cutoff,
        "limit": limit,
    }
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        _assert_reader(conn, cutoff)
        admitted: bool = conn.execute(
            text("""
            SELECT EXISTS(SELECT FROM public.api_fixture_series_sources WHERE source_id=:source)
        """),
            {"source": source_id},
        ).scalar_one()
        if admitted is not True:
            return FixtureSeries("NO_ADMITTED_SOURCE", None, asset, unit, ())
        items: tuple[FixtureSeriesPoint | FixtureNativeBar, ...]
        if grid == "native":
            items = tuple(
                FixtureSeriesPoint(
                    kind=row.kind,
                    event_at=as_utc(row.event_at),
                    available_at=as_utc(row.available_at),
                    price=row.price,
                )
                for row in conn.execute(_POINTS, params)
            )
            status: SeriesStatus = "AVAILABLE" if items else "NO_OBSERVATIONS"
        else:
            items = tuple(
                FixtureNativeBar(
                    kind="NATIVE_BAR",
                    grid_minutes=row.grid_minutes,
                    starts_at=as_utc(row.starts_at),
                    ends_at=as_utc(row.ends_at),
                    available_at=as_utc(row.available_at),
                    open=row.open_price,
                    high=row.high_price,
                    low=row.low_price,
                    close=row.close_price,
                    volume=row.volume,
                    volume_unit=row.volume_unit,
                )
                for row in conn.execute(_BARS, {**params, "minutes": int(grid)})
            )
            status = "AVAILABLE" if items else "GRID_UNAVAILABLE"
        return FixtureSeries(status, source_id, asset, unit, items)
