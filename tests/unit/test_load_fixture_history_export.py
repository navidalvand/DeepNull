"""Synthetic loopback history/export performance-tool contract; no real endpoints."""

import asyncio
import csv
import io
import json
from dataclasses import replace
from datetime import datetime, timedelta
from uuid import UUID

import httpx
import pytest

from tools import load_fixture_history_export as tool
from tools.load_read_api import LoadError, Phase, Plan, Sample

_READ = "synthetic-private-reader-token-for-loopback-only"
_OPS = "synthetic-private-operator-token-for-loopback-only"
_URL = "http://127.0.0.1:19871"
_IDS = [UUID(int=31), UUID(int=32), UUID(int=33)]
_NOW = "2026-12-08T22:04:00Z"
_ROWS = (
    ("2000-01-01T04:00:00Z", "RESOLVED", "100000.1250000000"),
    ("2000-01-01T02:00:00Z", "UNRESOLVED", None),
    ("2000-01-01T00:00:00Z", "PENDING", None),
)


def _plan(*, rps: int = 2, seconds: int = 1, workers: int = 3, warmup: int = 0) -> tool.FixturePlan:
    return tool.FixturePlan(
        fixture_id=_IDS[0],
        timing=Plan(seconds=seconds, rps=rps, workers=workers, warmup_seconds=warmup),
    )


def _z_plus_hour(value: str) -> str:
    return (datetime.fromisoformat(value) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")


def _history() -> dict[str, object]:
    page = []
    for (as_of, outcome, price), id_ in zip(_ROWS, _IDS, strict=True):
        page.append(
            {
                "forecast_id": str(id_),
                "asset_id": "GOLD_18K_IRR_PER_GRAM",
                "unit": "IRR_PER_GRAM",
                "as_of": as_of,
                "issued_at": _NOW,
                "target_at": _z_plus_hour(as_of),
                "grid_minutes": 30,
                "horizon_minutes": 60,
                "status": "NO_SIGNAL",
                "archive_cohort": "FIXTURE",
                "reference_price_irr": price,
                "outcome_state": outcome,
                "policy_version": "fixture-ledger-v1",
                "reason_codes": ["NO_APPROVED_MODEL"],
            }
        )
    return {
        "schema_version": 1,
        "data_mode": "FIXTURE",
        "mode": "COLLECT_ONLY",
        "generated_at": _NOW,
        "filters": {
            "from": tool.DEMO_FROM,
            "to": tool.DEMO_TO,
            "status": "NO_SIGNAL",
            "limit": 3,
            "bundle": None,
            "resolved_state": None,
        },
        "items": page,
        "next_cursor": None,
    }


def _csv(*, override: dict[str, str] | None = None) -> bytes:
    changes = override or {}
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=tool._COLUMNS)
    writer.writeheader()
    for index, ((as_of, state, reference), id_) in enumerate(zip(_ROWS, _IDS, strict=True)):
        row = {
            "data_mode": "FIXTURE",
            "cohort": "FIXTURE",
            "forecast_id": str(id_),
            "asset_id": "GOLD_18K_IRR_PER_GRAM",
            "price_unit": "IRR_PER_GRAM",
            "as_of_utc": as_of,
            "issued_at_utc": _NOW,
            "target_at_utc": _z_plus_hour(as_of),
            "status": "NO_SIGNAL",
            "reason_codes": "NO_APPROVED_MODEL",
            "reference_price_irr": reference or "",
            "policy_version": "fixture-ledger-v1",
            "outcome_state": state,
            "source_rights_sha256": "a" * 64,
        }
        if state != "PENDING":
            row |= {"outcome_revision": "1", "outcome_resolved_at_utc": _NOW}
        if state == "RESOLVED":
            row |= {
                "actual_target_price_irr": "100405.5000000000",
                "actual_direction": "UP",
                "actual_log_return": str(tool._DEMO_LOG_RETURN),
            }
        writer.writerow(row | (changes if index == 0 else {}))
    return stream.getvalue().encode("ascii")


def _response(req: httpx.Request) -> httpx.Response:
    path, token = req.url.path, req.headers.get("authorization")
    assert req.method == "GET" and req.url.host == "127.0.0.1"
    if path.startswith("/health/"):
        assert token is None
        return httpx.Response(200, json={"status": path.removeprefix("/health/")})
    if path == "/v1/status":
        assert token == "Bearer " + _READ
        return httpx.Response(
            200,
            json={
                "schema_version": 1,
                "data_mode": "FIXTURE",
                "mode": "COLLECT_ONLY",
                "server_time": _NOW,
                "asset": "GOLD_18K_IRR_PER_GRAM",
                "source_degradation": ["FIXTURE_ONLY"],
            },
            headers={"cache-control": "no-store"},
        )
    assert dict(req.url.params) == _plan().query
    if path == tool.HISTORY:
        assert token == "Bearer " + _READ
        return httpx.Response(200, json=_history(), headers={"cache-control": "no-store"})
    assert path == tool.EXPORT and req.headers["accept"] == "text/csv"
    if token != "Bearer " + _OPS:
        return httpx.Response(401 if token is None else 403)
    return httpx.Response(
        200,
        content=_csv(),
        headers={
            "content-type": "text/csv; charset=utf-8",
            "cache-control": "no-store",
            "content-disposition": 'attachment; filename="deepnull-forecast-evidence.csv"',
        },
    )


def test_exact_fixture_preflight_uses_separate_roles_and_never_uses_ops_for_history() -> None:
    calls: list[tuple[str, str | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.url.path, req.headers.get("authorization")))
        return _response(req)

    async def execute() -> tool._Pinned:
        async with httpx.AsyncClient(
            base_url=_URL, follow_redirects=False, transport=httpx.MockTransport(handler)
        ) as client:
            return await tool._preflight(client, _plan(), _READ, _OPS)

    pin = asyncio.run(execute())
    assert tuple(row.fixture_id for row in pin.rows) == tuple(_IDS)
    assert calls == [
        ("/health/live", None),
        ("/health/ready", None),
        ("/v1/status", "Bearer " + _READ),
        (tool.HISTORY, "Bearer " + _READ),
        (tool.EXPORT, None),
        (tool.EXPORT, "Bearer " + _READ),
        (tool.EXPORT, "Bearer " + _OPS),
    ]


@pytest.mark.parametrize(
    "failure",
    [
        "mode",
        "wrong-token",
        "wrong-cohort",
        "missing-id",
        "authless-export",
        "reader-export",
        "redirect",
    ],
)
def test_wrong_fixture_and_export_permissions_fail_before_operator_load(failure: str) -> None:
    calls: list[str] = []
    paths_ops: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        token = req.headers.get("authorization")
        calls.append(path)
        if token == "Bearer " + _OPS:
            paths_ops.append(path)
        if failure == "mode" and path == "/v1/status":
            return httpx.Response(
                200,
                json={
                    "schema_version": 1,
                    "data_mode": "AUTHENTIC",
                    "mode": "COLLECT_ONLY",
                    "server_time": _NOW,
                },
                headers={"cache-control": "no-store"},
            )
        if failure == "wrong-token" and path == "/v1/status":
            return httpx.Response(401)
        if failure == "wrong-cohort" and path == tool.HISTORY:
            page = _history()
            rows = page["items"]
            assert isinstance(rows, list)
            rows[0]["archive_cohort"] = "RESEARCH"
            return httpx.Response(200, json=page, headers={"cache-control": "no-store"})
        if failure == "authless-export" and path == tool.EXPORT and token is None:
            return httpx.Response(200)
        if failure == "reader-export" and path == tool.EXPORT and token == "Bearer " + _READ:
            return httpx.Response(200)
        if failure == "redirect" and path == tool.HISTORY:
            return httpx.Response(302, headers={"location": "https://example.invalid/never"})
        return _response(req)

    plan = replace(_plan(), fixture_id=UUID(int=999)) if failure == "missing-id" else _plan()

    async def execute() -> None:
        async with httpx.AsyncClient(
            base_url=_URL,
            trust_env=False,
            follow_redirects=False,
            transport=httpx.MockTransport(handler),
        ) as client:
            await tool._preflight(client, plan, _READ, _OPS)

    with pytest.raises(LoadError):
        asyncio.run(execute())
    assert not paths_ops
    assert set(calls) <= {"/health/live", "/health/ready", "/v1/status", tool.HISTORY, tool.EXPORT}


@pytest.mark.parametrize(
    "change",
    [
        {"cohort": "PUBLISHED"},
        {"data_mode": "AUTHENTIC"},
        {"forecast_id": str(UUID(int=100))},
        {"direction": "UP"},
        {"actual_target_price_irr": "50"},
        {"actual_log_return": "+formula"},
        {"actual_log_return": "0.999"},
        {"actual_log_return": "0.0"},
        {"outcome_resolved_at_utc": "2099-01-01T00:00:00Z"},
        {"source_rights_sha256": "b" * 64},
        {"outcome_state": "PENDING"},
    ],
)
def test_csv_validates_exact_history_cohort_and_synthetic_outcome(change: dict[str, str]) -> None:
    pinned = tool._history(json.dumps(_history()).encode(), _plan())
    with pytest.raises(LoadError):
        tool._csv(_csv(override=change), pinned, history_cutoff=datetime.fromisoformat(_NOW))


def test_duplicate_fixture_mode_json_cannot_be_used_as_preflight() -> None:
    with pytest.raises(LoadError, match="invalid bounded fixture JSON"):
        tool._strict_object(b'{"data_mode":"AUTHENTIC","data_mode":"FIXTURE"}')


def test_measured_body_drift_is_an_error_not_an_http_success() -> None:
    plan = _plan()
    old = tool._history(json.dumps(_history()).encode(), plan)
    import hashlib

    pin = tool._Pinned(old, hashlib.sha256(_csv()).digest())

    def handler(req: httpx.Request) -> httpx.Response:
        response = _response(req)
        return httpx.Response(
            200, content=response.content + b"unexpected suffix", headers=response.headers
        )

    async def execute() -> Sample:
        async with httpx.AsyncClient(
            base_url=_URL, transport=httpx.MockTransport(handler)
        ) as client:
            return await tool._measure(
                client, tool.EXPORT, plan, _OPS, pin, asyncio.get_running_loop().time() + 1
            )

    sample = asyncio.run(execute())
    assert sample.outcome == "invalid_response" and sample.status == 200


@pytest.mark.parametrize("mode", ["remote", "same-secret", "short-secret", "nonprintable"])
def test_no_client_opens_for_bad_origin_or_token_context(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda *_a, **_kw: pytest.fail("a client was allocated")
    )
    origin = "http://example.invalid:8000" if mode == "remote" else _URL
    ops = {"same-secret": _READ, "short-secret": "short", "nonprintable": _OPS + "\n"}.get(
        mode, _OPS
    )
    with pytest.raises(LoadError) as error:
        asyncio.run(tool.run(origin, _plan(), _READ, ops))
    assert _READ not in str(error.value) and _OPS not in str(error.value)


def test_full_load_threshold_is_separate_and_strictly_less_than_one_percent() -> None:
    plan = _plan(rps=5, seconds=600, workers=10, warmup=1)
    ok = [Sample(tool.ROUTES[i % 2], "success", 200, 80.0) for i in range(3000)]
    assert tool._gate(plan, Phase(tuple(ok), 600, 10), halted=False) == (
        "PASS_MEASURED_FIXTURE_SUBSET",
        "HISTORY_AND_CSV_ONLY",
        0,
    )
    wrong = tuple(replace(x, outcome="http_error", status=429) for x in ok[:30]) + tuple(ok[30:])
    assert tool._gate(plan, Phase(wrong, 600, 10), halted=False) == (
        "FAIL",
        "HISTORY_AND_CSV_ONLY",
        1,
    )
    at_p95_threshold = tuple(
        replace(x, elapsed_ms=250.0) if x.route == tool.EXPORT else x for x in ok
    )
    assert tool._gate(plan, Phase(at_p95_threshold, 600, 10), halted=False)[0] == "FAIL"


def test_cli_report_contains_no_credentials_or_response_body(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real_client = httpx.AsyncClient

    def isolated_client(**opts: object) -> httpx.AsyncClient:
        assert opts["follow_redirects"] is False and opts["trust_env"] is False
        return real_client(**opts, transport=httpx.MockTransport(_response))  # type: ignore[arg-type]

    monkeypatch.setattr(httpx, "AsyncClient", isolated_client)
    monkeypatch.setenv("DEEPNULL_FIXTURE_LOAD_READ_TOKEN", _READ)
    monkeypatch.setenv("DEEPNULL_FIXTURE_LOAD_OPS_TOKEN", _OPS)
    assert (
        tool.main(["--base-url", _URL, "--fixture-id", str(_IDS[0]), "--duration-seconds", "1"])
        == 0
    )
    capture = capsys.readouterr()
    result = json.loads(capture.out)
    assert (
        result["result"] == "SMOKE_OK"
        and result["history_export_load"] == "NOT_TESTED_FULL_WORKLOAD"
    )
    assert result["measurement"]["total"]["successes"] == 2
    assert set(result["measurement"]["per_endpoint"]) == set(tool.ROUTES)
    assert result["workload"]["excluded_preflight_requests"] == 7
    assert _READ not in capture.out and _OPS not in capture.out and "100000.125" not in capture.out
    assert not capture.err


def test_generic_service_tokens_are_not_accepted_as_load_credentials(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DEEPNULL_READ_TOKEN", _READ)
    monkeypatch.setenv("DEEPNULL_OPS_TOKEN", _OPS)
    monkeypatch.delenv("DEEPNULL_FIXTURE_LOAD_READ_TOKEN", raising=False)
    monkeypatch.delenv("DEEPNULL_FIXTURE_LOAD_OPS_TOKEN", raising=False)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda *_a, **_kw: pytest.fail("ordinary credentials reached a client"),
    )
    assert (
        tool.main(["--base-url", _URL, "--fixture-id", str(_IDS[0]), "--duration-seconds", "1"])
        == 2
    )
    got = capsys.readouterr()
    assert not got.out and "DEEPNULL_FIXTURE_LOAD_OPS_TOKEN" in got.err
    assert _READ not in got.err and _OPS not in got.err


@pytest.mark.parametrize("failure", ["history-drift", "export-auth"])
def test_no_further_ops_after_first_failed_attempt_and_warmup_halt_carries_forward(
    failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    history_n = ops_n = 0
    real_client = httpx.AsyncClient

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal history_n, ops_n
        if req.url.path == tool.HISTORY:
            history_n += 1
            if failure == "history-drift" and history_n == 2:
                payload = _history()
                payload["data_mode"] = "AUTHENTIC"
                return httpx.Response(200, json=payload, headers={"cache-control": "no-store"})
        if req.url.path == tool.EXPORT and req.headers.get("authorization") == "Bearer " + _OPS:
            ops_n += 1
            if failure == "export-auth" and ops_n == 2:
                return httpx.Response(403)
        return _response(req)

    def isolated_client(**opts: object) -> httpx.AsyncClient:
        return real_client(**opts, transport=httpx.MockTransport(handler))  # type: ignore[arg-type]

    monkeypatch.setattr(httpx, "AsyncClient", isolated_client)
    report, status = asyncio.run(tool.run(_URL, _plan(rps=5, seconds=1, warmup=1), _READ, _OPS))
    assert status == 1 and report["halted_on_failed_fixture_read"] is True
    assert report["measurement"]["total"]["attempted"] == 0  # type: ignore[index]
    assert report["measurement"]["total"]["outcomes"] == {"suppressed_after_failed_read": 5}  # type: ignore[index]
    assert (history_n, ops_n) == ((2, 1) if failure == "history-drift" else (2, 2))


@pytest.mark.parametrize("elapsed", [599.8, 600.0])
def test_last_corrupt_slot_with_every_request_attempted_cannot_pass_halted_gate(
    elapsed: float,
) -> None:
    plan = _plan(rps=5, seconds=600, workers=10, warmup=1)
    all_attempted = [Sample(tool.ROUTES[i % 2], "success", 200, 80.0) for i in range(3000)]
    all_attempted[-1] = replace(all_attempted[-1], outcome="invalid_response")
    # All route/timing/latency/aggregate budget checks previously allowed
    # one corrupted final CSV. The sticky safety halt is non-waivable.
    assert tool._gate(plan, Phase(tuple(all_attempted), elapsed, 10), halted=True) == (
        "FAIL",
        "HISTORY_AND_CSV_ONLY",
        1,
    )


@pytest.mark.parametrize("elapsed", [599.999999, float("nan"), float("inf")])
def test_full_load_requires_completed_finite_measured_window_even_with_all_successes(
    elapsed: float,
) -> None:
    plan = _plan(rps=5, seconds=600, workers=10, warmup=1)
    ok = tuple(Sample(tool.ROUTES[i % 2], "success", 200, 80.0) for i in range(3000))
    assert tool._gate(plan, Phase(ok, elapsed, 10), halted=False) == (
        "FAIL",
        "HISTORY_AND_CSV_ONLY",
        1,
    )
