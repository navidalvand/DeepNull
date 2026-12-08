"""Private operator metrics: only fixed process measurements, never provider metrics."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from typing import cast

import pytest
from fastapi.testclient import TestClient

from deepnull.api import main, ops_metrics
from deepnull.api.ops_metrics import ApiMetrics

OPS = "qa-ops-metrics-token-not-for-production"
READ = "qa-read-metrics-token-not-for-production"
HEADERS = {"Authorization": f"Bearer {OPS}"}
PATH = "/internal/metrics"
_DURATION = "deepnull_api_http_response_start_duration_seconds"
_BOUNDS = ("0.005", "0.010", "0.025", "0.050", "0.100", "0.250", "1.000", "5.000", "+Inf")


def _samples(rendered: str) -> dict[str, Decimal]:
    return {
        label: Decimal(value)
        for sample in rendered.splitlines()
        if not sample.startswith("#")
        for label, value in [sample.split()]
    }


def test_only_ops_token_can_read_the_bounded_plain_text() -> None:
    with TestClient(main.create_app(ready=lambda: True, read_token=READ, ops_token=OPS)) as c:
        for headers in ({}, {"Authorization": f"Bearer {READ}wrong-value"}):
            returned = c.get(PATH, headers=headers)
            assert returned.status_code == 401 and returned.headers["WWW-Authenticate"] == "Bearer"
            assert returned.headers["Cache-Control"] == "no-store"
        denied = c.get(PATH, headers={"Authorization": f"Bearer {READ}"})
        assert denied.status_code == 403 and denied.json()["error"]["code"] == "FORBIDDEN"
        result = c.get(PATH, headers=HEADERS)
        assert result.status_code == 200
        assert result.headers["Content-Type"] == "text/plain; version=0.0.4; charset=utf-8"
        assert result.headers["Cache-Control"] == "no-store"
        assert result.headers["X-Content-Type-Options"] == "nosniff"
        assert result.text.endswith("\n") and len(result.content) < 2500
        values = _samples(result.text)
        assert len(values) == 21 and values["deepnull_api_up"] == 1
        assert _bins(values)["+Inf"] == values[f"{_DURATION}_count"] == 3
        assert values['deepnull_api_http_responses_total{status_class="4xx"}'] == 3
        assert all(
            word not in result.text for word in (OPS, READ, "request_id", "provider=", "worker_")
        )


def test_query_params_and_mutating_methods_are_refused() -> None:
    with TestClient(main.create_app(ready=lambda: True, read_token=READ, ops_token=OPS)) as c:
        for suffix in ("?label=qa-secret", "?&&"):
            result = c.get(PATH + suffix, headers=HEADERS)
            assert result.status_code == 422 and "qa-secret" not in result.text
        assert c.get(PATH + "?label=qa-secret").status_code == 401
        assert c.post(PATH, headers=HEADERS).status_code == 405


def test_metrics_does_not_read_db_directly_or_synthesize_readiness() -> None:
    state = [True]
    calls: list[bool] = []
    tick = [1.0]

    def ready() -> bool:
        calls.append(state[0])
        return state[0]

    with TestClient(
        main.create_app(ready=ready, read_token=READ, ops_token=OPS, timer=lambda: tick[0])
    ) as c:
        response = c.get(PATH, headers=HEADERS)
        first = _samples(response.text)
        assert (
            not calls
            and first["deepnull_api_readiness_known"] == 0
            and first["deepnull_api_ready"] == 0
        )
        assert first["deepnull_api_degraded"] == 0
        assert c.get("/health/live").status_code == 200 and not calls
        assert c.get("/health/ready").status_code == 200
        after = _samples(c.get(PATH, headers=HEADERS).text)
        assert calls == [True]
        assert [
            after[k]
            for k in ("deepnull_api_readiness_known", "deepnull_api_ready", "deepnull_api_degraded")
        ] == [1, 1, 0]
        state[0] = False
        assert c.get("/health/ready").status_code == 503
        failed = c.get(PATH, headers=HEADERS)
        degraded = _samples(failed.text)
        assert failed.status_code == 200
        assert [
            degraded[k]
            for k in ("deepnull_api_readiness_known", "deepnull_api_ready", "deepnull_api_degraded")
        ] == [1, 0, 1]
        assert calls == [True, False]
        tick[0] += 30
        expired = _samples(c.get(PATH, headers=HEADERS).text)
        assert [
            expired[k]
            for k in ("deepnull_api_readiness_known", "deepnull_api_ready", "deepnull_api_degraded")
        ] == [0, 0, 0]
        assert calls == [True, False]


def test_dependency_is_cached_not_double_charged_and_metrics_counters_count_returned_status() -> (
    None
):
    clock = [10.0]
    with TestClient(
        main.create_app(
            ready=lambda: True,
            read_token=READ,
            ops_token=OPS,
            requests_per_minute=1,
            timer=lambda: clock[0],
        )
    ) as c:
        first = c.get(PATH, headers=HEADERS)
        second = c.get(PATH, headers=HEADERS)
        assert first.status_code == 200
        assert second.status_code == 429 and second.headers["Retry-After"] == "60"
        clock[0] += 60
        result = c.get(PATH, headers=HEADERS)
        values = _samples(result.text)
        assert values['deepnull_api_http_responses_total{status_class="2xx"}'] == 1
        assert values['deepnull_api_http_responses_total{status_class="4xx"}'] == 1


def test_fixture_not_ready_and_storage_error_text_are_never_metrics_labels() -> None:
    def bad() -> bool:
        raise OSError("qa-postgresql-dsn-as-secret")

    with TestClient(main.create_app(ready=bad, read_token=READ, ops_token=OPS)) as c:
        assert c.get("/v1/status", headers={"Authorization": f"Bearer {READ}"}).status_code == 503
        text = c.get(PATH, headers=HEADERS).text
        assert "qa-postgresql-dsn-as-secret" not in text
        assert _samples(text)["deepnull_api_degraded"] == 1
    with TestClient(
        main.create_app(
            ready=lambda: pytest.fail("Fixture DB must not be queried without a fixture port"),
            ops_token=OPS,
            fixture_mode=True,
        )
    ) as c:
        assert c.get("/health/ready").status_code == 503
        assert _samples(c.get(PATH, headers=HEADERS).text)["deepnull_api_ready"] == 0


def test_read_token_cannot_act_as_operator_when_operator_is_unconfigured() -> None:
    with TestClient(main.create_app(ready=lambda: True, read_token=READ)) as c:
        assert c.get(PATH, headers={"Authorization": f"Bearer {READ}"}).status_code == 403
        assert c.get(PATH, headers=HEADERS).status_code == 401


def test_metric_cardinality_is_fixed_under_concurrent_results() -> None:
    metrics = ApiMetrics()
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(metrics.record_response, [200, 302, 404, 503] * 100))
    metrics.record_response(699)
    rendered = _samples(metrics.exposition())
    for status in ("2xx", "3xx", "4xx", "5xx"):
        assert rendered[f'deepnull_api_http_responses_total{{status_class="{status}"}}'] == 100
    assert rendered['deepnull_api_http_responses_total{status_class="other"}'] == 1
    assert len(rendered) == 21
    assert all(value == 0 for value in _bins(rendered).values())
    assert rendered[f"{_DURATION}_count"] == rendered[f"{_DURATION}_sum"] == 0


def test_openapi_declares_operator_route_text_body_and_existing_bearer_auth() -> None:
    with TestClient(main.create_app(ready=lambda: True, ops_token=OPS)) as c:
        operation = c.get("/openapi.json", headers=HEADERS).json()["paths"][PATH]["get"]
    assert operation["security"] == [{"PrivateBearer": []}]
    assert operation["responses"]["200"]["content"]["text/plain"]["schema"]["type"] == "string"
    assert operation["responses"]["403"]
    assert "parameters" not in operation


def _bins(samples: dict[str, Decimal]) -> dict[str, Decimal]:
    return {bound: samples[f'{_DURATION}_bucket{{le="{bound}"}}'] for bound in _BOUNDS}


def test_exact_inclusive_thresholds_overflow_bucket_and_decimal_sum() -> None:
    metrics = ApiMetrics()
    elapsed = (0, 5_000_000, 5_000_001, 249_999_999, 250_000_000, 250_000_001, 5_000_000_001)
    for value in elapsed:
        metrics.record_response(200, elapsed_ns=value)
    text = metrics.exposition()
    assert f"# TYPE {_DURATION} histogram" in text
    assert "envelope seconds from entry until response headers are prepared" in text
    assert "excludes body flush and end-to-end/SLO timing" in text
    samples = _samples(text)
    assert tuple(_bins(samples).values()) == (2, 3, 3, 3, 3, 5, 6, 6, 7)
    assert samples[f"{_DURATION}_count"] == 7
    assert samples[f"{_DURATION}_sum"] == Decimal(sum(elapsed)) / 1_000_000_000


@pytest.mark.parametrize(
    "elapsed",
    [-1, 86_400_000_000_001, 1 << 256, True, 0.25, float("nan"), float("inf"), "250000000", None],
)
def test_invalid_duration_never_poison_histogram_or_response_counter(elapsed: object) -> None:
    metrics = ApiMetrics()
    metrics.record_response(404, elapsed_ns=cast(int | None, elapsed))
    parsed = _samples(metrics.exposition())
    assert parsed['deepnull_api_http_responses_total{status_class="4xx"}'] == 1
    assert parsed[f"{_DURATION}_count"] == parsed[f"{_DURATION}_sum"] == 0
    assert set(_bins(parsed).values()) == {0}


def test_response_histogram_and_status_counts_share_atomic_concurrent_snapshots() -> None:
    metrics = ApiMetrics()

    def record_or_scrape(index: int) -> dict[str, Decimal] | None:
        if index % 5 == 0:
            return _samples(metrics.exposition())
        metrics.record_response(200, elapsed_ns=250_000_000)
        return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        snapshots = [
            result for result in pool.map(record_or_scrape, range(800)) if result is not None
        ]
    snapshots.append(_samples(metrics.exposition()))
    assert snapshots[-1][f"{_DURATION}_count"] == 640
    for sample in snapshots:
        count = sample[f"{_DURATION}_count"]
        bins = _bins(sample)
        assert (
            count
            == bins["+Inf"]
            == bins["0.250"]
            == sample['deepnull_api_http_responses_total{status_class="2xx"}']
        )
        assert bins["0.100"] == 0 and sample[f"{_DURATION}_sum"] == count * Decimal("0.250")


def test_envelope_times_response_start_on_separate_monotonic_ns_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Auth/rate and readiness use their existing injected seconds clock, not this clock.
    ticks = iter((1, 5_000_001, 10, 250_000_010, 20, 250_000_021, 30, 40))
    monkeypatch.setattr(main, "monotonic_ns", lambda: next(ticks))
    rate_tick = [10.0]
    with TestClient(
        main.create_app(
            ready=lambda: True, ops_token=OPS, read_token=READ, timer=lambda: rate_tick[0]
        )
    ) as client:
        assert client.get("/health/live").status_code == 200
        assert (
            client.get("/v1/status", headers={"Authorization": f"Bearer {READ}"}).status_code == 200
        )
        assert client.get("/not-metrics-label/opaque-id?never=include").status_code == 404
        report = client.get(PATH, headers=HEADERS)
    samples = _samples(report.text)
    assert report.status_code == 200
    assert samples["deepnull_api_ready"] == 1 and rate_tick == [10.0]
    assert samples[f"{_DURATION}_count"] == 3  # current scrape is counted after its headers
    assert samples[f"{_DURATION}_sum"] == Decimal("0.505000001")
    assert _bins(samples)["0.250"] == 2 and _bins(samples)["+Inf"] == 3
    assert all(
        data not in report.text
        for data in ("/v1/status", "/not-metrics-label", "opaque-id", OPS, READ)
    )


def test_histogram_count_and_sum_freeze_together_at_exact_counter_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops_metrics, "_EXACT_FLOAT_MAX", 2)
    metrics = ApiMetrics()
    metrics.record_response(200, elapsed_ns=200_000_000)
    metrics.record_response(200, elapsed_ns=300_000_000)
    metrics.record_response(503, elapsed_ns=3_000_000_000)
    got = _samples(metrics.exposition())
    assert got[f"{_DURATION}_count"] == _bins(got)["+Inf"] == 2
    assert got[f"{_DURATION}_sum"] == Decimal("0.5")
    assert _bins(got)["0.250"] == 1
    assert got['deepnull_api_http_responses_total{status_class="5xx"}'] == 1
