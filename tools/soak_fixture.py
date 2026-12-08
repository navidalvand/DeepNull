#!/usr/bin/env python3
"""Bounded localhost DeepNull fixture read soak and Linux process RSS samples."""

import argparse
import asyncio
import json
import math
import os
import platform
import re
import signal
import socket
import sys
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, TextIO
from uuid import UUID

MAX_BODY: Final = 128 * 1024
MAX_HEADER: Final = 16 * 1024
SOAK_SECONDS: Final = 86_400
RSS_LIMIT: Final = 6_500_000_000
ASSET: Final = "GOLD_18K_IRR_PER_GRAM"
ROUTES: Final = ("live", "ready", "status", "latest", "market", "detail")
PATHS: Final = (
    "/health/live",
    "/health/ready",
    "/v1/status",
    "/v1/forecast/latest",
    "/v1/market/latest",
    "/v1/forecasts/{fixture_id}",
)
RSS_SCOPE: Final = (
    "Linux bounded /proc/PID/stat snapshot of selected roots and visible descendants only; "
    "sampled sum of RSS, not PSS/cgroup "
    "peak; shared pages may count repeatedly, races/namespace gaps/inter-sample peaks may be "
    "missed. No CPU, OOM, worker, dashboard, or system-wide attestation."
)
_URL = re.compile(r"http://(127\.0\.0\.1|localhost|\[::1\]):([0-9]{1,5})/?")
_STATUS = re.compile(rb"HTTP/1\.[01] ([1-5][0-9]{2})(?: [ -~]*)?")
_NAME = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")


class SoakError(ValueError):
    """Fixed safe diagnostics only. Never include a response or credentials."""


@dataclass(frozen=True, slots=True)
class Target:
    host: str
    port: int

    def __post_init__(self) -> None:
        if (
            self.host not in ("127.0.0.1", "::1")
            or type(self.port) is not int
            or not (1024 <= self.port <= 65535)
        ):
            raise SoakError("explicit HTTP loopback origin with port 1024-65535 required")

    @classmethod
    def parse(cls, value: str) -> "Target":
        found = _URL.fullmatch(value)
        if found is None or not 1024 <= int(found[2]) <= 65535:
            raise SoakError("explicit HTTP loopback origin with port 1024-65535 required")
        host = {"localhost": "127.0.0.1", "[::1]": "::1"}.get(found[1], found[1])
        return cls(host, int(found[2]))


@dataclass(frozen=True, slots=True)
class Plan:
    mode: str
    cadence: int
    fixture_id: UUID
    pids: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        if (
            self.mode not in {"smoke", "24h"}
            or self.cadence not in {30, 60}
            or not isinstance(self.fixture_id, UUID)
            or self.fixture_id.int == 0
            or len(self.pids) > 8
            or len(set(self.pids)) != len(self.pids)
            or any(type(pid) is not int or not 2 <= pid < 2**31 for pid in self.pids)
            or (self.mode == "24h" and not self.pids)
            or (self.pids and sys.platform != "linux")
        ):
            raise SoakError("invalid soak plan; 24h requires up to eight distinct Linux root PIDs")

    @property
    def seconds(self) -> int:
        return SOAK_SECONDS if self.mode == "24h" else 0

    @property
    def ticks(self) -> int:
        return self.seconds // self.cadence if self.seconds else 1


@dataclass(frozen=True, slots=True)
class Read:
    route: str
    outcome: str
    status: int | None
    ms: float | None


class Memory:
    """Observe explicitly scoped host PIDs and detect root PID reuse."""

    def __init__(self, pids: tuple[int, ...], proc: Path = Path("/proc")) -> None:
        self.proc = proc
        self.page_size = os.sysconf("SC_PAGE_SIZE") if pids else 0
        self.roots: dict[int, int] = {}
        for pid in pids:
            try:
                self.roots[pid] = self._stat(pid)[1]
            except (OSError, ValueError, IndexError):
                raise SoakError("cannot sample the selected process roots") from None

    @staticmethod
    def _bounded(path: Path) -> bytes:
        with path.open("rb") as source:
            value = source.read(8193)
        if len(value) > 8192:
            raise ValueError
        return value

    def _stat(self, pid: int) -> tuple[int, int, int]:
        # /proc/PID/stat field 2 comm may contain spaces and parentheses.
        prefix, sep, suffix = self._bounded(self.proc / str(pid) / "stat").rpartition(b")")
        parts = suffix.split()
        if not sep or prefix.split(maxsplit=1)[0] != str(pid).encode() or len(parts) < 22:
            raise ValueError
        ppid, start, rss = int(parts[1]), int(parts[19]), int(parts[21])
        if min(ppid, start, rss) < 0:
            raise ValueError
        return ppid, start, rss

    def sample(self) -> dict[str, int | str | None]:
        if not self.roots:
            return {"status": "NOT_REQUESTED", "rss_bytes": None, "processes": 0}
        # Read only capped process stat metadata (no args/environ); /proc's
        # per-thread children file is not available on all Linux runtimes.
        rows: dict[int, tuple[int, int, int]] = {}
        missed = scanned = 0
        incomplete = False
        try:
            with os.scandir(self.proc) as entries:
                for entry in entries:
                    if not entry.name.isascii() or not entry.name.isdigit():
                        continue
                    scanned += 1
                    if scanned > 4096:
                        incomplete = True
                        break
                    pid = int(entry.name)
                    try:
                        rows[pid] = self._stat(pid)
                    except (OSError, ValueError, IndexError):
                        missed += 1  # May have exited, be hidden or be unreadable.
        except OSError:
            incomplete = True
        missing_roots = {
            pid for pid, start in self.roots.items() if not (pid in rows and rows[pid][1] == start)
        }
        incomplete |= bool(missing_roots)
        children: dict[int, list[int]] = defaultdict(list)
        for pid, (parent, _, _) in rows.items():
            children[parent].append(pid)
        pending = list(self.roots.keys() - missing_roots)
        selected: set[int] = set()
        pages = 0
        while pending:
            pid = pending.pop()
            if pid in selected or pid in missing_roots:
                continue
            if len(selected) >= 128:
                incomplete = True
                break
            selected.add(pid)
            pages += rows[pid][2]
            pending.extend(children[pid])
        return {
            "status": "INCOMPLETE" if incomplete else "SAMPLED",
            "rss_bytes": None if incomplete else pages * self.page_size,
            "processes": len(selected),
            "unreadable_proc_stats": missed,
        }


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _body_headers(raw: bytes) -> tuple[int, int]:
    lines = raw[:-4].split(b"\r\n")
    status = _STATUS.fullmatch(lines[0])
    if status is None or len(lines) > 49 or len(raw) > MAX_HEADER:
        raise ValueError
    code = int(status[1])
    if code != 200:
        return code, 0  # No error body is read or persisted.
    headers: dict[bytes, bytes] = {}
    for line in lines[1:]:
        key, sep, value = line.partition(b":")
        key = key.lower()
        if not sep or not _NAME.fullmatch(key) or key in headers:
            raise ValueError
        headers[key] = value.strip()
    size = headers.get(b"content-length", b"")
    if (
        not size.isdigit()
        or len(size) > 6
        or not 1 <= int(size) <= MAX_BODY
        or b"transfer-encoding" in headers
        or headers.get(b"content-encoding", b"identity").lower() != b"identity"
        or headers.get(b"content-type", b"").split(b";", 1)[0].strip().lower()
        != b"application/json"
    ):
        raise ValueError
    return code, int(size)


def _nulls(data: dict[str, object], *fields: str) -> bool:
    return all(key in data and data[key] is None for key in fields)


def _matches(route: str, data: object, fixture_id: UUID) -> str:
    if not isinstance(data, dict):
        return "INVALID_RESPONSE"
    if route in {"live", "ready"}:
        return "OK" if data == {"status": route} else "INVALID_RESPONSE"
    if data.get("data_mode") != "FIXTURE" or data.get("mode") != "COLLECT_ONLY":
        return "UNSAFE_MODE_OR_SIGNAL"
    stamp = data.get("server_time")
    if (
        type(data.get("schema_version")) is not int
        or data["schema_version"] != 1
        or not (isinstance(stamp, str) and len(stamp) <= 40)
    ):
        return "INVALID_RESPONSE"
    try:
        if datetime.fromisoformat(stamp).utcoffset() != timedelta(0):
            return "INVALID_RESPONSE"
    except ValueError:
        return "INVALID_RESPONSE"
    if route == "status":
        return (
            "OK"
            if (
                data.get("asset") == ASSET
                and data.get("source_degradation") == ["FIXTURE_ONLY"]
                and _nulls(data, "last_forecast")
            )
            else "UNSAFE_MODE_OR_SIGNAL"
        )
    if route == "latest":
        return (
            "OK"
            if (
                data.get("current_state") == "COLLECT_ONLY"
                and data.get("reason_codes") == ["NO_APPROVED_MODEL"]
                and _nulls(data, "forecast", "expected_as_of", "valid_until")
            )
            else "UNSAFE_MODE_OR_SIGNAL"
        )
    if route == "market":
        items = data.get("items")
        return (
            "OK"
            if isinstance(items, list)
            and 1 <= len(items) <= 4
            and all(
                isinstance(row, dict)
                and (
                    (row.get("status") == "FIXTURE" and row.get("origin_kind") == "FIXTURE")
                    or (row.get("status") == "MISSING" and _nulls(row, "price", "origin_kind"))
                )
                for row in items
            )
            else "UNSAFE_MODE_OR_SIGNAL"
        )
    forecast = data.get("forecast")
    return (
        "OK"
        if (
            isinstance(forecast, dict)
            and forecast.get("forecast_id") == str(fixture_id)
            and forecast.get("status") == "NO_SIGNAL"
            and forecast.get("archive_cohort") == "FIXTURE"
            and _nulls(
                forecast,
                "direction",
                "probabilities",
                "confidence",
                "model_bundle",
                "feature_version",
                "calibration_version",
            )
            and forecast.get("reason_codes") == ["NO_APPROVED_MODEL"]
        )
        else "UNSAFE_MODE_OR_SIGNAL"
    )


async def _read(target: Target, token: str, route: str, path: str, fixture_id: UUID) -> Read:
    clock = asyncio.get_running_loop().time
    start = clock()
    writer = None
    status = None
    try:
        async with asyncio.timeout(2):
            reader, writer = await asyncio.open_connection(
                target.host, target.port, limit=MAX_HEADER, flags=socket.AI_NUMERICHOST
            )
            host = f"[{target.host}]" if ":" in target.host else target.host
            auth = f"Authorization: Bearer {token}\r\n" if route not in {"live", "ready"} else ""
            writer.write(
                f"GET {path} HTTP/1.1\r\nHost: {host}:{target.port}\r\n"
                f"{auth}Accept: application/json\r\nConnection: close\r\n\r\n".encode("ascii")
            )
            await writer.drain()
            status, length = _body_headers(await reader.readuntil(b"\r\n\r\n"))
            outcome = (
                "HTTP_ERROR"
                if status != 200
                else _matches(
                    route,
                    json.loads(
                        (await reader.readexactly(length)).decode("utf-8"), object_pairs_hook=_pairs
                    ),
                    fixture_id,
                )
            )
    except TimeoutError:
        outcome = "TIMEOUT"
    except (OSError, asyncio.IncompleteReadError):
        outcome = "TRANSPORT_ERROR"
    except (ValueError, RecursionError, asyncio.LimitOverrunError):
        outcome = "INVALID_RESPONSE"
    finally:
        if writer is not None:
            writer.close()
    return Read(route, outcome, status, round((clock() - start) * 1000, 3))


def _stamp() -> str:
    return datetime.now(UTC).isoformat()


def _write(evidence: TextIO, kind: str, **fields: object) -> None:
    evidence.write(json.dumps({"record": kind, "at": _stamp(), **fields}, allow_nan=False) + "\n")
    evidence.flush()
    os.fsync(evidence.fileno())


def _latency(ms: list[float]) -> dict[str, float | None]:
    by_time = sorted(ms)
    return {
        f"p{q}": by_time[math.ceil(q / 100 * len(by_time)) - 1] if by_time else None
        for q in (50, 95, 99)
    }


async def run(target: Target, plan: Plan, token: str, memory: Memory, evidence: TextIO) -> int:
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    signals: list[signal.Signals] = []
    if task is not None:
        for signal_name in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(signal_name, task.cancel)
            except (NotImplementedError, RuntimeError):
                continue
            signals.append(signal_name)
    _write(
        evidence,
        "BEGIN",
        state="IN_PROGRESS",
        data_mode="FIXTURE",
        mode="COLLECT_ONLY",
        test=plan.mode,
        expected_seconds=plan.seconds,
        ticks=plan.ticks,
        cadence=plan.cadence,
        routes=list(ROUTES),
        fixture_id=str(plan.fixture_id),
        python=platform.python_version(),
        system=platform.system(),
        machine=platform.machine(),
        logical_cpu_count=os.cpu_count(),
        memory_root_pids=list(plan.pids),
        memory_scope=RSS_SCOPE,
        read_scope="Fixed route sample; timestamp syntax/zone is not freshness or eligible-session evidence.",
        nfr03_certified=False,
        nfr04_certified=False,
    )
    started = loop.time()
    counters: dict[str, Counter[str]] = defaultdict(Counter)
    status_counts: dict[str, Counter[str]] = defaultdict(Counter)
    latency: dict[str, list[float]] = defaultdict(list)
    available = attempted_ticks = recorded = rss_samples = peak = 0
    unsafe = interrupted = False
    try:
        for index in range(plan.ticks):
            slot = started + index * plan.cadence
            if slot > loop.time():
                await asyncio.sleep(slot - loop.time())
            missed = loop.time() >= slot + plan.cadence
            reads: list[Read] = []
            if missed:
                reads = [Read(route, "SCHEDULER_MISSED", None, None) for route in ROUTES]
            else:
                attempted_ticks += 1
                for position, (route, path) in enumerate(zip(ROUTES, PATHS, strict=True)):
                    if (
                        unsafe
                        or (position >= 2 and any(item.outcome != "OK" for item in reads[:2]))
                        or (position >= 3 and reads[2].outcome != "OK")
                    ):
                        sample = Read(route, "PREFLIGHT_REFUSED", None, None)
                    else:
                        sample = await _read(
                            target,
                            token,
                            route,
                            path.format(fixture_id=plan.fixture_id),
                            plan.fixture_id,
                        )
                        unsafe |= sample.outcome == "UNSAFE_MODE_OR_SIGNAL"
                    reads.append(sample)
            for sample in reads:
                counters[sample.route][sample.outcome] += 1
                if sample.status is not None:
                    status_counts[sample.route][str(sample.status)] += 1
                if sample.ms is not None:
                    latency[sample.route].append(sample.ms)
            tick_ok = all(sample.outcome == "OK" for sample in reads)
            available += int(tick_ok)
            rss = (
                {"status": "NOT_SAMPLED_MISSED_SLOT", "rss_bytes": None, "processes": 0}
                if missed
                else memory.sample()
            )
            sampled = rss["rss_bytes"]
            if isinstance(sampled, int):
                peak = max(peak, sampled)
                rss_samples += 1
            _write(
                evidence,
                "SAMPLE",
                tick=index + 1,
                elapsed_seconds=round(loop.time() - started, 3),
                tick_ok=tick_ok,
                reads=[asdict(item) for item in reads],
                memory=rss,
            )
            recorded += 1
            if unsafe:
                break
        if not unsafe and plan.seconds:
            await asyncio.sleep(max(0, started + plan.seconds - loop.time()))
    except asyncio.CancelledError:
        interrupted = True
    finally:
        for signal_name in signals:
            loop.remove_signal_handler(signal_name)
    elapsed = loop.time() - started
    ok = recorded == plan.ticks and available * 100 >= 99 * plan.ticks
    memory_ok = rss_samples == plan.ticks and peak < RSS_LIMIT
    if interrupted:
        result, code = "INTERRUPTED", 130
    elif unsafe:
        result, code = "ABORTED_UNSAFE", 1
    elif plan.mode == "smoke":
        result, code = (
            ("SMOKE_OK", 0) if ok and (not plan.pids or memory_ok) else ("SMOKE_FAILED", 1)
        )
    elif ok and memory_ok and elapsed >= SOAK_SECONDS:
        result, code = "PASS_FIXTURE_SOAK", 0
    else:
        result, code = "FAIL_FIXTURE_SOAK", 1
    _write(
        evidence,
        "END",
        state=result,
        exit_code=code,
        elapsed_seconds=round(elapsed, 6),
        planned_ticks=plan.ticks,
        attempted_ticks=attempted_ticks,
        recorded_ticks=recorded,
        all_reads_ok_ticks=available,
        excluded_ticks=0,
        sampled_read_availability=available / plan.ticks,
        sampled_peak_tree_rss_bytes=peak if rss_samples else None,
        rss_samples=rss_samples,
        sampled_rss_budget_bytes=RSS_LIMIT,
        outcomes=counters,
        http_statuses=status_counts,
        attempt_latency_ms={route: _latency(latency[route]) for route in ROUTES},
        nfr03_certified=False,
        nfr04_certified=False,
    )
    print(result)
    return code


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:18000")
    parser.add_argument("--fixture-id", required=True, type=UUID, help="archive-demo forecast UUID")
    parser.add_argument("--duration", choices=("smoke", "24h"), default="smoke")
    parser.add_argument("--sample-interval", type=int, choices=(30, 60), default=60)
    parser.add_argument(
        "--pid", type=int, action="append", default=[], help="local service root PID"
    )
    parser.add_argument(
        "--evidence", type=Path, required=True, help="new private JSONL evidence path"
    )
    args = parser.parse_args(argv)
    try:
        target = Target.parse(args.url)
        token = os.environ.get("DEEPNULL_SOAK_FIXTURE_TOKEN", "")
        if not 32 <= len(token) <= 256 or any(not 33 <= ord(c) <= 126 for c in token):
            raise SoakError(
                "DEEPNULL_SOAK_FIXTURE_TOKEN must be a dedicated private fixture token (32-256 printable ASCII bytes)"
            )
        plan = Plan(args.duration, args.sample_interval, args.fixture_id, tuple(args.pid))
        memory = Memory(plan.pids)
        fd = os.open(args.evidence, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as evidence:
            return asyncio.run(run(target, plan, token, memory, evidence))
    except SoakError as error:
        print(str(error), file=sys.stderr)
        return 2
    except OSError:
        print("cannot create or persist the new evidence file", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130  # A partial log is deliberately not a PASS.


if __name__ == "__main__":
    raise SystemExit(main())
