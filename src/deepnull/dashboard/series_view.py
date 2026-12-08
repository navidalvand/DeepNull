"""Private market chart and exact observation table, never client interpolation."""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Final, Protocol

import httpx
import streamlit as st

from deepnull.api.schemas import DTO, MarketStatus
from deepnull.api.series import (
    BarSeries,
    Grid,
    PointSeries,
    SeriesEnvelope,
    SeriesProjection,
    SeriesQuery,
    market_series,
)
from deepnull.clock import utc_iso
from deepnull.dashboard.formatters import amount, display_money, tehran, time_field
from deepnull.domain.assets import Asset, Unit, canonical_unit

SERIES_VIEW: Final = "نمودار بازار"
_LIMIT: Final = 240
_HOURS: Final = (6, 1, 24)
_OLD_FIXTURE_WINDOW: Final = (
    datetime(2000, 1, 1, tzinfo=UTC),
    datetime(2000, 1, 1, 6, tzinfo=UTC),
)
_GRIDS: tuple[Grid, ...] = ("native", "30", "60")
_GRIDS_FA: Mapping[Grid, str] = {
    "native": "مشاهدات خام",
    "30": "کندل بومی ۳۰ دقیقه",
    "60": "کندل بومی ۶۰ دقیقه",
}
_GAPS: Mapping[str, str] = {
    "MISSING": "مشاهدهٔ مفقود",
    "CLOSED": "بازار بسته",
    "STALE": "دادهٔ کهنه",
    "SOURCE_OUTAGE": "قطع منبع",
    "UNKNOWN": "نامشخص",
}
_SESSIONS: Mapping[str, str] = {"OPEN": "باز", "CLOSED": "بسته", "UNKNOWN": "نامشخص"}
_STATE: Mapping[str, str] = {
    "NO_ADMITTED_SOURCE": "منبع پذیرفته‌شده‌ای برای این دارایی وجود ندارد.",
    "NO_OBSERVATIONS": "در این بازه مشاهده‌ای برای نمایش ثبت نشده است.",
    "GRID_UNAVAILABLE": "کندل بومی با این فاصلهٔ زمانی در دسترس نیست؛ ساخته نمی‌شود.",
}

type Series = PointSeries | BarSeries


class Reader(Protocol):
    def __call__[D: DTO](
        self,
        client: httpx.Client,
        path: str,
        model: type[D],
        *,
        params: Mapping[str, str] | None = None,
    ) -> D | None: ...


def _closes_at_data(series: Series) -> bool:
    closed = [
        (entry.starts_at, entry.ends_at) for entry in series.sessions if entry.state == "CLOSED"
    ] + [(entry.starts_at, entry.ends_at) for entry in series.gaps if entry.reason == "CLOSED"]
    if isinstance(series, PointSeries):
        return any(start <= row.event_at < end for row in series.items for start, end in closed)
    return any(
        row.starts_at < end and start < row.ends_at for row in series.items for start, end in closed
    )


def _valid_series(series: Series, status: MarketStatus, query: SeriesQuery) -> bool:
    if (
        series.data_mode != status.data_mode
        or series.asset is not query.asset
        or series.unit is not canonical_unit(query.asset)
        or series.grid != query.grid
        or series.from_at != query.from_at
        or series.to_at != query.to_at
        or series.as_of != query.to_at
        or series.server_time < status.server_time
    ):
        return False

    # Reuse the pure contract checks on the returned evidence: no provider calls,
    # no new observations, no aggregation, and no fabricated session intervals.
    try:
        projection = SeriesProjection(
            status=series.status,
            source_id=series.source_id,
            items=series.items,
            gaps=series.gaps,
            sessions=series.sessions,
        )
        market_series(
            query, cutoff=series.server_time, data_mode=series.data_mode, port=lambda _: projection
        )
    except ValueError:
        return False
    return not _closes_at_data(series)


def _intervals(series: SeriesEnvelope) -> None:
    if series.gaps:
        st.subheader("شکاف‌های گزارش‌شده")
        st.table(
            {
                "از (تهران)": [tehran(g.starts_at) for g in series.gaps],
                "تا (تهران)": [tehran(g.ends_at) for g in series.gaps],
                "علت": [_GAPS[g.reason] for g in series.gaps],
            }
        )
    else:
        st.caption("شکافی گزارش نشده؛ این به معنی پیوستگی داده یا باز بودن بازار نیست.")
    if series.sessions:
        st.subheader("جلسه‌های گزارش‌شدهٔ بازار")
        st.table(
            {
                "از (تهران)": [tehran(s.starts_at) for s in series.sessions],
                "تا (تهران)": [tehran(s.ends_at) for s in series.sessions],
                "وضعیت جلسه": [_SESSIONS[s.state] for s in series.sessions],
            }
        )
    else:
        st.caption("اطلاعات جلسهٔ بازار برای این بازه ثبت نشده است.")


def _values(series: Series) -> tuple[tuple[datetime, str], ...]:
    if isinstance(series, PointSeries):
        return tuple((row.event_at, row.price) for row in series.items)
    # A native close may be plotted at the declared end; it is not represented
    # as a trade or as an independently observed point.
    return tuple((row.ends_at, row.close) for row in series.items)


def _scatter(series: Series, *, in_toman: bool) -> bool:
    x: list[float] = []
    y: list[float] = []
    plotted: dict[float, Decimal] = {}
    unit: Unit = series.unit
    for stamp, raw in _values(series):
        price, unit = display_money(raw, series.unit, series.asset, in_toman=in_toman)
        numeric = float(price)
        if plotted.setdefault(numeric, price) != price:
            # Distinct exact prices may coincide as chart floats. Do not make
            # that look like an observed flat movement.
            st.caption("برای حفظ اختلاف دقیق قیمت‌ها، این بازه فقط به‌صورت جدول نمایش داده می‌شود.")
            return False
        x.append((stamp - series.from_at).total_seconds() / 60)
        y.append(numeric)
    x_title = "دقیقه از ابتدای بازه"
    y_title = f"قیمت ({unit.value})"
    duration = (series.to_at - series.from_at).total_seconds() / 60
    # Allocate pixels for the circle radius even at either edge of the full
    # request window. Scale padding changes no values and adds no data rows.
    x_axis = {"field": x_title, "type": "quantitative", "title": x_title}
    y_axis = {"field": y_title, "type": "quantitative", "title": y_title}
    st.vega_lite_chart(
        {x_title: x, y_title: y},
        {
            "mark": {"type": "circle", "size": 70},
            "encoding": {
                "x": {**x_axis, "scale": {"domain": [0.0, duration], "nice": False, "padding": 10}},
                "y": {**y_axis, "scale": {"zero": False, "padding": 10}},
                "tooltip": [x_axis, y_axis],
            },
        },
        width="stretch",
        alt="نمودار نقاط قیمت ثبت‌شده، بدون خط میان نقاط.",
    )
    if isinstance(series, BarSeries):
        st.caption("هر نقطه قیمت پایانی یک کندل بومی است و در زمان پایان کندل نمایش داده می‌شود.")
    else:
        st.caption("هر نقطه یک مشاهدهٔ ثبت‌شده است. بین نقاط خط یا قیمت فرضی رسم نمی‌شود.")
    return True


def _exact_table(series: Series, *, in_toman: bool, expanded: bool) -> None:
    def shown(price: str) -> str:
        return amount(price, series.unit, series.asset, in_toman=in_toman)

    with st.expander("جدول دقیق قیمت‌ها", expanded=expanded):
        if isinstance(series, PointSeries):
            st.table(
                {
                    "زمان مشاهده (تهران)": [tehran(row.event_at) for row in series.items],
                    "قیمت": [shown(row.price) for row in series.items],
                    "نوع مشاهده": [
                        "نرخ اعلامی" if row.kind == "QUOTE" else "معامله" for row in series.items
                    ],
                }
            )
        else:
            st.table(
                {
                    "شروع (تهران)": [tehran(row.starts_at) for row in series.items],
                    "پایان (تهران)": [tehran(row.ends_at) for row in series.items],
                    "باز": [shown(row.open) for row in series.items],
                    "بیشینه": [shown(row.high) for row in series.items],
                    "کمینه": [shown(row.low) for row in series.items],
                    "بسته": [shown(row.close) for row in series.items],
                }
            )


def render_series(
    client: httpx.Client,
    status: MarketStatus | None,
    *,
    reader: Reader,
    asset_labels: Mapping[Asset, str],
) -> None:
    st.header(SERIES_VIEW)
    if status is None:
        st.warning("بازهٔ نمودار مشخص نیست؛ ساعت سرور در دسترس نیست.")
        return
    if status.data_mode == "FIXTURE":
        st.warning("دادهٔ آزمایشی؛ به بازار واقعی مربوط نیست.")

    asset = st.selectbox(
        "دارایی نمودار",
        tuple(asset_labels),
        format_func=asset_labels.__getitem__,
        key="series_asset",
    )
    hours = st.selectbox("بازهٔ اخیر (ساعت)", _HOURS, key="series_range")
    grid = st.selectbox("نوع داده", _GRIDS, format_func=_GRIDS_FA.__getitem__, key="series_grid")
    if asset is None or hours is None or grid is None:
        return
    end = status.server_time
    try:
        start = end - timedelta(hours=hours)
    except OverflowError:
        st.warning("بازهٔ نمودار با ساعت گزارش‌شدهٔ سرور معتبر نیست.")
        return
    params = {
        "asset": asset.value,
        "from": utc_iso(start),
        "to": utc_iso(end),
        "grid": grid,
        "limit": str(_LIMIT),
    }
    query = SeriesQuery.model_validate(params)
    path = "/v1/market/series"
    series: Series | None
    if grid == "native":
        series = reader(client, path, PointSeries, params=params)
    else:
        series = reader(client, path, BarSeries, params=params)

    if series is None:
        st.warning("دادهٔ نمودار در دسترس نیست. می‌توانید بازهٔ کوتاه‌تری انتخاب کنید.")
        return
    if status.data_mode != "FIXTURE" and series.data_mode == "FIXTURE":
        st.warning("دادهٔ آزمایشی؛ به بازار واقعی مربوط نیست.")
    if not _valid_series(series, status, query):
        st.warning("منشأ، زمان یا وضعیت دادهٔ نمودار تأیید نشد؛ قیمت‌ها نمایش داده نمی‌شوند.")
        return
    if (
        series.data_mode == "FIXTURE"
        and asset is Asset.GOLD_18K_IRR_PER_GRAM
        and grid == "native"
        and end >= _OLD_FIXTURE_WINDOW[1]
        and st.toggle(
            "نمایش نمودار قدیمی آزمایشی",
            key="series_old_fixture",
            help="فقط مشاهدات خام آزمایشی طلای ۱۸ عیار در بازهٔ ثابتِ ۱ ژانویهٔ ۲۰۰۰.",
        )
    ):
        old_start, old_end = _OLD_FIXTURE_WINDOW
        old_params = {
            **params,
            "from": utc_iso(old_start),
            "to": utc_iso(old_end),
            "grid": "native",
        }
        old_query = SeriesQuery.model_validate(old_params)
        old = reader(client, path, PointSeries, params=old_params)
        if old is None:
            st.warning("نمودار قدیمی آزمایشی در دسترس نیست.")
            return
        if (
            old.data_mode != "FIXTURE"
            or old.server_time < series.server_time
            or not _valid_series(old, status, old_query)
        ):
            st.warning("منشأ یا بازهٔ نمودار قدیمی آزمایشی تأیید نشد.")
            return
        series = old
        st.caption("این بازه فقط نمونهٔ قدیمیِ مشاهدات خام آزمایشی است، نه قیمت فعلی یا واقعی.")
    time_field("ابتدای بازه به وقت تهران", series.from_at)
    time_field("انتهای بازه به وقت تهران", series.to_at)
    if series.status != "AVAILABLE":
        st.info(_STATE[series.status])
    else:
        st.caption("شناسهٔ منبع")
        st.code(series.source_id, language=None, wrap_lines=True)
        if "series_display_unit" not in st.session_state:
            st.session_state["series_display_unit"] = (
                "تومان" if st.session_state.get("prefers_toman") is True else "ریال"
            )
        choice = st.radio(
            "واحد قیمت‌های ریالی نمودار",
            ("ریال", "تومان"),
            horizontal=True,
            key="series_display_unit",
        )
        tmn = choice == "تومان"
        st.session_state["prefers_toman"] = tmn
        chart_drawn = _scatter(series, in_toman=tmn)
        _exact_table(series, in_toman=tmn, expanded=not chart_drawn)
    _intervals(series)
