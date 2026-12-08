"""Private, bounded chart projections. No aggregation, interpolation or source I/O."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Annotated, Final, Literal, Self

from pydantic import ConfigDict, Field, model_validator

from deepnull.api.forecast_history import Money, UTCQuery, UTCStamp
from deepnull.api.schemas import DTO, DataMode, Envelope
from deepnull.clock import as_utc
from deepnull.domain.assets import Asset, Unit, canonical_unit, positive_price

_MAX_ROWS: Final = 2000
_MAX_METADATA: Final = 200
_MAX_RANGE: Final = timedelta(days=90)
type Grid = Literal["native", "5", "10", "15", "30", "60"]
type NominalMinutes = Literal[5, 10, 15, 30, 60]
type State = Literal["AVAILABLE", "NO_ADMITTED_SOURCE", "NO_OBSERVATIONS", "GRID_UNAVAILABLE"]
type SeriesErrorCode = Literal["INVALID_RANGE", "SERIES_LIMIT_EXCEEDED"]
type SafeID = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}$")]
type SourceID = Annotated[
    str, Field(pattern=r"^(?:(?:fixture:)?[a-z][a-z0-9-]{0,47}|fixture:archive-demo:v1)$")
]


class SeriesRequestError(ValueError):
    def __init__(self, code: SeriesErrorCode) -> None:
        self.code = code
        super().__init__(code)


class SeriesQuery(DTO):
    asset: Asset
    from_at: UTCQuery = Field(alias="from", description="Inclusive UTC range start")
    to_at: UTCQuery = Field(
        alias="to", description="Exclusive UTC range end and inclusive availability cutoff"
    )
    grid: Grid = Field(
        default="native",
        description="native returns observations; numeric grids request native bars",
    )
    limit: Annotated[int, Field(ge=1, le=_MAX_ROWS)] = 500


class PortDTO(DTO):
    model_config = ConfigDict(revalidate_instances="always")


class SeriesPoint(PortDTO):
    kind: Literal["QUOTE", "TRADE"]
    event_at: UTCStamp
    available_at: UTCStamp
    price: Money

    @model_validator(mode="after")
    def validates_price_and_time(self) -> Self:
        positive_price(Decimal(self.price))
        if self.event_at > self.available_at:
            raise ValueError("Invalid point availability")
        return self


class NativeBar(PortDTO):
    kind: Literal["NATIVE_BAR"]
    grid_minutes: NominalMinutes
    starts_at: UTCStamp
    ends_at: UTCStamp
    available_at: UTCStamp
    open: Money
    high: Money
    low: Money
    close: Money
    volume: Money | None = None
    volume_unit: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,63}$")] | None = None

    @model_validator(mode="after")
    def validates_bar(self) -> Self:
        opening, high, low, closing = (
            positive_price(Decimal(value)) for value in (self.open, self.high, self.low, self.close)
        )
        if (
            not low <= min(opening, closing) <= max(opening, closing) <= high
            or self.ends_at - self.starts_at != timedelta(minutes=self.grid_minutes)
            or self.available_at < self.ends_at
            or (self.volume_unit is not None and self.volume is None)
        ):
            raise ValueError("Invalid native bar bounds or provenance")
        return self


class ReportedGap(PortDTO):
    starts_at: UTCStamp
    ends_at: UTCStamp
    reported_at: UTCStamp
    reason: Literal["MISSING", "CLOSED", "STALE", "SOURCE_OUTAGE", "UNKNOWN"]


class ReportedSession(PortDTO):
    starts_at: UTCStamp
    ends_at: UTCStamp
    known_at: UTCStamp
    calendar_version: SafeID
    state: Literal["OPEN", "CLOSED", "UNKNOWN"]


class SeriesProjection(PortDTO):
    """Trusted read-port shape, with only contract fields and no raw provider data."""

    status: State
    source_id: SourceID | None = None
    items: Annotated[tuple[SeriesPoint | NativeBar, ...], Field(max_length=_MAX_ROWS + 1)] = ()
    gaps: Annotated[tuple[ReportedGap, ...], Field(max_length=_MAX_METADATA)] = ()
    sessions: Annotated[tuple[ReportedSession, ...], Field(max_length=_MAX_METADATA)] = ()


class SeriesEnvelope(Envelope):
    asset: Asset
    unit: Unit
    from_at: UTCStamp = Field(alias="from")
    to_at: UTCStamp = Field(alias="to")
    as_of: UTCStamp
    grid: Grid
    status: State
    source_id: SourceID | None
    gaps: Annotated[tuple[ReportedGap, ...], Field(max_length=_MAX_METADATA)]
    sessions: Annotated[tuple[ReportedSession, ...], Field(max_length=_MAX_METADATA)]


class PointSeries(SeriesEnvelope):
    series_type: Literal["POINTS"] = "POINTS"
    items: Annotated[tuple[SeriesPoint, ...], Field(max_length=_MAX_ROWS)]


class BarSeries(SeriesEnvelope):
    series_type: Literal["NATIVE_BARS"] = "NATIVE_BARS"
    items: Annotated[tuple[NativeBar, ...], Field(max_length=_MAX_ROWS)]


type MarketSeries = Annotated[PointSeries | BarSeries, Field(discriminator="series_type")]


@dataclass(frozen=True, slots=True, kw_only=True)
class SeriesRead:
    """Return <= maximum_rows. Project only this source mode and [from,to)/as-of window."""

    asset: Asset
    unit: Unit
    data_mode: DataMode
    from_at: datetime
    to_at: datetime
    as_of: datetime
    grid: Grid
    maximum_rows: int


type SeriesReadPort = Callable[[SeriesRead], SeriesProjection]


def _check_times(
    entries: tuple[ReportedGap, ...] | tuple[ReportedSession, ...], request: SeriesRead
) -> None:
    last = request.from_at
    for row in entries:
        known = row.reported_at if isinstance(row, ReportedGap) else row.known_at
        if not last <= row.starts_at < row.ends_at <= request.to_at or known > request.as_of:
            raise ValueError("Invalid chart metadata time or overlapping bounds")
        last = row.ends_at


def market_series(
    query: SeriesQuery,
    *,
    cutoff: datetime,
    data_mode: DataMode,
    port: SeriesReadPort | None,
) -> PointSeries | BarSeries:
    start, end = as_utc(query.from_at), as_utc(query.to_at)
    if end > cutoff or not timedelta(0) < end - start <= _MAX_RANGE:
        raise SeriesRequestError("INVALID_RANGE")
    request = SeriesRead(
        asset=query.asset,
        unit=canonical_unit(query.asset),
        data_mode=data_mode,
        from_at=start,
        to_at=end,
        as_of=end,
        grid=query.grid,
        maximum_rows=query.limit + 1,
    )
    raw = port(request) if port is not None else SeriesProjection(status="NO_ADMITTED_SOURCE")
    if not isinstance(raw, SeriesProjection):
        raise ValueError("Invalid chart projection")
    result = SeriesProjection.model_validate(raw)
    if len(result.items) > request.maximum_rows:
        raise ValueError("Chart read port exceeded its bound")
    if result.status == "NO_ADMITTED_SOURCE":
        if result.source_id is not None or result.items or result.gaps or result.sessions:
            raise ValueError("Unadmitted source cannot return chart data")
    elif result.source_id is None or (
        result.source_id.startswith("fixture:") != (data_mode == "FIXTURE")
    ):
        raise ValueError("Chart source does not match the authorized cohort")
    if (result.status == "AVAILABLE") != bool(result.items) or (
        query.grid == "native" and result.status == "GRID_UNAVAILABLE"
    ):
        raise ValueError("Chart availability does not match the projection")
    _check_times(result.gaps, request)
    _check_times(result.sessions, request)

    point_items: list[SeriesPoint] = []
    bar_items: list[NativeBar] = []
    last_point: datetime | None = None
    last_bar_end = request.from_at
    for row in result.items:
        if row.available_at > request.as_of:
            raise ValueError("Chart would expose future-available observations")
        if isinstance(row, SeriesPoint):
            if (
                query.grid != "native"
                or not request.from_at <= row.event_at < request.to_at
                or (last_point is not None and row.event_at <= last_point)
            ):
                raise ValueError("Unexpected point type, time or order")
            last_point = row.event_at
            point_items.append(row)
        else:
            if (
                str(row.grid_minutes) != query.grid
                or not last_bar_end <= row.starts_at < row.ends_at <= request.to_at
            ):
                raise ValueError("Unexpected native bar grid, time or overlap")
            last_bar_end = row.ends_at
            bar_items.append(row)

    if len(result.items) > query.limit:
        raise SeriesRequestError("SERIES_LIMIT_EXCEEDED")
    fields = {
        "server_time": cutoff,
        "data_mode": data_mode,
        "asset": request.asset,
        "unit": request.unit,
        "from": request.from_at,
        "to": request.to_at,
        "as_of": request.as_of,
        "grid": request.grid,
        "status": result.status,
        "source_id": result.source_id,
        "gaps": result.gaps,
        "sessions": result.sessions,
    }
    if query.grid == "native":
        return PointSeries.model_validate({**fields, "items": tuple(point_items)})
    return BarSeries.model_validate({**fields, "items": tuple(bar_items)})
