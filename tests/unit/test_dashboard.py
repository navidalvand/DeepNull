"""Offline Streamlit AppTest coverage for actual widgets and private DTO rendering."""

import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest

from deepnull.api.evaluation_read import (
    CompletedReport,
    Counts,
    EvaluationFilters,
    EvaluationPage,
    Interval,
    MeasuredMetrics,
    ReliabilityBin,
)
from deepnull.api.forecast_history import (
    ArchivedOutcome,
    ArchiveEvidence,
    ArchiveForecast,
    ArchiveInvalidation,
    ForecastDetail,
    ForecastFilters,
    ForecastPage,
    ForecastProbabilities,
    ForecastSummary,
    ResolutionState,
)
from deepnull.api.models_read import ModelCard, ModelFilters, ModelPage
from deepnull.api.news_read import NewsCard, NewsFilters, NewsPage, NewsSemantics
from deepnull.api.schemas import (
    FixtureQuote,
    LatestMarket,
    MarketStatus,
    MissingQuote,
    ObservedQuote,
)
from deepnull.api.series import (
    Grid,
    NativeBar,
    ReportedGap,
    ReportedSession,
    SeriesPoint,
    SeriesProjection,
    SeriesQuery,
    market_series,
)
from deepnull.api.sources import SourceReadRecord, SourceTelemetry, source_response
from deepnull.clock import utc_iso
from deepnull.domain.assets import Asset, Unit
from deepnull.domain.forecast import Direction, ForecastStatus, Reason
from deepnull.domain.observations import QuoteKind
from deepnull.models.registry_policy import Track
from deepnull.news.normalize import Language
from deepnull.news.rules import EventType, Materiality, Relevance, ReportStatus

AppTest = pytest.importorskip("streamlit.testing.v1").AppTest
arrow_ipc = pytest.importorskip("pyarrow.ipc")
_TOKEN = "private-test-token-associated-with-dashboard-only"
_NOW = datetime(2026, 12, 8, 11, 0, 0, 12000, tzinfo=UTC)
_GOLD = Asset.GOLD_18K_IRR_PER_GRAM
_XAU = Asset.XAUUSD_USD_PER_TROY_OZ
_FILE = Path(__file__).resolve().parents[2] / "src/deepnull/dashboard/main.py"
_STATUS = "/v1/status"
_MARKET = "/v1/market/latest"
_SOURCES = "/v1/sources"


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch) -> Callable[[dict[str, Any]], list[str]]:
    real_client = httpx.Client
    monkeypatch.setenv("DEEPNULL_API_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("DEEPNULL_READ_TOKEN", _TOKEN)

    def serve(fixtures: dict[str, Any]) -> list[str]:
        calls: list[str] = []

        def dispatch(request: httpx.Request) -> httpx.Response:
            assert request.url.host == "127.0.0.1"
            assert request.headers.get("Authorization") == f"Bearer {_TOKEN}"
            assert request.headers.get("Accept-Encoding") == "identity"
            assert request.method == "GET"
            path = request.url.path
            if path == "/v1/forecasts":
                params = dict(request.url.params)
                assert params.pop("limit") == "20"
                assert params.pop("resolved_state", None) in (
                    None,
                    "PENDING",
                    "UNRESOLVED",
                    "RESOLVED",
                )
                assert params.pop("status", None) in (None, *tuple(ForecastStatus))
                if (bundle := params.pop("bundle", None)) is not None:
                    assert 1 <= len(bundle) <= 96
                if (cursor := params.pop("cursor", None)) is not None:
                    assert 1 <= len(cursor) <= 768 and set(params) == {"from", "to"}
                if params:
                    assert set(params) == {"from", "to"}
                    assert all(value.endswith("Z") for value in params.values())
            elif path == "/v1/evaluation":
                assert dict(request.url.params) in ({"limit": "10"}, _OLD_EVAL_QUERY)
            elif path == "/v1/news":
                assert dict(request.url.params) in ({"limit": "20"}, _OLD_NEWS_QUERY)
            elif path == "/v1/models":
                assert dict(request.url.params) == {"limit": "10"}
            elif path == "/v1/market/series":
                assert set(request.url.params) == {"asset", "from", "to", "grid", "limit"}
                assert request.url.params["limit"] == "240"
                assert request.url.params["from"].endswith("Z") and request.url.params[
                    "to"
                ].endswith("Z")
            else:
                assert not request.url.query
            calls.append(path)
            choice = fixtures[path]
            if isinstance(choice, list):
                choice = choice.pop(0)
            if callable(choice):
                choice = choice(request)
            if isinstance(choice, httpx.Response):
                return choice
            if isinstance(choice, BaseException):
                raise choice
            if isinstance(choice, int):
                return httpx.Response(choice, text=f"private detail: {_TOKEN}")
            if isinstance(choice, bytes):
                return httpx.Response(200, content=choice)
            return httpx.Response(200, json=choice)

        def fake_client(*args: object, **kwargs: Any) -> httpx.Client:
            assert kwargs["trust_env"] is False
            assert kwargs["follow_redirects"] is False
            # Every tested request is intercepted. Never open a socket.
            return real_client(*args, transport=httpx.MockTransport(dispatch), **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(httpx, "Client", fake_client)
        return calls

    return serve


def _status(*, fixture: bool = False) -> dict[str, Any]:
    return MarketStatus(
        data_mode="FIXTURE" if fixture else "AUTHENTIC",
        server_time=_NOW,
        source_degradation=["FIXTURE_ONLY" if fixture else "NO_ADMITTED_SOURCE"],
    ).model_dump(mode="json")


def _market(*, fixture: bool = False, price: str = "101.0100000001") -> dict[str, Any]:
    samples: list[MissingQuote | FixtureQuote] = [
        MissingQuote(asset_id=_GOLD, unit=Unit.IRR_PER_GRAM)
    ]
    if fixture:
        samples = [
            FixtureQuote(
                asset_id=_GOLD,
                unit=Unit.IRR_PER_GRAM,
                price=price,
                source_id="fixture:p01",
                event_at=_NOW,
                available_at=_NOW,
                age_seconds=0,
                origin_kind="FIXTURE",
            ),
            FixtureQuote(
                asset_id=_XAU,
                unit=Unit.USD_PER_TROY_OZ,
                price="23.4567890000",
                source_id="fixture:p01",
                event_at=_NOW,
                available_at=_NOW,
                age_seconds=0,
                origin_kind="FIXTURE",
            ),
        ]
    return LatestMarket(
        server_time=_NOW,
        data_mode="FIXTURE" if fixture else "AUTHENTIC",
        items=samples,
    ).model_dump(mode="json")


def _select(app: Any, label: str) -> Any:
    return app.selectbox(key="dashboard_view").set_value(label).run()


def _start() -> Any:
    return AppTest.from_file(str(_FILE), default_timeout=10).run()


def _values(app: Any, element: str) -> list[str]:
    return [x.value for x in getattr(app, element)]


def test_overview_never_infers_open_market_or_fills_missing_observations(
    offline: Callable[..., Any],
) -> None:
    calls = offline({_STATUS: _status(), _MARKET: _market()})
    app = _start()
    assert not app.exception
    assert calls == [_STATUS, _MARKET]
    assert _values(app, "header") == ["نمای بازار"]
    style = app.get("html")[0].proto.body
    assert "main h1, main h2, main h3 { direction: rtl; text-align: right !important; }" in style
    assert "pre, code { direction: ltr;" in style
    assert "وضعیت جلسهٔ بازار: نامشخص" in _values(app, "caption")
    assert _values(app, "markdown").count("قیمتی ثبت نشده است.") == 1
    assert _values(app, "caption").count("قیمتی ثبت نشده است.") == 3
    elements = list(app)
    assert elements.index(app.selectbox(key="dashboard_view")) > next(
        i
        for i, element in enumerate(elements)
        if element.type == "markdown" and element.value == "قیمتی ثبت نشده است."
    )
    assert _values(app, "subheader").count("طلای ۱۸ عیار / گرم") == 1
    assert not any("IRR_" in entry or "USD_PER_TROY_OZ" in entry for entry in _values(app, "code"))
    assert any("سیگنال قابل انتشار در دسترس نیست" in msg for msg in _values(app, "info"))
    assert not app.warning


def test_primary_focus_style_targets_only_the_two_keyed_native_controls(
    offline: Callable[..., Any],
) -> None:
    calls = offline({_STATUS: _status(), _MARKET: _market()})
    app = _start()
    assert not app.exception and calls == [_STATUS, _MARKET]
    assert app.selectbox(key="dashboard_view").label == "بخش داشبورد"
    assert app.button(key="dashboard_refresh").label == "به‌روزرسانی"
    static_style = app.get("html")[0].proto.body
    assert (
        '.st-key-dashboard_view [role="group"]:has(input[role="combobox"]:focus-visible)'
        in static_style
    )
    assert ".st-key-dashboard_refresh button:focus-visible" in static_style
    assert "outline-offset: 2px;" in static_style
    assert (
        "@media (forced-colors: active)" in static_style
        and "outline-color: Highlight;" in static_style
    )
    assert "<script" not in static_style
    app.button(key="dashboard_refresh").click().run()
    assert not app.exception and calls == [_STATUS, _MARKET, _STATUS, _MARKET]


def test_exact_fixture_presentation_switches_only_irr_and_keeps_real_zero_age(
    offline: Callable[..., Any],
) -> None:
    calls = offline({_STATUS: _status(fixture=True), _MARKET: _market(fixture=True)})
    app = _start()
    assert not app.exception
    assert any("بازار واقعی مربوط نیست" in msg for msg in _values(app, "warning"))
    elements = list(app)
    gold = next(
        i
        for i, element in enumerate(elements)
        if element.type == "code" and element.value == "101.0100000001 IRR_PER_GRAM"
    )
    assert elements.index(app.warning[0]) < elements.index(app.info[0]) < gold
    assert gold < elements.index(app.selectbox(key="dashboard_view"))
    assert gold < elements.index(app.radio(key="market_display_unit"))
    assert _values(app, "subheader").count("طلای ۱۸ عیار / گرم") == 1
    assert _values(app, "code").count("101.0100000001 IRR_PER_GRAM") == 1
    provenance = next(
        i
        for i, element in enumerate(elements)
        if element.type == "code"
        and element.value == "fixture:p01\n2026-12-08 14:30:00.012000+03:30"
    )
    assert gold < provenance < elements.index(app.selectbox(key="dashboard_view"))
    qualifier = "قیمت نمونهٔ آزمایشی، نه قیمت بازار"
    label = "شناسهٔ منبع · زمان مشاهده به وقت تهران"
    age = "عمر مشاهده نسبت به ساعت سرور"
    qualifier_index, label_index, age_index = (
        next(
            i
            for i, element in enumerate(elements)
            if element.type == "markdown" and element.value == text
        )
        for text in (qualifier, label, age)
    )
    assert qualifier_index < gold < label_index < provenance < age_index
    assert all(not elements[i].proto.allow_html for i in (qualifier_index, label_index, age_index))
    assert label not in _values(app, "caption")
    assert _values(app, "caption").count(qualifier) == 1  # Secondary XAU only.
    assert _values(app, "caption").count(age) == 1
    assert all("fixture:p01" not in text for text in _values(app, "markdown"))
    assert "23.4567890000 USD_PER_TROY_OZ" in _values(app, "code")
    assert "2026-12-08 14:30:00.012000+03:30" in _values(app, "code")
    assert _values(app, "text").count("0 ثانیه") == 2
    app.radio(key="market_display_unit").set_value("تومان").run()
    assert not app.exception
    assert calls == [_STATUS, _MARKET, _STATUS, _MARKET]
    assert "10.10100000001 TMN_PER_GRAM" in _values(app, "code")
    assert "101.0100000001 IRR_PER_GRAM" not in _values(app, "code")
    assert "23.4567890000 USD_PER_TROY_OZ" in _values(app, "code")


def test_fixture_banner_independent_of_status_outage_and_mismatch_hides_prices(
    offline: Callable[..., Any],
) -> None:
    fixture = _market(fixture=True)
    faults = {_STATUS: [503, 503, _status()], _MARKET: fixture}
    calls = offline(faults)
    app = _start()
    assert not app.exception
    assert calls == [_STATUS, _STATUS, _MARKET]
    assert len(app.warning) == 2
    assert "101.0100000001 IRR_PER_GRAM" in _values(app, "code")
    app.button[0].click().run()
    assert not app.exception
    assert any("قیمت‌ها نمایش داده نمی‌شوند" in msg for msg in _values(app, "warning"))
    assert any("بازار واقعی مربوط نیست" in msg for msg in _values(app, "warning"))
    assert not _values(app, "code")


@pytest.mark.parametrize(("price", "unit"), [("0", "IRR_PER_GRAM"), ("1", "IRR_PER_USD")])
def test_market_invalid_money_is_not_displayed_as_an_observation(
    offline: Callable[..., Any],
    price: str,
    unit: str,
) -> None:
    body = _market(fixture=True, price=price)
    body["items"][0]["unit"] = unit
    offline({_STATUS: _status(fixture=True), _MARKET: body})
    app = _start()
    assert not app.exception
    assert _values(app, "markdown").count("قیمت یا واحد آن معتبر نیست.") == 1
    assert "قیمت یا واحد آن معتبر نیست." not in _values(app, "caption")
    assert all(not value.endswith(unit) for value in _values(app, "code"))


def _sources(*rows: SourceReadRecord, fixture: bool = False) -> dict[str, Any]:
    return source_response(
        lambda: rows, data_mode="FIXTURE" if fixture else "AUTHENTIC", asset=None, cutoff=_NOW
    ).model_dump(mode="json")


def _zero_lag_source() -> SourceReadRecord:
    return SourceReadRecord(
        source_id="admitted-qa",
        assets=(_GOLD,),
        admission="ADMITTED",
        rights="APPROVED_INTERNAL",
        telemetry=SourceTelemetry(
            health="HEALTHY",
            checked_at=_NOW,
            valid_until=_NOW + timedelta(minutes=2),
            last_success_at=_NOW,
            observed_at=_NOW,
            quota_status="AVAILABLE",
        ),
    )


def test_source_panel_uses_telemetry_not_config_and_zero_is_distinct_from_unknown(
    offline: Callable[..., Any],
) -> None:
    configured = SourceReadRecord(
        source_id="configured-qa", assets=(_GOLD,), admission="CONFIGURED_ONLY", rights="UNKNOWN"
    )
    reported = _zero_lag_source()
    delayed = SourceReadRecord(
        source_id="degraded-qa",
        assets=(_XAU,),
        admission="ADMITTED",
        rights="APPROVED_INTERNAL",
        telemetry=SourceTelemetry(
            health="DEGRADED",
            checked_at=_NOW,
            valid_until=_NOW + timedelta(minutes=1),
            last_success_at=_NOW - timedelta(seconds=7),
            observed_at=_NOW - timedelta(seconds=10),
            quota_status="NEAR_LIMIT",
            error_category="TIMEOUT",
        ),
    )
    calls = offline(
        {_STATUS: _status(), _MARKET: _market(), _SOURCES: _sources(configured, reported, delayed)}
    )
    app = _select(_start(), "سلامت منابع")
    assert not app.exception
    assert calls == [_STATUS, _MARKET, _STATUS, _SOURCES]
    assert _values(app, "header") == ["سلامت منابع"]
    assert "پذیرش: فقط پیکربندی شده" in _values(app, "text")
    assert "وضعیت پایش: در انتظار شواهد معتبر" in _values(app, "text")
    assert "وضعیت پایش: سالم طبق آخرین بررسی ثبت‌شده" in _values(app, "text")
    assert "وضعیت پایش: اختلال طبق آخرین بررسی ثبت‌شده" in _values(app, "text")
    assert "0 ثانیه" in _values(app, "text") and "10 ثانیه" in _values(app, "text")
    assert "نامشخص" in _values(app, "text")
    assert "سهمیه: نزدیک سقف" in _values(app, "text")
    assert "نوع خطا: پایان مهلت پاسخ" in _values(app, "text")


def test_source_panel_partial_outage_or_oversize_response_is_pending_not_healthy(
    offline: Callable[..., Any],
) -> None:
    calls = offline({_STATUS: _status(), _MARKET: _market(), _SOURCES: [502, 503, b"z" * 140000]})
    app = _select(_start(), "سلامت منابع")
    assert not app.exception
    assert calls[-2:] == [_SOURCES, _SOURCES]
    assert any("در انتظار داده" in label for label in _values(app, "warning"))
    assert not _values(app, "text")
    assert all(_TOKEN not in value for value in _values(app, "warning"))
    app.button[0].click().run()
    assert not app.exception and calls[-2:] == [_STATUS, _SOURCES]
    assert any("در انتظار داده" in label for label in _values(app, "warning"))


def test_source_fixture_and_unknown_port_are_not_market_health(offline: Callable[..., Any]) -> None:
    fixture = SourceReadRecord(
        source_id="fixture:p01",
        assets=(_GOLD,),
        admission="FIXTURE_ONLY",
        rights="FIXTURE",
    )
    calls = offline(
        {
            _STATUS: [_status(fixture=True), _status(fixture=True), _status()],
            _MARKET: _market(fixture=True),
            _SOURCES: _sources(fixture, fixture=True),
        }
    )
    app = _select(_start(), "سلامت منابع")
    assert not app.exception
    assert calls[-1] == _SOURCES
    assert "fixture:p01" in _values(app, "code")
    assert len(app.warning) == 1 and "آزمایشی" in app.warning[0].value
    assert "وضعیت پایش: در انتظار شواهد معتبر" in _values(app, "text")
    app.button[0].click().run()
    assert not app.exception
    assert any("منشأ دادهٔ سلامت منابع تأیید نشد" in label for label in _values(app, "warning"))
    assert "fixture:p01" not in _values(app, "code")


def test_source_ui_does_not_render_untrusted_detail_or_future_health(
    offline: Callable[..., Any],
) -> None:
    future = _sources(_zero_lag_source())
    future["items"][0]["checked_at"] = "2099-12-08T11:00:00Z"
    untrusted = _sources(_zero_lag_source())
    untrusted["items"][0]["endpoint"] = "https://invalid.invalid/private-config"
    offline({_STATUS: _status(), _MARKET: _market(), _SOURCES: [future, untrusted]})
    app = _select(_start(), "سلامت منابع")
    assert not app.exception
    assert "وضعیت پایش: در انتظار شواهد معتبر" in _values(app, "text")
    assert all("2099" not in value for value in _values(app, "code"))
    app.button[0].click().run()
    assert not app.exception
    assert any("در انتظار داده" in label for label in _values(app, "warning"))
    assert not _values(app, "code")


@pytest.mark.parametrize(
    "patch",
    [
        {"checked_at": utc_iso(_NOW + timedelta(seconds=1))},
        {"checked_at": utc_iso(_NOW - timedelta(seconds=1))},
        {"last_success_at": utc_iso(_NOW - timedelta(seconds=1))},
        {"observed_at": None, "health": "DEGRADED", "degradation": ["SOURCE_DEGRADED"]},
        {"lag_seconds": 19},
        {"health": "UNKNOWN", "degradation": ["TELEMETRY_EXPIRED"]},
    ],
    ids=(
        "future-check",
        "last-after-check",
        "observed-after-last",
        "orphan-lag",
        "wrong-lag",
        "expired-quota",
    ),
)
def test_source_panel_refuses_inconsistent_telemetry_as_one_group(
    offline: Callable[..., Any], patch: dict[str, object]
) -> None:
    payload = _sources(_zero_lag_source())
    payload["items"][0].update(patch)
    calls = offline({_STATUS: _status(), _MARKET: _market(), _SOURCES: payload})
    app = _select(_start(), "سلامت منابع")
    assert not app.exception
    assert calls == [_STATUS, _MARKET, _STATUS, _SOURCES]
    assert "وضعیت پایش: در انتظار شواهد معتبر" in _values(app, "text")
    assert "پذیرش: پذیرفته شده" in _values(app, "text")
    assert len(_values(app, "code")) == 2  # Only response time and source identity.
    assert "admitted-qa" in _values(app, "code")
    assert not any(s.endswith("ثانیه") or s.startswith("سهمیه:") for s in _values(app, "text"))
    assert any("ناسازگار" in s for s in _values(app, "warning"))
    assert any("شواهد معتبر" in s for s in _values(app, "info"))


@pytest.mark.parametrize("fixture", [False, True], ids=("configured", "fixture"))
def test_source_panel_will_not_treat_nonadmitted_telemetry_as_historical(
    offline: Callable[..., Any], fixture: bool
) -> None:
    row = SourceReadRecord(
        source_id="fixture:p01" if fixture else "configured-qa",
        assets=(_GOLD,),
        admission="FIXTURE_ONLY" if fixture else "CONFIGURED_ONLY",
        rights="FIXTURE" if fixture else "UNKNOWN",
    )
    payload = _sources(row, fixture=fixture)
    payload["items"][0].update(
        checked_at=utc_iso(_NOW),
        last_success_at=utc_iso(_NOW),
        observed_at=utc_iso(_NOW),
        lag_seconds=0,
    )
    offline(
        {_STATUS: _status(fixture=fixture), _MARKET: _market(fixture=fixture), _SOURCES: payload}
    )
    app = _select(_start(), "سلامت منابع")
    assert not app.exception
    assert row.source_id in _values(app, "code")
    assert len(_values(app, "code")) == 2 and "0 ثانیه" not in _values(app, "text")
    assert any("ناسازگار" in s for s in _values(app, "warning"))


def test_source_panel_keeps_coherent_expired_history_without_claiming_current_health(
    offline: Callable[..., Any],
) -> None:
    expired = SourceReadRecord(
        source_id="expired-qa",
        assets=(_GOLD,),
        admission="ADMITTED",
        rights="APPROVED_INTERNAL",
        telemetry=SourceTelemetry(
            health="DEGRADED",
            checked_at=_NOW - timedelta(seconds=20),
            valid_until=_NOW - timedelta(seconds=1),
            last_success_at=_NOW - timedelta(seconds=22),
            observed_at=_NOW - timedelta(seconds=25),
            quota_status="NEAR_LIMIT",
            error_category="TIMEOUT",
        ),
    )
    offline({_STATUS: _status(), _MARKET: _market(), _SOURCES: _sources(expired)})
    app = _select(_start(), "سلامت منابع")
    assert not app.exception and not app.warning
    assert "وضعیت پایش: در انتظار شواهد معتبر" in _values(app, "text")
    assert "25 ثانیه" in _values(app, "text") and len(_values(app, "code")) == 5
    assert "سهمیه: نزدیک سقف" not in _values(app, "text")
    assert "نوع خطا: پایان مهلت پاسخ" not in _values(app, "text")
    assert "نوع خطا: نامشخص" in _values(app, "text")
    assert "نوع خطا: ثبت نشده" not in _values(app, "text")
    assert any("اعتبار بررسی قبلی منقضی شده" in s for s in _values(app, "caption"))


def test_source_panel_withholds_current_claim_when_envelope_says_unavailable(
    offline: Callable[..., Any],
) -> None:
    payload = _sources(_zero_lag_source())
    payload["status"] = "SOURCE_HEALTH_UNAVAILABLE"
    offline({_STATUS: _status(), _MARKET: _market(), _SOURCES: payload})
    app = _select(_start(), "سلامت منابع")
    assert not app.exception
    assert "وضعیت پایش: در انتظار شواهد معتبر" in _values(app, "text")
    assert len(_values(app, "code")) == 2 and "0 ثانیه" not in _values(app, "text")


def test_source_panel_preserves_a_valid_reported_outage_beside_invalid_telemetry(
    offline: Callable[..., Any],
) -> None:
    outage = SourceReadRecord(
        source_id="outage-qa",
        assets=(_GOLD,),
        admission="ADMITTED",
        rights="APPROVED_INTERNAL",
        telemetry=SourceTelemetry(
            health="UNAVAILABLE",
            checked_at=_NOW,
            valid_until=_NOW + timedelta(seconds=1),
            quota_status="EXHAUSTED",
            error_category="RATE_LIMITED",
        ),
    )
    payload = _sources(_zero_lag_source(), outage)
    payload["items"][0]["lag_seconds"] = 99
    offline({_STATUS: _status(), _MARKET: _market(), _SOURCES: payload})
    app = _select(_start(), "سلامت منابع")
    assert not app.exception
    text = _values(app, "text")
    assert "وضعیت پایش: در انتظار شواهد معتبر" in text
    assert "وضعیت پایش: خارج از دسترس طبق آخرین بررسی ثبت‌شده" in text
    assert "سهمیه: سقف مصرف شده" in text and "نوع خطا: محدودیت نرخ درخواست" in text
    assert len(_values(app, "code")) == 4 and "99 ثانیه" not in text
    assert sum("ناسازگار" in s for s in _values(app, "warning")) == 1


def test_source_panel_refuses_an_asset_filtered_envelope_on_the_unfiltered_view(
    offline: Callable[..., Any],
) -> None:
    filtered_empty = _sources()
    filtered_empty["asset"] = _GOLD.value
    calls = offline({_STATUS: _status(), _MARKET: _market(), _SOURCES: filtered_empty})
    app = _select(_start(), "سلامت منابع")
    assert not app.exception and calls[-1] == _SOURCES
    assert not _values(app, "info") and not _values(app, "code")
    assert any("منشأ دادهٔ سلامت منابع تأیید نشد" in s for s in _values(app, "warning"))


def test_source_panel_does_not_call_a_restricted_source_admitted(
    offline: Callable[..., Any],
) -> None:
    payload = _sources(_zero_lag_source())
    payload["items"][0]["rights"] = "RESTRICTED"
    offline({_STATUS: _status(), _MARKET: _market(), _SOURCES: payload})
    app = _select(_start(), "سلامت منابع")
    assert not app.exception and not _values(app, "code")
    assert not _values(app, "text")
    assert any("منشأ دادهٔ سلامت منابع تأیید نشد" in s for s in _values(app, "warning"))


def test_methodology_is_static_offline_and_unit_preference_survives_navigation(
    offline: Callable[..., Any],
) -> None:
    calls = offline({_STATUS: _status(fixture=True), _MARKET: _market(fixture=True)})
    app = _start()
    app.radio(key="market_display_unit").set_value("تومان").run()
    before = len(calls)
    app = _select(app, "روش‌شناسی")
    assert not app.exception
    assert _values(app, "header") == ["روش‌شناسی"] and len(calls) == before
    assert "GOLD_18K_IRR_PER_GRAM" in _values(app, "code")
    assert any("delta = 0.002" in value for value in _values(app, "code"))
    assert all("USD_PER_TROY_OZ" not in value for value in _values(app, "code"))
    app = _select(app, "نمای بازار")
    assert not app.exception
    assert app.radio(key="market_display_unit").value == "تومان"
    assert "10.10100000001 TMN_PER_GRAM" in _values(app, "code")


@pytest.mark.parametrize(
    "env_value",
    [
        "http://localhost:bad",
        "https://user:private@example.invalid",
        "https://example.invalid",
        "http://@localhost",
    ],
)
def test_invalid_environment_is_refused_without_leaking_details(
    offline: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    env_value: str,
) -> None:
    calls = offline({})
    monkeypatch.setenv("DEEPNULL_API_URL", env_value)
    app = _start()
    assert not app.exception and not calls
    assert _values(app, "error") == ["اتصال خصوصی API تنظیم نشده است."]
    assert env_value not in _values(app, "error")
    app = _select(app, "روش‌شناسی")
    assert not app.exception and not calls
    assert not app.error


def test_market_network_outage_is_bounded_and_displayed_as_absence(
    offline: Callable[..., Any],
) -> None:
    calls = offline(
        {
            _STATUS: _status(),
            _MARKET: [httpx.ReadError("hidden token"), httpx.ReadTimeout("hidden token")],
        }
    )
    app = _start()
    assert not app.exception and calls == [_STATUS, _MARKET, _MARKET]
    assert any("اطلاعات بازار در دسترس نیست" in msg for msg in _values(app, "warning"))
    assert not _values(app, "code")


def test_dashboard_refuses_encoded_inputs_and_duplicates_without_a_fake_price(
    offline: Callable[..., Any],
) -> None:
    duplicate = _market(fixture=True)
    duplicate["items"].append(duplicate["items"][0])
    encoded = httpx.Response(200, headers={"Content-Encoding": "unsupported"}, content=b"raw")
    calls = offline({_STATUS: _status(fixture=True), _MARKET: [duplicate, encoded]})
    app = _start()
    assert not app.exception and calls == [_STATUS, _MARKET]
    assert any("تکراری است" in msg for msg in _values(app, "warning"))
    assert not _values(app, "code")
    app.button[0].click().run()
    assert not app.exception and calls == [_STATUS, _MARKET, _STATUS, _MARKET]
    assert any("اطلاعات بازار در دسترس نیست" in msg for msg in _values(app, "warning"))
    assert not _values(app, "code")


_HISTORY = "/v1/forecasts"
_HIST_VIEW = "تاریخچهٔ پیش‌بینی"
_OUTCOME_FILTER = "history_outcome_filter"
_FORECAST_SELECTION = "history_forecast_selection"
_OLD_HISTORY_QUERY = {
    "limit": "20",
    "from": "2000-01-01T00:00:00Z",
    "to": "2000-01-01T06:00:00Z",
}
_SAMPLE_ID = UUID(int=211)
_SAMPLE_PATH = f"{_HISTORY}/{_SAMPLE_ID}"
_ORIGIN = _NOW - timedelta(days=1)
_TARGET = _ORIGIN + timedelta(minutes=60)


def _summary(
    *,
    state: ResolutionState = "PENDING",
    fixture: bool = True,
    status: ForecastStatus = ForecastStatus.NO_SIGNAL,
) -> ForecastSummary:
    p = ForecastProbabilities(up=0.2, flat=0.1, down=0.7)
    f = ArchiveForecast(
        forecast_id=_SAMPLE_ID,
        as_of=_ORIGIN,
        issued_at=_ORIGIN + timedelta(seconds=2),
        target_at=_TARGET,
        grid_minutes=30,
        reference_quote_at=_ORIGIN - timedelta(minutes=1),
        reference_price_irr="100000000.0000000001",
        status=status,
        probabilities=p if status is not ForecastStatus.NO_SIGNAL else None,
        direction=Direction.DOWN if status is ForecastStatus.SIGNAL else None,
        confidence=0.7 if status is not ForecastStatus.NO_SIGNAL else None,
        model_bundle="test-bundle",
        policy_version="test-policy",
        calibration_version="test-cal",
        reason_codes=(Reason.LOW_CONFIDENCE,) if status is ForecastStatus.NO_SIGNAL else (),
    )
    return ForecastSummary(
        **f.model_dump(),
        archive_cohort="FIXTURE" if fixture else "PUBLISHED",
        outcome_state=state,
    )


def _history(
    *rows: ForecastSummary,
    fixture: bool = True,
    cursor: str | None = None,
    resolved_state: ResolutionState | None = None,
) -> dict[str, Any]:
    filters = ForecastFilters.model_validate(
        {
            "from": _NOW - timedelta(days=30),
            "to": _NOW,
            "status": None,
            "bundle": None,
            "resolved_state": resolved_state,
            "limit": 20,
        }
    )
    return ForecastPage(
        generated_at=_NOW,
        data_mode="FIXTURE" if fixture else "AUTHENTIC",
        items=rows,
        next_cursor=cursor,
        filters=filters,
    ).model_dump(mode="json", by_alias=True)


def _scoped_history(
    request: httpx.Request,
    *rows: ForecastSummary,
    fixture: bool = True,
    cursor: str | None = None,
) -> dict[str, Any]:
    params = request.url.params
    page = _history(*rows, fixture=fixture, cursor=cursor)
    for key in ("from", "to", "status", "bundle", "resolved_state"):
        if key in params:
            page["filters"][key] = params[key]
    return page


def _apply_history_criteria(
    app: Any,
    *,
    start: date | None = None,
    end: date | None = None,
    forecast_status: ForecastStatus | str = "ALL",
    bundle: str = "",
) -> Any:
    app.date_input(key="history_date_start").set_value(start)
    app.date_input(key="history_date_end").set_value(end)
    app.selectbox(key="history_status_filter").set_value(forecast_status)
    app.text_input(key="history_bundle_filter").set_value(bundle)
    return app.button(key="history_apply_advanced").click().run()


_NEXT_PAGE = "next.fixture-signature"
_LAST_PAGE = "last.fixture-signature"
_REVERSE_QUERY = {"limit": "20", "from": utc_iso(_NOW - timedelta(days=30)), "to": utc_iso(_NOW)}


def _archive_batch(
    offset: int = 0, count: int = 20, *, fixture: bool = True, old: bool = False
) -> tuple[ForecastSummary, ...]:
    first = datetime(2000, 1, 1, 5, tzinfo=UTC) if old else _ORIGIN
    seed = _summary(fixture=fixture)
    return tuple(
        seed.model_copy(
            update={
                "forecast_id": UUID(int=_SAMPLE_ID.int + i),
                "as_of": instant,
                "issued_at": instant + timedelta(seconds=2),
                "target_at": instant + timedelta(hours=1),
                "reference_quote_at": instant - timedelta(minutes=1),
            }
        )
        for i in range(offset, offset + count)
        for instant in (first - timedelta(minutes=i),)
    )


def _detail(
    row: ForecastSummary,
    *,
    outcome: ArchivedOutcome | None = None,
    fixture: bool = True,
) -> dict[str, Any]:
    evidence = ArchiveEvidence(kind="OBSERVATION", evidence_id=UUID(int=933), available_at=_ORIGIN)
    invalidation = ArchiveInvalidation(
        invalidated_at=_ORIGIN + timedelta(minutes=5), reason="DATA_STALE"
    )
    return ForecastDetail(
        server_time=_NOW,
        data_mode="FIXTURE" if fixture else "AUTHENTIC",
        forecast=row,
        outcome=outcome,
        evidence=(evidence,),
        invalidations=(invalidation,),
    ).model_dump(mode="json")


def _pick_history(app: Any) -> Any:
    return app.selectbox(key="history_forecast_selection").set_value(str(_SAMPLE_ID)).run()


def test_history_empty_and_transport_unavailable_are_distinct(offline: Callable[..., Any]) -> None:
    calls = offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _HISTORY: [_history(), 503, 503],
        }
    )
    app = _select(_start(), _HIST_VIEW)
    assert not app.exception and not app.table
    assert calls[-2:] == [_STATUS, _HISTORY]
    assert not any(box.key == "history_forecast_selection" for box in app.selectbox)
    assert app.button(key="history_previous_page").disabled
    assert app.button(key="history_next_page").disabled
    assert any(
        "رکورد پیش‌بینی ثبت‌شده‌ای برای نمایش وجود ندارد" in msg for msg in _values(app, "info")
    )
    assert any("بازار واقعی مربوط نیست" in msg for msg in _values(app, "warning"))
    app.button[0].click().run()
    assert not app.exception and not app.table
    assert calls[-3:] == [_STATUS, _HISTORY, _HISTORY]
    assert any("تاریخچه در دسترس نیست" in msg for msg in _values(app, "warning"))
    assert (
        not any(box.key == "history_forecast_selection" for box in app.selectbox) and not app.info
    )


@pytest.mark.parametrize(
    ("state", "label"),
    [
        ("PENDING", "در انتظار نتیجهٔ ثبت‌شده"),
        ("UNRESOLVED", "نتیجه قابل تعیین نبود"),
        ("RESOLVED", "نتیجه ثبت شده است"),
    ],
)
def test_outcome_filter_uses_exact_server_query_without_selecting_detail(
    offline: Callable[..., Any], state: ResolutionState, label: str
) -> None:
    queries: list[dict[str, str]] = []

    def history(request: httpx.Request) -> dict[str, Any]:
        query = dict(request.url.params)
        queries.append(query)
        if query == {"limit": "20", "resolved_state": state}:
            return _history(_summary(state=state), resolved_state=state)
        return _history()

    calls = offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _HISTORY: history,
        }
    )
    app = _select(_start(), _HIST_VIEW)
    assert not app.exception and calls == [_STATUS, _MARKET, _STATUS, _HISTORY]
    selector = app.selectbox(key=_OUTCOME_FILTER)
    assert selector.label == "وضعیت نتیجه" and selector.value == "ALL"
    assert selector.options == ["همه", "در انتظار", "بدون نتیجه", "نتیجه‌دار"]
    selector.set_value(state).run()
    assert not app.exception
    assert queries == [{"limit": "20"}, {"limit": "20", "resolved_state": state}]
    assert calls[-2:] == [_STATUS, _HISTORY]
    forecast = app.selectbox(key=_FORECAST_SELECTION)
    assert forecast.value is None and any(label in option for option in forecast.options)
    assert any("بازار واقعی مربوط نیست" in msg for msg in _values(app, "warning"))
    app.selectbox(key=_OUTCOME_FILTER).set_value("ALL").run()
    assert not app.exception and queries[-1] == {"limit": "20"}
    assert calls[-2:] == [_STATUS, _HISTORY]


@pytest.mark.parametrize(
    "fault",
    [
        "wrong_echo",
        "wrong_row",
        "unexpected_status",
        "unexpected_bundle",
        "wrong_window",
        "foreign_row",
        "foreign_envelope",
    ],
)
def test_filtered_history_rejects_entire_inconsistent_page(
    offline: Callable[..., Any], fault: str
) -> None:
    bad = _history(_summary(state="PENDING"), resolved_state="PENDING")
    if fault == "wrong_echo":
        bad["filters"]["resolved_state"] = None
    elif fault == "wrong_row":
        bad["items"][0]["outcome_state"] = "RESOLVED"
    elif fault == "unexpected_status":
        bad["filters"]["status"] = "NO_SIGNAL"
    elif fault == "unexpected_bundle":
        bad["filters"]["bundle"] = "test-bundle"
    elif fault == "wrong_window":
        bad["filters"]["from"] = utc_iso(_NOW - timedelta(days=15))
    elif fault == "foreign_row":
        bad["items"][0]["archive_cohort"] = "PUBLISHED"
    else:
        bad = _history(_summary(fixture=False), fixture=False, resolved_state="PENDING")
    calls = offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _HISTORY: [_history(), bad],
        }
    )
    app = _select(_start(), _HIST_VIEW)
    app.selectbox(key=_OUTCOME_FILTER).set_value("PENDING").run()
    assert not app.exception and calls[-2:] == [_STATUS, _HISTORY]
    assert any("رکوردها نمایش داده نمی‌شوند" in msg for msg in _values(app, "warning"))
    assert not any(box.key == _FORECAST_SELECTION for box in app.selectbox)
    assert not app.info and not app.table


def test_filtered_history_empty_is_not_an_api_failure(offline: Callable[..., Any]) -> None:
    calls = offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _HISTORY: [_history(), _history(resolved_state="RESOLVED"), 503, 503],
        }
    )
    app = _select(_start(), _HIST_VIEW)
    app.selectbox(key=_OUTCOME_FILTER).set_value("RESOLVED").run()
    assert not app.exception and calls[-2:] == [_STATUS, _HISTORY]
    assert any("برای وضعیت نتیجهٔ انتخاب‌شده" in msg for msg in _values(app, "info"))
    assert not any(box.key == _FORECAST_SELECTION for box in app.selectbox)
    app.button[0].click().run()
    assert not app.exception and calls[-3:] == [_STATUS, _HISTORY, _HISTORY]
    assert any("تاریخچه در دسترس نیست" in msg for msg in _values(app, "warning"))
    assert not app.info


def test_history_new_filter_or_navigation_clears_even_same_id_and_keeps_filter(
    offline: Callable[..., Any],
) -> None:
    row = _summary()

    def history(request: httpx.Request) -> dict[str, Any]:
        current = request.url.params.get("resolved_state")
        assert current in (None, "PENDING")
        return _history(row, resolved_state=current)

    calls = offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _HISTORY: history,
            _SAMPLE_PATH: _detail(row),
        }
    )
    app = _pick_history(_select(_start(), _HIST_VIEW))
    assert not app.exception and calls.count(_SAMPLE_PATH) == 1
    app.selectbox(key=_OUTCOME_FILTER).set_value("PENDING").run()
    assert not app.exception and calls.count(_SAMPLE_PATH) == 1
    assert app.selectbox(key=_FORECAST_SELECTION).value is None
    app = _pick_history(app)
    assert not app.exception and calls.count(_SAMPLE_PATH) == 2
    assert "در انتظار نتیجهٔ ثبت‌شده" in _values(app, "text")
    app = _select(_select(app, "روش‌شناسی"), _HIST_VIEW)
    assert not app.exception and calls.count(_SAMPLE_PATH) == 2
    assert app.selectbox(key=_OUTCOME_FILTER).value == "PENDING"
    assert app.selectbox(key=_FORECAST_SELECTION).value is None


def test_filtered_detail_cannot_display_an_outcome_outside_its_filter(
    offline: Callable[..., Any],
) -> None:
    pending = _summary()
    resolved_later = _detail(
        _summary(state="UNRESOLVED"),
        outcome=ArchivedOutcome(
            state="UNRESOLVED",
            revision=1,
            resolved_at=_TARGET + timedelta(minutes=7),
            reason_codes=("BASE_UNAVAILABLE",),
        ),
    )
    calls = offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _HISTORY: [
                _history(),
                _history(pending, resolved_state="PENDING"),
                _history(pending, resolved_state="PENDING"),
            ],
            _SAMPLE_PATH: resolved_later,
        }
    )
    app = _select(_start(), _HIST_VIEW)
    app.selectbox(key=_OUTCOME_FILTER).set_value("PENDING").run()
    app = _pick_history(app)
    assert not app.exception and calls[-1] == _SAMPLE_PATH
    assert any("جزئیات با رکورد انتخاب‌شده سازگار نیست" in msg for msg in _values(app, "warning"))
    assert "نتیجهٔ ثبت‌شده" not in _values(app, "subheader")


@pytest.mark.parametrize(
    ("first", "last", "utc_first", "utc_end"),
    [
        (date(2026, 12, 7), date(2026, 12, 7), "2026-12-06T20:30:00Z", "2026-12-07T20:30:00Z"),
        (date(2022, 3, 22), date(2022, 3, 22), "2022-03-21T20:30:00Z", "2022-03-22T19:30:00Z"),
        (date(2022, 9, 21), date(2022, 9, 21), "2022-09-20T19:30:00Z", "2022-09-21T20:30:00Z"),
        (date(2021, 12, 23), date(2022, 3, 22), "2021-12-22T20:30:00Z", "2022-03-22T19:30:00Z"),
        (date(2026, 9, 8), date(2026, 12, 6), "2026-09-07T20:30:00Z", "2026-12-06T20:30:00Z"),
    ],
)
def test_history_civil_dates_are_gregorian_tehran_and_half_open_in_utc(
    offline: Callable[..., Any], first: date, last: date, utc_first: str, utc_end: str
) -> None:
    queries: list[dict[str, str]] = []

    def history(request: httpx.Request) -> dict[str, Any]:
        queries.append(dict(request.url.params))
        return _scoped_history(request)

    calls = offline(
        {_STATUS: _status(fixture=True), _MARKET: _market(fixture=True), _HISTORY: history}
    )
    app = _select(_start(), _HIST_VIEW)
    assert not app.exception and calls == [_STATUS, _MARKET, _STATUS, _HISTORY]
    assert app.date_input(key="history_date_start").value is None
    assert app.date_input(key="history_date_end").value is None
    assert any("میلادی و به وقت تهران" in msg for msg in _values(app, "caption"))
    app = _apply_history_criteria(app, start=first, end=last)
    assert not app.exception
    assert queries == [{"limit": "20"}, {"limit": "20", "from": utc_first, "to": utc_end}]
    assert not app.toggle and calls[-2:] == [_STATUS, _HISTORY]
    assert any("مرز پایان (غیرشامل)" in msg for msg in _values(app, "caption"))
    assert any("فیلترهای اعمال‌شده" in msg for msg in _values(app, "info"))


@pytest.mark.parametrize(
    ("first", "last", "bundle", "warning"),
    [
        (date(2026, 12, 7), None, "", "هر دو تاریخ"),
        (date(2026, 12, 8), date(2026, 12, 7), "", "نباید پس از"),
        (date(2026, 12, 9), date(2026, 12, 10), "", "هنوز آغاز نشده"),
        (date(2022, 6, 24), date(2022, 9, 21), "", "۹۰ روزِ سپری‌شده"),
        (None, None, "not/a-bundle", "شناسهٔ مدل باید دقیق"),
        (None, None, "X ", "شناسهٔ مدل باید دقیق"),
    ],
)
def test_history_refuses_invalid_advanced_input_before_archive_request(
    offline: Callable[..., Any], first: date | None, last: date | None, bundle: str, warning: str
) -> None:
    calls = offline(
        {_STATUS: _status(fixture=True), _MARKET: _market(fixture=True), _HISTORY: _history()}
    )
    app = _apply_history_criteria(
        _select(_start(), _HIST_VIEW), start=first, end=last, bundle=bundle
    )
    assert not app.exception and calls == [_STATUS, _MARKET, _STATUS, _HISTORY, _STATUS]
    assert any(warning in msg for msg in _values(app, "warning"))
    assert not app.info and not any(item.key == _FORECAST_SELECTION for item in app.selectbox)


def test_history_requires_observed_api_time_to_apply_explicit_dates(
    offline: Callable[..., Any],
) -> None:
    calls = offline(
        {
            _STATUS: [_status(fixture=True), _status(fixture=True), 403],
            _MARKET: _market(fixture=True),
            _HISTORY: _history(),
        }
    )
    app = _apply_history_criteria(
        _select(_start(), _HIST_VIEW), start=date(2026, 12, 7), end=date(2026, 12, 7)
    )
    assert not app.exception
    assert calls.count(_HISTORY) == 1 and calls[-1] == _STATUS
    assert any("زمان معتبر API لازم است" in msg for msg in _values(app, "warning"))


def test_history_refuses_pinned_end_when_api_clock_moves_behind_it(
    offline: Callable[..., Any],
) -> None:
    earlier = {**_status(fixture=True), "server_time": utc_iso(_NOW - timedelta(hours=1))}
    calls = offline(
        {
            _STATUS: [_status(fixture=True)] * 3 + [earlier],
            _MARKET: _market(fixture=True),
            _HISTORY: _scoped_history,
        }
    )
    app = _apply_history_criteria(
        _select(_start(), _HIST_VIEW), start=date(2026, 12, 8), end=date(2026, 12, 8)
    )
    assert not app.exception and calls[-1] == _HISTORY
    app.button[0].click().run()
    assert not app.exception and calls[-1] == _STATUS and calls.count(_HISTORY) == 2
    assert any("زمان معتبر API لازم است" in msg for msg in _values(app, "warning"))
    assert not app.info


@pytest.mark.parametrize(
    ("kind", "bundle", "extra"),
    [
        (ForecastStatus.NO_SIGNAL, "", {"status": "NO_SIGNAL"}),
        ("ALL", "test-bundle", {"bundle": "test-bundle"}),
    ],
)
def test_history_each_advanced_nondatetime_filter_is_forwarded_exactly(
    offline: Callable[..., Any], kind: ForecastStatus | str, bundle: str, extra: dict[str, str]
) -> None:
    queries: list[dict[str, str]] = []

    def history(request: httpx.Request) -> dict[str, Any]:
        queries.append(dict(request.url.params))
        return _scoped_history(request, _summary())

    calls = offline(
        {_STATUS: _status(fixture=True), _MARKET: _market(fixture=True), _HISTORY: history}
    )
    app = _apply_history_criteria(
        _select(_start(), _HIST_VIEW), forecast_status=kind, bundle=bundle
    )
    assert not app.exception and calls[-2:] == [_STATUS, _HISTORY]
    assert queries == [{"limit": "20"}, {"limit": "20", **extra}]
    assert app.selectbox(key=_FORECAST_SELECTION).value is None


def test_history_combines_all_criteria_pins_cutoff_and_clears_stale_detail(
    offline: Callable[..., Any],
) -> None:
    queries: list[dict[str, str]] = []
    row = _summary()

    def history(request: httpx.Request) -> dict[str, Any]:
        queries.append(dict(request.url.params))
        return _scoped_history(request, row)

    later = {**_status(fixture=True), "server_time": utc_iso(_NOW + timedelta(hours=1))}
    calls = offline(
        {
            _STATUS: [_status(fixture=True)] * 5 + [later, later],
            _MARKET: _market(fixture=True),
            _HISTORY: history,
            _SAMPLE_PATH: _detail(row),
        }
    )
    app = _select(_start(), _HIST_VIEW)
    app.selectbox(key=_OUTCOME_FILTER).set_value("PENDING").run()
    app = _pick_history(app)
    assert not app.exception and calls.count(_SAMPLE_PATH) == 1
    app = _apply_history_criteria(
        app,
        start=date(2026, 12, 7),
        end=date(2026, 12, 8),
        forecast_status=ForecastStatus.NO_SIGNAL,
        bundle="test-bundle",
    )
    expected = {
        "limit": "20",
        "resolved_state": "PENDING",
        "status": "NO_SIGNAL",
        "bundle": "test-bundle",
        "from": "2026-12-06T20:30:00Z",
        "to": utc_iso(_NOW),
    }
    assert not app.exception and queries[-1] == expected and calls.count(_SAMPLE_PATH) == 1
    assert app.selectbox(key=_FORECAST_SELECTION).value is None
    assert any("هنگام اعمال فیلتر محدود شده" in msg for msg in _values(app, "caption"))
    app = _pick_history(app)
    assert not app.exception and queries[-1] == expected and calls.count(_SAMPLE_PATH) == 2
    assert "در انتظار نتیجهٔ ثبت‌شده" in _values(app, "text")
    app.button(key="history_reset_advanced").click().run()
    assert not app.exception and queries[-1] == {"limit": "20", "resolved_state": "PENDING"}
    assert calls.count(_SAMPLE_PATH) == 2 and app.selectbox(key=_FORECAST_SELECTION).value is None
    assert app.date_input(key="history_date_start").value is None
    assert app.text_input(key="history_bundle_filter").value == ""


@pytest.mark.parametrize(
    "fault", ["date_echo", "status_echo", "bundle_echo", "row_status", "row_bundle", "foreign_row"]
)
def test_history_hides_records_outside_advanced_echo_and_scope(
    offline: Callable[..., Any], fault: str
) -> None:
    def history(request: httpx.Request) -> dict[str, Any]:
        if "status" not in request.url.params:
            return _history()
        page = _scoped_history(request, _summary())
        if fault == "date_echo":
            page["filters"]["to"] = utc_iso(_NOW)
        elif fault == "status_echo":
            page["filters"]["status"] = None
        elif fault == "bundle_echo":
            page["filters"]["bundle"] = "alternate-bundle"
        elif fault == "row_status":
            page["items"][0] = _summary(status=ForecastStatus.RESEARCH_ONLY).model_dump(mode="json")
        elif fault == "row_bundle":
            page["items"][0]["model_bundle"] = "alternate-bundle"
        else:
            page["items"][0]["archive_cohort"] = "PUBLISHED"
        return page

    calls = offline(
        {_STATUS: _status(fixture=True), _MARKET: _market(fixture=True), _HISTORY: history}
    )
    app = _apply_history_criteria(
        _select(_start(), _HIST_VIEW),
        start=date(2026, 12, 7),
        end=date(2026, 12, 7),
        forecast_status=ForecastStatus.NO_SIGNAL,
        bundle="test-bundle",
    )
    assert not app.exception and calls[-2:] == [_STATUS, _HISTORY]
    assert any("رکوردها نمایش داده نمی‌شوند" in msg for msg in _values(app, "warning"))
    assert not app.info and not any(item.key == _FORECAST_SELECTION for item in app.selectbox)


def test_history_next_previous_and_first_repeat_verified_rolling_window_without_prefetch(
    offline: Callable[..., Any],
) -> None:
    requests: list[dict[str, str]] = []

    def history(request: httpx.Request) -> dict[str, Any]:
        query = dict(request.url.params)
        requests.append(query)
        match query.get("cursor"):
            case None:
                page = _scoped_history(request, *_archive_batch(), cursor=_NEXT_PAGE)
            case token if token == _NEXT_PAGE:
                page = _scoped_history(request, *_archive_batch(20), cursor=_LAST_PAGE)
            case token if token == _LAST_PAGE:
                page = _scoped_history(request, *_archive_batch(40, 1))
            case _:
                pytest.fail("Unexpected cursor")
        if "from" in query:
            page["generated_at"] = utc_iso(_NOW + timedelta(seconds=len(requests)))
        return page

    calls = offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _HISTORY: history,
            _SAMPLE_PATH: _detail(_summary()),
        }
    )
    app = _select(_start(), _HIST_VIEW)
    assert not app.exception and requests == [{"limit": "20"}]
    assert app.button(key="history_previous_page").disabled
    first_table = app.table[0].value["زمان مبنا (تهران)"].tolist()
    assert len(first_table) == 20
    assert not app.button(key="history_next_page").disabled
    app = _pick_history(app)
    assert not app.exception and calls.count(_SAMPLE_PATH) == 1
    assert requests[-1] == {"limit": "20"}
    app.button(key="history_next_page").click().run()
    assert not app.exception and calls.count(_SAMPLE_PATH) == 1
    assert requests[-1] == {**_REVERSE_QUERY, "cursor": _NEXT_PAGE}
    assert app.selectbox(key=_FORECAST_SELECTION).value is None
    assert "صفحهٔ 2" in _values(app, "caption")
    second_table = app.table[0].value["زمان مبنا (تهران)"].tolist()
    assert len(second_table) == 20 and set(second_table).isdisjoint(first_table)
    app.button(key="history_next_page").click().run()
    assert not app.exception and calls.count(_SAMPLE_PATH) == 1
    assert requests[-1] == {**_REVERSE_QUERY, "cursor": _LAST_PAGE}
    assert app.button(key="history_next_page").disabled
    assert not app.button(key="history_previous_page").disabled
    assert "صفحهٔ 3" in _values(app, "caption") and not app.info
    assert "صفحهٔ دیگری در این بازه وجود ندارد." in _values(app, "caption")
    app.button(key="history_previous_page").click().run()
    app.button(key="history_previous_page").click().run()
    assert not app.exception and calls.count(_SAMPLE_PATH) == 1
    assert requests == [
        {"limit": "20"},
        {"limit": "20"},
        {**_REVERSE_QUERY, "cursor": _NEXT_PAGE},
        {**_REVERSE_QUERY, "cursor": _LAST_PAGE},
        {**_REVERSE_QUERY, "cursor": _NEXT_PAGE},
        _REVERSE_QUERY,
    ]
    assert app.button(key="history_previous_page").disabled
    assert app.selectbox(key=_FORECAST_SELECTION).value is None
    visible = _values(app, "caption") + _values(app, "code") + _values(app, "text")
    assert all(token not in value for token in (_NEXT_PAGE, _LAST_PAGE) for value in visible)


def test_history_continuation_pins_advanced_status_bundle_and_outcome(
    offline: Callable[..., Any],
) -> None:
    requests: list[dict[str, str]] = []

    def history(request: httpx.Request) -> dict[str, Any]:
        query = dict(request.url.params)
        requests.append(query)
        if "from" not in query:
            return _scoped_history(request)
        if "cursor" in query:
            return _scoped_history(request, *_archive_batch(20, 2))
        return _scoped_history(request, *_archive_batch(), cursor=_NEXT_PAGE)

    offline({_STATUS: _status(fixture=True), _MARKET: _market(fixture=True), _HISTORY: history})
    app = _select(_start(), _HIST_VIEW)
    app.selectbox(key=_OUTCOME_FILTER).set_value("PENDING").run()
    app = _apply_history_criteria(
        app,
        start=date(2026, 12, 7),
        end=date(2026, 12, 8),
        forecast_status=ForecastStatus.NO_SIGNAL,
        bundle="test-bundle",
    )
    exact = {
        "limit": "20",
        "from": "2026-12-06T20:30:00Z",
        "to": utc_iso(_NOW),
        "status": "NO_SIGNAL",
        "bundle": "test-bundle",
        "resolved_state": "PENDING",
    }
    assert not app.exception and requests[-1] == exact
    app.button(key="history_next_page").click().run()
    app.button(key="history_previous_page").click().run()
    assert not app.exception
    assert requests[-3:] == [exact, {**exact, "cursor": _NEXT_PAGE}, exact]


def test_old_fixture_history_paging_stays_opted_in_and_only_calls_exact_old_window(
    offline: Callable[..., Any],
) -> None:
    requests: list[dict[str, str]] = []

    def history(request: httpx.Request) -> dict[str, Any]:
        query = dict(request.url.params)
        requests.append(query)
        if "from" not in query:
            return _scoped_history(request)
        if "cursor" in query:
            return _scoped_history(request, *_archive_batch(20, 2, old=True))
        return _scoped_history(request, *_archive_batch(old=True), cursor=_NEXT_PAGE)

    offline({_STATUS: _status(fixture=True), _MARKET: _market(fixture=True), _HISTORY: history})
    app = _select(_start(), _HIST_VIEW)
    app.selectbox(key=_OUTCOME_FILTER).set_value("PENDING").run()
    app.toggle(key="history_old_fixture").set_value(True).run()
    expected = {**_OLD_HISTORY_QUERY, "resolved_state": "PENDING"}
    assert not app.exception and requests[-2:] == [
        {"limit": "20", "resolved_state": "PENDING"},
        expected,
    ]
    app.button(key="history_next_page").click().run()
    assert not app.exception and requests[-2:] == [expected, {**expected, "cursor": _NEXT_PAGE}]
    assert app.toggle(key="history_old_fixture").value is True
    assert any("نه تاریخچهٔ فعلی یا واقعی" in msg for msg in _values(app, "caption"))
    app.button(key="history_previous_page").click().run()
    assert not app.exception and requests[-2:] == [{**expected, "cursor": _NEXT_PAGE}, expected]
    app.toggle(key="history_old_fixture").set_value(False).run()
    assert not app.exception and requests[-1] == {"limit": "20", "resolved_state": "PENDING"}
    assert app.button(key="history_next_page").disabled
    assert app.button(key="history_previous_page").disabled


def test_history_empty_continuation_can_reverse_but_never_fetches_detail(
    offline: Callable[..., Any],
) -> None:
    def history(request: httpx.Request) -> dict[str, Any]:
        if "cursor" in request.url.params:
            return _scoped_history(request)
        return _scoped_history(request, *_archive_batch(), cursor=_NEXT_PAGE)

    calls = offline(
        {_STATUS: _status(fixture=True), _MARKET: _market(fixture=True), _HISTORY: history}
    )
    app = _select(_start(), _HIST_VIEW)
    app.button(key="history_next_page").click().run()
    assert not app.exception and calls[-2:] == [_STATUS, _HISTORY]
    assert any("رکوردی در این صفحه وجود ندارد" in msg for msg in _values(app, "info"))
    assert not app.table and not any(box.key == _FORECAST_SELECTION for box in app.selectbox)
    assert app.button(key="history_next_page").disabled
    assert not app.button(key="history_previous_page").disabled


def test_history_previous_refuses_a_changed_row_identity_in_the_pinned_window(
    offline: Callable[..., Any],
) -> None:
    requests: list[dict[str, str]] = []

    def history(request: httpx.Request) -> dict[str, Any]:
        query = dict(request.url.params)
        requests.append(query)
        if "cursor" in query:
            return _scoped_history(request, *_archive_batch(20, 1))
        if "from" in query:
            changed = _archive_batch(1, 20)
            return _scoped_history(request, *changed, cursor=_NEXT_PAGE)
        return _scoped_history(request, *_archive_batch(), cursor=_NEXT_PAGE)

    offline({_STATUS: _status(fixture=True), _MARKET: _market(fixture=True), _HISTORY: history})
    app = _select(_start(), _HIST_VIEW)
    app.button(key="history_next_page").click().run()
    app.button(key="history_previous_page").click().run()
    assert not app.exception and requests == [
        {"limit": "20"},
        {**_REVERSE_QUERY, "cursor": _NEXT_PAGE},
        _REVERSE_QUERY,
    ]
    assert any("اعتبار پیمایش" in msg for msg in _values(app, "warning"))
    assert not any(box.key == _FORECAST_SELECTION for box in app.selectbox)


@pytest.mark.parametrize(
    "fault",
    [
        "expired",
        "bad_echo",
        "cross_mode",
        "cross_order",
        "previous_uuid",
        "cyclic",
        "backward_time",
    ],
)
def test_history_rejects_entire_bad_continuation_and_requires_explicit_restart(
    offline: Callable[..., Any], fault: str
) -> None:
    requests: list[dict[str, str]] = []

    def history(request: httpx.Request) -> dict[str, Any] | int:
        query = dict(request.url.params)
        requests.append(query)
        if "cursor" not in query:
            return _scoped_history(request, *_archive_batch(), cursor=_NEXT_PAGE)
        if fault == "expired":
            return 400
        if fault == "cross_mode":
            return _scoped_history(request, *_archive_batch(20, fixture=False), fixture=False)
        page = _scoped_history(request, *_archive_batch(20))
        if fault == "bad_echo":
            page["filters"]["status"] = "NO_SIGNAL"
        elif fault == "cross_order":
            page["items"] = [_summary().model_dump(mode="json")]
        elif fault == "previous_uuid":
            page["items"][0]["forecast_id"] = str(_SAMPLE_ID)
        elif fault == "cyclic":
            page["next_cursor"] = _NEXT_PAGE
        elif fault == "backward_time":
            page["generated_at"] = utc_iso(_NOW - timedelta(seconds=1))
        return page

    calls = offline(
        {_STATUS: _status(fixture=True), _MARKET: _market(fixture=True), _HISTORY: history}
    )
    app = _select(_start(), _HIST_VIEW)
    app.button(key="history_next_page").click().run()
    assert not app.exception and requests == [
        {"limit": "20"},
        {**_REVERSE_QUERY, "cursor": _NEXT_PAGE},
    ]
    assert any("اعتبار پیمایش" in msg for msg in _values(app, "warning")) and not app.info
    assert not app.table and not any(box.key == _FORECAST_SELECTION for box in app.selectbox)
    app.button[0].click().run()
    assert not app.exception and calls[-1] == _STATUS and len(requests) == 2
    app.button(key="history_restart_paging").click().run()
    assert not app.exception and requests[-1] == {"limit": "20"}


@pytest.mark.parametrize("token", ["x" * 769, " ", "https://other.test/a", "a.b.c", "a"])
def test_history_bad_first_cursor_never_creates_a_request_or_renders_rows(
    offline: Callable[..., Any],
    token: str,
) -> None:
    calls = offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _HISTORY: _history(*_archive_batch(), cursor=token),
        }
    )
    app = _select(_start(), _HIST_VIEW)
    assert not app.exception and calls.count(_HISTORY) == 1
    assert any("صفحه‌بندی تاریخچه معتبر نیست" in msg for msg in _values(app, "warning"))
    assert not any(box.key == _FORECAST_SELECTION for box in app.selectbox)
    assert not any(button.key == "history_next_page" for button in app.button)


def test_history_paging_does_not_inherit_cursor_on_filter_or_view_change(
    offline: Callable[..., Any],
) -> None:
    requests: list[dict[str, str]] = []

    def history(request: httpx.Request) -> dict[str, Any]:
        query = dict(request.url.params)
        requests.append(query)
        if query.get("resolved_state") == "RESOLVED":
            return _scoped_history(request)
        if "cursor" in query:
            return _scoped_history(request, *_archive_batch(20, 1))
        return _scoped_history(request, *_archive_batch(), cursor=_NEXT_PAGE)

    offline({_STATUS: _status(fixture=True), _MARKET: _market(fixture=True), _HISTORY: history})
    app = _select(_start(), _HIST_VIEW)
    app.button(key="history_next_page").click().run()
    app.selectbox(key=_OUTCOME_FILTER).set_value("RESOLVED").run()
    assert not app.exception and requests[-1] == {"limit": "20", "resolved_state": "RESOLVED"}
    app.selectbox(key=_OUTCOME_FILTER).set_value("ALL").run()
    app.button(key="history_next_page").click().run()
    app = _select(_select(app, "روش‌شناسی"), _HIST_VIEW)
    assert not app.exception and requests[-1] == {"limit": "20"}
    assert app.selectbox(key=_FORECAST_SELECTION).value is None


def test_history_paging_caps_its_private_trail_at_ten_pages(
    offline: Callable[..., Any],
) -> None:
    page_requests = 0

    def history(request: httpx.Request) -> dict[str, Any]:
        nonlocal page_requests
        page_requests += 1
        return _scoped_history(
            request,
            *_archive_batch((page_requests - 1) * 20),
            cursor=f"page-{page_requests}.fixture-signature",
        )

    offline({_STATUS: _status(fixture=True), _MARKET: _market(fixture=True), _HISTORY: history})
    app = _select(_start(), _HIST_VIEW)
    for _ in range(9):
        assert not app.button(key="history_next_page").disabled
        app.button(key="history_next_page").click().run()
        assert not app.exception
    assert page_requests == 10 and app.button(key="history_next_page").disabled
    assert not app.button(key="history_previous_page").disabled
    assert any("سقف پیمایش" in msg for msg in _values(app, "caption"))


def test_history_explicit_abstention_and_pending_until_single_selected_uuid(
    offline: Callable[..., Any],
) -> None:
    row = _summary()
    calls = offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _HISTORY: _history(*_archive_batch(), cursor=_NEXT_PAGE),
            _SAMPLE_PATH: _detail(row),
        }
    )
    app = _select(_start(), _HIST_VIEW)
    assert not app.exception and calls == [_STATUS, _MARKET, _STATUS, _HISTORY]
    assert app.selectbox(key="history_forecast_selection").value is None
    assert all(
        str(_SAMPLE_ID) not in option and "گام " not in option
        for option in app.selectbox(key="history_forecast_selection").options
    )
    assert all(_NEXT_PAGE not in value for value in _values(app, "caption") + _values(app, "code"))
    assert any("رکوردهای قدیمی‌تری" in msg for msg in _values(app, "caption"))
    assert any(
        "در انتظار نتیجهٔ ثبت‌شده" in option
        for option in app.selectbox(key="history_forecast_selection").options
    )
    app = _pick_history(app)
    assert not app.exception and calls[-3:] == [_STATUS, _HISTORY, _SAMPLE_PATH]
    assert "خودداری از صدور سیگنال" in _values(app, "text")
    assert "نتیجهٔ ثبت‌شده" in _values(app, "subheader")
    assert "در انتظار نتیجهٔ ثبت‌شده" in _values(app, "text")
    assert "احتمال کالیبره‌شده به آستانه نرسید" in _values(app, "text")
    assert "2026-12-07 15:30:00.012000+03:30" in _values(app, "code")
    assert any("به معنی حرکت خنثی نیست" in m for m in _values(app, "caption"))
    assert not any(
        m.startswith(("حرکت مشاهده‌شده:", "حرکت در دادهٔ آزمایشی:")) for m in _values(app, "text")
    )


def test_history_native_summary_shows_only_exact_archive_facts_without_detail_read(
    offline: Callable[..., Any],
) -> None:
    instant = _ORIGIN - timedelta(minutes=30)
    recent = _summary(state="RESOLVED", status=ForecastStatus.RESEARCH_ONLY).model_copy(
        update={"issued_at": _ORIGIN + timedelta(microseconds=1)}
    )
    previous = _summary(state="UNRESOLVED").model_copy(
        update={
            "forecast_id": UUID(int=_SAMPLE_ID.int + 1),
            "as_of": instant,
            "issued_at": instant + timedelta(hours=1, microseconds=12_300),
            "target_at": instant + timedelta(hours=1),
            "reference_quote_at": instant - timedelta(minutes=1),
            "grid_minutes": 15,
        }
    )
    oldest_cutoff = instant - timedelta(minutes=30)
    oldest = _summary().model_copy(
        update={
            "forecast_id": UUID(int=_SAMPLE_ID.int + 2),
            "as_of": oldest_cutoff,
            "issued_at": oldest_cutoff,
            "target_at": oldest_cutoff + timedelta(hours=1),
            "reference_quote_at": oldest_cutoff - timedelta(minutes=1),
            "grid_minutes": 60,
        }
    )
    calls = offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _HISTORY: _history(recent, previous, oldest),
        }
    )
    app = _select(_start(), _HIST_VIEW)
    assert not app.exception and calls == [_STATUS, _MARKET, _STATUS, _HISTORY]
    assert app.selectbox(key=_FORECAST_SELECTION).value is None
    assert not app.dataframe and len(app.table) == 1 and not app.get("download_button")
    table = app.table[0]
    assert table.proto.hide_index and table.proto.alt == "خلاصهٔ رکوردهای آزمایشی این صفحه"
    assert list(table.value.columns) == [
        "زمان مبنا (تهران)",
        "وضعیت پیش‌بینی",
        "وضعیت نتیجه",
        "گام (دقیقه)",
        "تأخیر تاریخی ثبت (ثانیه)",
    ]
    assert table.value["زمان مبنا (تهران)"].tolist() == [
        "`2026-12-07 14:30:00.012000+03:30`",
        "`2026-12-07 14:00:00.012000+03:30`",
        "`2026-12-07 13:30:00.012000+03:30`",
    ]
    assert table.value["وضعیت پیش‌بینی"].tolist() == [
        "صرفاً پژوهشی",
        "خودداری از صدور سیگنال",
        "خودداری از صدور سیگنال",
    ]
    assert table.value["وضعیت نتیجه"].tolist() == [
        "نتیجه ثبت شده است",
        "نتیجه قابل تعیین نبود",
        "در انتظار نتیجهٔ ثبت‌شده",
    ]
    assert table.value["گام (دقیقه)"].tolist() == [30, 15, 60]
    assert table.value["تأخیر تاریخی ثبت (ثانیه)"].tolist() == ["0.000001", "3600.0123", "0"]
    assert any("نه اطمینان پیش‌بینی" in line for line in _values(app, "caption"))


def test_history_same_time_and_outcome_choices_request_the_exact_two_ids(
    offline: Callable[..., Any],
) -> None:
    first = _summary()
    second = first.model_copy(
        update={"forecast_id": UUID(int=_SAMPLE_ID.int + 1), "grid_minutes": 15}
    )
    second_path = f"{_HISTORY}/{second.forecast_id}"
    calls = offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _HISTORY: _history(second, first),
            _SAMPLE_PATH: _detail(first),
            second_path: _detail(second),
        }
    )
    app = _select(_start(), _HIST_VIEW)
    assert not app.exception and calls[-1] == _HISTORY
    picker = app.selectbox(key=_FORECAST_SELECTION)
    assert picker.value is None
    options = picker.options
    app = picker.set_value(str(second.forecast_id)).run()
    assert not app.exception and calls[-1] == second_path
    app.selectbox(key=_FORECAST_SELECTION).set_value(str(first.forecast_id)).run()
    assert not app.exception and calls[-1] == _SAMPLE_PATH
    assert [path for path in calls if path.startswith(_HISTORY + "/")] == [
        second_path,
        _SAMPLE_PATH,
    ]
    assert len(options) == len(set(options)) == 2
    assert "گام 15 دقیقه" in options[0] and str(second.forecast_id) in options[0]
    assert "گام 30 دقیقه" in options[1] and str(first.forecast_id) in options[1]


def test_resolved_result_is_actual_fixture_record_not_prior_probabilities(
    offline: Callable[..., Any],
) -> None:
    row = _summary(state="RESOLVED", status=ForecastStatus.RESEARCH_ONLY)
    outcome = ArchivedOutcome(
        state="RESOLVED",
        revision=2,
        resolved_at=_TARGET + timedelta(minutes=7),
        actual_direction=Direction.FLAT,
        actual_log_return=0.0,
        actual_base_quote_at=_ORIGIN - timedelta(minutes=1),
        actual_target_quote_at=_TARGET,
        actual_base_price_irr="100000000.0000000001",
        actual_target_price_irr="100000000.0000000001",
        horizon_error_seconds=0.0,
    )
    offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _HISTORY: _history(row),
            _SAMPLE_PATH: _detail(row, outcome=outcome),
        }
    )
    app = _pick_history(_select(_start(), _HIST_VIEW))
    assert not app.exception
    assert "صرفاً پژوهشی؛ بدون سیگنال قابل انتشار" in _values(app, "text")
    assert "نتیجه ثبت شده است" in _values(app, "text")
    assert "کاهش: 70.0%" in _values(app, "text")
    assert "حرکت در دادهٔ آزمایشی: در محدودهٔ خنثی" in _values(app, "text")
    assert _values(app, "code").count("100,000,000.0000000001 IRR_PER_GRAM") == 2
    assert "r = 0.0\nerror = 0.0 s" in _values(app, "code")
    assert any("فعال نیست" in msg for msg in _values(app, "warning"))


def test_unresolved_reason_is_not_neutral_and_detail_outage_does_not_infer_result(
    offline: Callable[..., Any],
) -> None:
    row = _summary(state="UNRESOLVED")
    outcome = ArchivedOutcome(
        state="UNRESOLVED",
        revision=1,
        resolved_at=_TARGET + timedelta(minutes=7),
        reason_codes=("TARGET_UNAVAILABLE",),
    )
    calls = offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _HISTORY: _history(row),
            _SAMPLE_PATH: [_detail(row, outcome=outcome), 404],
        }
    )
    app = _pick_history(_select(_start(), _HIST_VIEW))
    assert not app.exception
    assert "نتیجه قابل تعیین نبود" in _values(app, "text")
    assert "مشاهدهٔ هدف در دسترس نبود" in _values(app, "text")
    assert not any("حرکت در داده" in value for value in _values(app, "text"))
    assert not any("IRR_PER_GRAM" in value for value in _values(app, "code"))
    app.button[0].click().run()
    assert not app.exception and calls[-1] == _SAMPLE_PATH
    assert any("جزئیات رکورد در دسترس نیست" in msg for msg in _values(app, "warning"))
    assert "نتیجهٔ ثبت‌شده" not in _values(app, "subheader")


def test_history_hides_cohort_mismatch_wrong_detail_and_malformed_archive_row(
    offline: Callable[..., Any],
) -> None:
    record = _summary()
    authentic = _summary(fixture=False)
    wrong = _detail(record)
    wrong["forecast"]["forecast_id"] = str(UUID(int=999))
    calls = offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _HISTORY: [
                _history(record),
                _history(record),
                _history(authentic),
                _history(record, record),
            ],
            _SAMPLE_PATH: wrong,
        }
    )
    app = _select(_start(), _HIST_VIEW)
    app = _pick_history(app)
    assert not app.exception and calls[-1] == _SAMPLE_PATH
    assert any("جزئیات با رکورد انتخاب‌شده سازگار نیست" in msg for msg in _values(app, "warning"))
    assert "نتیجهٔ ثبت‌شده" not in _values(app, "subheader")
    for _ in range(2):
        app.button[0].click().run()
        assert not app.exception and calls[-1] == _HISTORY
        assert any("منشأ یا ترتیب تاریخچه تأیید نشد" in msg for msg in _values(app, "warning"))
        assert not any(box.key == "history_forecast_selection" for box in app.selectbox)


def test_published_archive_record_cannot_be_confused_with_a_current_signal(
    offline: Callable[..., Any],
) -> None:
    row = _summary(fixture=False, status=ForecastStatus.SIGNAL)
    offline(
        {
            _STATUS: _status(),
            _MARKET: _market(),
            _HISTORY: _history(row, fixture=False),
            _SAMPLE_PATH: _detail(row, fixture=False),
        }
    )
    app = _pick_history(_select(_start(), _HIST_VIEW))
    assert not app.exception
    assert "سیگنال ثبت‌شده در گذشته" in _values(app, "text")
    assert any("این رکورد سیگنال جاری نیست" in label for label in _values(app, "caption"))
    assert not any("بازار واقعی مربوط نیست" in label for label in _values(app, "warning"))
    assert "در انتظار نتیجهٔ ثبت‌شده" in _values(app, "text")
    assert not any(label.startswith("حرکت مشاهده‌شده") for label in _values(app, "text"))


def test_history_allows_newly_resolved_outcome_but_hides_inconsistent_evidence(
    offline: Callable[..., Any],
) -> None:
    pending = _summary()
    settled = _summary(state="UNRESOLVED")
    outcome = ArchivedOutcome(
        state="UNRESOLVED",
        revision=2,
        resolved_at=_TARGET + timedelta(minutes=7),
        reason_codes=("BASE_UNAVAILABLE",),
    )
    good = _detail(settled, outcome=outcome)
    impossible = _detail(settled, outcome=outcome)
    impossible["evidence"][0]["available_at"] = _NOW.isoformat()
    offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _HISTORY: _history(pending),
            _SAMPLE_PATH: [good, impossible],
        }
    )
    app = _pick_history(_select(_start(), _HIST_VIEW))
    assert not app.exception
    assert "نتیجه قابل تعیین نبود" in _values(app, "text")
    assert "مشاهدهٔ مبنا در دسترس نبود" in _values(app, "text")
    app.button[0].click().run()
    assert not app.exception
    assert any("جزئیات با رکورد انتخاب‌شده سازگار نیست" in msg for msg in _values(app, "warning"))
    assert "نتیجهٔ ثبت‌شده" not in _values(app, "subheader")


_SERIES = "/v1/market/series"
_SERIES_VIEW = "نمودار بازار"


def _series_response(
    request: httpx.Request,
    *,
    projection: SeriesProjection,
    fixture: bool = True,
    grid: Grid = "native",
    hours: int = 6,
) -> dict[str, Any]:
    params = dict(request.url.params)
    assert params == {
        "asset": _GOLD.value,
        "from": utc_iso(_NOW - timedelta(hours=hours)),
        "to": utc_iso(_NOW),
        "grid": grid,
        "limit": "240",
    }
    query = SeriesQuery.model_validate(params)
    return market_series(
        query,
        cutoff=_NOW + timedelta(seconds=1),
        data_mode="FIXTURE" if fixture else "AUTHENTIC",
        port=lambda _: projection,
    ).model_dump(mode="json", by_alias=True)


def _point(hours_before: int, price: str, *, trade: bool = False) -> SeriesPoint:
    stamp = _NOW - timedelta(hours=hours_before)
    return SeriesPoint(
        kind="TRADE" if trade else "QUOTE",
        event_at=stamp,
        available_at=stamp + timedelta(seconds=1),
        price=price,
    )


def _chart_elements(app: Any) -> Any:
    return app.get("vega_lite_chart")


def test_series_plots_only_returned_points_and_labels_closed_session_and_gap(
    offline: Callable[..., Any],
) -> None:
    start, end = _NOW - timedelta(hours=4), _NOW - timedelta(hours=3)
    projection = SeriesProjection(
        status="AVAILABLE",
        source_id="fixture:chart",
        items=(_point(5, "101.0100000001"), _point(1, "99.0000000001", trade=True)),
        sessions=(
            ReportedSession(
                starts_at=start,
                ends_at=end,
                known_at=_NOW,
                state="CLOSED",
                calendar_version="fixture-v1",
            ),
        ),
        gaps=(ReportedGap(starts_at=start, ends_at=end, reported_at=_NOW, reason="CLOSED"),),
    )
    calls = offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _SERIES: lambda r: _series_response(r, projection=projection),
        }
    )
    app = _select(_start(), _SERIES_VIEW)
    assert not app.exception
    assert calls == [_STATUS, _MARKET, _STATUS, _SERIES]
    assert _values(app, "header") == [_SERIES_VIEW]
    assert any("بازار واقعی مربوط نیست" in label for label in _values(app, "warning"))
    (chart,) = _chart_elements(app)
    spec = json.loads(chart.proto.spec)
    assert spec["mark"]["type"] == "circle"
    assert spec["encoding"]["x"]["scale"] == {"domain": [0.0, 360.0], "nice": False, "padding": 10}
    encoded = chart.proto.datasets[0].data.data if chart.proto.datasets else chart.proto.data.data
    with arrow_ipc.open_stream(encoded) as arrow:
        actual_points = arrow.read_all()
    assert actual_points.num_rows == 2
    assert actual_points["دقیقه از ابتدای بازه"].to_pylist() == [60.0, 300.0]
    assert actual_points["قیمت (IRR_PER_GRAM)"].to_pylist() == [101.0100000001, 99.0000000001]
    assert "هر نقطه یک مشاهدهٔ ثبت‌شده است. بین نقاط خط یا قیمت فرضی رسم نمی‌شود." in _values(
        app, "caption"
    )
    price_table, gaps, session = [item.value for item in app.table]
    assert price_table["قیمت"].tolist() == [
        "101.0100000001 IRR_PER_GRAM",
        "99.0000000001 IRR_PER_GRAM",
    ]
    assert price_table["نوع مشاهده"].tolist() == ["نرخ اعلامی", "معامله"]
    assert price_table["زمان مشاهده (تهران)"].tolist() == [
        "2026-12-08 09:30:00.012000+03:30",
        "2026-12-08 13:30:00.012000+03:30",
    ]
    assert gaps["علت"].tolist() == ["بازار بسته"]
    assert session["وضعیت جلسه"].tolist() == ["بسته"]
    app.radio(key="series_display_unit").set_value("تومان").run()
    assert not app.exception
    assert app.table[0].value["قیمت"].tolist() == [
        "10.10100000001 TMN_PER_GRAM",
        "9.90000000001 TMN_PER_GRAM",
    ]


def test_series_uses_actual_native_ohlc_and_respects_bounded_selected_range(
    offline: Callable[..., Any],
) -> None:
    quote = _point(5, "101", trade=False)
    open_from = _NOW - timedelta(minutes=45)
    close_at = open_from + timedelta(minutes=30)
    native = NativeBar(
        kind="NATIVE_BAR",
        grid_minutes=30,
        starts_at=open_from,
        ends_at=close_at,
        available_at=close_at,
        open="100.5",
        high="105.01",
        low="99.001",
        close="104.03",
    )
    calls = offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _SERIES: [
                lambda r: _series_response(
                    r,
                    projection=SeriesProjection(
                        status="AVAILABLE",
                        source_id="fixture:chart",
                        items=(quote,),
                    ),
                ),
                lambda r: _series_response(
                    r,
                    hours=1,
                    projection=SeriesProjection(
                        status="NO_OBSERVATIONS",
                        source_id="fixture:chart",
                    ),
                ),
                lambda r: _series_response(
                    r,
                    hours=1,
                    grid="30",
                    projection=SeriesProjection(
                        status="AVAILABLE",
                        source_id="fixture:chart",
                        items=(native,),
                    ),
                ),
            ],
        }
    )
    app = _select(_start(), _SERIES_VIEW)
    assert not app.exception
    app.selectbox(key="series_range").set_value(1).run()
    assert not app.exception and not _chart_elements(app)
    assert any("مشاهده‌ای برای نمایش ثبت نشده است" in msg for msg in _values(app, "info"))
    app.selectbox(key="series_grid").set_value("30").run()
    assert not app.exception and calls.count(_SERIES) == 3
    assert json.loads(_chart_elements(app)[0].proto.spec)["mark"]["type"] == "circle"
    row = app.table[0].value.iloc[0]
    assert row["باز"] == "100.5 IRR_PER_GRAM"
    assert row["بیشینه"] == "105.01 IRR_PER_GRAM"
    assert row["کمینه"] == "99.001 IRR_PER_GRAM"
    assert row["بسته"] == "104.03 IRR_PER_GRAM"
    assert any("قیمت پایانی یک کندل بومی" in label for label in _values(app, "caption"))


def test_series_sub_float_distinction_has_only_an_exact_table(
    offline: Callable[..., Any],
) -> None:
    projection = SeriesProjection(
        status="AVAILABLE",
        source_id="fixture:chart",
        items=(_point(5, "100000000.0000000001"), _point(1, "100000000.0000000002")),
    )
    offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _SERIES: lambda r: _series_response(r, projection=projection),
        }
    )
    app = _select(_start(), _SERIES_VIEW)
    assert not app.exception and not _chart_elements(app)
    assert any("اختلاف دقیق قیمت‌ها" in label for label in _values(app, "caption"))
    assert app.table[0].value["قیمت"].tolist() == [
        "100,000,000.0000000001 IRR_PER_GRAM",
        "100,000,000.0000000002 IRR_PER_GRAM",
    ]


def test_series_reports_no_admitted_source_and_never_uses_local_clock_when_offline(
    offline: Callable[..., Any],
) -> None:
    calls = offline(
        {
            _STATUS: [_status(), _status(), 503, 503],
            _MARKET: _market(),
            _SERIES: lambda r: _series_response(
                r,
                fixture=False,
                projection=SeriesProjection(
                    status="NO_ADMITTED_SOURCE",
                ),
            ),
        }
    )
    app = _select(_start(), _SERIES_VIEW)
    assert not app.exception and not _chart_elements(app) and not app.table
    assert any("منبع پذیرفته‌شده‌ای" in msg for msg in _values(app, "info"))
    app.button[0].click().run()
    assert not app.exception and calls.count(_SERIES) == 1
    assert any("ساعت سرور در دسترس نیست" in msg for msg in _values(app, "warning"))
    assert not _chart_elements(app)


def test_series_refuses_wrong_cohort_and_any_point_inside_a_declared_closure(
    offline: Callable[..., Any],
) -> None:
    point = _point(5, "104.03")
    projection = SeriesProjection(
        status="AVAILABLE",
        source_id="fixture:chart",
        items=(point,),
        sessions=(
            ReportedSession(
                starts_at=point.event_at,
                ends_at=point.event_at + timedelta(hours=1),
                known_at=_NOW,
                state="CLOSED",
                calendar_version="fixture-v1",
            ),
        ),
    )
    offline(
        {
            _STATUS: [_status(), _status(), _status(fixture=True)],
            _MARKET: _market(),
            _SERIES: lambda r: _series_response(r, projection=projection),
        }
    )
    app = _select(_start(), _SERIES_VIEW)
    for i in range(2):
        if i:
            app.button[0].click().run()
        assert not app.exception and not _chart_elements(app) and not app.table
        assert any("به بازار واقعی مربوط نیست" in label for label in _values(app, "warning"))
        assert any("دادهٔ نمودار تأیید نشد" in label for label in _values(app, "warning"))


def test_series_never_constructs_bars_when_native_grid_is_unavailable(
    offline: Callable[..., Any],
) -> None:
    available = SeriesProjection(
        status="AVAILABLE",
        source_id="fixture:chart",
        items=(_point(1, "101"),),
    )
    no_grid = SeriesProjection(status="GRID_UNAVAILABLE", source_id="fixture:chart")
    calls = offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _SERIES: [
                lambda r: _series_response(r, projection=available),
                lambda r: _series_response(r, projection=no_grid, grid="60"),
            ],
        }
    )
    app = _select(_start(), _SERIES_VIEW)
    assert not app.exception and _chart_elements(app)
    app.selectbox(key="series_grid").set_value("60").run()
    assert not app.exception and not _chart_elements(app) and not app.table
    assert any("کندل بومی با این فاصلهٔ زمانی در دسترس نیست" in msg for msg in _values(app, "info"))
    assert calls.count(_SERIES) == 2


_NEWS = "/v1/news"
_EVAL = "/v1/evaluation"
_MODELS = "/v1/models"
_ARTICLE_TIME = _NOW - timedelta(hours=4)
_URL = "https://wire.example.com/articles/curated-only"
_RAW_TITLE = "Source title [literal markup](https://evil.invalid/private)"
_OLD_NEWS_QUERY = {
    "limit": "20",
    "from": "2025-01-02T00:00:00Z",
    "to": "2025-01-04T00:00:00Z",
}
_DEMO_NEWS_TITLE = "[آزمایشی] تمرین دسته‌بندی خبر"


def _news_card(*, fixture: bool = False, annotated: bool = True, key: int = 312) -> NewsCard:
    return NewsCard(
        article_id=UUID(int=key),
        source_id="fixture:wire" if fixture else "wire",
        title=_RAW_TITLE,
        original_url=_URL,
        language=Language.FA,
        cluster_id=UUID(int=912),
        cluster_available_at=_ARTICLE_TIME,
        published_at=_ARTICLE_TIME - timedelta(minutes=5),
        first_seen_at=_ARTICLE_TIME,
        available_at=_ARTICLE_TIME,
        annotation_status="AVAILABLE" if annotated else "PENDING",
        annotation=NewsSemantics(
            available_at=_ARTICLE_TIME,
            encoder_version="rules-v1",
            category=EventType.SANCTIONS,
            relevance=Relevance.RELEVANT,
            materiality=Materiality.MEDIUM,
            report_status=ReportStatus.ALLEGATION,
        )
        if annotated
        else None,
    )


def _news_page(*items: NewsCard, fixture: bool = False) -> dict[str, Any]:
    filters = NewsFilters.model_validate(
        {
            "from": _NOW - timedelta(days=30),
            "to": _NOW,
            "limit": 20,
            "language": None,
            "category": None,
        }
    )
    return NewsPage(
        server_time=_NOW,
        generated_at=_NOW,
        data_mode="FIXTURE" if fixture else "AUTHENTIC",
        status="AVAILABLE" if items else "NO_PERMITTED_ARTICLES",
        filters=filters,
        items=items,
        next_cursor=None,
    ).model_dump(mode="json", by_alias=True)


def _old_news_card() -> NewsCard:
    at = datetime(2025, 1, 2, 9, tzinfo=UTC)
    return NewsCard(
        article_id=UUID(int=584),
        source_id="fixture:synthetic-news-fa",
        title=_DEMO_NEWS_TITLE,
        original_url=None,
        link_status="UNSUPPORTED_LINK_POLICY",
        language=Language.FA,
        published_at=at - timedelta(minutes=5),
        first_seen_at=at,
        available_at=at,
        annotation_status="PENDING",
    )


def _old_news_page(*items: NewsCard, fixture: bool = True) -> dict[str, Any]:
    page = _news_page(*items, fixture=fixture)
    page["filters"]["from"], page["filters"]["to"] = _OLD_NEWS_QUERY["from"], _OLD_NEWS_QUERY["to"]
    return page


def test_news_annotation_and_literal_title_use_only_curated_user_click_link(
    offline: Callable[..., Any],
) -> None:
    calls = offline(
        {
            _STATUS: _status(),
            _MARKET: _market(),
            _NEWS: _news_page(_news_card()),
        }
    )
    app = _select(_start(), "اخبار")
    assert not app.exception and calls == [_STATUS, _MARKET, _STATUS, _NEWS]
    assert _RAW_TITLE in _values(app, "text")
    assert not any(_RAW_TITLE in entry for entry in _values(app, "markdown"))
    assert "نوع گزارش: ادعا یا گزارش تأییدنشده" in _values(app, "text")
    assert "موضوع: تحریم" in _values(app, "text")
    assert "2026-12-08 10:25:00.012000+03:30" in _values(app, "code")
    assert "2026-12-08 10:30:00.012000+03:30" in _values(app, "code")
    (link,) = app.get("link_button")
    assert link.proto.url == _URL


@pytest.mark.parametrize(
    "unsafe",
    [
        "http://wire.example.com/story",
        "https://wire.example.com:8443/story",
        "https://user@wire.example.com/story",
        "https://127.0.0.1/story",
        "https://malicious.local/story",
        "https://wire.example.com/a%2F%2Fprivate",
        "https://wire.example.com/a?id=secret",
        "https://wire.example.com/%2E%2E/story",
        "https://wire.example.com/%00",
        "https://wire.example.com/%FF",
    ],
)
def test_original_link_requires_independent_safe_syntax(unsafe: str) -> None:
    # Import the optional dashboard module after the module-wide AppTest skip.
    from deepnull.dashboard.read_views import safe_original_url

    assert safe_original_url(unsafe) is None
    assert safe_original_url(_URL) == _URL


def test_authentic_news_empty_and_unavailable_remain_distinct(
    offline: Callable[..., Any],
) -> None:
    calls = offline(
        {
            _STATUS: _status(),
            _MARKET: _market(),
            _NEWS: [
                _news_page(),
                503,
                503,
            ],
        }
    )
    app = _select(_start(), "اخبار")
    assert not app.exception and not app.get("link_button") and not app.toggle
    assert any("خبر مجاز برای نمایش" in label for label in _values(app, "info"))
    assert not app.warning
    app.button[0].click().run()
    assert not app.exception and calls[-2:] == [_NEWS, _NEWS] and not app.toggle
    assert any("نمای اخبار در دسترس نیست" in label for label in _values(app, "warning"))
    assert not app.info


def test_old_fixture_news_is_explicit_linkless_dated_and_keeps_pending_distinct(
    offline: Callable[..., Any],
) -> None:
    lookups: list[dict[str, str]] = []

    def news(request: httpx.Request) -> dict[str, Any]:
        params = dict(request.url.params)
        lookups.append(params)
        return _old_news_page(_old_news_card()) if "from" in params else _news_page(fixture=True)

    offline({_STATUS: _status(fixture=True), _MARKET: _market(fixture=True), _NEWS: news})
    app = _select(_start(), "اخبار")
    assert not app.exception and lookups == [{"limit": "20"}]
    assert _DEMO_NEWS_TITLE not in _values(app, "text")
    assert "خبر مجاز برای نمایش در این بازه ثبت نشده است." in _values(app, "info")
    assert not app.toggle(key="news_old_fixture").value

    app.toggle(key="news_old_fixture").set_value(True).run()
    assert not app.exception and lookups == [{"limit": "20"}, {"limit": "20"}, _OLD_NEWS_QUERY]
    assert _DEMO_NEWS_TITLE in _values(app, "text") and not app.get("link_button")
    assert any("به معنی اثر خنثی نیست" in label for label in _values(app, "caption"))
    assert any("بازار واقعی مربوط نیست" in label for label in _values(app, "warning"))
    assert any("خبر زنده، خروجی مدل یا سیگنال نیستند" in label for label in _values(app, "warning"))
    assert "بازهٔ خبرهای آزمایشی به وقت تهران (پایان غیرشامل)" in _values(app, "markdown")
    assert "زمان انتشار نمونهٔ آزمایشی (تهران)" in _values(app, "caption")
    assert "زمان اولین مشاهدهٔ آزمایشی (تهران)" in _values(app, "caption")
    assert "این نمونه پیوند خارجی ندارد." in _values(app, "caption")
    assert "2025-01-02 03:30:00+03:30 → 2025-01-04 03:30:00+03:30" in _values(app, "code")
    assert "2025-01-02 12:25:00+03:30" in _values(app, "code")
    assert "2025-01-02 12:30:00+03:30" in _values(app, "code")

    app.toggle(key="news_old_fixture").set_value(False).run()
    assert lookups[-1] == {"limit": "20"} and lookups.count(_OLD_NEWS_QUERY) == 1
    assert _DEMO_NEWS_TITLE not in _values(app, "text")


def test_old_fixture_selection_never_carries_into_authentic_or_unattested_status(
    offline: Callable[..., Any],
) -> None:
    lookups: list[dict[str, str]] = []

    def news(request: httpx.Request) -> dict[str, Any]:
        params = dict(request.url.params)
        lookups.append(params)
        if "from" in params:
            return _old_news_page(_old_news_card())
        return _news_page(fixture=len(lookups) <= 3 or len(lookups) == 5)

    statuses = [_status(fixture=True)] * 3 + [_status(), 503, 503]
    offline({_STATUS: statuses, _MARKET: _market(fixture=True), _NEWS: news})
    app = _select(_start(), "اخبار")
    app.toggle(key="news_old_fixture").set_value(True).run()
    assert _DEMO_NEWS_TITLE in _values(app, "text")

    app.button[0].click().run()  # Authentic status with an authentic recent response.
    assert not app.exception and not app.toggle
    assert _DEMO_NEWS_TITLE not in _values(app, "text")
    assert not any("بازار واقعی مربوط نیست" in label for label in _values(app, "warning"))
    assert lookups[-1] == {"limit": "20"}

    app.button[0].click().run()  # No status while the recent news envelope claims FIXTURE.
    assert not app.exception and not app.toggle
    assert lookups.count(_OLD_NEWS_QUERY) == 1 and lookups[-1] == {"limit": "20"}
    assert _DEMO_NEWS_TITLE not in _values(app, "text")


@pytest.mark.parametrize(
    "problem", ["scope", "fixture-mode", "link", "title", "stale-response", "end"]
)
def test_old_fixture_news_rejects_mismatched_response_without_showing_content(
    offline: Callable[..., Any],
    problem: str,
) -> None:
    old = _old_news_page(_old_news_card())
    article = old["items"][0]
    if problem == "scope":
        old["filters"]["from"] = "2025-01-01T00:00:00Z"
    elif problem == "fixture-mode":
        old["data_mode"] = "AUTHENTIC"
        article["source_id"] = "wire"
    elif problem == "link":
        article["original_url"] = _URL
        article["link_status"] = "ORIGINAL"
    elif problem == "title":
        article["title"] = "unmarked content"
    elif problem == "stale-response":
        old["generated_at"] = old["server_time"] = utc_iso(_NOW - timedelta(seconds=1))
    else:
        article["available_at"] = _OLD_NEWS_QUERY["to"]

    def news(request: httpx.Request) -> dict[str, Any]:
        return old if "from" in request.url.params else _news_page(fixture=True)

    offline({_STATUS: _status(fixture=True), _MARKET: _market(fixture=True), _NEWS: news})
    app = _select(_start(), "اخبار")
    app.toggle(key="news_old_fixture").set_value(True).run()
    assert not app.exception and not app.get("link_button") and not app.info
    assert _DEMO_NEWS_TITLE not in _values(app, "text") and "unmarked content" not in _values(
        app, "text"
    )
    assert any("بازهٔ خبرهای قدیمی آزمایشی تأیید نشد" in label for label in _values(app, "warning"))


def test_fixture_news_current_call_cannot_display_archive_or_recent_sample(
    offline: Callable[..., Any],
) -> None:
    calls = offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _NEWS: [
                _old_news_page(_old_news_card()),
                _news_page(_news_card(fixture=True, annotated=False), fixture=True),
            ],
        }
    )
    app = _select(_start(), "اخبار")
    for reload in (False, True):
        if reload:
            app.button[0].click().run()
        assert not app.exception and not app.toggle and not app.get("link_button")
        assert not _values(app, "text")
        assert any("منشأ یا زمان دادهٔ خبر تأیید نشد" in label for label in _values(app, "warning"))
    assert calls == [_STATUS, _MARKET, _STATUS, _NEWS, _STATUS, _NEWS]


def test_old_fixture_news_unavailable_and_empty_remain_distinct(
    offline: Callable[..., Any],
) -> None:
    old_results: list[int | dict[str, Any]] = [_old_news_page(), 503, 503]

    def news(request: httpx.Request) -> int | dict[str, Any]:
        return old_results.pop(0) if "from" in request.url.params else _news_page(fixture=True)

    offline({_STATUS: _status(fixture=True), _MARKET: _market(fixture=True), _NEWS: news})
    app = _select(_start(), "اخبار")
    app.toggle(key="news_old_fixture").set_value(True).run()
    assert not app.exception and not app.get("link_button")
    assert "نمونهٔ خبری آزمایشی در این بازه ثبت نشده است." in _values(app, "info")

    app.button[0].click().run()
    assert not app.exception and not app.get("link_button") and not app.info
    assert "نمونهٔ خبری قدیمی آزمایشی در دسترس نیست." in _values(app, "warning")


def test_news_refuses_future_annotation_and_metadata_not_in_safe_contract(
    offline: Callable[..., Any],
) -> None:
    future = _news_page(_news_card())
    future["items"][0]["annotation"]["available_at"] = utc_iso(_NOW + timedelta(seconds=1))
    body_bearing = _news_page(_news_card())
    body_bearing["items"][0]["provider_body"] = "unpermitted-detail-that-must-not-render"
    offline({_STATUS: _status(), _MARKET: _market(), _NEWS: [future, body_bearing]})
    app = _select(_start(), "اخبار")
    assert not app.exception and not app.get("link_button")
    assert any("زمان دادهٔ خبر تأیید نشد" in label for label in _values(app, "warning"))
    app.button[0].click().run()
    assert not app.exception and not app.get("link_button") and not app.text
    assert any("نمای اخبار در دسترس نیست" in label for label in _values(app, "warning"))


def _completed() -> CompletedReport:
    return CompletedReport(
        report_id=UUID(int=923),
        bundle_id="model-qa",
        baseline_id="prior-qa",
        report_version="version-qa",
        methodology_version="protocol-qa",
        period_start=_NOW - timedelta(days=3),
        period_end=_NOW - timedelta(days=1),
        completed_at=_ARTICLE_TIME,
        counts=Counts(
            scheduled=6,
            eligible=4,
            issued=3,
            accepted=0,
            resolved=3,
            unresolved=1,
            scored=3,
            non_overlapping_resolved=2,
            sessions=2,
        ),
        metrics=MeasuredMetrics(
            log_loss=1.25,
            brier=0.65,
            balanced_accuracy=0.0,
            reliability=(
                ReliabilityBin(lower=0.0, upper=0.5, count=0, mean_confidence=None, accuracy=None),
                ReliabilityBin(lower=0.5, upper=1.0, count=3, mean_confidence=0.8, accuracy=0.5),
            ),
        ),
        uncertainty=Interval(
            method="PAIRED_DAY_BOOTSTRAP",
            metric="PAIRED_LOG_LOSS_DELTA",
            estimate=-0.2,
            lower=-0.4,
            upper=0.1,
            confidence_level=0.95,
            samples=2,
        ),
    )


def _evaluation_page(*items: CompletedReport, fixture: bool = True) -> dict[str, Any]:
    return EvaluationPage(
        server_time=_NOW,
        generated_at=_NOW,
        data_mode="FIXTURE" if fixture else "AUTHENTIC",
        status="RESEARCH_ONLY" if items else "NO_COMPLETED_REPORT",
        items=items,
        filters=EvaluationFilters.model_validate(
            {
                "from": _NOW - timedelta(days=30),
                "to": _NOW,
                "limit": 10,
                "bundle_id": None,
                "cohort": "FIXTURE_QA" if fixture else "DEVELOPMENT",
            }
        ),
    ).model_dump(mode="json", by_alias=True)


def test_evaluation_labels_scope_denominators_zero_and_missing_without_a_fake_chart(
    offline: Callable[..., Any],
) -> None:
    legacy = _evaluation_page(_completed())
    metrics = legacy["items"][0]["metrics"]
    metrics.pop("class_precision", None)
    metrics.pop("confusion_matrix", None)
    calls = offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _EVAL: legacy,
        }
    )
    app = _select(_start(), "ارزیابی")
    assert not app.exception and not _chart_elements(app)
    assert calls == [_STATUS, _MARKET, _STATUS, _EVAL]
    assert any("امتیازهای آزمایشی مصنوعی‌اند" in msg for msg in _values(app, "warning"))
    assert "گروه ارزیابی: آزمایش نرم‌افزار با دادهٔ مصنوعی" in _values(app, "text")
    assert "پوشش (پذیرفته‌شده / واجد شرایط): 0 / 4 = 0.00%" in _values(app, "text")
    counts, measured, calibration = [table.value for table in app.table]
    assert counts["مقدار"].tolist() == [6, 4, 3, 0, 3, 1, 3, 2, 2]
    assert measured["مقدار"].tolist() == ["1.25", "0.65", "ثبت نشده", "0.00%", "ثبت نشده"]
    assert calibration["نمونه"].tolist() == [0, 3]
    assert calibration["دقت ثبت‌شده"].tolist() == ["ثبت نشده", "50.00%"]
    assert "estimate = -0.2\ninterval = [-0.4, 0.1]" in _values(app, "code")
    assert "صحت پیش‌بینی به تفکیک کلاس" not in _values(app, "subheader")
    assert "ماتریس خطا" not in _values(app, "subheader")


def _class_metrics_page(*, tied: bool = False) -> dict[str, Any]:
    # One scored row lacks a unique argmax. UP is never predicted; FLAT receives
    # one incorrect prediction, and DOWN one correct prediction. The all-tied
    # case is measured too, but its decision matrix has empty support.
    body = _evaluation_page(_completed())
    empty = {"up": None, "flat": None, "down": None}
    body["items"][0]["metrics"].update(
        balanced_accuracy=None,
        class_recall=empty if tied else {"up": 0.0, "flat": None, "down": 1.0},
        class_precision=empty if tied else {"up": None, "flat": 0.0, "down": 1.0},
        reliability=[
            {
                "lower": 0.0,
                "upper": 1.0,
                "count": 0 if tied else 2,
                "mean_confidence": None if tied else 0.8,
                "accuracy": None if tied else 0.5,
            }
        ],
        confusion_matrix={
            "class_order": ["UP", "FLAT", "DOWN"],
            "counts": [[0, 0, 0], [0, 0, 0], [0, 0, 0]]
            if tied
            else [[0, 1, 0], [0, 0, 0], [0, 0, 1]],
            "hard_scored": 0 if tied else 2,
        },
    )
    return body


def test_evaluation_displays_supplied_precision_and_actual_rows_predicted_columns(
    offline: Callable[..., Any],
) -> None:
    calls = offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _EVAL: _class_metrics_page(),
        }
    )
    app = _select(_start(), "ارزیابی")
    assert not app.exception and not _chart_elements(app)
    assert calls == [_STATUS, _MARKET, _STATUS, _EVAL]
    headings = _values(app, "subheader")
    assert "صحت پیش‌بینی به تفکیک کلاس" in headings and "ماتریس خطا" in headings
    text = _values(app, "markdown")
    assert any(
        "ردیف‌ها نتیجهٔ واقعی‌اند" in line and "ستون‌ها کلاس پیش‌بینی‌شده" in line for line in text
    )
    assert any("موارد تساوی در بیشترین احتمال" in line for line in text)
    assert "تعداد نمونه‌های ماتریس: 2" in _values(app, "text")
    assert any("امتیازهای آزمایشی مصنوعی‌اند" in msg for msg in _values(app, "warning"))
    counts, _, precision, matrix, _ = [table.value for table in app.table]
    assert counts.set_index("شمارش").loc["امتیازدهی‌شده", "مقدار"] == 3
    assert precision["کلاس"].tolist() == ["افزایش", "خنثی", "کاهش"]
    assert precision["صحت (Precision)"].tolist() == ["ثبت نشده", "0.00%", "100.00%"]
    assert matrix.columns.tolist() == ["نتیجهٔ واقعی", "افزایش", "خنثی", "کاهش"]
    assert matrix["نتیجهٔ واقعی"].tolist() == ["افزایش", "خنثی", "کاهش"]
    assert matrix[["افزایش", "خنثی", "کاهش"]].to_numpy().tolist() == [
        [0, 1, 0],
        [0, 0, 0],
        [0, 0, 1],
    ]


def test_evaluation_measured_empty_hard_cohort_does_not_invent_precision(
    offline: Callable[..., Any],
) -> None:
    offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _EVAL: _class_metrics_page(tied=True),
        }
    )
    app = _select(_start(), "ارزیابی")
    assert not app.exception and not _chart_elements(app)
    assert "تعداد نمونه‌های ماتریس: 0" in _values(app, "text")
    _, _, precision, matrix, _ = [table.value for table in app.table]
    assert precision["صحت (Precision)"].tolist() == ["ثبت نشده"] * 3
    assert matrix[["افزایش", "خنثی", "کاهش"]].to_numpy().tolist() == [[0, 0, 0]] * 3


def test_evaluation_refuses_a_malformed_measured_class_order(
    offline: Callable[..., Any],
) -> None:
    body = _class_metrics_page()
    body["items"][0]["metrics"]["confusion_matrix"]["class_order"] = ["UP", "DOWN", "FLAT"]
    offline({_STATUS: _status(fixture=True), _MARKET: _market(fixture=True), _EVAL: body})
    app = _select(_start(), "ارزیابی")
    assert not app.exception and not app.table and not _chart_elements(app)
    assert any("گزارش‌های ارزیابی در دسترس نیستند" in msg for msg in _values(app, "warning"))


def test_evaluation_empty_is_pending_and_wire_coverage_mismatch_shows_no_metrics(
    offline: Callable[..., Any],
) -> None:
    malformed = _evaluation_page(_completed(), fixture=False)
    malformed["items"][0]["eligible_coverage"] = 1.0  # API ratio disagrees with counts
    offline(
        {
            _STATUS: _status(),
            _MARKET: _market(),
            _EVAL: [_evaluation_page(fixture=False), malformed],
        }
    )
    app = _select(_start(), "ارزیابی")
    assert not app.exception and not app.table
    assert any("در انتظار شواهد است" in msg for msg in _values(app, "info"))
    app.button[0].click().run()
    assert not app.exception and not app.table
    assert any("گزارش‌های ارزیابی در دسترس نیستند" in msg for msg in _values(app, "warning"))
    assert not app.info


def _model_page(*items: ModelCard, fixture: bool = False) -> dict[str, Any]:
    return ModelPage(
        server_time=_NOW,
        generated_at=_NOW,
        data_mode="FIXTURE" if fixture else "AUTHENTIC",
        status="APPROVED_CARDS" if items else "NO_APPROVED_MODELS",
        filters=ModelFilters(limit=10),
        items=items,
        next_cursor=None,
    ).model_dump(mode="json")


def test_models_are_metadata_only_and_approved_is_not_active_or_published(
    offline: Callable[..., Any],
) -> None:
    card = ModelCard(
        card_id=UUID(int=998),
        bundle_id="prior-qa",
        family="MARKET_PRIOR",
        track=Track.MARKET_ONLY,
        model_version="v1",
        grid_minutes=30,
        approved_at=_ARTICLE_TIME,
        feature_version="features-v1",
        calibration_version="cal-v1",
        policy_version="policy-v1",
    )
    calls = offline(
        {
            _STATUS: _status(),
            _MARKET: _market(),
            _MODELS: [_model_page(card), _model_page()],
        }
    )
    app = _select(_start(), "مدل‌ها")
    assert not app.exception and calls[-2:] == [_STATUS, _MODELS]
    assert any("به معنی فعال بودن یا انتشار فعلی نیست" in msg for msg in _values(app, "info"))
    assert "گروه ورودی: فقط دادهٔ بازار" in _values(app, "text")
    assert not app.get("link_button")
    assert len(app.button) == 1  # manual refresh only; no operator action
    app.button[0].click().run()
    assert not app.exception
    assert any("کارت مدل تأییدشده‌ای برای نمایش ثبت نشده" in msg for msg in _values(app, "info"))


def _old_fixture_page(*, resolved_state: ResolutionState | None = None) -> dict[str, Any]:
    start = datetime(2000, 1, 1, tzinfo=UTC)
    row = _summary(state=resolved_state or "PENDING").model_copy(
        update={
            "as_of": start,
            "issued_at": start + timedelta(seconds=2),
            "target_at": start + timedelta(hours=1),
            "reference_quote_at": start - timedelta(minutes=1),
        }
    )
    page = _history(row, resolved_state=resolved_state)
    page["filters"]["from"], page["filters"]["to"] = (
        utc_iso(start),
        utc_iso(start + timedelta(hours=6)),
    )
    return page


def test_old_fixture_archive_lookup_requires_explicit_fixture_only_selection(
    offline: Callable[..., Any],
) -> None:
    looked_up: list[dict[str, str]] = []

    def fixture_archive(request: httpx.Request) -> dict[str, Any]:
        params = dict(request.url.params)
        looked_up.append(params)
        if "from" in params:
            return _old_fixture_page()
        return _history(fixture=len(looked_up) < 4)

    offline(
        {
            _STATUS: [
                _status(fixture=True),
                _status(fixture=True),
                _status(fixture=True),
                _status(),
            ],
            _MARKET: _market(fixture=True),
            _HISTORY: fixture_archive,
        }
    )
    app = _select(_start(), _HIST_VIEW)
    assert not app.exception and looked_up == [{"limit": "20"}]
    assert not any(box.key == "history_forecast_selection" for box in app.selectbox)
    assert not app.toggle(key="history_old_fixture").value
    app.toggle(key="history_old_fixture").set_value(True).run()
    assert not app.exception
    assert looked_up[-2:] == [
        {"limit": "20"},
        {"limit": "20", "from": "2000-01-01T00:00:00Z", "to": "2000-01-01T06:00:00Z"},
    ]
    assert any("نه تاریخچهٔ فعلی یا واقعی" in msg for msg in _values(app, "caption"))
    assert any(
        "2000-01-01" in option for option in app.selectbox(key="history_forecast_selection").options
    )
    app.button[0].click().run()  # AUTHENTIC must not inherit the selected fixture state.
    assert not app.exception and looked_up[-1] == {"limit": "20"}
    assert len(looked_up) == 4 and not app.toggle


def test_filter_reaches_old_fixture_window_and_resets_selection_for_same_id(
    offline: Callable[..., Any],
) -> None:
    queries: list[dict[str, str]] = []
    omit_old_echo = False

    def history(request: httpx.Request) -> dict[str, Any]:
        params = dict(request.url.params)
        queries.append(params)
        resolution = params.get("resolved_state")
        assert resolution in (None, "PENDING")
        if "from" in params:
            return _old_fixture_page(resolved_state=None if omit_old_echo else resolution)
        return _history(_summary(), resolved_state=resolution)

    calls = offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _HISTORY: history,
            _SAMPLE_PATH: _detail(_summary()),
        }
    )
    app = _select(_start(), _HIST_VIEW)
    app.selectbox(key=_OUTCOME_FILTER).set_value("PENDING").run()
    app = _pick_history(app)
    assert not app.exception and calls.count(_SAMPLE_PATH) == 1
    assert all("from" not in query for query in queries)
    app.toggle(key="history_old_fixture").set_value(True).run()
    assert not app.exception and calls.count(_SAMPLE_PATH) == 1
    assert queries[-2:] == [
        {"limit": "20", "resolved_state": "PENDING"},
        {**_OLD_HISTORY_QUERY, "resolved_state": "PENDING"},
    ]
    assert any("نه تاریخچهٔ فعلی یا واقعی" in msg for msg in _values(app, "caption"))
    picker = app.selectbox(key=_FORECAST_SELECTION)
    assert picker.value is None and any("2000-01-01" in option for option in picker.options)

    omit_old_echo = True
    app.button[0].click().run()
    assert not app.exception and calls.count(_SAMPLE_PATH) == 1
    assert not any(box.key == _FORECAST_SELECTION for box in app.selectbox)
    assert any(
        "منشأ یا بازهٔ نمونهٔ قدیمی آزمایشی تأیید نشد" in msg for msg in _values(app, "warning")
    )


def test_history_explicit_custom_dates_replace_old_fixture_scope_without_mixing(
    offline: Callable[..., Any],
) -> None:
    queries: list[dict[str, str]] = []

    def history(request: httpx.Request) -> dict[str, Any]:
        query = dict(request.url.params)
        queries.append(query)
        if query == _OLD_HISTORY_QUERY:
            return _old_fixture_page()
        return _scoped_history(request)

    offline({_STATUS: _status(fixture=True), _MARKET: _market(fixture=True), _HISTORY: history})
    app = _select(_start(), _HIST_VIEW)
    app.toggle(key="history_old_fixture").set_value(True).run()
    assert not app.exception and queries[-1] == _OLD_HISTORY_QUERY
    previous_count = len(queries)
    app = _apply_history_criteria(app, start=date(2026, 12, 7), end=date(2026, 12, 7))
    assert not app.exception and not app.toggle
    assert queries[previous_count:] == [
        {"limit": "20", "from": "2026-12-06T20:30:00Z", "to": "2026-12-07T20:30:00Z"}
    ]
    assert not any("نه تاریخچهٔ فعلی یا واقعی" in msg for msg in _values(app, "caption"))
    assert any("بازار واقعی مربوط نیست" in msg for msg in _values(app, "warning"))
    app.button(key="history_reset_advanced").click().run()
    assert not app.exception and queries[-1] == {"limit": "20"}
    assert not app.toggle(key="history_old_fixture").value


def test_old_fixture_archive_hides_an_unbound_secondary_response(
    offline: Callable[..., Any],
) -> None:
    calls = offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _HISTORY: [_history(), _history(), _history(_summary())],
        }
    )
    app = _select(_start(), _HIST_VIEW)
    app.toggle(key="history_old_fixture").set_value(True).run()
    assert not app.exception and calls.count(_HISTORY) == 3
    assert not any(box.key == "history_forecast_selection" for box in app.selectbox)
    assert any(
        "منشأ یا بازهٔ نمونهٔ قدیمی آزمایشی تأیید نشد" in msg for msg in _values(app, "warning")
    )


_OLD_EVAL_QUERY = {
    "limit": "10",
    "cohort": "FIXTURE_QA",
    "from": "2025-01-01T00:00:00Z",
    "to": "2025-01-08T00:00:00Z",
}


def _old_evaluation_page() -> dict[str, Any]:
    report = _completed().model_copy(
        update={
            "period_start": datetime(2025, 1, 2, 8, tzinfo=UTC),
            "period_end": datetime(2025, 1, 7, 14, tzinfo=UTC),
        }
    )
    old = _evaluation_page(report)
    old["filters"]["from"], old["filters"]["to"] = _OLD_EVAL_QUERY["from"], _OLD_EVAL_QUERY["to"]
    return old


def test_fixture_evaluation_reads_old_scores_only_after_explicit_opt_in(
    offline: Callable[..., Any],
) -> None:
    requests: list[dict[str, str]] = []

    def fixture_evaluation(request: httpx.Request) -> dict[str, Any]:
        params = dict(request.url.params)
        requests.append(params)
        return _old_evaluation_page() if "from" in params else _evaluation_page()

    offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _EVAL: fixture_evaluation,
        }
    )
    app = _select(_start(), "ارزیابی")
    assert not app.exception and requests == [{"limit": "10"}]
    assert not app.table and not app.toggle(key="evaluation_old_fixture").value
    app.toggle(key="evaluation_old_fixture").set_value(True).run()
    assert not app.exception and requests == [{"limit": "10"}, {"limit": "10"}, _OLD_EVAL_QUERY]
    assert app.table[1].value["مقدار"].tolist()[:2] == ["1.25", "0.65"]
    assert any("امتیازهای آزمایشی مصنوعی‌اند" in item for item in _values(app, "warning"))
    assert any("تأیید عملکرد تولید" in item for item in _values(app, "info"))


def test_fixture_evaluation_hides_bad_cohort_and_never_uses_dates_in_authentic_mode(
    offline: Callable[..., Any],
) -> None:
    mismatched = _old_evaluation_page()
    mismatched["data_mode"] = "AUTHENTIC"
    requests: list[dict[str, str]] = []

    def failing_evaluation(request: httpx.Request) -> dict[str, Any]:
        params = dict(request.url.params)
        requests.append(params)
        if "from" in params:
            return mismatched
        return _evaluation_page(fixture=len(requests) < 4)

    offline(
        {
            _STATUS: [
                _status(fixture=True),
                _status(fixture=True),
                _status(fixture=True),
                _status(),
            ],
            _MARKET: _market(fixture=True),
            _EVAL: failing_evaluation,
        }
    )
    app = _select(_start(), "ارزیابی")
    app.toggle(key="evaluation_old_fixture").set_value(True).run()
    assert not app.exception and not app.table
    assert any(
        "منشأ یا بازهٔ ارزیابی قدیمی آزمایشی تأیید نشد" in msg for msg in _values(app, "warning")
    )
    app.button[0].click().run()
    assert not app.exception and not app.toggle and not app.table
    assert requests == [{"limit": "10"}, {"limit": "10"}, _OLD_EVAL_QUERY, {"limit": "10"}]
    assert "گروه ارزیابی: نمونهٔ توسعه" in _values(app, "text")


_OLD_SERIES_QUERY = {
    "asset": _GOLD.value,
    "from": "2000-01-01T00:00:00Z",
    "to": "2000-01-01T06:00:00Z",
    "grid": "native",
    "limit": "240",
}


def _old_series_response(request: httpx.Request) -> dict[str, Any]:
    params = dict(request.url.params)
    assert params == _OLD_SERIES_QUERY
    first = datetime(2000, 1, 1, 4, tzinfo=UTC)
    second = first + timedelta(minutes=59, seconds=48)
    return market_series(
        SeriesQuery.model_validate(params),
        cutoff=_NOW + timedelta(seconds=1),
        data_mode="FIXTURE",
        port=lambda _: SeriesProjection(
            status="AVAILABLE",
            source_id="fixture:p01",
            items=(
                SeriesPoint(
                    kind="QUOTE", event_at=first, available_at=first, price="100000.1250000000"
                ),
                SeriesPoint(
                    kind="QUOTE", event_at=second, available_at=second, price="100405.5000000000"
                ),
            ),
        ),
    ).model_dump(mode="json", by_alias=True)


def test_old_fixture_chart_is_explicit_and_preserves_returned_quote_points(
    offline: Callable[..., Any],
) -> None:
    requests: list[dict[str, str]] = []

    def fixture_series(request: httpx.Request) -> dict[str, Any]:
        params = dict(request.url.params)
        requests.append(params)
        if params == _OLD_SERIES_QUERY:
            return _old_series_response(request)
        return _series_response(
            request,
            projection=SeriesProjection(
                status="NO_OBSERVATIONS",
                source_id="fixture:p01",
            ),
        )

    offline(
        {_STATUS: _status(fixture=True), _MARKET: _market(fixture=True), _SERIES: fixture_series}
    )
    app = _select(_start(), _SERIES_VIEW)
    assert not app.exception and len(requests) == 1 and requests[0]["to"] == utc_iso(_NOW)
    assert not _chart_elements(app)
    assert not app.toggle(key="series_old_fixture").value
    app.toggle(key="series_old_fixture").set_value(True).run()
    assert not app.exception and requests == [requests[0], requests[0], _OLD_SERIES_QUERY]
    assert any("نه قیمت فعلی یا واقعی" in value for value in _values(app, "caption"))
    assert any("بازار واقعی مربوط نیست" in value for value in _values(app, "warning"))
    assert "2000-01-01 03:30:00+03:30" in _values(app, "code")
    assert "2000-01-01 09:30:00+03:30" in _values(app, "code")
    assert app.table[0].value["قیمت"].tolist() == [
        "100,000.1250000000 IRR_PER_GRAM",
        "100,405.5000000000 IRR_PER_GRAM",
    ]
    assert app.table[0].value["نوع مشاهده"].tolist() == ["نرخ اعلامی", "نرخ اعلامی"]
    assert json.loads(_chart_elements(app)[0].proto.spec)["encoding"]["x"]["scale"]["domain"] == [
        0,
        360,
    ]


def test_old_fixture_chart_refuses_a_mixed_response_and_never_uses_old_dates_in_authentic(
    offline: Callable[..., Any],
) -> None:
    requests: list[dict[str, str]] = []

    def inconsistent_series(request: httpx.Request) -> dict[str, Any]:
        params = dict(request.url.params)
        requests.append(params)
        if params == _OLD_SERIES_QUERY:
            mismatched = _old_series_response(request)
            mismatched["data_mode"] = "AUTHENTIC"
            return mismatched
        fixture = len(requests) < 4
        return _series_response(
            request, fixture=fixture, projection=SeriesProjection(status="NO_ADMITTED_SOURCE")
        )

    offline(
        {
            _STATUS: [
                _status(fixture=True),
                _status(fixture=True),
                _status(fixture=True),
                _status(),
            ],
            _MARKET: _market(fixture=True),
            _SERIES: inconsistent_series,
        }
    )
    app = _select(_start(), _SERIES_VIEW)
    app.toggle(key="series_old_fixture").set_value(True).run()
    assert not app.exception and not _chart_elements(app) and not app.table
    assert any(
        "منشأ یا بازهٔ نمودار قدیمی آزمایشی تأیید نشد" in msg for msg in _values(app, "warning")
    )
    app.button[0].click().run()
    assert not app.exception and not app.toggle and not _chart_elements(app)
    assert requests == [requests[0], requests[0], _OLD_SERIES_QUERY, requests[0]]


def _observed_market() -> dict[str, Any]:
    """Synthetic wire vectors for UI contract verification, never real quotes."""
    return LatestMarket(
        data_mode="AUTHENTIC",
        server_time=_NOW,
        items=[
            ObservedQuote(
                asset_id=_GOLD,
                unit=Unit.IRR_PER_GRAM,
                status="OBSERVED",
                price="101.1234567890",
                source_id="qa-observed-gold",
                event_at=_NOW - timedelta(seconds=5),
                available_at=_NOW,
                age_seconds=5,
                freshness_limit_seconds=300,
                origin_kind="OBSERVED",
                availability_basis="LIVE_OBSERVED",
                quote_kind=QuoteKind.QUOTE,
            ),
            ObservedQuote(
                asset_id=Asset.USD_IRR_FREE,
                unit=Unit.IRR_PER_USD,
                status="STALE",
                price="1200.01",
                source_id="qa-observed-fx",
                event_at=_NOW - timedelta(seconds=300, microseconds=1),
                available_at=_NOW,
                age_seconds=300,
                freshness_limit_seconds=300,
                origin_kind="OBSERVED",
                availability_basis="LIVE_OBSERVED",
                quote_kind=QuoteKind.QUOTE,
            ),
            ObservedQuote(
                asset_id=_XAU,
                unit=Unit.USD_PER_TROY_OZ,
                status="OBSERVED",
                price="23.4567890000",
                source_id="qa-observed-xau",
                event_at=_NOW - timedelta(seconds=7),
                available_at=_NOW,
                age_seconds=7,
                freshness_limit_seconds=300,
                origin_kind="OBSERVED",
                availability_basis="LIVE_OBSERVED",
                quote_kind=QuoteKind.TRADE,
            ),
        ],
    ).model_dump(mode="json")


def test_synthetic_observed_wire_prices_distinguish_stale_fresh_trade_and_unavailable(
    offline: Callable[..., Any],
) -> None:
    offline({_STATUS: _status(), _MARKET: _observed_market()})
    app = _start()
    assert not app.exception
    notes = _values(app, "caption")
    assert "قیمت مشاهده‌شده، نه پیش‌بینی" in _values(app, "markdown")
    assert "آخرین قیمت مشاهده‌شده کهنه است؛ قیمت فعلی نیست." in notes
    assert "قیمت معاملهٔ مشاهده‌شده، نه پیش‌بینی" in notes
    assert "قیمتی ثبت نشده است." in notes
    assert "101.1234567890 IRR_PER_GRAM" in _values(app, "code")
    assert "1,200.01 IRR_PER_USD" in _values(app, "code")
    assert "qa-observed-gold\n2026-12-08 14:29:55.012000+03:30" in _values(app, "code")
    assert any("سیگنال قابل انتشار در دسترس نیست" in msg for msg in _values(app, "info"))
    assert not app.warning
    app.radio(key="market_display_unit").set_value("تومان").run()
    assert not app.exception
    assert "10.11234567890 TMN_PER_GRAM" in _values(app, "code")
    assert "120.001 TMN_PER_USD" in _values(app, "code")
    assert "23.4567890000 USD_PER_TROY_OZ" in _values(app, "code")


def test_observed_future_or_false_freshness_remains_unverifiable_in_dashboard(
    offline: Callable[..., Any],
) -> None:
    body = _observed_market()
    body["items"][0]["available_at"] = utc_iso(_NOW + timedelta(microseconds=1))
    body["items"][1]["status"] = "OBSERVED"  # elapsed time exceeds policy by one microsecond
    offline({_STATUS: _status(), _MARKET: body})
    app = _start()
    assert not app.exception
    reason = "منشأ، زمان یا وضعیت تازگی قیمت تأیید نشد."
    assert _values(app, "markdown").count(reason) == 1
    assert _values(app, "caption").count(reason) == 1
    assert "101.1234567890 IRR_PER_GRAM" not in _values(app, "code")
    assert "1,200.01 IRR_PER_USD" not in _values(app, "code")


def test_stale_primary_quote_exposes_unmuted_staleness_and_keeps_exact_money(
    offline: Callable[..., Any],
) -> None:
    body = _observed_market()
    gold = body["items"][0]
    gold["event_at"] = utc_iso(_NOW - timedelta(seconds=301))
    gold["age_seconds"] = 301
    gold["status"] = "STALE"
    offline({_STATUS: _status(), _MARKET: body})
    app = _start()
    assert not app.exception
    stale = "آخرین قیمت مشاهده‌شده کهنه است؛ قیمت فعلی نیست."
    assert _values(app, "markdown").count(stale) == 1
    assert _values(app, "caption").count(stale) == 1  # Secondary FX only.
    assert "101.1234567890 IRR_PER_GRAM" in _values(app, "code")
    assert "qa-observed-gold\n2026-12-08 14:24:59.012000+03:30" in _values(app, "code")


def test_dashboard_hides_mixed_observed_and_fixture_cohorts(
    offline: Callable[..., Any],
) -> None:
    payload = _market(fixture=True)
    payload["items"][0] = _observed_market()["items"][0]
    offline({_STATUS: _status(fixture=True), _MARKET: payload})
    app = _start()
    assert not app.exception
    assert any("قیمت‌ها نمایش داده نمی‌شوند" in msg for msg in _values(app, "warning"))
    assert any("بازار واقعی مربوط نیست" in msg for msg in _values(app, "warning"))
    assert not _values(app, "code")
