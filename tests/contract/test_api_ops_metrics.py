"""Private operator metrics: only fixed process measurements, never provider metrics."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from deepnull.api import main
from deepnull.api.ops_metrics import ApiMetrics

OPS = "qa-ops-metrics-token-not-for-production"
READ = "qa-read-metrics-token-not-for-production"
HEADERS = {"Authorization": f"Bearer {OPS}"}
PATH = "/internal/metrics"


def _samples(rendered: str) -> dict[str, int]:
    return {
        label: int(value)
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
        assert result.text.endswith("\n") and len(result.content) < 2048
        values = _samples(result.text)
        assert len(values) == 10 and values["deepnull_api_up"] == 1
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
    assert len(rendered) == 10


def test_openapi_declares_operator_route_text_body_and_existing_bearer_auth() -> None:
    with TestClient(main.create_app(ready=lambda: True, ops_token=OPS)) as c:
        operation = c.get("/openapi.json", headers=HEADERS).json()["paths"][PATH]["get"]
    assert operation["security"] == [{"PrivateBearer": []}]
    assert operation["responses"]["200"]["content"]["text/plain"]["schema"]["type"] == "string"
    assert operation["responses"]["403"]
    assert "parameters" not in operation
