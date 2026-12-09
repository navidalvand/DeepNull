"""Private Persian read-only dashboard. All runtime observations come via the API."""

import os
import re
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta
from typing import Final, Literal, NamedTuple
from urllib.parse import urlsplit

import httpx
import streamlit as st
from streamlit.delta_generator import DeltaGenerator

from deepnull.api.forecast_history import (
    ArchivedOutcome,
    ForecastDetail,
    ForecastPage,
    ForecastReadRecord,
    ForecastSummary,
    ResolutionState,
)
from deepnull.api.models_read import ModelPage
from deepnull.api.news_read import NewsPage
from deepnull.api.schemas import (
    DTO,
    DataMode,
    Envelope,
    FixtureQuote,
    LatestMarket,
    MarketStatus,
    MissingQuote,
    ObservedQuote,
)
from deepnull.api.sources import SourceItem, Sources
from deepnull.clock import TEHRAN, utc_iso
from deepnull.dashboard.formatters import amount as _amount
from deepnull.dashboard.formatters import tehran as _tehran
from deepnull.dashboard.formatters import time_field as _time_field
from deepnull.dashboard.read_views import (
    EVALUATION_LIMIT,
    EVALUATION_VIEW,
    MODELS_LIMIT,
    MODELS_VIEW,
    NEWS_LIMIT,
    NEWS_VIEW,
    EvaluationWire,
    render_evaluation,
    render_models,
    render_news,
)
from deepnull.dashboard.series_view import SERIES_VIEW, render_series
from deepnull.domain.assets import Asset, Unit
from deepnull.domain.forecast import Direction, ForecastStatus
from deepnull.domain.observations import QuoteKind

_ASSET: Mapping[Asset, str] = {
    Asset.GOLD_18K_IRR_PER_GRAM: "طلای ۱۸ عیار / گرم",
    Asset.USD_IRR_FREE: "دلار بازار آزاد",
    Asset.XAUUSD_USD_PER_TROY_OZ: "اونس جهانی",
    Asset.USDT_IRR: "تتر",
}
_ADMISSION: Mapping[str, str] = {
    "NOT_ADMITTED": "پذیرفته نشده",
    "CONFIGURED_ONLY": "فقط پیکربندی شده",
    "ADMITTED": "پذیرفته شده",
    "FIXTURE_ONLY": "فقط آزمایشی",
}
_RIGHTS: Mapping[str, str] = {
    "UNKNOWN": "نامشخص",
    "PERSONAL_ONLY": "فقط استفادهٔ شخصی",
    "RESTRICTED": "محدود",
    "TRIAL_ONLY": "فقط دورهٔ آزمایشی ارائه‌دهنده",
    "ATTRIBUTION": "نیازمند ذکر منبع",
    "APPROVED_INTERNAL": "مجاز برای استفادهٔ داخلی",
    "FIXTURE": "آزمایشی",
}
_HEALTH: Mapping[str, str] = {
    "HEALTHY": "سالم طبق آخرین بررسی ثبت‌شده",
    "DEGRADED": "اختلال طبق آخرین بررسی ثبت‌شده",
    "UNAVAILABLE": "خارج از دسترس طبق آخرین بررسی ثبت‌شده",
    "UNKNOWN": "در انتظار شواهد معتبر",
}
_QUOTA: Mapping[str, str] = {
    "AVAILABLE": "در دسترس",
    "NEAR_LIMIT": "نزدیک سقف",
    "EXHAUSTED": "سقف مصرف شده",
}
_ERROR: Mapping[str, str] = {
    "NETWORK": "شبکه",
    "TIMEOUT": "پایان مهلت پاسخ",
    "HTTP_STATUS": "پاسخ ناموفق منبع",
    "RATE_LIMITED": "محدودیت نرخ درخواست",
    "PARSE": "قالب داده",
    "UNIT": "واحد ناسازگار",
    "RIGHTS": "مجوز استفاده",
    "STALE": "دادهٔ کهنه",
    "INTERNAL": "خطای داخلی",
}
_DEGRADATION: Mapping[str, str] = {
    "NOT_ADMITTED": "منبع پذیرفته نشده",
    "CONFIG_ONLY": "پیکربندی شده، بدون شواهد عملیاتی",
    "NOT_MONITORED": "هنوز پایش نشده",
    "TELEMETRY_EXPIRED": "اعتبار بررسی قبلی منقضی شده",
    "SOURCE_DEGRADED": "اختلال گزارش شده",
    "SOURCE_UNAVAILABLE": "عدم دسترسی گزارش شده",
    "FIXTURE_ONLY": "خارج از عملیات بازار واقعی",
}
_VIEW_MARKET: Final = "نمای بازار"
_VIEW_SOURCES: Final = "سلامت منابع"
_VIEW_METHOD: Final = "روش‌شناسی"
_VIEW_HISTORY: Final = "تاریخچهٔ پیش‌بینی"
_HISTORY_LIMIT: Final = 20
_HISTORY_DEFAULT_WINDOW: Final = timedelta(days=30)
_HISTORY_FILTER_WIDGET: Final = "history_outcome_filter"
_HISTORY_FILTER_VALUE: Final = "history_applied_outcome"
_HISTORY_SELECTION: Final = "history_forecast_selection"
_HISTORY_CONTEXT: Final = "history_selection_context"
_HISTORY_PAGER: Final = "history_pager"
_HISTORY_PAGE_MOVE: Final = "history_page_move"
_HISTORY_PAGE_ERROR: Final = "history_page_error"
_HISTORY_PAGE_CAP: Final = 10
_HISTORY_CURSOR = re.compile(r"[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+")
_HISTORY_ADVANCED: Final = "history_advanced"
_HISTORY_ERROR: Final = "history_advanced_error"
_HISTORY_START: Final = "history_date_start"
_HISTORY_END: Final = "history_date_end"
_HISTORY_STATUS: Final = "history_status_filter"
_HISTORY_BUNDLE: Final = "history_bundle_filter"
_HISTORY_CLOCK_ERROR: Final = "برای اعمال یا بازخوانی بازهٔ انتخابی، زمان معتبر API لازم است."
_HISTORY_BUNDLE_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}")
type _OutcomeFilter = ResolutionState | Literal["ALL"]

_HISTORY_OUTCOME_FILTERS: Mapping[_OutcomeFilter, str] = {
    "ALL": "همه",
    "PENDING": "در انتظار",
    "UNRESOLVED": "بدون نتیجه",
    "RESOLVED": "نتیجه‌دار",
}
_OLD_FIXTURE_WINDOW: Final = (
    datetime(2000, 1, 1, 0, tzinfo=UTC),
    datetime(2000, 1, 1, 6, tzinfo=UTC),
)
_DESCRIPTION: Mapping[ForecastStatus, str] = {
    ForecastStatus.SIGNAL: "سیگنال ثبت‌شده در گذشته",
    ForecastStatus.RESEARCH_ONLY: "صرفاً پژوهشی؛ بدون سیگنال قابل انتشار",
    ForecastStatus.NO_SIGNAL: "خودداری از صدور سیگنال",
}
_HISTORY_FORECAST_FILTERS: Mapping[ForecastStatus | Literal["ALL"], str] = {
    "ALL": "همه",
    ForecastStatus.NO_SIGNAL: "خودداری از صدور سیگنال",
    ForecastStatus.RESEARCH_ONLY: "صرفاً پژوهشی",
    ForecastStatus.SIGNAL: "سیگنال ثبت‌شده در گذشته",
}


class _HistoryCriteria(NamedTuple):
    dates: tuple[date, date] | None = None
    window: tuple[datetime, datetime] | None = None
    clipped: bool = False
    status: ForecastStatus | None = None
    bundle: str | None = None


type _HistoryWindow = tuple[datetime, datetime]
type _HistoryScope = tuple[
    _HistoryWindow | None, bool, ResolutionState | None, ForecastStatus | None, str | None
]


class _HistoryStep(NamedTuple):
    cursor: str | None
    next_cursor: str | None
    keys: tuple[tuple[datetime, int], ...]


class _HistoryPager(NamedTuple):
    scope: _HistoryScope
    window: _HistoryWindow
    mode: DataMode
    generated: datetime
    steps: tuple[_HistoryStep, ...]
    active: bool = False


_OUTCOME_STATUS: Mapping[str, str] = {
    "PENDING": "در انتظار نتیجهٔ ثبت‌شده",
    "UNRESOLVED": "نتیجه قابل تعیین نبود",
    "RESOLVED": "نتیجه ثبت شده است",
}
_DIRECTIONS: Mapping[Direction, str] = {
    Direction.UP: "افزایش",
    Direction.FLAT: "در محدودهٔ خنثی",
    Direction.DOWN: "کاهش",
}
_COHORT: Mapping[str, str] = {
    "FIXTURE": "آزمایشی (نه بازار واقعی)",
    "RESEARCH": "پژوهشی",
    "PUBLISHED": "آرشیو انتشار قبلی",
}
_ARCHIVE_REASONS: Mapping[str, str] = {
    "PAUSED": "انتشار متوقف شده بود",
    "MARKET_CLOSED": "بازار بسته بود",
    "SESSION_UNKNOWN": "جلسهٔ بازار نامشخص بود",
    "NO_APPROVED_MODEL": "مدل تأییدشده در دسترس نبود",
    "STALE_GOLD": "مشاهدهٔ طلا کهنه بود",
    "STALE_FX": "مشاهدهٔ نرخ ارز کهنه بود",
    "SOURCE_CONFLICT": "اختلاف در دادهٔ منبع",
    "UNIT_MISMATCH": "واحد ناسازگار بود",
    "FEATURE_SCHEMA_MISMATCH": "قالب ورودی مدل ناسازگار بود",
    "MODEL_INVALID": "مدل معتبر نبود",
    "NEWS_UNAVAILABLE": "دادهٔ خبری در دسترس نبود",
    "LOW_CONFIDENCE": "احتمال کالیبره‌شده به آستانه نرسید",
    "LOW_MARGIN": "فاصلهٔ دو احتمال برتر کم بود",
    "DRIFT": "توزیع داده تغییر کرده بود",
    "DEADLINE_EXCEEDED": "مهلت ثبت گذشته بود",
    "MISSED_SLOT": "نوبت زمان‌بندی‌شده از دست رفت",
    "BASE_UNAVAILABLE": "مشاهدهٔ مبنا در دسترس نبود",
    "TARGET_UNAVAILABLE": "مشاهدهٔ هدف در دسترس نبود",
    "DATA_STALE": "داده کهنه شده بود",
    "MODE_CHANGED": "حالت سامانه تغییر کرده بود",
    "MODEL_REVOKED": "تأیید مدل پس گرفته شده بود",
}
_EVIDENCE: Mapping[str, str] = {
    "OBSERVATION": "مشاهده",
    "NEWS_EVENT": "رویداد خبری",
    "QUALITY_POLICY": "سیاست کیفیت",
}
_FIXTURE: Final = "دادهٔ آزمایشی؛ به بازار واقعی مربوط نیست."
_UNKNOWN: Final = "نامشخص"
_MAX_RESPONSE: Final = 128 * 1024
_RETRYABLE: Final = frozenset({502, 503, 504})
_STYLE: Final = """
<style>
main, article { direction: rtl; text-align: start; }
main h1, main h2, main h3 { direction: rtl; text-align: right !important; }
pre, code { direction: ltr; text-align: left; unicode-bidi: isolate; }
/* The keyed controls keep native keyboard focus; two edges work on either theme. */
main :is(.st-key-dashboard_view [role="group"]:has(input[role="combobox"]:focus-visible),
         .st-key-dashboard_refresh button:focus-visible) {
    outline: 2px solid #111827;
    outline-offset: 2px;
    box-shadow: 0 0 0 2px #fff;
}
@media (forced-colors: active) {
    main :is(.st-key-dashboard_view [role="group"]:has(input[role="combobox"]:focus-visible),
             .st-key-dashboard_refresh button:focus-visible) { outline-color: Highlight; }
}
</style>
"""


def _private_client() -> httpx.Client:
    url = os.environ.get("DEEPNULL_API_URL", "http://127.0.0.1:8000")
    target = urlsplit(url)
    port = target.port
    if (
        target.scheme not in {"http", "https"}
        or target.hostname not in {"api", "localhost", "127.0.0.1", "::1"}
        or target.username is not None
        or target.password is not None
        or target.path not in {"", "/"}
        or target.query
        or target.fragment
        or port == 0
    ):
        raise ValueError("invalid private API URL")
    token = os.environ.get("DEEPNULL_READ_TOKEN", "")
    if not 32 <= len(token) <= 512 or not all(33 <= ord(c) <= 126 for c in token):
        raise ValueError("invalid private token")
    return httpx.Client(
        base_url=url,
        headers={"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"},
        timeout=3.0,
        follow_redirects=False,
        trust_env=False,
    )


def _read[D: DTO](
    client: httpx.Client, path: str, model: type[D], *, params: Mapping[str, str] | None = None
) -> D | None:
    for attempt in range(2):
        try:
            with client.stream("GET", path, params=params) as response:
                if attempt == 0 and response.status_code in _RETRYABLE:
                    continue
                response.raise_for_status()
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    return None
                result = bytearray()
                for block in response.iter_bytes():
                    if len(result) + len(block) > _MAX_RESPONSE:
                        return None
                    result.extend(block)
            return model.model_validate_json(result)
        except (httpx.TimeoutException, httpx.NetworkError):
            if attempt == 0:
                continue
        except (httpx.HTTPError, ValueError):
            return None
    return None


def _fixture_banner(*responses: Envelope | ForecastPage | None) -> None:
    if any(response is not None and response.data_mode == "FIXTURE" for response in responses):
        st.warning(_FIXTURE)


def _cohorts_match(status: MarketStatus | None, response: Envelope | ForecastPage) -> bool:
    return status is None or status.data_mode == response.data_mode


def _render_quote(
    asset: Asset,
    quote: MissingQuote | FixtureQuote | ObservedQuote | None,
    market: LatestMarket,
    *,
    in_toman: bool,
    primary: bool = False,
) -> None:
    # Primary qualifiers carry meaning (fixture, stale, unavailable, provenance).
    # Native paragraph text respects the theme without the muted caption opacity.
    # Only controlled prose goes here; source IDs and exact values stay in code widgets.
    detail = st.markdown if primary else st.caption
    with st.container(border=True):
        st.subheader(_ASSET[asset])
        if quote is None or isinstance(quote, MissingQuote):
            detail("قیمتی ثبت نشده است.")
            return
        if isinstance(quote, FixtureQuote):
            eligible = (
                market.data_mode == "FIXTURE"
                and quote.origin_kind == "FIXTURE"
                and quote.event_at <= quote.available_at <= market.server_time
            )
            note = "قیمت نمونهٔ آزمایشی، نه قیمت بازار"
        else:
            eligible = market.data_mode == "AUTHENTIC" and quote.matches_cutoff(market.server_time)
            if quote.status == "STALE":
                note = "آخرین قیمت مشاهده‌شده کهنه است؛ قیمت فعلی نیست."
            elif quote.quote_kind is QuoteKind.TRADE:
                note = "قیمت معاملهٔ مشاهده‌شده، نه پیش‌بینی"
            else:
                note = "قیمت مشاهده‌شده، نه پیش‌بینی"
        if not eligible:
            detail("منشأ، زمان یا وضعیت تازگی قیمت تأیید نشد.")
            return
        try:
            formatted = _amount(quote.price, quote.unit, quote.asset_id, in_toman=in_toman)
        except ValueError:
            detail("قیمت یا واحد آن معتبر نیست.")
            return
        detail(note)
        st.code(formatted, language=None, wrap_lines=True)
        if primary:
            detail("شناسهٔ منبع · زمان مشاهده به وقت تهران")
            st.code(f"{quote.source_id}\n{_tehran(quote.event_at)}", language=None, wrap_lines=True)
        else:
            st.caption("شناسهٔ منبع")
            st.code(quote.source_id, language=None, wrap_lines=True)
            _time_field("زمان مشاهده به وقت تهران", quote.event_at)
        detail("عمر مشاهده نسبت به ساعت سرور")
        st.text(f"{quote.age_seconds:,} ثانیه")


def _remember_market_unit() -> None:
    st.session_state["prefers_toman"] = st.session_state.get("market_display_unit") == "تومان"


def _market(
    status: MarketStatus | None, market: LatestMarket | None, *, primary: DeltaGenerator
) -> None:
    # The unit callback runs before each rerender. Thus gold and FX use the same
    # preference even though the accessible selector follows the primary card.
    in_toman = st.session_state.get("prefers_toman") is True
    gold = Asset.GOLD_18K_IRR_PER_GRAM
    with primary.container():
        st.header(_VIEW_MARKET)
        _fixture_banner(status, market)
        if status is None:
            st.warning("وضعیت فعلی سامانه و جلسهٔ بازار در دسترس نیست.")
        else:
            st.info("حالت جمع‌آوری داده؛ سیگنال قابل انتشار در دسترس نیست.")
        if market is None:
            st.subheader(_ASSET[gold])
            st.warning("اطلاعات بازار در دسترس نیست. قیمتی نمایش داده نمی‌شود.")
            return
        if not _cohorts_match(status, market) or (
            any(
                (isinstance(row, FixtureQuote) and market.data_mode != "FIXTURE")
                or (isinstance(row, ObservedQuote) and market.data_mode != "AUTHENTIC")
                for row in market.items
            )
        ):
            st.subheader(_ASSET[gold])
            st.warning("منشأ دادهٔ بازار تأیید نشد؛ قیمت‌ها نمایش داده نمی‌شوند.")
            return
        by_asset = {item.asset_id: item for item in market.items}
        if len(by_asset) != len(market.items):
            st.subheader(_ASSET[gold])
            st.warning("دادهٔ بازار برای یک دارایی تکراری است؛ قیمت‌ها نمایش داده نمی‌شوند.")
            return
        _render_quote(gold, by_asset.get(gold), market, in_toman=in_toman, primary=True)

    if status is not None:
        st.caption("وضعیت جلسهٔ بازار: نامشخص")
    _time_field("زمان پاسخ API به وقت تهران", market.server_time)
    if "market_display_unit" not in st.session_state:
        st.session_state["market_display_unit"] = "تومان" if in_toman else "ریال"
    st.radio(
        "واحد قیمت‌های ریالی",
        ("ریال", "تومان"),
        horizontal=True,
        key="market_display_unit",
        on_change=_remember_market_unit,
        help="قیمت جهانی اونس همیشه به دلار آمریکا بر اونس تروا نمایش داده می‌شود.",
    )
    for asset in Asset:
        if asset is not gold:
            _render_quote(asset, by_asset.get(asset), market, in_toman=in_toman)


def _valid_source_scope(source: SourceItem, *, fixture: bool) -> bool:
    return (
        (source.admission == "FIXTURE_ONLY") == fixture
        and source.source_id.startswith("fixture:") == fixture
        and (source.rights == "FIXTURE") == fixture
        and (source.admission != "ADMITTED" or source.rights == "APPROVED_INTERNAL")
    )


def _source_telemetry_consistent(source: SourceItem, now: datetime) -> bool:
    """Validate the displayed group against the response clock, not the browser clock."""
    checked, succeeded, observed = source.checked_at, source.last_success_at, source.observed_at
    if source.admission != "ADMITTED" or checked is None:
        no_telemetry_reason = {
            "NOT_ADMITTED": "NOT_ADMITTED",
            "CONFIGURED_ONLY": "CONFIG_ONLY",
            "FIXTURE_ONLY": "FIXTURE_ONLY",
            "ADMITTED": "NOT_MONITORED",
        }[source.admission]
        return (
            source.health == "UNKNOWN"
            and source.degradation == (no_telemetry_reason,)
            and all(
                value is None
                for value in (
                    checked,
                    succeeded,
                    observed,
                    source.lag_seconds,
                    source.quota_status,
                    source.error_category,
                )
            )
        )
    if (
        checked > now
        or (succeeded is not None and succeeded > checked)
        or (observed is not None and (succeeded is None or observed > succeeded))
        or source.lag_seconds
        != (None if observed is None else int((now - observed).total_seconds()))
    ):
        return False
    if source.health == "UNKNOWN":
        return (
            source.degradation == ("TELEMETRY_EXPIRED",)
            and source.quota_status is None
            and source.error_category is None
        )
    if source.health == "HEALTHY":
        return (
            not source.degradation
            and observed is not None
            and source.quota_status != "EXHAUSTED"
            and source.error_category is None
        )
    reason = "SOURCE_DEGRADED" if source.health == "DEGRADED" else "SOURCE_UNAVAILABLE"
    return source.degradation == (reason,)


def _source_card(source: SourceItem, *, telemetry_valid: bool) -> None:
    health = source.health if telemetry_valid else "UNKNOWN"
    with st.container(border=True):
        st.caption("شناسهٔ منبع")
        st.code(source.source_id, language=None, wrap_lines=True)
        st.text("وضعیت پایش: " + _HEALTH[health])
        st.text("پذیرش: " + _ADMISSION[source.admission])
        st.caption("دارایی‌ها: " + "، ".join(_ASSET[asset] for asset in source.assets))
        with st.expander(f"جزئیات {source.source_id}"):
            st.text("حقوق استفاده: " + _RIGHTS[source.rights])
            if not telemetry_valid:
                st.warning("داده‌های پایش این منبع ناسازگار است و نمایش داده نمی‌شود.")
                return
            _time_field("زمان آخرین بررسی (تهران)", source.checked_at)
            _time_field("آخرین دریافت موفق (تهران)", source.last_success_at)
            _time_field("زمان آخرین مشاهده (تهران)", source.observed_at)
            st.caption("عمر آخرین مشاهده نسبت به ساعت سرور")
            lag, quota, error = source.lag_seconds, source.quota_status, source.error_category
            st.text(_UNKNOWN if lag is None else f"{lag:,} ثانیه")
            st.text("سهمیه: " + (_QUOTA[quota] if quota else _UNKNOWN))
            error_label = _UNKNOWN if health == "UNKNOWN" else "ثبت نشده"
            st.text("نوع خطا: " + (_ERROR[error] if error else error_label))
            if source.degradation:
                st.caption("علت محدودیت: " + "، ".join(_DEGRADATION[d] for d in source.degradation))


def _sources(status: MarketStatus | None, sources: Sources | None) -> None:
    st.header(_VIEW_SOURCES)
    _fixture_banner(status, sources)
    if sources is None:
        st.warning("وضعیت منابع در انتظار داده است؛ API سلامت منابع در دسترس نیست.")
        return
    fixture = sources.data_mode == "FIXTURE"
    if (
        not _cohorts_match(status, sources)
        or sources.asset is not None  # This view requests the unfiltered catalog.
        or (sources.status == "FIXTURE_ONLY") != fixture
        or any(not _valid_source_scope(row, fixture=fixture) for row in sources.items)
        or len({row.source_id for row in sources.items}) != len(sources.items)
    ):
        st.warning("منشأ دادهٔ سلامت منابع تأیید نشد؛ دادهٔ سلامت نمایش داده نمی‌شود.")
        return
    messages = {
        "NO_ADMITTED_SOURCE": "هیچ منبع بازار واقعی پذیرفته نشده است؛ پایش در انتظار داده است.",
        "SOURCE_HEALTH_UNAVAILABLE": "شواهد معتبر برای سلامت منابع هنوز در دسترس نیست.",
        "SOURCE_HEALTH_RECORDED": "آخرین بررسی ثبت‌شدهٔ هر منبع در ادامه آمده است.",
        "FIXTURE_ONLY": "این بخش فقط برای بررسی نرم‌افزار است و سلامت منابع واقعی را نشان نمی‌دهد.",
    }
    rows = tuple(
        (
            row,
            _source_telemetry_consistent(row, sources.server_time)
            and (row.health == "UNKNOWN" or sources.status == "SOURCE_HEALTH_RECORDED"),
        )
        for row in sources.items
    )
    if fixture:
        display_status = "FIXTURE_ONLY"
    elif any(valid and row.health != "UNKNOWN" for row, valid in rows):
        display_status = "SOURCE_HEALTH_RECORDED"
    elif any(row.admission == "ADMITTED" for row, _ in rows):
        display_status = "SOURCE_HEALTH_UNAVAILABLE"
    else:
        display_status = "NO_ADMITTED_SOURCE"
    st.info(messages[display_status])
    _time_field("زمان پاسخ API به وقت تهران", sources.server_time)
    if not sources.items:
        st.caption("رکوردی برای نمایش وجود ندارد.")
    for source, valid in rows:
        _source_card(source, telemetry_valid=valid)


def _cohort_allowed(record: ForecastSummary, *, fixture: bool) -> bool:
    return (record.archive_cohort == "FIXTURE") == fixture and (
        record.status is not ForecastStatus.SIGNAL or record.archive_cohort == "PUBLISHED"
    )


def _history_consistent(
    page: ForecastPage,
    status: MarketStatus | None,
    *,
    resolution: ResolutionState | None,
    criteria: _HistoryCriteria,
    window: tuple[datetime, datetime] | None,
) -> bool:
    filters = page.filters
    matches_window = (
        (filters.from_at, filters.to_at) == window
        if window is not None
        else (
            filters.to_at == page.generated_at
            and filters.to_at - filters.from_at == _HISTORY_DEFAULT_WINDOW
        )
    )
    if (
        not _cohorts_match(status, page)
        or filters.limit != _HISTORY_LIMIT
        or filters.status is not criteria.status
        or filters.bundle != criteria.bundle
        or filters.resolved_state != resolution
        or not filters.from_at < filters.to_at <= page.generated_at
        or not matches_window
        or len(page.items) > _HISTORY_LIMIT
        or len({record.forecast_id for record in page.items}) != len(page.items)
    ):
        return False
    last: tuple[datetime, int] | None = None
    for record in page.items:
        key = (record.as_of, record.forecast_id.int)
        if (
            not _cohort_allowed(record, fixture=page.data_mode == "FIXTURE")
            or not filters.from_at <= record.as_of < filters.to_at
            or (resolution is not None and record.outcome_state != resolution)
            or (criteria.status is not None and record.status is not criteria.status)
            or (criteria.bundle is not None and record.model_bundle != criteria.bundle)
            or record.issued_at > page.generated_at
            or (last is not None and key >= last)
        ):
            return False
        last = key
    return True


def _detail_consistent(
    detail: ForecastDetail, page: ForecastPage, selected: ForecastSummary
) -> bool:
    f, outcome, cutoff = detail.forecast, detail.outcome, detail.server_time
    if (
        detail.data_mode != page.data_mode
        or f.model_dump(exclude={"outcome_state"}) != selected.model_dump(exclude={"outcome_state"})
        or f.outcome_state != (outcome.state if outcome is not None else "PENDING")
        or (
            page.filters.resolved_state is not None
            and f.outcome_state != page.filters.resolved_state
        )
        or (selected.outcome_state != "PENDING" and outcome is None)
        or cutoff < page.generated_at
        or f.issued_at > cutoff
        or (outcome is not None and outcome.resolved_at > cutoff)
        or any(event.invalidated_at > cutoff for event in detail.invalidations)
    ):
        return False
    try:
        # Page/Detail DTOs do not on their own assert all cross-record invariants.
        ForecastReadRecord.model_validate(
            {
                "forecast": f.model_dump(exclude={"archive_cohort", "outcome_state"}),
                "cohort": f.archive_cohort,
                "outcome": outcome,
                "evidence": detail.evidence,
                "invalidations": detail.invalidations,
            }
        )
    except ValueError:
        return False
    return True


def _archive_reasons(reasons: tuple[str, ...]) -> None:
    for reason in reasons:
        st.text(_ARCHIVE_REASONS.get(reason, "علت ثبت‌شده نامشخص است."))
        if reason not in _ARCHIVE_REASONS:
            st.code(reason, language=None, wrap_lines=True)


def _outcome(outcome: ArchivedOutcome | None, *, fixture: bool) -> None:
    st.subheader("نتیجهٔ ثبت‌شده")
    status = outcome.state if outcome is not None else "PENDING"
    st.text(_OUTCOME_STATUS[status])
    if outcome is None:
        st.caption("نتیجه‌ای ثبت نشده است؛ این وضعیت به معنی حرکت خنثی نیست.")
        return
    _time_field("زمان ثبت نتیجه (تهران)", outcome.resolved_at)
    if outcome.state == "UNRESOLVED":
        _archive_reasons(outcome.reason_codes)
        return
    if outcome.actual_direction is not None:
        label = "حرکت در دادهٔ آزمایشی: " if fixture else "حرکت مشاهده‌شده: "
        st.text(label + _DIRECTIONS[outcome.actual_direction])
    tmn = st.session_state.get("prefers_toman") is True
    for title, when, price in (
        ("مشاهدهٔ مبنا", outcome.actual_base_quote_at, outcome.actual_base_price_irr),
        ("مشاهدهٔ هدف", outcome.actual_target_quote_at, outcome.actual_target_price_irr),
    ):
        _time_field(f"{title} (تهران)", when)
        if price is not None:
            st.code(
                _amount(price, Unit.IRR_PER_GRAM, Asset.GOLD_18K_IRR_PER_GRAM, in_toman=tmn),
                language=None,
                wrap_lines=True,
            )
    st.caption("بازده لگاریتمی و اختلاف مشاهدهٔ هدف با افق (ثانیه)")
    st.code(
        f"r = {outcome.actual_log_return}\nerror = {outcome.horizon_error_seconds} s",
        language=None,
        wrap_lines=True,
    )


def _history_detail(detail: ForecastDetail) -> None:
    f = detail.forecast
    st.subheader("تصمیم ثبت‌شده")
    st.text(_DESCRIPTION[f.status])
    st.caption("نوع رکورد: " + _COHORT[f.archive_cohort] + " · این رکورد سیگنال جاری نیست.")
    for label, when in (
        ("زمان مبنای پیش‌بینی (تهران)", f.as_of),
        ("زمان صدور (تهران)", f.issued_at),
        ("زمان هدف ۶۰ دقیقه‌ای (تهران)", f.target_at),
    ):
        _time_field(label, when)
    _archive_reasons(f.reason_codes)
    if f.probabilities is not None:
        p = f.probabilities
        st.caption("احتمال‌های ثبت‌شده در گذشته، گرد شده؛ نه نتیجهٔ بازار و نه توصیهٔ معاملاتی.")
        for label, value in (("افزایش", p.up), ("خنثی", p.flat), ("کاهش", p.down)):
            st.text(f"{label}: {value:.1%}")
    with st.expander("روش و شواهد این رکورد"):
        st.caption("مدل، سیاست و آستانهٔ بازده لگاریتمی")
        st.code(
            f"model = {f.model_bundle or '—'}\npolicy = {f.policy_version}\n"
            f"delta = {f.flat_threshold_log_return}",
            language=None,
            wrap_lines=True,
        )
        if not detail.evidence:
            st.caption("مرجع شواهدی برای این رکورد ثبت نشده است.")
        for entry in detail.evidence:
            st.caption(_EVIDENCE[entry.kind])
            st.code(
                f"{entry.evidence_id}\n{_tehran(entry.available_at)}",
                language=None,
                wrap_lines=True,
            )
    if detail.invalidations:
        st.warning("بی‌اعتبارسازی برای این رکورد ثبت شده است؛ این رکورد فعال نیست.")
        with st.expander("دلایل بی‌اعتبارسازی"):
            for event in detail.invalidations:
                _archive_reasons((event.reason,))
                st.code(_tehran(event.invalidated_at), language=None, wrap_lines=True)
    _outcome(detail.outcome, fixture=detail.data_mode == "FIXTURE")


def _clear_history_selection() -> None:
    st.session_state.pop(_HISTORY_SELECTION, None)
    st.session_state.pop(_HISTORY_CONTEXT, None)


def _history_filter() -> ResolutionState | None:
    if _HISTORY_FILTER_WIDGET not in st.session_state:
        st.session_state[_HISTORY_FILTER_WIDGET] = st.session_state.get(
            _HISTORY_FILTER_VALUE, "ALL"
        )
    choice = st.selectbox(
        "وضعیت نتیجه",
        tuple(_HISTORY_OUTCOME_FILTERS),
        format_func=_HISTORY_OUTCOME_FILTERS.__getitem__,
        key=_HISTORY_FILTER_WIDGET,
    )
    st.session_state[_HISTORY_FILTER_VALUE] = choice or "ALL"
    return None if choice is None or choice == "ALL" else choice


def _tehran_day_start(day: date) -> datetime:
    """Earliest UTC instant of the civil day, even at a local midnight transition."""
    midnight = datetime.combine(day, time.min)
    candidates = sorted(
        midnight.replace(tzinfo=TEHRAN, fold=fold).astimezone(UTC) for fold in (0, 1)
    )
    for candidate in candidates:
        if candidate.astimezone(TEHRAN).replace(tzinfo=None) == midnight:
            return candidate
    # A zone transition can skip midnight. The two offsets bracket the gap;
    # find the first local second of the day, not a nominal UTC offset.
    low, high = candidates
    if not low.astimezone(TEHRAN).date() < day == high.astimezone(TEHRAN).date():
        raise ValueError("invalid local date boundary")
    second = timedelta(seconds=1)
    while high - low > second:
        mid = low + ((high - low) // second // 2) * second
        if mid.astimezone(TEHRAN).date() < day:
            low = mid
        else:
            high = mid
    return high


def _build_history_criteria(
    start: date | None,
    end: date | None,
    status_filter: ForecastStatus | None,
    bundle: str,
    cutoff: datetime | None,
) -> _HistoryCriteria:
    if bundle and _HISTORY_BUNDLE_ID.fullmatch(bundle) is None:
        raise ValueError("شناسهٔ مدل باید دقیق و لاتین باشد؛ حداکثر ۹۶ نویسه و بدون فاصله.")
    if start is None and end is None:
        return _HistoryCriteria(status=status_filter, bundle=bundle or None)
    if start is None or end is None or start > end:
        raise ValueError("هر دو تاریخ را انتخاب کنید؛ تاریخ آغاز نباید پس از تاریخ پایان باشد.")
    if cutoff is None:
        raise ValueError(_HISTORY_CLOCK_ERROR)
    try:
        began = _tehran_day_start(start)
        end_exclusive = _tehran_day_start(end + timedelta(days=1))
    except (ValueError, OverflowError):
        raise ValueError("مرز زمانی تاریخ‌های انتخابی معتبر نیست.") from None
    until = min(end_exclusive, cutoff)
    if not began < until:
        raise ValueError("بازهٔ انتخابی هنوز آغاز نشده یا خالی است.")
    if until - began > timedelta(days=90):
        raise ValueError("بازهٔ مؤثر نمی‌تواند بیش از ۹۰ روزِ سپری‌شده باشد.")
    return _HistoryCriteria(
        dates=(start, end),
        window=(began, until),
        clipped=until < end_exclusive,
        status=status_filter,
        bundle=bundle or None,
    )


def _reset_history_advanced() -> None:
    for key in (
        _HISTORY_ADVANCED,
        _HISTORY_ERROR,
        _HISTORY_START,
        _HISTORY_END,
        _HISTORY_STATUS,
        _HISTORY_BUNDLE,
    ):
        st.session_state.pop(key, None)
    _clear_history_selection()


def _history_advanced(status: MarketStatus | None) -> _HistoryCriteria | None:
    # Keep only built-in storage in session state; this script is reloaded on reruns.
    current = _HistoryCriteria(*st.session_state.get(_HISTORY_ADVANCED, ()))
    with st.expander("فیلترهای پیشرفتهٔ تاریخچه"):
        st.caption(
            "تاریخ‌ها میلادی و به وقت تهران‌اند. روز پایان شامل می‌شود. "
            "بازهٔ مؤثر حداکثر ۹۰ روزِ سپری‌شده است."
        )
        with st.form("history_advanced_form"):
            first, last = current.dates or (None, None)
            start = st.date_input(
                "تاریخ آغاز (میلادی)",
                value=first,
                min_value=date(2, 1, 1),
                max_value=date(9999, 12, 30),
                format="YYYY-MM-DD",
                key=_HISTORY_START,
            )
            end = st.date_input(
                "تاریخ پایان (میلادی، شامل آن روز)",
                value=last,
                min_value=date(2, 1, 1),
                max_value=date(9999, 12, 30),
                format="YYYY-MM-DD",
                key=_HISTORY_END,
            )
            options = tuple(_HISTORY_FORECAST_FILTERS)
            kind = st.selectbox(
                "وضعیت پیش‌بینی",
                options,
                index=options.index(current.status or "ALL"),
                format_func=_HISTORY_FORECAST_FILTERS.__getitem__,
                key=_HISTORY_STATUS,
            )
            bundle = st.text_input(
                "شناسهٔ دقیق مدل (اختیاری)",
                value=current.bundle or "",
                max_chars=96,
                key=_HISTORY_BUNDLE,
            )
            apply = st.form_submit_button("اعمال فیلترهای پیشرفته", key="history_apply_advanced")
        if apply:
            try:
                current = _build_history_criteria(
                    start,
                    end,
                    kind if isinstance(kind, ForecastStatus) else None,
                    bundle,
                    status.server_time if status is not None else None,
                )
            except ValueError as error:
                st.session_state[_HISTORY_ERROR] = str(error)
            else:
                st.session_state[_HISTORY_ADVANCED] = tuple(current)
                st.session_state.pop(_HISTORY_ERROR, None)
        if current != _HistoryCriteria() or _HISTORY_ERROR in st.session_state:
            st.button(
                "پاک کردن فیلترهای پیشرفته",
                key="history_reset_advanced",
                on_click=_reset_history_advanced,
            )
    if error_text := st.session_state.get(_HISTORY_ERROR):
        st.warning(error_text)
        return None
    if current.window is not None and (status is None or current.window[1] > status.server_time):
        st.warning(_HISTORY_CLOCK_ERROR)
        return None
    return current


def _history_old_toggle() -> bool:
    return st.toggle(
        "نمایش نمونهٔ قدیمی آزمایشی",
        key="history_old_fixture",
        help="فقط رکورد آزمایشی قدیمی از ۱ ژانویهٔ ۲۰۰۰، نه پیش‌بینی جدید یا قیمت بازار.",
    )


def _history_restart() -> None:
    for key in (_HISTORY_PAGER, _HISTORY_PAGE_MOVE, _HISTORY_PAGE_ERROR):
        st.session_state.pop(key, None)
    _clear_history_selection()


def _history_move(direction: Literal["next", "previous"]) -> None:
    st.session_state[_HISTORY_PAGE_MOVE] = direction
    _clear_history_selection()


def _history_pager() -> _HistoryPager | None:
    stored = st.session_state.get(_HISTORY_PAGER)
    if stored is None:
        return None
    scope, window, mode, generated, steps, active = stored
    return _HistoryPager(
        scope, window, mode, generated, tuple(_HistoryStep(*step) for step in steps), active
    )


def _save_history_pager(pager: _HistoryPager) -> None:
    st.session_state[_HISTORY_PAGER] = (
        pager.scope,
        pager.window,
        pager.mode,
        pager.generated,
        tuple(tuple(step) for step in pager.steps),
        pager.active,
    )


def _history_step(
    page: ForecastPage, cursor: str | None, past: tuple[_HistoryStep, ...]
) -> _HistoryStep | None:
    next_cursor = page.next_cursor
    if next_cursor is not None and (
        not 1 <= len(next_cursor) <= 768
        or _HISTORY_CURSOR.fullmatch(next_cursor) is None
        or len(page.items) != _HISTORY_LIMIT
        or next_cursor == cursor
        or any(next_cursor == step.cursor for step in past)
    ):
        return None
    keys = tuple((item.as_of, item.forecast_id.int) for item in page.items)
    if past:
        if not past[-1].keys or (keys and keys[0] >= past[-1].keys[-1]):
            return None
        already_seen = {identifier for step in past for _, identifier in step.keys}
        if any(identifier in already_seen for _, identifier in keys):
            return None
    return _HistoryStep(cursor, next_cursor, keys)


def _history_paging_error(*, fixture: bool) -> None:
    _clear_history_selection()
    st.session_state[_HISTORY_PAGE_ERROR] = True
    if fixture:
        st.warning(_FIXTURE)
    st.warning("صفحه در دسترس نیست یا اعتبار پیمایش پایان یافته است؛ رکوردی نمایش داده نمی‌شود.")
    st.button("شروع دوباره از صفحهٔ اول", key="history_restart_paging", on_click=_history_restart)


def _history_paging_controls(pager: _HistoryPager) -> None:
    page_number = len(pager.steps)
    has_next = pager.steps[-1].next_cursor is not None
    st.caption(f"صفحهٔ {page_number}")
    if has_next and page_number < _HISTORY_PAGE_CAP:
        st.caption("رکوردهای قدیمی‌تری در صفحهٔ بعد وجود دارد.")
    if has_next and page_number == _HISTORY_PAGE_CAP:
        st.caption("به سقف پیمایش رسیدید؛ برای رکوردهای دیگر بازه را محدود کنید.")
    if not has_next and pager.steps[-1].keys:
        st.caption("صفحهٔ دیگری در این بازه وجود ندارد.")
    previous, following = st.columns(2)
    previous.button(
        "صفحهٔ قبل",
        key="history_previous_page",
        disabled=page_number == 1,
        on_click=_history_move,
        args=("previous",),
    )
    following.button(
        "صفحهٔ بعد",
        key="history_next_page",
        disabled=not has_next or page_number == _HISTORY_PAGE_CAP,
        on_click=_history_move,
        args=("next",),
    )


def _fetch_pinned_history(
    client: httpx.Client,
    status: MarketStatus | None,
    pager: _HistoryPager,
    move: str | None,
    *,
    resolution: ResolutionState | None,
    criteria: _HistoryCriteria,
    params: dict[str, str],
) -> tuple[ForecastPage, _HistoryPager] | None:
    index = len(pager.steps) - 1
    target = index + (1 if move == "next" else -1 if move == "previous" else 0)
    if not 0 <= target < _HISTORY_PAGE_CAP:
        return None
    known = pager.steps[target] if target <= index else None
    if known is None and pager.steps[-1].next_cursor is None:
        return None
    cursor = known.cursor if known is not None else pager.steps[-1].next_cursor
    start, end = pager.window
    query = {**params, "from": utc_iso(start), "to": utc_iso(end)}
    if cursor is not None:
        query["cursor"] = cursor
    page = _read(client, "/v1/forecasts", ForecastPage, params=query)
    if (
        page is None
        or page.data_mode != pager.mode
        or page.generated_at < pager.generated
        or not _history_consistent(
            page, status, resolution=resolution, criteria=criteria, window=pager.window
        )
    ):
        return None
    past = pager.steps[:target]
    step = _history_step(page, cursor, past)
    if step is None or (known is not None and known.keys != step.keys):
        return None
    return page, pager._replace(generated=page.generated_at, steps=(*past, step), active=True)


def _history_latency(record: ForecastSummary) -> str:
    elapsed = record.issued_at - record.as_of
    if elapsed < timedelta(0):
        return _UNKNOWN
    whole, micros = divmod(elapsed // timedelta(microseconds=1), 1_000_000)
    return f"{whole}.{micros:06d}".rstrip("0") if micros else str(whole)


def _history_summary(page: ForecastPage) -> None:
    rows = page.items
    title = (
        "خلاصهٔ رکوردهای آزمایشی این صفحه"
        if page.data_mode == "FIXTURE"
        else "خلاصهٔ رکوردهای این صفحه"
    )
    st.subheader(title)
    st.caption("تأخیر تاریخی، فاصلهٔ زمان مبنا تا ثبت هر رکورد است، نه اطمینان پیش‌بینی.")
    # A bounded native table has real header semantics and its own keyboard
    # scroll area. Cells are projections of controlled enums and exact values.
    st.table(
        {
            "زمان مبنا (تهران)": [f"`{_tehran(row.as_of)}`" for row in rows],
            "وضعیت پیش‌بینی": [_HISTORY_FORECAST_FILTERS[row.status] for row in rows],
            "وضعیت نتیجه": [_OUTCOME_STATUS[row.outcome_state] for row in rows],
            "گام (دقیقه)": [row.grid_minutes for row in rows],
            "تأخیر تاریخی ثبت (ثانیه)": [_history_latency(row) for row in rows],
        },
        border="horizontal",
        width="stretch",
        height=min(320, 52 + 42 * len(rows)),
        hide_index=True,
        alt=title,
    )


def _history(client: httpx.Client, status: MarketStatus | None) -> None:
    st.header(_VIEW_HISTORY)
    resolution = _history_filter()
    criteria = _history_advanced(status)
    if criteria is None:
        _history_restart()
        return
    params = {"limit": str(_HISTORY_LIMIT)}
    if resolution is not None:
        params["resolved_state"] = resolution
    if criteria.status is not None:
        params["status"] = criteria.status.value
    if criteria.bundle is not None:
        params["bundle"] = criteria.bundle
    window = criteria.window
    if window is not None:
        start, end = window
        params |= {"from": utc_iso(start), "to": utc_iso(end)}
        # An explicitly selected date range never inherits the old fixture toggle.
        st.session_state.pop("history_old_fixture", None)
    requested_old = window is None and st.session_state.get("history_old_fixture") is True
    scope = (window, requested_old, resolution, criteria.status, criteria.bundle)
    move = st.session_state.pop(_HISTORY_PAGE_MOVE, None)
    pager = _history_pager()
    if pager is not None and (
        pager.scope != scope or (status is not None and status.data_mode != pager.mode)
    ):
        _history_restart()
        pager, move = None, None
    if pager is not None and (
        pager.active or move == "next" or st.session_state.get(_HISTORY_PAGE_ERROR)
    ):
        fixture = pager.mode == "FIXTURE"
        if window is None and fixture and _history_old_toggle() != requested_old:
            _history_restart()
            st.warning("محدودهٔ تاریخچه تغییر کرده است؛ صفحه را دوباره بازخوانی کنید.")
            return
        if st.session_state.get(_HISTORY_PAGE_ERROR):
            _history_paging_error(fixture=fixture)
            return
        pinned = _fetch_pinned_history(
            client, status, pager, move, resolution=resolution, criteria=criteria, params=params
        )
        if pinned is None:
            _history_paging_error(fixture=fixture)
            return
        page, pager = pinned
        window = pager.window
        show_old_fixture = requested_old
        _fixture_banner(status, page)
    else:
        first_page = _read(client, "/v1/forecasts", ForecastPage, params=params)
        _fixture_banner(status, first_page)
        if first_page is None:
            _history_restart()
            st.warning("تاریخچه در دسترس نیست؛ نتیجه‌ای از نبود پاسخ استنباط نمی‌شود.")
            return
        page = first_page
        if not _history_consistent(
            page, status, resolution=resolution, criteria=criteria, window=window
        ):
            _history_restart()
            st.warning("منشأ یا ترتیب تاریخچه تأیید نشد؛ رکوردها نمایش داده نمی‌شوند.")
            return
        show_old_fixture = window is None and page.data_mode == "FIXTURE" and _history_old_toggle()
        if show_old_fixture:
            start, end = _OLD_FIXTURE_WINDOW
            sample = _read(
                client,
                "/v1/forecasts",
                ForecastPage,
                params={**params, "from": utc_iso(start), "to": utc_iso(end)},
            )
            if sample is None:
                _history_restart()
                st.warning("نمونهٔ قدیمی آزمایشی در دسترس نیست.")
                return
            if (
                sample.data_mode != "FIXTURE"
                or sample.generated_at < page.generated_at
                or not _history_consistent(
                    sample,
                    status,
                    resolution=resolution,
                    criteria=criteria,
                    window=_OLD_FIXTURE_WINDOW,
                )
            ):
                _history_restart()
                st.warning("منشأ یا بازهٔ نمونهٔ قدیمی آزمایشی تأیید نشد.")
                return
            page, window = sample, _OLD_FIXTURE_WINDOW
        first = _history_step(page, None, ())
        if first is None:
            _history_restart()
            st.warning("صفحه‌بندی تاریخچه معتبر نیست؛ رکوردی نمایش داده نمی‌شود.")
            return
        pager = _HistoryPager(
            (criteria.window, show_old_fixture, resolution, criteria.status, criteria.bundle),
            (page.filters.from_at, page.filters.to_at),
            page.data_mode,
            page.generated_at,
            (first,),
        )
    _save_history_pager(pager)
    if show_old_fixture:
        st.caption("این بازه نمونهٔ قدیمی آزمایشی است، نه تاریخچهٔ فعلی یا واقعی.")
    elif window is not None:
        st.caption("بازهٔ اعمال‌شده به وقت تهران: از آغاز تا مرز پایان (غیرشامل).")
        if criteria.clipped:
            st.caption("مرز پایان به زمان ثبت‌شدهٔ API هنگام اعمال فیلتر محدود شده است.")
    if window is not None:
        st.code(f"{_tehran(window[0])} → {_tehran(window[1])}", language=None, wrap_lines=True)
    _time_field("زمان پاسخ API به وقت تهران", page.generated_at)
    _history_paging_controls(pager)
    if not page.items:
        _clear_history_selection()
        st.info(
            "رکوردی در این صفحه وجود ندارد؛ می‌توانید به صفحهٔ قبل برگردید."
            if pager.active and len(pager.steps) > 1
            else "رکورد پیش‌بینی برای وضعیت نتیجهٔ انتخاب‌شده در این بازه وجود ندارد."
            if resolution is not None
            else (
                "رکورد پیش‌بینی برای فیلترهای اعمال‌شده وجود ندارد."
                if criteria != _HistoryCriteria()
                else "در بازهٔ تاریخچه، رکورد پیش‌بینی ثبت‌شده‌ای برای نمایش وجود ندارد."
            )
        )
        return
    st.caption(
        "حداکثر ۲۰ رکورد آزمایشی از این بازه، از تازه‌ترین به قدیمی‌ترین."
        if show_old_fixture
        else (
            "حداکثر ۲۰ رکورد از بازهٔ اعمال‌شده، از تازه‌ترین به قدیمی‌ترین."
            if window is not None
            else "حداکثر ۲۰ رکورد از بازهٔ پیش‌فرض API، از تازه‌ترین به قدیمی‌ترین."
        )
    )
    _history_summary(page)
    index = {str(record.forecast_id): record for record in page.items}
    # The default range rolls with the server clock. Reset on a meaningful
    # cohort/window/filter change or when the selected identity is no longer listed.
    context = (pager.scope, page.data_mode, window, len(pager.steps))
    selection_key = st.session_state.get(_HISTORY_SELECTION)
    if (
        st.session_state.get(_HISTORY_CONTEXT) != context
        or not isinstance(selection_key, str)
        or selection_key not in index
    ):
        _clear_history_selection()
    st.session_state[_HISTORY_CONTEXT] = context

    labels = {
        key: (
            f"{_tehran(record.as_of)} · {_DESCRIPTION[record.status]} · "
            f"{_OUTCOME_STATUS[record.outcome_state]}"
        )
        for key, record in index.items()
    }
    counts = Counter(labels.values())

    def label(key: str) -> str:
        base = labels[key]
        if counts[base] == 1:
            return base
        # Streamlit serializes the formatted label. Disambiguate by complete
        # identity, even if two records also happen to share the same grid.
        return f"{base} · گام {index[key].grid_minutes} دقیقه · \u2066{key}\u2069"

    selection = st.selectbox(
        "رکورد برای مشاهدهٔ جزئیات",
        tuple(index),
        index=None,
        placeholder="یک رکورد را انتخاب کنید",
        format_func=label,
        key=_HISTORY_SELECTION,
    )
    if selection is None or selection not in index:
        return
    detail = _read(client, f"/v1/forecasts/{index[selection].forecast_id}", ForecastDetail)
    if detail is None:
        st.warning("جزئیات رکورد در دسترس نیست؛ نتیجه نمایش داده نمی‌شود.")
        return
    if page.data_mode != detail.data_mode and detail.data_mode == "FIXTURE":
        _fixture_banner(detail)
    if not _detail_consistent(detail, page, index[selection]):
        st.warning("جزئیات با رکورد انتخاب‌شده سازگار نیست؛ نتیجه نمایش داده نمی‌شود.")
        return
    _history_detail(detail)


def _methodology() -> None:
    st.header(_VIEW_METHOD)
    st.caption("نسخهٔ ۱ · بر اساس مشخصات V3")
    st.subheader("دقیقاً چه چیزی اندازه‌گیری می‌شود؟")
    st.write(
        "معیار پژوهش، قیمت مشاهده‌شدهٔ هر گرم طلای ۱۸ عیار در بازار ایران است. "
        "قیمت نظری حاصل از اونس و نرخ ارز، قیمت مشاهده‌شدهٔ بازار ایران نیست. "
        "هر تومان برابر ۱۰ ریال است. اونس جهانی با دلار آمریکا بر اونس تروا نمایش داده می‌شود."
    )
    st.code("GOLD_18K_IRR_PER_GRAM", language=None, wrap_lines=True)
    st.subheader("افق و آستانهٔ پژوهش")
    st.write(
        "افق دقیقاً ۶۰ دقیقهٔ سپری‌شده است. بازده لگاریتمی، لگاریتم طبیعی قیمت هدف "
        "تقسیم بر قیمت مبناست. آستانهٔ اولیهٔ پژوهش ۰\u066b۰۰۲ است (حدود ۰\u066b۲٪). "
        "نتیجهٔ خنثی با نبود داده یا صادر نشدن سیگنال یکی نیست."
    )
    st.code("r = ln(P_target / P_base)   |   delta = 0.002", language=None, wrap_lines=True)
    st.subheader("محدودیت داده و انتشار")
    st.write(
        "زمان‌ها به وقت تهران نمایش داده می‌شوند. قیمت کهنه یا مفقود و دادهٔ آزمایشی "
        "نباید جای مشاهدهٔ بازار را بگیرند. زمان‌بندی واقعی به پوشش داده و اعتبارسنجی وابسته است. "
        "صدور سیگنال به تأیید مدل، آزمون خارج از نمونه و بررسی آینده‌نگر نیاز دارد."
    )
    st.caption("اطلاعات این داشبورد توصیهٔ معاملاتی یا تضمین نتیجه نیست.")


def render() -> None:
    st.set_page_config(page_title="DeepNull | نمای بازار", layout="wide")
    st.html(_STYLE)
    st.title("DeepNull")
    # Reserve the first-view area without reading any market data on other tabs.
    primary = st.empty()
    view = (
        st.selectbox(
            "بخش داشبورد",
            (
                _VIEW_MARKET,
                SERIES_VIEW,
                _VIEW_HISTORY,
                NEWS_VIEW,
                EVALUATION_VIEW,
                MODELS_VIEW,
                _VIEW_SOURCES,
                _VIEW_METHOD,
            ),
            key="dashboard_view",
        )
        or _VIEW_MARKET
    )
    if view != _VIEW_HISTORY:
        _history_restart()
    if view == _VIEW_METHOD:
        _methodology()
        return
    st.button("به‌روزرسانی", key="dashboard_refresh", help="داده‌ها را دوباره از API بخوان")
    try:
        with _private_client() as client:
            status = _read(client, "/v1/status", MarketStatus)
            if view == SERIES_VIEW:
                render_series(client, status, reader=_read, asset_labels=_ASSET)
            elif view == _VIEW_HISTORY:
                _history(client, status)
            elif view == NEWS_VIEW:
                render_news(
                    status,
                    _read(client, "/v1/news", NewsPage, params={"limit": str(NEWS_LIMIT)}),
                    load_old_fixture=lambda start, end: _read(
                        client,
                        "/v1/news",
                        NewsPage,
                        params={
                            "limit": str(NEWS_LIMIT),
                            "from": utc_iso(start),
                            "to": utc_iso(end),
                        },
                    ),
                )
            elif view == EVALUATION_VIEW:
                render_evaluation(
                    status,
                    _read(
                        client,
                        "/v1/evaluation",
                        EvaluationWire,
                        params={"limit": str(EVALUATION_LIMIT)},
                    ),
                    load_old_fixture=lambda start, end: _read(
                        client,
                        "/v1/evaluation",
                        EvaluationWire,
                        params={
                            "limit": str(EVALUATION_LIMIT),
                            "cohort": "FIXTURE_QA",
                            "from": utc_iso(start),
                            "to": utc_iso(end),
                        },
                    ),
                )
            elif view == MODELS_VIEW:
                render_models(
                    status,
                    _read(client, "/v1/models", ModelPage, params={"limit": str(MODELS_LIMIT)}),
                )
            elif view == _VIEW_SOURCES:
                _sources(status, _read(client, "/v1/sources", Sources))
            else:
                _market(status, _read(client, "/v1/market/latest", LatestMarket), primary=primary)
    except (ValueError, httpx.InvalidURL):
        if view == _VIEW_HISTORY:
            _history_restart()
        if view == _VIEW_MARKET:
            with primary.container():
                st.header(_VIEW_MARKET)
                st.subheader(_ASSET[Asset.GOLD_18K_IRR_PER_GRAM])
                st.error("اتصال خصوصی API تنظیم نشده است.")
        else:
            st.error("اتصال خصوصی API تنظیم نشده است.")


if __name__ == "__main__":
    render()
