"""Private F04 API contracts. Any point or bar in this test file is synthetic."""

from datetime import UTC, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from deepnull.api.main import create_app
from deepnull.api.series import (
    NativeBar,
    ReportedGap,
    ReportedSession,
    SeriesPoint,
    SeriesProjection,
    SeriesRead,
    SeriesReadPort,
)
from deepnull.clock import utc_iso
from deepnull.domain.assets import Asset, Unit

READ = "read-test-credential-not-for-deployments"
HEADERS = {"Authorization": f"Bearer {READ}"}
NOW = datetime(2026, 12, 8, 20, 10, tzinfo=UTC)
MIN = timedelta(minutes=1)
START = NOW - 4 * timedelta(hours=1)
END = NOW - timedelta(hours=1)
BASE = "/v1/market/series"
GOLD = Asset.GOLD_18K_IRR_PER_GRAM
USD = Asset.USD_IRR_FREE
DEFAULT = {"asset": GOLD.value, "from": utc_iso(START), "to": utc_iso(END)}
OFFSET = timezone(timedelta(hours=3, minutes=30))
SOURCE = "qa-series-shape"


def _client(
    reader: SeriesReadPort | None = None, *, fixture=False, ready=True, calls=60
) -> TestClient:
    return TestClient(
        create_app(
            ready=lambda: ready,
            clock=lambda: NOW,
            read_token=READ,
            series_reader=reader,
            fixture_mode=fixture,
            fixture_reader=tuple if fixture else None,
            requests_per_minute=calls,
        )
    )


def _point(at: datetime = START, *, available_at: datetime | None = None) -> SeriesPoint:
    return SeriesPoint(
        kind="QUOTE",
        event_at=at.astimezone(OFFSET),
        available_at=(available_at or at).astimezone(OFFSET),
        price="12345678901234567890.1234567890",
    )


def _bar(at: datetime = START, *, minutes=30, volume=None) -> NativeBar:
    end = at + minutes * MIN
    return NativeBar(
        kind="NATIVE_BAR",
        grid_minutes=minutes,
        starts_at=at.astimezone(OFFSET),
        ends_at=end.astimezone(OFFSET),
        available_at=end.astimezone(OFFSET),
        open="1234567.0000000001",
        high="1234568.5000000000",
        low="1234565.0",
        close="1234568.50",
        volume=volume,
    )


@pytest.mark.parametrize(
    ("grid", "kind"), [("native", "POINTS"), ("5", "NATIVE_BARS"), ("30", "NATIVE_BARS")]
)
def test_no_admitted_source_defaults_to_typed_empty_not_fake_chart(grid: str, kind: str) -> None:
    with _client() as c:
        result = c.get(BASE, params={**DEFAULT, "grid": grid}, headers=HEADERS)
    assert result.status_code == 200 and result.headers["Cache-Control"] == "no-store"
    assert result.json() == {
        "schema_version": 1,
        "data_mode": "AUTHENTIC",
        "mode": "COLLECT_ONLY",
        "server_time": utc_iso(NOW),
        "asset": GOLD.value,
        "unit": "IRR_PER_GRAM",
        "from": utc_iso(START),
        "to": utc_iso(END),
        "as_of": utc_iso(END),
        "grid": grid,
        "series_type": kind,
        "status": "NO_ADMITTED_SOURCE",
        "source_id": None,
        "items": [],
        "gaps": [],
        "sessions": [],
    }


def test_private_reads_rate_limited_and_invalid_filters_do_not_reach_port() -> None:
    calls: list[SeriesRead] = []

    def port(request: SeriesRead) -> SeriesProjection:
        calls.append(request)
        return SeriesProjection(status="NO_ADMITTED_SOURCE")

    with _client(port, calls=2) as c:
        assert c.get(BASE, params=DEFAULT).status_code == 401
        assert c.get(BASE + "?grid=7").status_code == 401
        assert c.get(BASE, params={**DEFAULT, "grid": "7"}, headers=HEADERS).status_code == 422
        assert not calls
        assert c.get(BASE, params=DEFAULT, headers=HEADERS).status_code == 200
        response = c.get(BASE, params=DEFAULT, headers=HEADERS)
        assert response.status_code == 429
        assert int(response.headers["Retry-After"]) > 0
        assert c.post(BASE, params=DEFAULT, headers=HEADERS).status_code == 405
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("updates", "status", "code"),
    [
        ({"asset": "gold"}, 422, "INVALID_INPUT"),
        ({"asset": "usdt"}, 422, "INVALID_INPUT"),
        ({"grid": "verified"}, 422, "INVALID_INPUT"),
        ({"limit": 0}, 422, "INVALID_INPUT"),
        ({"limit": 2001}, 422, "INVALID_INPUT"),
        ({"from": "2026-12-01"}, 422, "INVALID_INPUT"),
        ({"from": "2026-12-01T00:00:00+03:30"}, 422, "INVALID_INPUT"),
        ({"to": utc_iso(NOW + MIN)}, 400, "INVALID_RANGE"),
        ({"from": utc_iso(END)}, 400, "INVALID_RANGE"),
        ({"from": utc_iso(END - timedelta(days=90) - MIN)}, 400, "INVALID_RANGE"),
    ],
)
def test_strict_params_rejected_before_provider_or_storage_read(updates, status, code) -> None:
    def port(_: SeriesRead) -> SeriesProjection:
        pytest.fail("invalid filters reached the read port")

    with _client(port) as c:
        result = c.get(BASE, params={**DEFAULT, **updates}, headers=HEADERS)
    assert result.status_code == status and result.json()["error"]["code"] == code


def test_duplicate_aliases_missing_required_fields_and_all_inputs_visible_in_schema() -> None:
    with _client() as c:
        assert (
            c.get(
                BASE, params=(*DEFAULT.items(), ("asset", USD.value)), headers=HEADERS
            ).status_code
            == 422
        )
        assert c.get(BASE, params={"asset": GOLD.value}, headers=HEADERS).status_code == 422
        schema = c.get("/openapi.json", headers=HEADERS).json()
    route = schema["paths"][BASE]["get"]
    assert route["security"] == [{"PrivateBearer": []}]
    assert {p["name"]: p["required"] for p in route["parameters"]} == {
        "asset": True,
        "from": True,
        "to": True,
        "grid": False,
        "limit": False,
    }


def test_points_numerical_precision_timestamps_and_only_explicit_gap_metadata() -> None:
    calls: list[SeriesRead] = []
    reported_gap = ReportedGap(
        starts_at=START + 12 * MIN,
        ends_at=START + 30 * MIN,
        reported_at=END,
        reason="SOURCE_OUTAGE",
    )
    reported_session = ReportedSession(
        starts_at=START,
        ends_at=END,
        known_at=START - 20 * MIN,
        calendar_version="qa-calendar",
        state="OPEN",
    )
    points = (_point(), _point(START + 72 * MIN, available_at=END))

    def port(request: SeriesRead) -> SeriesProjection:
        calls.append(request)
        return SeriesProjection(
            status="AVAILABLE",
            source_id=SOURCE,
            items=points,
            gaps=(reported_gap,),
            sessions=(reported_session,),
        )

    with _client(port) as c:
        response = c.get(
            BASE, params={**DEFAULT, "asset": USD.value, "limit": 2000}, headers=HEADERS
        )
    assert response.status_code == 200
    assert len(calls) == 1 and calls[0].maximum_rows == 2001
    assert (calls[0].asset, calls[0].unit, calls[0].as_of) == (USD, Unit.IRR_PER_USD, END)
    p = response.json()
    assert p["series_type"] == "POINTS" and p["unit"] == "IRR_PER_USD"
    assert p["source_id"] == SOURCE and p["status"] == "AVAILABLE"
    assert p["items"] == [
        {
            "kind": "QUOTE",
            "price": "12345678901234567890.1234567890",
            "event_at": utc_iso(START),
            "available_at": utc_iso(START),
        },
        {
            "kind": "QUOTE",
            "price": "12345678901234567890.1234567890",
            "event_at": utc_iso(START + 72 * MIN),
            "available_at": utc_iso(END),
        },
    ]
    assert [g["reason"] for g in p["gaps"]] == ["SOURCE_OUTAGE"]
    assert p["sessions"][0]["calendar_version"] == "qa-calendar"


def test_native_bars_never_have_synthetic_volume_or_point_carry_fill() -> None:
    raw = SeriesProjection(
        status="AVAILABLE",
        source_id=SOURCE,
        items=(_bar(), _bar(START + 60 * MIN, volume="0.0000")),
    )
    with _client(lambda _: raw) as c:
        result = c.get(BASE, params={**DEFAULT, "grid": "30"}, headers=HEADERS)
    assert result.status_code == 200
    b = result.json()
    assert b["series_type"] == "NATIVE_BARS" and not b["gaps"] and not b["sessions"]
    assert len(b["items"]) == 2 and b["items"][0]["kind"] == "NATIVE_BAR"
    assert b["items"][0]["volume"] is None and b["items"][1]["volume"] == "0.0000"
    assert b["items"][0]["high"] == "1234568.5000000000"
    assert b["items"][0]["starts_at"] == utc_iso(START) and b["items"][0]["ends_at"] == utc_iso(
        START + 30 * MIN
    )


def test_native_grid_unavailable_is_explicit_not_a_point_fallback() -> None:
    raw = SeriesProjection(status="GRID_UNAVAILABLE", source_id=SOURCE)
    with _client(lambda _: raw) as c:
        result = c.get(BASE, params={**DEFAULT, "grid": "15"}, headers=HEADERS)
    assert result.status_code == 200 and result.json()["status"] == "GRID_UNAVAILABLE"
    assert result.json()["series_type"] == "NATIVE_BARS" and result.json()["items"] == []


def test_chart_limit_is_explicit_and_never_partially_truncates() -> None:
    points = (_point(), _point(START + MIN), _point(START + 2 * MIN))
    with _client(
        lambda _: SeriesProjection(status="AVAILABLE", source_id=SOURCE, items=points)
    ) as c:
        result = c.get(BASE, params={**DEFAULT, "limit": 2}, headers=HEADERS)
        invalid_backend = c.get(BASE, params={**DEFAULT, "limit": 1}, headers=HEADERS)
    assert result.status_code == 400 and result.json()["error"]["code"] == "SERIES_LIMIT_EXCEEDED"
    assert invalid_backend.status_code == 503
    assert "items" not in result.json() and "items" not in invalid_backend.json()


def test_fixture_scope_isolated_for_points() -> None:
    item = SeriesProjection(status="AVAILABLE", source_id="fixture:p01", items=(_point(),))
    with _client(lambda _: item, fixture=True) as c:
        fixture = c.get(BASE, params=DEFAULT, headers=HEADERS)
    with _client(lambda _: item) as c:
        forbidden = c.get(BASE, params=DEFAULT, headers=HEADERS)
    assert fixture.status_code == 200 and fixture.json()["data_mode"] == "FIXTURE"
    assert forbidden.status_code == 503 and "fixture:p01" not in forbidden.text


@pytest.mark.parametrize(
    ("grid", "case"),
    [
        ("native", "future_available"),
        ("native", "at_exclusive_to"),
        ("native", "wrong_point_order"),
        ("native", "bars_as_points"),
        ("30", "mixed"),
        ("30", "wrong_interval"),
        ("30", "overlap"),
        ("30", "impossible_OHLC"),
        ("native", "conflicting_availability"),
        ("native", "late_gap_report"),
        ("native", "outside_session_metadata"),
        ("native", "fake_entitlement"),
    ],
)
def test_invalid_projections_fail_closed_without_future_results(grid: str, case: str) -> None:
    bar = _bar()
    source = SOURCE
    state = "AVAILABLE"
    items = (_point(),)
    gaps = ()
    sessions = ()
    if case == "future_available":
        items = (_point(available_at=END + MIN),)
    elif case == "at_exclusive_to":
        items = (_point(END),)
    elif case == "wrong_point_order":
        items = (_point(START + MIN), _point())
    elif case == "bars_as_points":
        items = (bar,)
    elif case == "mixed":
        items = (bar, _point(START + 70 * MIN))
    elif case == "wrong_interval":
        items = (_bar(minutes=15),)
    elif case == "overlap":
        items = (bar, _bar(START + 15 * MIN))
    elif case == "impossible_OHLC":
        items = (bar.model_copy(update={"high": "0.1"}),)
    elif case == "conflicting_availability":
        items = (_point().model_copy(update={"available_at": START - MIN}),)
    elif case == "late_gap_report":
        gaps = (ReportedGap(starts_at=START, ends_at=END, reported_at=END + MIN, reason="STALE"),)
    elif case == "outside_session_metadata":
        sessions = (
            ReportedSession(
                starts_at=START - MIN,
                ends_at=END,
                known_at=START,
                calendar_version="qa-calendar",
                state="OPEN",
            ),
        )
    else:
        state = "NO_ADMITTED_SOURCE"
    projection = SeriesProjection.model_construct(
        status=state, source_id=source, items=items, gaps=gaps, sessions=sessions
    )
    with _client(lambda _: projection) as c:
        response = c.get(BASE, params={**DEFAULT, "grid": grid}, headers=HEADERS)
    assert response.status_code == 503 and response.json()["error"]["code"] == "UNAVAILABLE"
    assert (
        source not in response.text
        and response.json()["error"]["request_id"] == response.headers["X-Request-ID"]
    )


def test_backend_bad_record_or_error_redacted_and_unready_fails_before_read() -> None:
    calls: list[SeriesRead] = []

    def broken(request: SeriesRead) -> SeriesProjection:
        calls.append(request)
        raise RuntimeError("qa-internal-private-provider-error")

    for ready in (False, True):
        with _client(broken, ready=ready) as c:
            response = c.get(BASE, params=DEFAULT, headers=HEADERS)
        assert response.status_code == 503
        assert "qa-internal-private-provider-error" not in response.text
    assert len(calls) == 1
