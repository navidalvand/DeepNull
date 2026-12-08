#!/usr/bin/env python3
"""Bounded DeepNull loopback read-load QA. No traffic to remote hosts."""

import argparse
import asyncio
import json
import math
import os
import platform
import re
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, NoReturn
from uuid import UUID

import httpx

ROUTES: Final = ("/v1/status", "/v1/market/latest", "/v1/forecast/latest")
_MAX_BODY = 128 * 1024
_URL = re.compile(r"http://(127\.0\.0\.1|localhost|\[::1\]):([0-9]{1,5})/?")
_UTC_STAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)"
)
_ASSET_UNITS = {
    "GOLD_18K_IRR_PER_GRAM": "IRR_PER_GRAM",
    "USD_IRR_FREE": "IRR_PER_USD",
    "XAUUSD_USD_PER_TROY_OZ": "USD_PER_TROY_OZ",
    "USDT_IRR": "IRR_PER_USDT",
}
_QA_PRICE = re.compile(r"[0-9]{1,20}(?:\.[0-9]{1,10})?")
_FIXTURE_SOURCE = re.compile(r"fixture:[A-Za-z0-9_.:-]{1,88}")
_DETAIL: Final = "/v1/forecasts/{fixture_id}"


class LoadError(ValueError):
    """Fixed diagnostic. Never include request headers or server response text."""


def loopback_origin(value: str) -> str:
    matched = _URL.fullmatch(value)
    if matched is None:
        raise LoadError("use an explicit plaintext HTTP loopback origin with a port")
    host, port = matched.group(1), int(matched.group(2))
    if not 1024 <= port <= 65535:
        raise LoadError("port must be in the range 1024-65535")
    # Resolve localhost here, not through environment proxies, hosts files or DNS.
    return f"http://{'127.0.0.1' if host == 'localhost' else host}:{port}"


@dataclass(frozen=True, slots=True, kw_only=True)
class Plan:
    seconds: int = 600
    rps: int = 5
    workers: int = 10
    warmup_seconds: int = 10
    timeout_seconds: int = 2
    data_mode: str = "FIXTURE"
    detail_id: UUID | None = None

    def __post_init__(self) -> None:
        for value, lo, hi in (
            (self.seconds, 1, 600),
            (self.rps, 1, 5),
            (self.workers, 1, 10),
            (self.warmup_seconds, 0, 60),
            (self.timeout_seconds, 1, 3),
        ):
            if type(value) is not int or not lo <= value <= hi:
                raise LoadError(
                    "workload exceeds its fixed duration, aggregate rate, worker or timeout bound"
                )
        if self.data_mode not in {"FIXTURE", "AUTHENTIC"}:
            raise LoadError("explicit FIXTURE or AUTHENTIC mode required")
        if self.detail_id is not None and (
            self.data_mode != "FIXTURE"
            or not isinstance(self.detail_id, UUID)
            or self.detail_id.int == 0
        ):
            raise LoadError("detail replay requires an explicit synthetic fixture UUID")

    @property
    def routes(self) -> tuple[str, ...]:
        return (*ROUTES, _DETAIL) if self.detail_id is not None else ROUTES

    @property
    def full_latest_workload(self) -> bool:
        return (self.seconds, self.rps, self.workers) == (600, 5, 10) and self.warmup_seconds > 0


@dataclass(frozen=True, slots=True)
class Sample:
    route: str
    outcome: str
    status: int | None
    elapsed_ms: float | None


@dataclass(frozen=True, slots=True)
class Phase:
    samples: tuple[Sample, ...]
    elapsed_seconds: float
    peak_in_flight: int


async def _body(response: httpx.Response) -> bytes:
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise LoadError("unexpected content encoding")
    data = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=16_384):
        if len(data) + len(chunk) > _MAX_BODY:
            raise LoadError("response exceeds the body bound")
        data.extend(chunk)
    return bytes(data)


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise LoadError("duplicate response JSON fields")
    return fields


def _unknown_json_number(_: str) -> NoReturn:
    raise LoadError("non-finite response JSON number")


def _document(body: bytes) -> dict[str, object]:
    try:
        data = json.loads(
            body.decode("utf-8"),
            object_pairs_hook=_unique_fields,
            parse_constant=_unknown_json_number,
        )
    except (ValueError, RecursionError):
        raise LoadError("invalid response JSON") from None
    if not isinstance(data, dict):
        raise LoadError("response must be a JSON object")
    return data


def _expected_quote(item: object, *, fixture: bool) -> bool:
    if not isinstance(item, dict):
        return False
    asset = item.get("asset_id")
    if (
        not isinstance(asset, str)
        or asset not in _ASSET_UNITS
        or item.get("unit") != _ASSET_UNITS[asset]
    ):
        return False
    status = item.get("status")
    if status == "MISSING":
        return all(
            item.get(field) is None
            for field in (
                "origin_kind",
                "source_id",
                "price",
                "event_at",
                "available_at",
                "age_seconds",
            )
        )
    source, price = item.get("source_id"), item.get("price")
    if (
        not isinstance(source, str)
        or not isinstance(price, str)
        or _QA_PRICE.fullmatch(price) is None
        or not any(c in "123456789" for c in price)
    ):
        return False
    if fixture:
        return (
            status == "FIXTURE"
            and item.get("origin_kind") == "FIXTURE"
            and _FIXTURE_SOURCE.fullmatch(source) is not None
        )
    return (
        status in ("OBSERVED", "STALE")
        and item.get("origin_kind") == "OBSERVED"
        and not source.startswith("fixture:")
    )


def _expected_read(body: bytes, route: str, plan: Plan) -> bool:
    """Check fixed QA isolation markers, not the complete API payload schema."""
    data = _document(body)
    stamp = data.get("server_time")
    if (
        type(data.get("schema_version")) is not int
        or data["schema_version"] != 1
        or data.get("data_mode") != plan.data_mode
        or data.get("mode") != "COLLECT_ONLY"
        or not isinstance(stamp, str)
        or _UTC_STAMP.fullmatch(stamp) is None
    ):
        return False
    try:
        datetime.fromisoformat(stamp)
    except ValueError:
        return False
    if route == "/v1/status":
        return data.get("asset") == "GOLD_18K_IRR_PER_GRAM" and (
            plan.data_mode != "FIXTURE" or data.get("source_degradation") == ["FIXTURE_ONLY"]
        )
    if route == "/v1/market/latest":
        items = data.get("items")
        return (
            isinstance(items, list)
            and len(items) <= 4
            and all(_expected_quote(item, fixture=plan.data_mode == "FIXTURE") for item in items)
        )
    if route == "/v1/forecast/latest":
        return (
            "forecast" in data
            and data["forecast"] is None
            and data.get("current_state") == "COLLECT_ONLY"
        )
    detail = data.get("forecast")
    return (
        route == _DETAIL
        and plan.detail_id is not None
        and isinstance(detail, dict)
        and detail.get("forecast_id") == str(plan.detail_id)
        and detail.get("archive_cohort") == "FIXTURE"
        and detail.get("status") == "NO_SIGNAL"
        and "direction" in detail
        and detail["direction"] is None
        and detail.get("probabilities") is None
        and detail.get("confidence") is None
    )


async def _health(client: httpx.AsyncClient, timeout: int) -> None:
    try:
        for name in ("live", "ready"):
            async with (
                asyncio.timeout(timeout),
                client.stream("GET", f"/health/{name}") as response,
            ):
                if response.status_code != 200 or _document(await _body(response)) != {
                    "status": name
                }:
                    raise LoadError("loopback server did not pass DeepNull health preflight")
    except (httpx.RequestError, TimeoutError, LoadError):
        raise LoadError("loopback server did not pass DeepNull health preflight") from None


async def _sample(
    client: httpx.AsyncClient,
    route: str,
    plan: Plan,
    token: str,
    *,
    slot_ends_at: float | None = None,
) -> Sample:
    clock = asyncio.get_running_loop().time
    start = clock()
    if slot_ends_at is not None and start >= slot_ends_at:
        return Sample(route, "scheduler_missed", None, None)
    status = None
    try:
        path = route
        if route == _DETAIL:
            if plan.detail_id is None:
                raise LoadError("forecast detail requires a fixture UUID")
            path = f"/v1/forecasts/{plan.detail_id}"
        async with (
            asyncio.timeout(plan.timeout_seconds),
            client.stream("GET", path, headers={"Authorization": f"Bearer {token}"}) as response,
        ):
            status = response.status_code
            body = await _body(response)
            if status == 200 and (
                response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                != "application/json"
                or not _expected_read(body, route, plan)
            ):
                raise LoadError("response does not match expected DeepNull read envelope")
    except (httpx.TimeoutException, TimeoutError):
        outcome = "timeout"
    except httpx.RequestError:
        outcome = "transport_error"
    except LoadError:
        outcome = "invalid_response"
    else:
        outcome = "success" if status == 200 else "http_error"
    return Sample(route, outcome, status, (clock() - start) * 1000)


async def _sleep_until(deadline: float) -> None:
    clock = asyncio.get_running_loop().time
    while (remaining := deadline - clock()) > 0:
        # A timer can wake within the loop's clock resolution before its target.
        await asyncio.sleep(remaining)


async def _phase(client: httpx.AsyncClient, plan: Plan, token: str, seconds: int) -> Phase:
    if not seconds:
        return Phase((), 0.0, 0)
    loop = asyncio.get_running_loop()
    started = loop.time()
    interval = 1 / plan.rps
    completed: list[Sample] = []
    pending: set[asyncio.Task[Sample]] = set()
    peak = 0
    routes = plan.routes

    try:
        # Fixed, aggregate slots. Workers never multiply the requested req/s;
        # saturated or missed slots are recorded as errors instead of queued/bursting.
        for slot in range(plan.rps * seconds):
            deadline = started + slot * interval
            await _sleep_until(deadline)
            for item in tuple(pending):
                if item.done():
                    completed.append(item.result())
                    pending.remove(item)
            route = routes[slot % len(routes)]
            if loop.time() >= deadline + interval:
                completed.append(Sample(route, "scheduler_missed", None, None))
            elif len(pending) >= plan.workers:
                completed.append(Sample(route, "client_saturated", None, None))
            else:
                pending.add(
                    asyncio.create_task(
                        _sample(client, route, plan, token, slot_ends_at=deadline + interval)
                    )
                )
                peak = max(peak, len(pending))
        await _sleep_until(started + seconds)
        if pending:
            completed.extend(await asyncio.gather(*pending))
    finally:
        for task in pending:
            if not task.done():
                task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    return Phase(tuple(completed), loop.time() - started, peak)


def _percentiles(values: Sequence[float]) -> dict[str, float | None]:
    ranks = {"p50": 0.50, "p95": 0.95, "p99": 0.99, "max": 1.0}
    ordered = sorted(values)
    return {
        label: round(ordered[math.ceil(ratio * len(ordered)) - 1], 6) if ordered else None
        for label, ratio in ranks.items()
    }


def _metrics(samples: Sequence[Sample]) -> dict[str, object]:
    attempted = [s for s in samples if s.elapsed_ms is not None]
    latency = [s.elapsed_ms for s in attempted if s.elapsed_ms is not None]
    success = [
        s.elapsed_ms for s in attempted if s.outcome == "success" and s.elapsed_ms is not None
    ]
    n = len(samples)
    return {
        "scheduled": n,
        "attempted": len(attempted),
        "successes": len(success),
        "errors": n - len(success),
        "error_fraction": (n - len(success)) / n if n else None,
        "outcomes": dict(Counter(s.outcome for s in samples)),
        "http_statuses": dict(Counter(str(s.status) for s in samples if s.status is not None)),
        "successful_latency_ms": _percentiles(success),
        "all_attempt_latency_ms": _percentiles(latency),
    }


def _describe(phase: Phase, routes: tuple[str, ...] = ROUTES) -> dict[str, object]:
    return {
        "elapsed_seconds_with_drain": round(phase.elapsed_seconds, 6),
        "peak_in_flight": phase.peak_in_flight,
        "total": _metrics(phase.samples),
        "per_endpoint": {
            route: _metrics([s for s in phase.samples if s.route == route]) for route in routes
        },
    }


def _gate(plan: Plan, measured: Phase) -> tuple[str, str, int]:
    n = plan.rps * plan.seconds
    good = [
        s.elapsed_ms
        for s in measured.samples
        if s.outcome == "success" and s.elapsed_ms is not None
    ]
    failures = n - len(good)
    coherent = (
        math.isfinite(measured.elapsed_seconds)
        and measured.elapsed_seconds >= plan.seconds
        and len(measured.samples) == n
        and all(
            s.outcome != "invalid_response"
            and (s.elapsed_ms is None or (math.isfinite(s.elapsed_ms) and s.elapsed_ms >= 0))
            for s in measured.samples
        )
    )
    if not plan.full_latest_workload:
        passed = coherent and failures == 0
        return (
            "SMOKE_OK" if passed else "SMOKE_FAILED",
            "NOT_TESTED_FULL_WORKLOAD",
            int(not passed),
        )
    per_route_p95 = [
        _percentiles(
            [
                s.elapsed_ms
                for s in measured.samples
                if s.route == route and s.outcome == "success" and s.elapsed_ms is not None
            ]
        )["p95"]
        for route in plan.routes
    ]
    if (
        not coherent
        or any(s.elapsed_ms is None for s in measured.samples)
        or failures >= n * 0.01
        or any(p95 is None or p95 >= 250 for p95 in per_route_p95)
    ):
        return "FAIL", "FAILED_MEASURED_SUBSET", 1
    status = "PASS_FIXTURE_LATEST_AND_DETAIL" if plan.detail_id else "BLOCKED_DETAIL_NOT_MEASURED"
    return "PASS_MEASURED_SUBSET", status, 0


async def run(origin: str, plan: Plan, token: str) -> tuple[dict[str, object], int]:
    origin = loopback_origin(origin)
    if not 32 <= len(token) <= 512 or any(not 33 <= ord(c) <= 126 for c in token):
        raise LoadError("set a valid DEEPNULL_READ_TOKEN via the environment")
    started_at = datetime.now(UTC)
    limits = httpx.Limits(max_connections=plan.workers, max_keepalive_connections=plan.workers)
    async with httpx.AsyncClient(
        base_url=origin,
        follow_redirects=False,
        trust_env=False,
        timeout=plan.timeout_seconds,
        headers={"Accept-Encoding": "identity", "Accept": "application/json"},
        limits=limits,
    ) as client:
        await _health(client, plan.timeout_seconds)
        warmup = await _phase(client, plan, token, plan.warmup_seconds)
        measured = await _phase(client, plan, token, plan.seconds)
    result, gate, exit_code = _gate(plan, measured)
    return {
        "started_at_utc": started_at.isoformat(),
        "result": result,
        "nfr02": gate,
        "limitations": [
            "History and export are not measured; detail is measured only with an explicit fixture ID.",
            "One configured read principal; the production rate limit is not bypassed.",
            "This run measures the chosen local instance, not proof of hardware equivalence or fully warmed storage.",
        ],
        "environment": {
            "origin": origin,
            "transport": "loopback TCP HTTP",
            "system": platform.system(),
            "kernel": platform.release(),
            "machine": platform.machine(),
            "logical_cpus_reported": os.cpu_count(),
            "python": platform.python_version(),
            "httpx": httpx.__version__,
        },
        "workload": {
            "data_mode": plan.data_mode,
            "duration_seconds": plan.seconds,
            "requests_per_second_aggregate": plan.rps,
            "workers_maximum": plan.workers,
            "warmup_seconds": plan.warmup_seconds,
            "timeout_seconds": plan.timeout_seconds,
            "excluded_preflight_requests": 2,
            "routes": plan.routes,
        },
        "warmup": _describe(warmup, plan.routes),
        "measurement": _describe(measured, plan.routes),
    }, exit_code


def main(args: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url", required=True, help="Local DeepNull HTTP origin with explicit port"
    )
    parser.add_argument("--duration-seconds", type=int, default=600)
    parser.add_argument("--rps", type=int, default=5, help="Aggregate requests/sec, not per worker")
    parser.add_argument("--workers", type=int, default=10)
    parser.add_argument("--warmup-seconds", type=int, default=10)
    parser.add_argument("--timeout-seconds", type=int, default=2)
    parser.add_argument("--data-mode", choices=("FIXTURE", "AUTHENTIC"), default="FIXTURE")
    parser.add_argument("--fixture-detail-id", type=UUID, help="optional synthetic forecast ID")
    opts = parser.parse_args(args)
    try:
        plan = Plan(
            seconds=opts.duration_seconds,
            rps=opts.rps,
            workers=opts.workers,
            warmup_seconds=opts.warmup_seconds,
            timeout_seconds=opts.timeout_seconds,
            data_mode=opts.data_mode,
            detail_id=opts.fixture_detail_id,
        )
        report, result = asyncio.run(
            run(opts.base_url, plan, os.environ.get("DEEPNULL_READ_TOKEN", ""))
        )
    except LoadError as error:
        print(f"load check refused: {error}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return result


if __name__ == "__main__":
    raise SystemExit(main())
