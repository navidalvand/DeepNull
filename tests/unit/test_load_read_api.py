"""Loopback-only performance QA contract; never talks to an external service."""

import asyncio
import zlib
from dataclasses import replace
from typing import cast

import httpx
import pytest

from tools.load_read_api import (
    ROUTES,
    LoadError,
    Phase,
    Plan,
    Sample,
    _describe,
    _gate,
    _health,
    _phase,
    _sample,
    _sleep_until,
    loopback_origin,
    main,
)

_TOKEN = "private-synthetic-load-test-token-1234567890"
_BASE = "http://127.0.0.1:8000"


def _ok(route: str) -> httpx.Response:
    route_fields: dict[str, dict[str, object]] = {
        "/v1/status": {"asset": "GOLD_18K_IRR_PER_GRAM", "source_degradation": ["FIXTURE_ONLY"]},
        "/v1/forecast/latest": {"current_state": "COLLECT_ONLY", "forecast": None},
        "/v1/market/latest": {"items": []},
    }
    return httpx.Response(
        200,
        json={
            "schema_version": 1,
            "server_time": "2026-12-08T12:00:00Z",
            "data_mode": "FIXTURE",
            "mode": "COLLECT_ONLY",
            **route_fields[route],
        },
    )


@pytest.mark.parametrize(
    "untrusted",
    [
        "https://127.0.0.1:8000",
        "http://example.invalid:8000",
        "http://localhost.example.invalid:8000",
        "http://127.0.0.2:8000",
        "http://2130706433:8000",
        "http://127.0.0.1:80",
        "http://127.0.0.1:99999",
        "http://127.0.0.1:8000/health",
        "http://127.0.0.1:8000?target=example.invalid",
        "http://user:pass@127.0.0.1:8000",
        "http://127.0.0.1:8000#fragment",
        "http://[::ffff:127.0.0.1]:8000",
        "http://[::1]",
        "http://127.0.0.1:8000\n",
    ],
)
def test_origin_has_no_external_or_ambiguous_path(untrusted: str) -> None:
    with pytest.raises(LoadError):
        loopback_origin(untrusted)


def test_literal_localhost_and_ipv6_are_canonical() -> None:
    assert loopback_origin("http://localhost:8000/") == _BASE
    assert loopback_origin("http://[::1]:8000") == "http://[::1]:8000"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("workers", 11),
        ("rps", 6),
        ("rps", 0),
        ("seconds", 601),
        ("warmup_seconds", 61),
        ("timeout_seconds", 4),
        ("data_mode", "PUBLISHED"),
        ("workers", True),
    ],
)
def test_plan_has_hard_workload_bounds(key: str, value: object) -> None:
    with pytest.raises(LoadError):
        replace(Plan(), **{key: value})


def test_queue_saturation_is_counted_without_raising_the_request_rate() -> None:
    actual: list[str] = []
    concurrent = 0
    peak = 0

    async def transport(request: httpx.Request) -> httpx.Response:
        nonlocal concurrent, peak
        assert request.url.host == "127.0.0.1"
        assert request.headers["authorization"] == "Bearer " + _TOKEN
        actual.append(request.url.path)
        concurrent += 1
        peak = max(peak, concurrent)
        try:
            await asyncio.sleep(0.3)
            return _ok(request.url.path)
        finally:
            concurrent -= 1

    async def exercise() -> Phase:
        async with httpx.AsyncClient(
            base_url=_BASE, transport=httpx.MockTransport(transport)
        ) as client:
            return await _phase(client, Plan(seconds=1, warmup_seconds=0, workers=1), _TOKEN, 1)

    phase = asyncio.run(exercise())
    assert len(phase.samples) == 5
    totals = cast(dict[str, object], _describe(phase)["total"])
    assert totals["scheduled"] == 5
    assert totals["attempted"] == len(actual)
    assert 1 <= len(actual) < 5
    assert peak == phase.peak_in_flight == 1
    assert any(sample.outcome == "client_saturated" for sample in phase.samples)
    assert set(actual) <= set(ROUTES)
    assert phase.elapsed_seconds >= 1


def test_task_from_expired_slot_does_not_send() -> None:
    async def no_call(_: httpx.Request) -> httpx.Response:
        pytest.fail("stale schedule attempted an outbound read")

    async def exercise() -> Sample:
        async with httpx.AsyncClient(base_url=_BASE, transport=httpx.MockTransport(no_call)) as c:
            return await _sample(c, ROUTES[0], Plan(), _TOKEN, slot_ends_at=0)

    assert asyncio.run(exercise()).outcome == "scheduler_missed"


def test_rejections_timeouts_redirects_and_transport_failures_are_measured() -> None:
    replies = iter(
        [
            httpx.Response(429, json={"error": "limited"}),
            httpx.Response(503, json={"error": "not ready"}),
            httpx.Response(302, headers={"location": "https://example.invalid/never"}),
            httpx.Response(200, json={"message": "not the declared API"}),
            httpx.Response(
                200, headers={"content-encoding": "deflate"}, content=zlib.compress(b"no decode")
            ),
            httpx.Response(200, content=b"x" * (128 * 1024 + 1)),
            httpx.ReadTimeout("PRIVATE detail"),
            httpx.ConnectError("PRIVATE detail"),
        ]
    )

    async def transport(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "127.0.0.1"
        result = next(replies)
        if isinstance(result, httpx.RequestError):
            raise result
        return result

    async def exercise() -> list[Sample]:
        async with httpx.AsyncClient(
            base_url=_BASE, transport=httpx.MockTransport(transport), follow_redirects=False
        ) as client:
            return [await _sample(client, ROUTES[0], Plan(), _TOKEN) for _ in range(8)]

    samples = asyncio.run(exercise())
    assert [s.outcome for s in samples] == [
        "http_error",
        "http_error",
        "http_error",
        "invalid_response",
        "invalid_response",
        "invalid_response",
        "timeout",
        "transport_error",
    ]
    total = cast(dict[str, object], _describe(Phase(tuple(samples), 3.0, 1))["total"])
    assert total["http_statuses"] == {"429": 1, "503": 1, "302": 1, "200": 3}
    assert total["errors"] == 8
    assert total["error_fraction"] == 1.0
    assert cast(dict[str, object], total["successful_latency_ms"])["p95"] is None
    assert cast(dict[str, object], total["all_attempt_latency_ms"])["p95"] is not None
    assert "PRIVATE" not in repr(total)


@pytest.mark.parametrize(
    ("route", "patch"),
    [
        (ROUTES[0], {"mode": "PUBLISHED"}),
        (ROUTES[0], {"server_time": "2026-02-31T12:00:00Z"}),
        (ROUTES[0], {"server_time": "2026-12-08T12:00:00+03:30"}),
        (ROUTES[0], {"asset": None}),
        (ROUTES[0], {"source_degradation": []}),
        (ROUTES[1], {"items": None}),
        (ROUTES[1], {"items": [{"status": "FIXTURE", "origin_kind": "OBSERVED"}]}),
        (ROUTES[1], {"items": [{"status": "FIXTURE", "origin_kind": "FIXTURE"}]}),
        (
            ROUTES[1],
            {
                "items": [
                    {
                        "asset_id": "GOLD_18K_IRR_PER_GRAM",
                        "unit": "IRR_PER_GRAM",
                        "status": "MISSING",
                        "price": "11.01",
                        "source_id": "not-fixture",
                    }
                ]
            },
        ),
        (ROUTES[2], {"current_state": None}),
        (ROUTES[2], {"forecast": {"status": "SIGNAL"}}),
    ],
)
def test_http_200_with_wrong_fixture_provenance_is_not_success(
    route: str, patch: dict[str, object]
) -> None:
    async def verify() -> Sample:
        async with httpx.AsyncClient(
            base_url=_BASE,
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={**_ok(route).json(), **patch})
            ),
        ) as client:
            return await _sample(client, route, Plan(), _TOKEN)

    assert asyncio.run(verify()).outcome == "invalid_response"


def test_unauthenticated_health_checks_and_safe_error() -> None:
    paths = []

    async def transport(request: httpx.Request) -> httpx.Response:
        assert "authorization" not in request.headers
        paths.append(request.url.path)
        return httpx.Response(
            200, json={"status": "live" if request.url.path.endswith("live") else "wrong"}
        )

    async def exercise() -> None:
        async with httpx.AsyncClient(base_url=_BASE, transport=httpx.MockTransport(transport)) as c:
            with pytest.raises(LoadError, match="health preflight"):
                await _health(c, 1)

    asyncio.run(exercise())
    assert paths == ["/health/live", "/health/ready"]


def test_gates_keep_smoke_full_subset_read_detail_and_429_separate() -> None:
    def phase(n: int, bad: int = 0, latency: float = 245.0) -> Phase:
        x = tuple(
            Sample(
                ROUTES[i % len(ROUTES)],
                "http_error" if i < bad else "success",
                429 if i < bad else 200,
                latency,
            )
            for i in range(n)
        )
        return Phase(x, float(n), 7)

    assert _gate(Plan(seconds=1, rps=1), phase(1)) == ("SMOKE_OK", "NOT_TESTED_FULL_WORKLOAD", 0)
    assert _gate(Plan(seconds=1, rps=1), phase(1, 1))[0] == "SMOKE_FAILED"
    assert _gate(Plan(), phase(3000, 29)) == (
        "PASS_MEASURED_SUBSET",
        "BLOCKED_DETAIL_NOT_MEASURED",
        0,
    )
    assert _gate(Plan(), phase(3000, 30)) == ("FAIL", "FAILED_MEASURED_SUBSET", 1)
    assert _gate(Plan(), phase(3000, latency=250)) == ("FAIL", "FAILED_MEASURED_SUBSET", 1)
    assert _gate(Plan(), phase(2999))[0] == "FAIL"
    missed = replace(
        phase(3000),
        samples=(Sample(ROUTES[0], "scheduler_missed", None, None), *phase(2999).samples),
    )
    assert _gate(Plan(), missed)[0] == "FAIL"


def test_early_scheduler_wakeup_is_rechecked_before_sampling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def exercise() -> None:
        plan_clock = iter((0.25, 0.75, 1.0))
        loop = asyncio.get_running_loop()

        async def pretend_sleep(delay: float) -> None:
            sleeps.append(delay)

        with monkeypatch.context() as test:
            test.setattr(loop, "time", lambda: next(plan_clock))
            test.setattr(asyncio, "sleep", pretend_sleep)
            await _sleep_until(1.0)

    asyncio.run(exercise())
    assert sleeps == [0.75, 0.25]


@pytest.mark.parametrize("elapsed", [599.999, float("nan"), float("inf")])
def test_full_load_requires_the_complete_finite_measurement_window(elapsed: float) -> None:
    samples = tuple(Sample(ROUTES[i % len(ROUTES)], "success", 200, 1.0) for i in range(3000))
    assert _gate(Plan(), Phase(samples, elapsed, 2)) == ("FAIL", "FAILED_MEASURED_SUBSET", 1)


def test_full_load_refuses_invalid_fixture_response_even_below_error_threshold() -> None:
    samples = tuple(Sample(ROUTES[i % len(ROUTES)], "success", 200, 1.0) for i in range(3000))
    invalid = (*samples[:-1], Sample(samples[-1].route, "invalid_response", 200, 1.0))
    assert _gate(Plan(), Phase(invalid, 600.0, 2))[0] == "FAIL"


@pytest.mark.parametrize("latency", [-0.001, float("nan"), float("inf")])
def test_smoke_refuses_invalid_observed_latency(latency: float) -> None:
    samples = (Sample(ROUTES[0], "success", 200, latency),)
    assert _gate(Plan(seconds=1, rps=1), Phase(samples, 1.0, 1))[0] == "SMOKE_FAILED"


def test_cli_refuses_missing_token_without_disclosing_value(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DEEPNULL_READ_TOKEN", raising=False)
    assert main(["--base-url", _BASE, "--duration-seconds", "1"]) == 2
    assert "DEEPNULL_READ_TOKEN" in capsys.readouterr().err


@pytest.mark.parametrize("data_mode", ["AUTHENTIC", "PUBLISHED"])
def test_forecast_detail_load_is_fixture_only(data_mode: str) -> None:
    from uuid import UUID

    with pytest.raises(LoadError):
        Plan(data_mode=data_mode, detail_id=UUID(int=42))


@pytest.mark.parametrize("probabilities", [None, {"up": 0.9}])
def test_fixture_detail_uses_only_exact_relative_path_and_reports_no_record_id(
    probabilities: dict[str, float] | None,
) -> None:
    from uuid import UUID

    from tools.load_read_api import _DETAIL

    identifier = UUID(int=42)
    plan = Plan(detail_id=identifier)
    actual: list[str] = []

    def transport(request: httpx.Request) -> httpx.Response:
        actual.append(request.url.path)
        return httpx.Response(
            200,
            json={
                "schema_version": 1,
                "mode": "COLLECT_ONLY",
                "server_time": "2000-01-01T00:00:00Z",
                "data_mode": "FIXTURE",
                "forecast": {
                    "forecast_id": str(identifier),
                    "archive_cohort": "FIXTURE",
                    "status": "NO_SIGNAL",
                    "direction": None,
                    "probabilities": probabilities,
                },
            },
        )

    async def verify() -> Sample:
        async with httpx.AsyncClient(
            base_url=_BASE, transport=httpx.MockTransport(transport)
        ) as client:
            return await _sample(client, _DETAIL, plan, _TOKEN)

    sample = asyncio.run(verify())
    assert sample.outcome == ("success" if probabilities is None else "invalid_response")
    assert sample.route == _DETAIL and str(identifier) not in sample.route
    assert actual == [f"/v1/forecasts/{identifier}"] and plan.routes[-1] == _DETAIL
