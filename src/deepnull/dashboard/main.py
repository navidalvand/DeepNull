"""Private Persian read-only dashboard. All runtime observations come via the API."""

import os
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Final
from urllib.parse import urlsplit

import httpx
import streamlit as st

from deepnull.api.schemas import (
    DTO,
    Envelope,
    FixtureQuote,
    LatestMarket,
    MarketStatus,
    MissingQuote,
)
from deepnull.api.sources import SourceItem, Sources
from deepnull.clock import TEHRAN
from deepnull.domain.assets import Asset, Unit, canonical_unit, irr_to_toman, positive_price

_ASSET: Mapping[Asset, str] = {
    Asset.GOLD_18K_IRR_PER_GRAM: "طلای ۱۸ عیار / گرم",
    Asset.USD_IRR_FREE: "دلار بازار آزاد",
    Asset.XAUUSD_USD_PER_TROY_OZ: "اونس جهانی",
    Asset.USDT_IRR: "تتر",
}
_TOMAN: Mapping[Unit, Unit] = {
    Unit.IRR_PER_GRAM: Unit.TMN_PER_GRAM,
    Unit.IRR_PER_USD: Unit.TMN_PER_USD,
    Unit.IRR_PER_USDT: Unit.TMN_PER_USDT,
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
_FIXTURE: Final = "دادهٔ آزمایشی؛ به بازار واقعی مربوط نیست."
_UNKNOWN: Final = "نامشخص"
_MAX_RESPONSE: Final = 128 * 1024
_RETRYABLE: Final = frozenset({502, 503, 504})
_STYLE: Final = """
<style>
main, article { direction: rtl; text-align: start; }
pre, code { direction: ltr; text-align: left; unicode-bidi: isolate; }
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


def _read[D: DTO](client: httpx.Client, path: str, model: type[D]) -> D | None:
    for attempt in range(2):
        try:
            with client.stream("GET", path) as response:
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


def _tehran(when: datetime) -> str:
    return when.astimezone(TEHRAN).isoformat(sep=" ")


def _time_field(label: str, when: datetime | None) -> None:
    st.caption(label)
    if when is None:
        st.text(_UNKNOWN)
    else:
        st.code(_tehran(when), language=None, wrap_lines=True)


def _fixture_banner(*responses: Envelope | None) -> None:
    if any(response is not None and response.data_mode == "FIXTURE" for response in responses):
        st.warning(_FIXTURE)


def _cohorts_match(status: MarketStatus | None, response: Envelope) -> bool:
    return status is None or status.data_mode == response.data_mode


def _amount(raw: str, unit: Unit, asset: Asset, *, in_toman: bool) -> str:
    if len(raw) > 48 or unit is not canonical_unit(asset):
        raise ValueError("unexpected quote representation")
    try:
        value = positive_price(Decimal(raw))
    except InvalidOperation:
        raise ValueError("invalid Decimal price") from None
    if in_toman and unit in _TOMAN:
        value, unit = irr_to_toman(value), _TOMAN[unit]
    return f"{value:,f} {unit.value}"


def _render_quote(
    asset: Asset, quote: MissingQuote | FixtureQuote | None, market: LatestMarket, *, in_toman: bool
) -> None:
    with st.container(border=True):
        st.subheader(_ASSET[asset])
        if quote is None or isinstance(quote, MissingQuote):
            st.caption("قیمتی ثبت نشده است.")
            return
        if (
            market.data_mode != "FIXTURE"
            or quote.origin_kind != "FIXTURE"
            or not quote.event_at <= quote.available_at <= market.server_time
        ):
            st.caption("منشأ یا زمان قیمت تأیید نشد.")
            return
        try:
            formatted = _amount(quote.price, quote.unit, quote.asset_id, in_toman=in_toman)
        except ValueError:
            st.caption("قیمت یا واحد آن معتبر نیست.")
            return
        st.caption("قیمت نمونهٔ آزمایشی، نه قیمت بازار")
        st.code(formatted, language=None, wrap_lines=True)
        st.caption("شناسهٔ منبع")
        st.code(quote.source_id, language=None, wrap_lines=True)
        _time_field("زمان مشاهده به وقت تهران", quote.event_at)
        st.caption("عمر مشاهده نسبت به ساعت سرور")
        st.text(f"{quote.age_seconds:,} ثانیه")


def _market(status: MarketStatus | None, market: LatestMarket | None) -> None:
    st.header(_VIEW_MARKET)
    _fixture_banner(status, market)
    if status is None:
        st.warning("وضعیت فعلی سامانه و جلسهٔ بازار در دسترس نیست.")
    else:
        st.info("حالت جمع‌آوری داده؛ سیگنال قابل انتشار در دسترس نیست.")
        st.caption("وضعیت جلسهٔ بازار: نامشخص")
    if market is None:
        st.warning("اطلاعات بازار در دسترس نیست. قیمتی نمایش داده نمی‌شود.")
        return
    if not _cohorts_match(status, market) or (
        market.data_mode != "FIXTURE" and any(isinstance(i, FixtureQuote) for i in market.items)
    ):
        st.warning("منشأ دادهٔ بازار تأیید نشد؛ قیمت‌ها نمایش داده نمی‌شوند.")
        return
    by_asset = {item.asset_id: item for item in market.items}
    if len(by_asset) != len(market.items):
        st.warning("دادهٔ بازار برای یک دارایی تکراری است؛ قیمت‌ها نمایش داده نمی‌شوند.")
        return
    _time_field("زمان پاسخ API به وقت تهران", market.server_time)
    if "market_display_unit" not in st.session_state:
        st.session_state["market_display_unit"] = (
            "تومان" if st.session_state.get("prefers_toman") is True else "ریال"
        )
    choice = st.radio(
        "واحد قیمت‌های ریالی",
        ("ریال", "تومان"),
        horizontal=True,
        key="market_display_unit",
        help="قیمت جهانی اونس همیشه به دلار آمریکا بر اونس تروا نمایش داده می‌شود.",
    )
    in_toman = choice == "تومان"
    st.session_state["prefers_toman"] = in_toman
    for asset in Asset:
        _render_quote(asset, by_asset.get(asset), market, in_toman=in_toman)


def _valid_source_scope(source: SourceItem, *, fixture: bool) -> bool:
    return (
        (source.admission == "FIXTURE_ONLY") == fixture
        and source.source_id.startswith("fixture:") == fixture
        and (source.rights == "FIXTURE") == fixture
    )


def _source_health(source: SourceItem, now: datetime) -> str:
    times = (source.checked_at, source.last_success_at, source.observed_at)
    if (
        source.admission != "ADMITTED"
        or source.rights != "APPROVED_INTERNAL"
        or source.checked_at is None
        or any(when is not None and when > now for when in times)
        or "TELEMETRY_EXPIRED" in source.degradation
        or (
            source.health == "HEALTHY"
            and (
                any(when is None for when in times)
                or source.error_category is not None
                or source.quota_status == "EXHAUSTED"
            )
        )
        or (source.last_success_at is not None and source.last_success_at > source.checked_at)
        or (
            source.observed_at is not None
            and (source.last_success_at is None or source.observed_at > source.last_success_at)
        )
    ):
        return "UNKNOWN"
    return source.health


def _source_card(source: SourceItem, now: datetime) -> None:
    health = _source_health(source, now)

    def past(when: datetime | None) -> datetime | None:
        return when if when is not None and when <= now else None

    observed = past(source.observed_at)
    lag = source.lag_seconds if observed is not None else None
    quota = source.quota_status if health != "UNKNOWN" else None
    error = source.error_category if health != "UNKNOWN" else None
    with st.container(border=True):
        st.caption("شناسهٔ منبع")
        st.code(source.source_id, language=None, wrap_lines=True)
        st.text("وضعیت پایش: " + _HEALTH[health])
        st.text("پذیرش: " + _ADMISSION[source.admission])
        st.caption("دارایی‌ها: " + "، ".join(_ASSET[asset] for asset in source.assets))
        with st.expander(f"جزئیات {source.source_id}"):
            st.text("حقوق استفاده: " + _RIGHTS[source.rights])
            _time_field("زمان آخرین بررسی (تهران)", past(source.checked_at))
            _time_field("آخرین دریافت موفق (تهران)", past(source.last_success_at))
            _time_field("زمان آخرین مشاهده (تهران)", observed)
            st.caption("عمر آخرین مشاهده نسبت به ساعت سرور")
            st.text(_UNKNOWN if lag is None else f"{lag:,} ثانیه")
            st.text("سهمیه: " + (_QUOTA[quota] if quota else _UNKNOWN))
            st.text("نوع خطا: " + (_ERROR[error] if error else "ثبت نشده"))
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
    st.info(messages[sources.status])
    _time_field("زمان پاسخ API به وقت تهران", sources.server_time)
    if not sources.items:
        st.caption("رکوردی برای نمایش وجود ندارد.")
    for source in sources.items:
        _source_card(source, sources.server_time)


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
    view = st.radio(
        "بخش داشبورد", (_VIEW_MARKET, _VIEW_SOURCES, _VIEW_METHOD), key="dashboard_view"
    )
    if view == _VIEW_METHOD:
        _methodology()
        return
    st.button("به‌روزرسانی", help="داده‌ها را دوباره از API بخوان")
    try:
        with _private_client() as client:
            status = _read(client, "/v1/status", MarketStatus)
            if view == _VIEW_SOURCES:
                _sources(status, _read(client, "/v1/sources", Sources))
            else:
                _market(status, _read(client, "/v1/market/latest", LatestMarket))
    except (ValueError, httpx.InvalidURL):
        st.error("اتصال خصوصی API تنظیم نشده است.")


if __name__ == "__main__":
    render()
