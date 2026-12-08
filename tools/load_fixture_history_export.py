#!/usr/bin/env python3
"""Bounded loopback QA for DeepNull synthetic history and operator CSV.

Use a dedicated isolated fixture listener and two fixture-only short-lived
credentials. Plaintext HTTP cannot attest the peer identity across reconnects;
never place a production token in the fixture load environment.
"""

import argparse
import asyncio
import csv
import hashlib
import hmac
import io
import json
import math
import os
import platform
import re
import sys
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from typing import Final
from uuid import UUID

import httpx

from tools.load_read_api import (
    LoadError,
    Phase,
    Plan,
    Sample,
    _body,
    _describe,
    _health,
    _percentiles,
    loopback_origin,
)

HISTORY: Final = "/v1/forecasts"
EXPORT: Final = "/v1/exports/forecasts.csv"
ROUTES: Final = (HISTORY, EXPORT)
DEMO_FROM: Final = "2000-01-01T00:00:00Z"
DEMO_TO: Final = "2000-01-01T06:00:00Z"
_EXPECTED: Final = (
    ("2000-01-01T04:00:00Z", "RESOLVED", "100000.1250000000"),
    ("2000-01-01T02:00:00Z", "UNRESOLVED", None),
    ("2000-01-01T00:00:00Z", "PENDING", None),
)
_ASSET: Final = "GOLD_18K_IRR_PER_GRAM"
_POLICY: Final = "fixture-ledger-v1"
_UNIT: Final = "IRR_PER_GRAM"
_COLUMNS: Final = (
    "data_mode",
    "cohort",
    "forecast_id",
    "asset_id",
    "price_unit",
    "as_of_utc",
    "issued_at_utc",
    "target_at_utc",
    "status",
    "direction",
    "reason_codes",
    "reference_price_irr",
    "model_bundle",
    "feature_version",
    "calibration_version",
    "policy_version",
    "outcome_state",
    "outcome_revision",
    "outcome_resolved_at_utc",
    "actual_target_price_irr",
    "actual_direction",
    "actual_log_return",
    "source_rights_sha256",
)
_RIGHTS = re.compile(r"[a-f0-9]{64}")
_LOG_RETURN = re.compile(r"0\.[0-9]{1,32}")
_READ_TOKEN_ENV: Final = "DEEPNULL_FIXTURE_LOAD_READ_TOKEN"
_OPS_TOKEN_ENV: Final = "DEEPNULL_FIXTURE_LOAD_OPS_TOKEN"
with localcontext() as _context:
    _context.prec = 70
    _DEMO_LOG_RETURN: Final = float(
        (Decimal("100405.5000000000") / Decimal("100000.1250000000")).ln()
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class FixturePlan:
    fixture_id: UUID
    timing: Plan
    from_utc: str = DEMO_FROM
    to_utc: str = DEMO_TO

    def __post_init__(self) -> None:
        if (
            not isinstance(self.fixture_id, UUID)
            or self.fixture_id.int == 0
            or not isinstance(self.timing, Plan)
            or self.timing.data_mode != "FIXTURE"
            or self.timing.detail_id is not None
            or self.timing.seconds * self.timing.rps < len(ROUTES)
            or self.from_utc != DEMO_FROM
            or self.to_utc != DEMO_TO
        ):
            raise LoadError(
                "use the exact synthetic demo range, a seeded fixture UUID and both routes"
            )

    @property
    def query(self) -> dict[str, str]:
        return {"from": self.from_utc, "to": self.to_utc, "status": "NO_SIGNAL", "limit": "3"}


@dataclass(frozen=True, slots=True)
class _Row:
    fixture_id: UUID
    as_of: datetime
    issued_at: datetime
    target_at: datetime
    outcome: str
    reference_price: str | None


@dataclass(frozen=True, slots=True)
class _Pinned:
    rows: tuple[_Row, ...]
    csv_digest: bytes


def _timestamp(value: object) -> datetime:
    if isinstance(value, str) and 20 <= len(value) <= 27 and value.endswith("Z"):
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.isoformat().replace("+00:00", "Z") == value:
                return parsed
        except ValueError:
            pass
    raise LoadError("expected a canonical UTC fixture time")


def _uuid(value: object) -> UUID:
    if isinstance(value, str) and len(value) == 36:
        try:
            parsed = UUID(value)
            if parsed.int and str(parsed) == value:
                return parsed
        except ValueError:
            pass
    raise LoadError("invalid fixture row identifier")


def _strict_object(raw: bytes) -> dict[str, object]:
    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        output: dict[str, object] = {}
        for key, value in pairs:
            if key in output:
                raise LoadError("duplicate fixture JSON field")
            output[key] = value
        return output

    def no_constant(_: str) -> object:
        raise LoadError("non-finite fixture JSON number")

    try:
        value: object = json.loads(
            raw.decode("ascii"), object_pairs_hook=unique, parse_constant=no_constant
        )
    except (ValueError, RecursionError):
        raise LoadError("invalid bounded fixture JSON body") from None
    if not isinstance(value, dict):
        raise LoadError("fixture JSON body must be an object")
    return value


def _mode(body: dict[str, object], time_key: str) -> datetime:
    if (
        type(body.get("schema_version")) is not int
        or body["schema_version"] != 1
        or body.get("data_mode") != "FIXTURE"
        or body.get("mode") != "COLLECT_ONLY"
    ):
        raise LoadError("endpoint is not the expected protected FIXTURE/COLLECT_ONLY envelope")
    return _timestamp(body.get(time_key))


def _row(
    fixture_id: object,
    as_of: object,
    issued: object,
    target: object,
    state: object,
    price: object,
    expected: tuple[str, str, str | None],
) -> _Row:
    if (as_of, state, price) != expected:
        raise LoadError("archive row does not match the synthetic demo outcome and range")
    start, write, end = _timestamp(as_of), _timestamp(issued), _timestamp(target)
    if write < start or end - start != timedelta(minutes=60):
        raise LoadError("archive row does not match the synthetic demo horizon")
    return _Row(_uuid(fixture_id), start, write, end, expected[1], expected[2])


def _history(raw: bytes, plan: FixturePlan) -> tuple[_Row, ...]:
    body = _strict_object(raw)
    at = _mode(body, "generated_at")
    items = body.get("items")
    if (
        body.get("filters")
        != {
            "from": plan.from_utc,
            "to": plan.to_utc,
            "status": "NO_SIGNAL",
            "limit": 3,
            "bundle": None,
            "resolved_state": None,
        }
        or "next_cursor" not in body
        or body["next_cursor"] is not None
        or not isinstance(items, list)
        or len(items) != len(_EXPECTED)
    ):
        raise LoadError("archive history is not the bounded synthetic demo page")
    output = []
    for item, expected in zip(items, _EXPECTED, strict=True):
        if (
            not isinstance(item, dict)
            or item.get("archive_cohort") != "FIXTURE"
            or item.get("status") != "NO_SIGNAL"
            or item.get("asset_id") != _ASSET
            or item.get("unit") != _UNIT
            or item.get("grid_minutes") != 30
            or item.get("horizon_minutes") != 60
            or item.get("policy_version") != _POLICY
            or item.get("reason_codes") != ["NO_APPROVED_MODEL"]
            or any(
                item.get(k) is not None
                for k in (
                    "model_bundle",
                    "feature_version",
                    "calibration_version",
                    "direction",
                    "probabilities",
                    "confidence",
                )
            )
        ):
            raise LoadError("archive history unexpectedly exposes a non-fixture row or signal")
        observed = _row(
            item.get("forecast_id"),
            item.get("as_of"),
            item.get("issued_at"),
            item.get("target_at"),
            item.get("outcome_state"),
            item.get("reference_price_irr"),
            expected,
        )
        if observed.issued_at > at:
            raise LoadError("archive row was not available at the response cutoff")
        output.append(observed)
    ids = {row.fixture_id for row in output}
    if len(ids) != len(output) or plan.fixture_id not in ids:
        raise LoadError("seeded synthetic fixture UUID is missing from this archive page")
    return tuple(output)


def _csv(raw: bytes, expected_rows: tuple[_Row, ...], *, history_cutoff: datetime) -> None:
    try:
        records = list(csv.reader(io.StringIO(raw.decode("ascii"), newline=""), strict=True))
    except (UnicodeError, csv.Error):
        raise LoadError("invalid synthetic evidence CSV") from None
    if (
        len(records) != len(_EXPECTED) + 1
        or tuple(records[0]) != _COLUMNS
        or not raw.endswith(b"\r\n")
        or len(raw.splitlines()) != len(records)
    ):
        raise LoadError("synthetic evidence CSV has unexpected columns or row count")
    rights: str | None = None
    for values, expected, pinned in zip(records[1:], _EXPECTED, expected_rows, strict=True):
        if len(values) != len(_COLUMNS):
            raise LoadError("synthetic evidence CSV has an invalid row")
        row = dict(zip(_COLUMNS, values, strict=True))
        digest = row["source_rights_sha256"]
        if (
            row["data_mode"] != "FIXTURE"
            or row["cohort"] != "FIXTURE"
            or row["asset_id"] != _ASSET
            or row["price_unit"] != _UNIT
            or row["status"] != "NO_SIGNAL"
            or row["policy_version"] != _POLICY
            or row["reason_codes"] != "NO_APPROVED_MODEL"
            or any(
                row[k]
                for k in ("model_bundle", "feature_version", "calibration_version", "direction")
            )
            or _RIGHTS.fullmatch(digest) is None
            or (rights is not None and digest != rights)
        ):
            raise LoadError("synthetic evidence CSV includes non-fixture rows or signal metadata")
        rights = digest
        observed = _row(
            row["forecast_id"],
            row["as_of_utc"],
            row["issued_at_utc"],
            row["target_at_utc"],
            row["outcome_state"],
            row["reference_price_irr"] or None,
            expected,
        )
        if observed != pinned:
            raise LoadError("operator evidence CSV does not match the pinned reader history")
        target, actual, log_return = (
            row[k] for k in ("actual_target_price_irr", "actual_direction", "actual_log_return")
        )
        if observed.outcome == "PENDING":
            valid = not (
                target
                or actual
                or log_return
                or row["outcome_revision"]
                or row["outcome_resolved_at_utc"]
            )
        else:
            valid = (
                row["outcome_revision"] == "1"
                and observed.target_at
                <= _timestamp(row["outcome_resolved_at_utc"])
                <= history_cutoff
            )
            valid = valid and (
                (
                    target == "100405.5000000000"
                    and actual == "UP"
                    and _LOG_RETURN.fullmatch(log_return) is not None
                    and abs(float(log_return) - _DEMO_LOG_RETURN) <= math.ulp(_DEMO_LOG_RETURN)
                )
                if observed.outcome == "RESOLVED"
                else not (target or actual or log_return)
            )
        if not valid:
            raise LoadError(
                "operator evidence CSV does not match the exact synthetic outcome contract"
            )


def _headers(token: str | None, path: str) -> dict[str, str]:
    headers = {"Accept": "text/csv" if path == EXPORT else "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return headers


async def _response(
    client: httpx.AsyncClient, path: str, plan: FixturePlan, token: str | None
) -> tuple[int, bytes]:
    async with (
        asyncio.timeout(plan.timing.timeout_seconds),
        client.stream(
            "GET",
            path,
            params=plan.query if path in ROUTES else None,
            headers=_headers(token, path),
        ) as response,
    ):
        status = response.status_code
        if status != 200:
            return status, b""
        kind = "text/csv; charset=utf-8" if path == EXPORT else "application/json"
        if (
            response.headers.get("content-type", "").lower() != kind
            or response.headers.get("cache-control") != "no-store"
        ):
            raise LoadError("protected fixture response content type or cache policy disagrees")
        if (
            path == EXPORT
            and response.headers.get("content-disposition")
            != 'attachment; filename="deepnull-forecast-evidence.csv"'
        ):
            raise LoadError("operator response is not the expected protected CSV attachment")
        return status, await _body(response)


async def _preflight(client: httpx.AsyncClient, plan: FixturePlan, read: str, ops: str) -> _Pinned:
    await _health(client, plan.timing.timeout_seconds)
    try:
        status, raw = await _response(client, "/v1/status", plan, read)
        if status != 200:
            raise LoadError("fixture status preflight did not accept the read principal")
        status_doc = _strict_object(raw)
        _mode(status_doc, "server_time")
        if status_doc.get("asset") != _ASSET or status_doc.get("source_degradation") != [
            "FIXTURE_ONLY"
        ]:
            raise LoadError("fixture status does not show exclusive synthetic provenance")
        status, raw = await _response(client, HISTORY, plan, read)
        if status != 200:
            raise LoadError("fixture history preflight did not accept the read principal")
        rows = _history(raw, plan)
        history_cutoff = _mode(_strict_object(raw), "generated_at")
        if (await _response(client, EXPORT, plan, None))[0] != 401 or (
            await _response(client, EXPORT, plan, read)
        )[0] != 403:
            raise LoadError("operator CSV is not restricted to the separate operator role")
        status, raw = await _response(client, EXPORT, plan, ops)
        if status != 200:
            raise LoadError("fixture CSV preflight did not accept the operator principal")
        _csv(raw, rows, history_cutoff=history_cutoff)
        return _Pinned(rows, hashlib.sha256(raw).digest())
    except (httpx.RequestError, TimeoutError):
        raise LoadError("loopback fixture history/export preflight did not complete") from None


async def _measure(
    client: httpx.AsyncClient,
    path: str,
    plan: FixturePlan,
    token: str,
    pinned: _Pinned,
    ends_at: float,
    stopped: asyncio.Event | None = None,
) -> Sample:
    clock = asyncio.get_running_loop().time
    start = clock()
    if stopped is not None and stopped.is_set():
        return Sample(path, "suppressed_after_failed_read", None, None)
    if start >= ends_at:
        return Sample(path, "scheduler_missed", None, None)
    status = None
    try:
        status, body = await _response(client, path, plan, token)
        if status == 200 and (
            _history(body, plan) != pinned.rows
            if path == HISTORY
            else not hmac.compare_digest(hashlib.sha256(body).digest(), pinned.csv_digest)
        ):
            raise LoadError("measured fixture response changed from the pinned preflight")
    except (httpx.TimeoutException, TimeoutError):
        outcome = "timeout"
    except httpx.RequestError:
        outcome = "transport_error"
    except LoadError:
        outcome = "invalid_response"
    else:
        outcome = "success" if status == 200 else "http_error"
    if stopped is not None and outcome != "success":
        stopped.set()
    return Sample(path, outcome, status, (clock() - start) * 1000)


async def _pause_or_stop(seconds: float, stopped: asyncio.Event) -> None:
    if seconds > 0 and not stopped.is_set():
        with suppress(TimeoutError):
            await asyncio.wait_for(stopped.wait(), timeout=seconds)


async def _phase(
    client: httpx.AsyncClient,
    plan: FixturePlan,
    read: str,
    ops: str,
    pin: _Pinned,
    seconds: int,
    stopped: asyncio.Event,
) -> Phase:
    if not seconds:
        return Phase((), 0.0, 0)
    timing = plan.timing
    loop = asyncio.get_running_loop()
    started = loop.time()
    interval = 1 / timing.rps
    samples: list[Sample] = []
    pending: dict[asyncio.Task[Sample], str] = {}
    slots = timing.rps * seconds
    next_slot = peak = 0
    try:
        for slot in range(slots):
            deadline = started + slot * interval
            await _pause_or_stop(deadline - loop.time(), stopped)
            for task in tuple(pending):
                if task.done():
                    samples.append(task.result())
                    del pending[task]
            if stopped.is_set():
                break
            next_slot = slot + 1
            route = ROUTES[slot % len(ROUTES)]
            if loop.time() >= deadline + interval:
                samples.append(Sample(route, "scheduler_missed", None, None))
            elif len(pending) >= timing.workers:
                samples.append(Sample(route, "client_saturated", None, None))
            else:
                token = read if route == HISTORY else ops
                task = asyncio.create_task(
                    _measure(client, route, plan, token, pin, deadline + interval, stopped)
                )
                pending[task] = route
                peak = max(peak, len(pending))
        # A scheduler timer can resume fractionally early. Do not treat
        # dispatching the final slot as having completed the whole window.
        while not stopped.is_set() and (remaining := started + seconds - loop.time()) > 0:
            await _pause_or_stop(remaining, stopped)
        if stopped.is_set():
            for task in pending:
                if not task.done():
                    task.cancel()
        if pending:
            outcomes = await asyncio.gather(*pending, return_exceptions=True)
            for route, outcome in zip(pending.values(), outcomes, strict=True):
                if isinstance(outcome, asyncio.CancelledError):
                    samples.append(Sample(route, "cancelled_after_failed_read", None, None))
                elif isinstance(outcome, BaseException):
                    raise outcome
                else:
                    samples.append(outcome)
    finally:
        for task in pending:
            if not task.done():
                task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    samples.extend(
        Sample(ROUTES[slot % len(ROUTES)], "suppressed_after_failed_read", None, None)
        for slot in range(next_slot, slots)
    )
    return Phase(tuple(samples), loop.time() - started, peak)


def _gate(plan: FixturePlan, results: Phase, *, halted: bool) -> tuple[str, str, int]:
    good = [
        sample
        for sample in results.samples
        if sample.outcome == "success" and sample.elapsed_ms is not None
    ]
    expected = plan.timing.rps * plan.timing.seconds
    complete = (
        not halted
        and math.isfinite(results.elapsed_seconds)
        and results.elapsed_seconds >= plan.timing.seconds
        and len(results.samples) == expected
        and {sample.route for sample in good} == set(ROUTES)
    )
    failures = expected - len(good)
    if not plan.timing.full_latest_workload:
        passed = complete and failures == 0
        return (
            "SMOKE_OK" if passed else "SMOKE_FAILED",
            "NOT_TESTED_FULL_WORKLOAD",
            int(not passed),
        )
    # These are separately scoped engineering measurements, not NFR02 latest/detail.
    route_p95 = [
        _percentiles([s.elapsed_ms for s in good if s.route == route and s.elapsed_ms is not None])[
            "p95"
        ]
        for route in ROUTES
    ]
    passed = (
        complete
        and failures * 100 < expected
        and all(s.elapsed_ms is not None for s in results.samples)
        and all(p95 is not None and p95 < 250 for p95 in route_p95)
    )
    return (
        "PASS_MEASURED_FIXTURE_SUBSET" if passed else "FAIL",
        "HISTORY_AND_CSV_ONLY",
        int(not passed),
    )


async def run(origin: str, plan: FixturePlan, read: str, ops: str) -> tuple[dict[str, object], int]:
    origin = loopback_origin(origin)
    if any(
        not 32 <= len(token) <= 256 or any(not 33 <= ord(c) <= 126 for c in token)
        for token in (read, ops)
    ) or hmac.compare_digest(read, ops):
        raise LoadError(
            f"set distinct fixture-only {_READ_TOKEN_ENV} and {_OPS_TOKEN_ENV} via the environment"
        )
    started = datetime.now(UTC)
    limits = httpx.Limits(
        max_connections=plan.timing.workers, max_keepalive_connections=plan.timing.workers
    )
    async with httpx.AsyncClient(
        base_url=origin,
        trust_env=False,
        follow_redirects=False,
        timeout=plan.timing.timeout_seconds,
        headers={"Accept-Encoding": "identity"},
        limits=limits,
    ) as client:
        pin = await _preflight(client, plan, read, ops)
        stopped = asyncio.Event()
        warmup = await _phase(client, plan, read, ops, pin, plan.timing.warmup_seconds, stopped)
        measured = await _phase(client, plan, read, ops, pin, plan.timing.seconds, stopped)
    result, gate, exit_code = _gate(plan, measured, halted=stopped.is_set())
    return {
        "started_at_utc": started.isoformat(),
        "result": result,
        "halted_on_failed_fixture_read": stopped.is_set(),
        "history_export_load": gate,
        "nfr02": "SEPARATE_FIXTURE_HISTORY_EXPORT_ONLY",
        "limitations": [
            "No latest/detail, authentic data, production workload or deployment proof."
        ],
        "environment": {
            "origin": origin,
            "system": platform.system(),
            "kernel": platform.release(),
            "machine": platform.machine(),
            "logical_cpus_reported": os.cpu_count(),
            "python": platform.python_version(),
            "httpx": httpx.__version__,
        },
        "workload": {
            "data_mode": "FIXTURE",
            "fixture_id": str(plan.fixture_id),
            "from": plan.from_utc,
            "to": plan.to_utc,
            "duration_seconds": plan.timing.seconds,
            "requests_per_second_aggregate": plan.timing.rps,
            "workers_maximum": plan.timing.workers,
            "warmup_seconds": plan.timing.warmup_seconds,
            "timeout_seconds": plan.timing.timeout_seconds,
            "excluded_preflight_requests": 7,
            "routes": ROUTES,
        },
        "warmup": _describe(warmup, ROUTES),
        "measurement": _describe(measured, ROUTES),
    }, exit_code


def main(args: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url", required=True, help="loopback fixture HTTP origin with explicit port"
    )
    parser.add_argument(
        "--fixture-id",
        required=True,
        type=UUID,
        help="UUID returned by the isolated archive demo seed",
    )
    parser.add_argument(
        "--from-utc", default=DEMO_FROM, help="exact seeded demo inclusive UTC beginning"
    )
    parser.add_argument("--to-utc", default=DEMO_TO, help="exact seeded demo exclusive UTC ending")
    parser.add_argument("--duration-seconds", type=int, default=5)
    parser.add_argument(
        "--rps", type=int, default=2, help="aggregate history plus CSV requests per second"
    )
    parser.add_argument("--workers", type=int, default=10)
    parser.add_argument("--warmup-seconds", type=int, default=0)
    parser.add_argument("--timeout-seconds", type=int, default=2)
    opts = parser.parse_args(args)
    try:
        plan = FixturePlan(
            fixture_id=opts.fixture_id,
            from_utc=opts.from_utc,
            to_utc=opts.to_utc,
            timing=Plan(
                seconds=opts.duration_seconds,
                rps=opts.rps,
                workers=opts.workers,
                warmup_seconds=opts.warmup_seconds,
                timeout_seconds=opts.timeout_seconds,
            ),
        )
        report, result = asyncio.run(
            run(
                opts.base_url,
                plan,
                os.environ.get(_READ_TOKEN_ENV, ""),
                os.environ.get(_OPS_TOKEN_ENV, ""),
            )
        )
    except LoadError as error:
        print(f"fixture history/export load check refused: {error}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return result


if __name__ == "__main__":
    raise SystemExit(main())
