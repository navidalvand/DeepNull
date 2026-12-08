"""Deterministic private fixture soak tests; real TCP only on numeric loopback."""

import asyncio
import json
import os
import stat
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

import pytest

from tools.soak_fixture import (
    ASSET,
    MAX_BODY,
    PATHS,
    ROUTES,
    Memory,
    Plan,
    Read,
    SoakError,
    Target,
    _body_headers,
    _matches,
    _read,
    main,
    run,
)

_UUID = UUID("52525b60-ad41-4f66-9a05-075bcca7bffc")
_TOKEN = "synthetic-private-read-token-not-a-credential"
_TARGET = Target.parse("http://localhost:18000/")
_ENVELOPE = {
    "schema_version": 1,
    "server_time": "2026-12-08T12:00:00Z",
    "data_mode": "FIXTURE",
    "mode": "COLLECT_ONLY",
}


def _json(route: str) -> dict[str, object]:
    if route in {"live", "ready"}:
        return {"status": route}
    specific: dict[str, dict[str, object]] = {
        "status": {"asset": ASSET, "source_degradation": ["FIXTURE_ONLY"], "last_forecast": None},
        "latest": {
            "current_state": "COLLECT_ONLY",
            "reason_codes": ["NO_APPROVED_MODEL"],
            "forecast": None,
            "expected_as_of": None,
            "valid_until": None,
        },
        "market": {"items": [{"status": "FIXTURE", "origin_kind": "FIXTURE"}]},
        "detail": {
            "forecast": {
                "forecast_id": str(_UUID),
                "status": "NO_SIGNAL",
                "direction": None,
                "probabilities": None,
                "confidence": None,
                "model_bundle": None,
                "feature_version": None,
                "calibration_version": None,
                "archive_cohort": "FIXTURE",
                "reason_codes": ["NO_APPROVED_MODEL"],
            },
        },
    }
    return {**_ENVELOPE, **specific[route]}


def _wire(data: bytes, *, status: int = 200, extra: bytes = b"") -> bytes:
    return (
        f"HTTP/1.1 {status} x\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(data)}\r\n".encode("ascii")
        + extra
        + b"\r\n"
        + data
    )


def _records(file: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in file.read_text().splitlines()]


def _proc_entry(base: Path, pid: int, parent: int, start: int, rss: int) -> None:
    root = base / str(pid)
    root.mkdir(exist_ok=True)
    fields = ["S", str(parent), *["0"] * 17, str(start), "0", str(rss)]
    (root / "stat").write_text(f"{pid} (read ) fixture name) " + " ".join(fields))


@pytest.mark.parametrize(
    "url",
    [
        "http://remote.example:18000",
        "http://127.1:18000",
        "http://127.0.0.2:18000",
        "http://localhost.remote.example:18000",
        "http://[::ffff:127.0.0.1]:18000",
        "http://localhost:18000?query=1",
        "http://localhost:18000/route",
        "https://localhost:18000",
        "http://me:secret@localhost:18000",
        "http://localhost:99999",
        "http://localhost:80",
        "http://localhost:18000\n",
    ],
)
def test_only_numeric_loopback_origin_is_allowed(url: str) -> None:
    with pytest.raises(SoakError, match="explicit HTTP loopback"):
        Target.parse(url)


def test_exact_workload_has_no_implicit_long_run() -> None:
    assert Target("127.0.0.1", 18000) == _TARGET
    assert Target.parse("http://[::1]:18000") == Target("::1", 18000)
    assert Plan("smoke", 60, _UUID).ticks == 1
    assert Plan("24h", 60, _UUID, (200,)).ticks == 1440
    assert Plan("24h", 30, _UUID, (200,)).ticks == 2880
    assert Plan("24h", 30, _UUID, (200,)).seconds == 86400
    with pytest.raises(SoakError, match="root PIDs"):
        Plan("24h", 30, _UUID)
    with pytest.raises(SoakError, match="root PIDs"):
        Plan("24h", 30, _UUID, (200, 200))
    with pytest.raises(SoakError):
        Plan("24h", 4, _UUID, (200,))


@pytest.mark.parametrize("route", ROUTES)
def test_fixture_read_matches_its_exact_contract(route: str) -> None:
    assert _matches(route, _json(route), _UUID) == "OK"


@pytest.mark.parametrize(
    ("route", "changes", "outcome"),
    [
        ("live", {"status": "ready"}, "INVALID_RESPONSE"),
        ("status", {"data_mode": "AUTHENTIC"}, "UNSAFE_MODE_OR_SIGNAL"),
        ("status", {"mode": "PUBLISHED"}, "UNSAFE_MODE_OR_SIGNAL"),
        ("status", {"last_forecast": {}}, "UNSAFE_MODE_OR_SIGNAL"),
        ("status", {"source_degradation": []}, "UNSAFE_MODE_OR_SIGNAL"),
        ("status", {"schema_version": True}, "INVALID_RESPONSE"),
        ("status", {"server_time": "2026-12-08T12:00:00+02:00"}, "INVALID_RESPONSE"),
        ("status", {"server_time": "invalid"}, "INVALID_RESPONSE"),
        ("latest", {"forecast": {"status": "SIGNAL"}}, "UNSAFE_MODE_OR_SIGNAL"),
        ("latest", {"reason_codes": []}, "UNSAFE_MODE_OR_SIGNAL"),
        ("market", {"items": []}, "UNSAFE_MODE_OR_SIGNAL"),
        (
            "market",
            {"items": [{"status": "LIVE", "origin_kind": "OBSERVED"}]},
            "UNSAFE_MODE_OR_SIGNAL",
        ),
        ("market", {"items": [{"status": "MISSING", "price": None, "origin_kind": None}]}, "OK"),
        (
            "detail",
            {"forecast": {"forecast_id": "wrong", "status": "NO_SIGNAL"}},
            "UNSAFE_MODE_OR_SIGNAL",
        ),
        (
            "detail",
            {"forecast": {"forecast_id": str(_UUID), "status": "SIGNAL"}},
            "UNSAFE_MODE_OR_SIGNAL",
        ),
    ],
)
def test_checks_block_real_data_or_active_signals(
    route: str, changes: dict[str, object], outcome: str
) -> None:
    assert _matches(route, {**_json(route), **changes}, _UUID) == outcome


@pytest.mark.parametrize(
    "bad",
    [
        {"archive_cohort": "PUBLISHED"},
        {"probabilities": {"UP": 1, "FLAT": 0, "DOWN": 0}},
        {"model_bundle": "unexpected-bundle"},
        {"confidence": 1},
        {"reason_codes": ["LOW_CONFIDENCE"]},
    ],
)
def test_correct_fixture_id_cannot_hide_crossed_or_issued_detail(bad: dict[str, object]) -> None:
    data = _json("detail")
    forecast = data["forecast"]
    assert isinstance(forecast, dict)
    data["forecast"] = {**forecast, **bad}
    assert _matches("detail", data, _UUID) == "UNSAFE_MODE_OR_SIGNAL"


@pytest.mark.parametrize(
    "bad",
    [
        b"HTTP/2 200 OK\r\n\r\n",
        b"HTTP/1.1 200 OK\r\n\r\n",
        _wire(b"{}", extra=b"Content-Length: 2\r\n").split(b"\r\n\r\n")[0] + b"\r\n\r\n",
        _wire(b"{}", extra=b"Transfer-Encoding: chunked\r\n").split(b"\r\n\r\n")[0] + b"\r\n\r\n",
        _wire(b"{}", extra=b"Content-Encoding: gzip\r\n").split(b"\r\n\r\n")[0] + b"\r\n\r\n",
        f"HTTP/1.1 200 OK\r\nContent-Length: {MAX_BODY + 1}\r\nContent-Type: application/json\r\n\r\n".encode(),
    ],
)
def test_unbounded_or_ambiguous_success_response_is_rejected(bad: bytes) -> None:
    with pytest.raises(ValueError):
        _body_headers(bad)


def test_process_scope_deduplicates_roots_and_blocks_reused_or_missing_pid(tmp_path: Path) -> None:
    _proc_entry(tmp_path, 200, 1, 2000, 25)
    _proc_entry(tmp_path, 201, 200, 2100, 11)
    memory = Memory((200, 201), proc=tmp_path)
    assert memory.sample() == {
        "status": "SAMPLED",
        "rss_bytes": 36 * os.sysconf("SC_PAGE_SIZE"),
        "processes": 2,
        "unreadable_proc_stats": 0,
    }
    _proc_entry(tmp_path, 201, 200, 9000, 40)
    assert memory.sample()["rss_bytes"] is None
    assert memory.sample()["status"] == "INCOMPLETE"
    with pytest.raises(SoakError, match="cannot sample"):
        Memory((999,), proc=tmp_path)
    assert Memory(()).sample()["rss_bytes"] is None


def test_only_selected_tree_rss_is_reported_with_unreadable_stats_count(tmp_path: Path) -> None:
    _proc_entry(tmp_path, 200, 1, 2000, 25)
    _proc_entry(tmp_path, 201, 1, 2000, 25)  # unrelated/reparented, not counted
    (tmp_path / "202").mkdir()  # stat disappeared in the snapshot
    memory = Memory((200,), proc=tmp_path)
    assert memory.sample() == {
        "status": "SAMPLED",
        "rss_bytes": 25 * os.sysconf("SC_PAGE_SIZE"),
        "processes": 1,
        "unreadable_proc_stats": 1,
    }


@pytest.mark.parametrize(
    ("host", "port"),
    [("203.0.113.1", 18000), ("localhost", 18000), ("127.0.0.1", True), ("::1", 443)],
)
def test_direct_programmatic_target_cannot_bypass_loopback_validation(host: str, port: int) -> None:
    with pytest.raises(SoakError, match="explicit HTTP loopback"):
        Target(host, port)


def _tcp_workload(evidence: Path, make_response: Callable[[str], bytes]) -> tuple[int, list[str]]:
    async def workload() -> tuple[int, list[str]]:
        called: list[str] = []

        async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            request = await reader.readuntil(b"\r\n\r\n")
            method, path, version = request.splitlines()[0].decode().split(" ")
            assert method == "GET" and version == "HTTP/1.1"
            allowed_paths = [item.format(fixture_id=_UUID) for item in PATHS]
            route = ROUTES[allowed_paths.index(path)]  # Reject any discovered/redirect path.
            assert (f"Bearer {_TOKEN}".encode() in request) == (route not in {"live", "ready"})
            called.append(route)
            writer.write(make_response(route))
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            with evidence.open("w") as output:
                code = await run(
                    Target("127.0.0.1", port), Plan("smoke", 60, _UUID), _TOKEN, Memory(()), output
                )
        return code, called

    return asyncio.run(workload())


def test_real_local_read_smoke_records_latency_without_passing_soak(tmp_path: Path) -> None:
    evidence = tmp_path / "smoke.jsonl"
    code, called = _tcp_workload(evidence, lambda route: _wire(json.dumps(_json(route)).encode()))
    begin, sample, end = _records(evidence)
    assert code == 0 and called == list(ROUTES)
    assert begin["state"] == "IN_PROGRESS" and sample["tick_ok"]
    assert end["state"] == "SMOKE_OK" and end["sampled_read_availability"] == 1
    assert end["nfr03_certified"] is False and end["nfr04_certified"] is False
    assert end["sampled_peak_tree_rss_bytes"] is None
    assert "p95" in end["attempt_latency_ms"]["detail"]  # type: ignore[index]
    assert _TOKEN not in evidence.read_text() and ASSET not in evidence.read_text()


def test_wrong_mode_stops_after_first_auth_guard(tmp_path: Path) -> None:
    evidence = tmp_path / "refused.jsonl"

    def reply(route: str) -> bytes:
        data = _json(route)
        if route == "status":
            data["data_mode"] = "AUTHENTIC"
        return _wire(json.dumps(data).encode())

    code, called = _tcp_workload(evidence, reply)
    assert code == 1 and called == ["live", "ready", "status"]
    assert _records(evidence)[-1]["state"] == "ABORTED_UNSAFE"


def test_readiness_unavailable_is_counted_and_no_private_read_is_attempted(tmp_path: Path) -> None:
    evidence = tmp_path / "unavailable.jsonl"

    def reply(route: str) -> bytes:
        if route == "ready":
            return _wire(b"do not log", status=503)
        return _wire(json.dumps(_json(route)).encode())

    code, called = _tcp_workload(evidence, reply)
    assert code == 1 and called == ["live", "ready"]
    end = _records(evidence)[-1]
    assert end["state"] == "SMOKE_FAILED" and end["sampled_read_availability"] == 0
    assert end["http_statuses"] == {"live": {"200": 1}, "ready": {"503": 1}}
    assert "do not log" not in evidence.read_text()


def test_redirect_is_counted_not_followed_and_duplicate_json_not_trusted(tmp_path: Path) -> None:
    evidence = tmp_path / "redirect.jsonl"

    def reply(route: str) -> bytes:
        if route == "status":
            return _wire(
                b"secret body", status=302, extra=b"Location: https://untrusted.example\r\n"
            )
        return _wire(json.dumps(_json(route)).encode())

    code, called = _tcp_workload(evidence, reply)
    assert code == 1 and called == ["live", "ready", "status"]
    assert _records(evidence)[-1]["http_statuses"] == {
        "live": {"200": 1},
        "ready": {"200": 1},
        "status": {"302": 1},
    }
    assert "untrusted.example" not in evidence.read_text()
    second = tmp_path / "malformed.jsonl"
    code, called = _tcp_workload(second, lambda _: _wire(b'{"status":"live","status":"ready"}'))
    assert code == 1 and called == ["live", "ready"]
    assert _records(second)[-1]["outcomes"] == {
        "live": {"INVALID_RESPONSE": 1},
        "ready": {"INVALID_RESPONSE": 1},
        **{route: {"PREFLIGHT_REFUSED": 1} for route in ROUTES[2:]},
    }


def test_interruption_never_forges_24_hour_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence = tmp_path / "interrupt.jsonl"
    _proc_entry(tmp_path, 200, 1, 2000, 25)

    async def fake_read(*args: object) -> Read:
        return Read(str(args[2]), "OK", 200, 0.1)

    monkeypatch.setattr("tools.soak_fixture._read", fake_read)

    async def interrupted() -> int:
        plan = Plan("24h", 60, _UUID, (200,))
        task = asyncio.current_task()
        assert task is not None
        asyncio.get_running_loop().call_later(0.02, task.cancel)
        with evidence.open("w") as output:
            return await run(_TARGET, plan, _TOKEN, Memory(plan.pids, proc=tmp_path), output)

    assert asyncio.run(interrupted()) == 130
    begin, sample, end = _records(evidence)
    assert begin["state"] == "IN_PROGRESS" and sample["tick_ok"]
    assert end["state"] == "INTERRUPTED" and end["planned_ticks"] == 1440
    assert end["recorded_ticks"] == 1 and end["elapsed_seconds"] < 1


def test_cli_requires_private_token_and_never_overwrites_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "existing.jsonl"
    args = ["--fixture-id", str(_UUID), "--evidence", str(path)]
    monkeypatch.delenv("DEEPNULL_SOAK_FIXTURE_TOKEN", raising=False)
    assert main(args) == 2 and not path.exists()
    path.write_text("maintain")
    monkeypatch.setenv("DEEPNULL_SOAK_FIXTURE_TOKEN", _TOKEN)
    assert main(args) == 2 and path.read_text() == "maintain"
    new = tmp_path / "private.jsonl"

    async def fake_read(*args: object) -> Read:
        return Read(str(args[2]), "OK", 200, 0.1)

    monkeypatch.setattr("tools.soak_fixture._read", fake_read)
    assert main(["--fixture-id", str(_UUID), "--evidence", str(new)]) == 0
    assert stat.S_IMODE(new.stat().st_mode) == 0o600


def test_early_close_status_is_counted_as_transport_error() -> None:
    async def aborted() -> Read:
        async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\n")
            writer.close()
            await writer.wait_closed()

        async with await asyncio.start_server(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            return await _read(Target("127.0.0.1", port), _TOKEN, "live", "/health/live", _UUID)

    assert asyncio.run(aborted()).outcome == "TRANSPORT_ERROR"
