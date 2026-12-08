"""Offline Streamlit AppTest coverage for actual widgets and private DTO rendering."""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest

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
from deepnull.api.schemas import FixtureQuote, LatestMarket, MarketStatus, MissingQuote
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
                assert dict(request.url.params) == {"limit": "20"}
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
    return app.radio(key="dashboard_view").set_value(label).run()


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
    assert _values(app, "caption").count("قیمتی ثبت نشده است.") == 4
    assert not any("IRR_" in entry or "USD_PER_TROY_OZ" in entry for entry in _values(app, "code"))
    assert any("سیگنال قابل انتشار در دسترس نیست" in msg for msg in _values(app, "info"))
    assert not app.warning


def test_exact_fixture_presentation_switches_only_irr_and_keeps_real_zero_age(
    offline: Callable[..., Any],
) -> None:
    calls = offline({_STATUS: _status(fixture=True), _MARKET: _market(fixture=True)})
    app = _start()
    assert not app.exception
    assert any("بازار واقعی مربوط نیست" in msg for msg in _values(app, "warning"))
    assert "101.0100000001 IRR_PER_GRAM" in _values(app, "code")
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
    assert "قیمت یا واحد آن معتبر نیست." in _values(app, "caption")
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
    *rows: ForecastSummary, fixture: bool = True, cursor: str | None = None
) -> dict[str, Any]:
    filters = ForecastFilters.model_validate(
        {
            "from": _NOW - timedelta(days=30),
            "to": _NOW,
            "status": None,
            "bundle": None,
            "resolved_state": None,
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
    assert not app.exception
    assert calls[-2:] == [_STATUS, _HISTORY]
    assert not app.selectbox
    assert any(
        "رکورد پیش‌بینی ثبت‌شده‌ای برای نمایش وجود ندارد" in msg for msg in _values(app, "info")
    )
    assert any("بازار واقعی مربوط نیست" in msg for msg in _values(app, "warning"))
    app.button[0].click().run()
    assert not app.exception
    assert calls[-3:] == [_STATUS, _HISTORY, _HISTORY]
    assert any("تاریخچه در دسترس نیست" in msg for msg in _values(app, "warning"))
    assert not app.selectbox and not app.info


def test_history_explicit_abstention_and_pending_until_single_selected_uuid(
    offline: Callable[..., Any],
) -> None:
    row = _summary()
    calls = offline(
        {
            _STATUS: _status(fixture=True),
            _MARKET: _market(fixture=True),
            _HISTORY: _history(row, cursor="opaque-not-used-or-rendered"),
            _SAMPLE_PATH: _detail(row),
        }
    )
    app = _select(_start(), _HIST_VIEW)
    assert not app.exception and calls == [_STATUS, _MARKET, _STATUS, _HISTORY]
    assert app.selectbox(key="history_forecast_selection").value is None
    assert "opaque-not-used-or-rendered" not in repr(app)
    assert any("رکوردهای قدیمی‌تری" in msg for msg in _values(app, "caption"))
    assert any("در انتظار نتیجهٔ ثبت‌شده" in option for option in app.selectbox[0].options)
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
        assert not app.selectbox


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
    assert json.loads(chart.proto.spec)["mark"]["type"] == "circle"
    with arrow_ipc.open_stream(chart.proto.datasets[0].data.data) as arrow:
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
