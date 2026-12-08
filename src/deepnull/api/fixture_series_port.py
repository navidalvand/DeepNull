"""Translate explicit test-only PostgreSQL points and genuine native bars."""

from sqlalchemy import Engine

from deepnull.api.series import NativeBar, SeriesPoint, SeriesProjection, SeriesRead
from deepnull.storage.fixture_series import (
    FixtureSeries,
    FixtureSeriesPoint,
    read_fixture_market_series,
)


def _project(result: FixtureSeries) -> SeriesProjection:
    points: list[SeriesPoint | NativeBar] = []
    for row in result.items:
        if isinstance(row, FixtureSeriesPoint):
            points.append(
                SeriesPoint(
                    kind=row.kind,
                    event_at=row.event_at,
                    available_at=row.available_at,
                    price=format(row.price, "f"),
                )
            )
        else:
            points.append(
                NativeBar(
                    kind=row.kind,
                    grid_minutes=row.grid_minutes,
                    starts_at=row.starts_at,
                    ends_at=row.ends_at,
                    available_at=row.available_at,
                    open=format(row.open, "f"),
                    high=format(row.high, "f"),
                    low=format(row.low, "f"),
                    close=format(row.close, "f"),
                    volume=(
                        format(row.volume, "f")
                        if row.volume is not None and row.volume_unit is not None
                        else None
                    ),
                    volume_unit=row.volume_unit if row.volume is not None else None,
                )
            )
    return SeriesProjection(status=result.status, source_id=result.source_id, items=tuple(points))


class FixtureMarketSeriesReader:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def __call__(self, request: SeriesRead, /) -> SeriesProjection:
        if request.data_mode != "FIXTURE":
            return SeriesProjection(status="NO_ADMITTED_SOURCE")
        absence = SeriesProjection(status="NO_ADMITTED_SOURCE")
        # Prefer the bounded historical QA demonstration where it exists. An
        # empty source never hides a second source that actually has rows.
        # Neither selected series can mix sources or invent missing data.
        for source in ("fixture:archive-demo:v1", "fixture:p01"):
            reply = _project(
                read_fixture_market_series(
                    self._engine,
                    asset=request.asset,
                    source_id=source,
                    from_at=request.from_at,
                    to_at=request.to_at,
                    as_of=request.as_of,
                    grid=request.grid,
                    limit=request.maximum_rows,
                )
            )
            if reply.status == "AVAILABLE":
                return reply
            if absence.status == "NO_ADMITTED_SOURCE":
                absence = reply
        return absence
