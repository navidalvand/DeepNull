"""Private P01 boundary: these traffic examples are synthetic, never market evidence."""

import json
from datetime import UTC, datetime, timedelta, timezone
from importlib.resources import files
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from deepnull.api.main import create_app
from deepnull.domain.assets import Asset

READ = "read-test-credential-not-for-deployments"
OPS = "ops-test-credential-not-for-deployments"
HEADERS = {"Authorization": f"Bearer {READ}"}
NOW = datetime(2026, 1, 5, 10, 30, tzinfo=UTC)
GOLD = Asset.GOLD_18K_IRR_PER_GRAM.value
USD = Asset.USD_IRR_FREE.value
ROW = {
    "asset_id": GOLD,
    "source_id": "fixture:p01",
    "unit": "IRR_PER_GRAM",
    "price": "12345678901234567890.1234567890",
    "event_at": "2026-01-05T10:29:55Z",
    "available_at": "2026-01-05T10:30:00Z",
    "origin_kind": "FIXTURE",
}


def test_liveness_is_independent_of_storage_and_readiness_is_not() -> None:
    calls: list[int] = []

    def unavailable() -> bool:
        calls.append(1)
        raise OSError("private-dsn-example")

    with TestClient(create_app(ready=unavailable, read_token=READ)) as client:
        res = client.get("/health/live")
        assert res.status_code == 200 and res.json() == {"status": "live"} and not calls
        for path in ("/health/ready", "/v1/status", "/v1/market/latest", "/v1/forecast/latest"):
            res = client.get(path, headers=HEADERS)
            assert res.status_code == 503
            assert res.json()["error"]["code"] == "UNAVAILABLE"
            assert res.json()["error"]["request_id"] == res.headers["X-Request-ID"]
            assert "private-dsn-example" not in res.text
        assert len(calls) == 4


@pytest.mark.parametrize("configured", [None, READ])
def test_private_by_default_access_denied_before_storage_or_parameter_validation(
    configured: str | None,
) -> None:
    calls: list[int] = []

    def counted() -> bool:
        calls.append(1)
        return True

    with TestClient(create_app(ready=counted, read_token=configured)) as client:
        for path in (
            "/v1/status",
            "/v1/market/latest?assets=unknown",
            "/v1/forecast/latest",
            "/openapi.json",
        ):
            for headers in (
                {},
                {"Authorization": "Basic not-a-token"},
                {"Authorization": "Bearer " + OPS},
            ):
                res = client.get(path, headers=headers)
                assert res.status_code == 401 and res.headers["WWW-Authenticate"] == "Bearer"
                assert res.json()["error"]["code"] == "UNAUTHENTICATED"
                assert res.headers["Cache-Control"] == "no-store"
                assert OPS not in res.text
        assert calls == []


@pytest.mark.parametrize("bad", ["", "a" * 31, "🟠" * 32, " " * 32, "a" * 513])
def test_bad_token_fails_startup_without_echoing_secret(bad: str) -> None:
    with pytest.raises(ValueError) as error:
        create_app(ready=lambda: True, read_token=bad)
    assert not bad or bad not in str(error.value)


def test_separate_principals():
    with pytest.raises(ValueError, match="distinct"):
        create_app(ready=lambda: True, read_token=READ, ops_token=READ)


def test_latest_fixture_exact_decimal_and_utc_filter_order_and_missing() -> None:
    offset = timezone(timedelta(hours=3, minutes=30))
    app = create_app(
        ready=lambda: True,
        fixture_reader=lambda: [ROW],
        fixture_mode=True,
        read_token=READ,
        clock=lambda: NOW.astimezone(offset),
    )
    with TestClient(app) as client:
        res = client.get(
            "/v1/market/latest", params=[("assets", USD), ("assets", GOLD)], headers=HEADERS
        )
        assert res.status_code == 200
        assert res.headers["Cache-Control"] == "no-store"
        assert res.headers["X-Content-Type-Options"] == "nosniff"
        assert UUID(res.headers["X-Request-ID"]).version == 4
        payload = res.json()
        assert payload["server_time"] == "2026-01-05T10:30:00Z"
        assert payload["data_mode"] == "FIXTURE" and payload["mode"] == "COLLECT_ONLY"
        missing, quote = payload["items"]
        assert quote == {**ROW, "status": "FIXTURE", "age_seconds": 5}
        assert missing["asset_id"] == USD and missing["unit"] == "IRR_PER_USD"
        assert missing["status"] == "MISSING"
        assert all(
            missing[k] is None
            for k in (
                "price",
                "event_at",
                "available_at",
                "source_id",
                "age_seconds",
                "origin_kind",
            )
        )
        status = client.get("/v1/status", headers=HEADERS).json()
        assert status["source_degradation"] == ["FIXTURE_ONLY"]
        assert status["current_session"] == "UNKNOWN" and status["cadence_minutes"] is None


def test_collect_only_is_not_a_published_forecast_and_never_opens_fixture_reader() -> None:
    calls: list[int] = []

    def fixture_only() -> list[dict[str, str]]:
        calls.append(1)
        return [ROW]

    with TestClient(
        create_app(
            ready=lambda: True, read_token=READ, fixture_reader=fixture_only, clock=lambda: NOW
        )
    ) as client:
        market = client.get("/v1/market/latest", headers=HEADERS).json()
        assert market["data_mode"] == "AUTHENTIC" and len(market["items"]) == 4
        assert all(q["price"] is None and q["status"] == "MISSING" for q in market["items"])
        assert calls == []
        forecast = client.get("/v1/forecast/latest", headers=HEADERS).json()
        assert forecast["current_state"] == forecast["mode"] == "COLLECT_ONLY"
        assert forecast["forecast"] is forecast["expected_as_of"] is forecast["valid_until"] is None
        assert forecast["reason_codes"] == ["NO_APPROVED_MODEL"]
        assert "direction" not in forecast and "probabilities" not in forecast
        status = client.get("/v1/status", headers=HEADERS).json()
        assert status["source_degradation"] == ["NO_ADMITTED_SOURCE"]


@pytest.mark.parametrize(
    ("key", "invalid"),
    [
        ("price", 1.0),
        ("price", 1),
        ("price", "1e25"),
        ("price", "NaN"),
        ("price", "0"),
        ("price", "-1"),
        ("price", "0.00000000001"),
        ("asset_id", "GOLD_REF"),
        ("unit", "TMN_PER_GRAM"),
        ("source_id", "live:provider"),
        ("source_id", "https://private-url/?secret"),
        ("origin_kind", "OBSERVED"),
        ("event_at", "2026-01-05T10:31:00Z"),
        ("available_at", "2026-01-05T10:30:01Z"),
        ("event_at", "2026-01-05T10:29:55"),
        ("event_at", 1_767_609_000),
        ("extra_secret_key", "private-url"),
    ],
)
def test_invalid_or_unavailable_fixture_rows_fail_closed(key: str, invalid: object) -> None:
    with TestClient(
        create_app(
            ready=lambda: True,
            fixture_reader=lambda: [{**ROW, key: invalid}],
            fixture_mode=True,
            read_token=READ,
            clock=lambda: NOW,
        )
    ) as client:
        res = client.get("/v1/market/latest", headers=HEADERS)
        assert res.status_code == 503
        assert res.json()["error"]["code"] == "UNAVAILABLE" and "private-url" not in res.text


@pytest.mark.parametrize("rows", [[ROW, ROW], [ROW] * 5])
def test_ambiguous_latest_is_not_a_success(rows: list[dict[str, str]]) -> None:
    with TestClient(
        create_app(
            ready=lambda: True,
            fixture_reader=lambda: rows,
            fixture_mode=True,
            read_token=READ,
            clock=lambda: NOW,
        )
    ) as client:
        assert client.get("/v1/market/latest", headers=HEADERS).status_code == 503


def test_no_fixture_source_or_naive_clock_is_not_a_valid_snapshot() -> None:
    with TestClient(create_app(ready=lambda: True, read_token=READ, fixture_mode=True)) as c:
        for path in ("/health/ready", "/v1/status", "/v1/forecast/latest", "/v1/market/latest"):
            assert c.get(path, headers=HEADERS).status_code == 503
    with TestClient(
        create_app(ready=lambda: True, read_token=READ, clock=lambda: datetime(2026, 1, 1))
    ) as c:
        assert c.get("/v1/forecast/latest", headers=HEADERS).status_code == 503


@pytest.mark.parametrize(
    "query",
    [
        "assets=gold",
        "assets=",
        "unused=private-input",
        f"assets={GOLD}&assets={GOLD}",
        "&".join("assets=" + a.value for a in Asset) + "&assets=" + GOLD,
    ],
)
def test_query_validation_is_bounded_and_redacted(query: str) -> None:
    with TestClient(create_app(ready=lambda: True, read_token=READ)) as c:
        res = c.get("/v1/market/latest?" + query, headers=HEADERS)
        assert res.status_code == 422 and set(res.json()["error"]) == {
            "code",
            "message",
            "request_id",
            "details",
        }
        assert "private-input" not in res.text


def test_large_or_malformed_query_cannot_reach_storage() -> None:
    with TestClient(create_app(ready=lambda: True, read_token=READ)) as c:
        assert c.get("/v1/status?x=" + "z" * 2049, headers=HEADERS).status_code == 414
        assert c.get("/v1/status?x=%ff", headers=HEADERS).status_code == 400
        assert c.get("/v1/status?asset=USD_IRR_FREE", headers=HEADERS).status_code == 422


def test_rate_limit_per_verified_principal_with_monotonic_expiry() -> None:
    values = [10.0]
    with TestClient(
        create_app(
            ready=lambda: True,
            read_token=READ,
            ops_token=OPS,
            requests_per_minute=1,
            timer=lambda: values[0],
        )
    ) as c:
        assert c.get("/v1/status", headers=HEADERS).status_code == 200
        res = c.get("/v1/status", headers=HEADERS)
        assert res.status_code == 429 and res.headers["Retry-After"] == "60"
        assert c.get("/v1/status", headers={"Authorization": "Bearer " + OPS}).status_code == 200
        assert c.get("/health/ready").status_code == 200
        values[0] += 60
        assert c.get("/v1/status", headers=HEADERS).status_code == 200


def test_checked_in_openapi_describes_only_read_operations_and_real_auth() -> None:
    with TestClient(create_app(ready=lambda: True, read_token=READ)) as c:
        schema = c.get("/openapi.json", headers=HEADERS).json()
        expected = json.loads(files("deepnull.api").joinpath("openapi.v1.json").read_text())
        assert schema == expected
        assert all(set(methods) == {"get"} for methods in schema["paths"].values())
        for path in ("/v1/status", "/v1/market/latest", "/v1/forecast/latest"):
            assert schema["paths"][path]["get"]["security"] == [{"PrivateBearer": []}]
        for path in ("/health/live", "/health/ready"):
            assert "security" not in schema["paths"][path]["get"]
        assert c.post("/v1/status", headers=HEADERS).status_code == 405
        assert c.get("/v1/shell", headers=HEADERS).status_code == 404


def test_lifespan_disposes_resources() -> None:
    disposed: list[bool] = []
    with TestClient(create_app(ready=lambda: True, shutdown=lambda: disposed.append(True))) as c:
        assert c.get("/health/ready").status_code == 200
        assert disposed == []
    assert disposed == [True]


def test_ambiguous_authorization_rejected() -> None:
    with TestClient(create_app(ready=lambda: True, read_token=READ)) as client:
        response = client.get(
            "/v1/status",
            headers=[("Authorization", "Bearer " + READ), ("Authorization", "Bearer " + OPS)],
        )
        assert response.status_code == 401


def test_generic_error_is_redacted_and_health_keeps_serving(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def failure() -> datetime:
        raise RuntimeError("private-internal-example")

    with TestClient(create_app(ready=lambda: True, read_token=READ, clock=failure)) as client:
        response = client.get("/v1/status", headers=HEADERS)
        assert response.status_code == 500
        assert response.json()["error"]["request_id"] == response.headers["X-Request-ID"]
        assert (
            "private-internal-example" not in response.text
            and "private-internal-example" not in caplog.text
        )
        assert client.get("/health/live").status_code == 200
