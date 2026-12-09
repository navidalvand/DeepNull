"""Check pinned fixture-soak JSONL from stdin without contacting or starting a service."""

import argparse
import hashlib
import json
import math
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final
from uuid import UUID

from tools.soak_fixture import ROUTES, RSS_LIMIT, SOAK_SECONDS

MAX_BYTES: Final = 4 * 1024 * 1024
MAX_LINE: Final = 8192
MAX_ROWS: Final = 2882
STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{6})?\+00:00")
SHA256 = re.compile(r"[a-f0-9]{64}")
FLAGS = {"nfr03_certified": False, "nfr04_certified": False}
OUTCOMES = {
    "OK",
    "HTTP_ERROR",
    "TIMEOUT",
    "TRANSPORT_ERROR",
    "INVALID_RESPONSE",
    "UNSAFE_MODE_OR_SIGNAL",
    "SCHEDULER_MISSED",
    "PREFLIGHT_REFUSED",
}
SKIPPED = {"SCHEDULER_MISSED", "PREFLIGHT_REFUSED"}


class EvidenceError(ValueError):
    """A bounded safe diagnosis; do not quote any untrusted input."""


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise EvidenceError(reason)


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    _require(len(obj) == len(pairs), "duplicate JSON key")
    return obj


def _invalid_constant(_: str) -> object:
    raise EvidenceError("invalid JSON number")


def _float(token: str) -> float:
    value = float(token)
    _require(math.isfinite(value), "invalid JSON number")
    return value


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(k, str) for k in value):
        raise EvidenceError("expected JSON object")
    # JSON keys are always strings; make ownership and typing explicit.
    return dict(value)


def _number(value: object, ceiling: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value <= ceiling:
        raise EvidenceError("invalid non-negative measurement")
    return float(value)


def _integer(value: object, lower: int, upper: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not lower <= value <= upper:
        raise EvidenceError("invalid integer measurement")
    return value


def _same(left: object, right: object) -> bool:
    # Strict JSON comparison distinguishes bool from int unlike Python equality.
    return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(
        right, sort_keys=True, allow_nan=False
    )


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str) or not STAMP.fullmatch(value):
        raise EvidenceError("invalid UTC record time")
    return datetime.fromisoformat(value)


def _values(value: object, count: int) -> list[object]:
    if not isinstance(value, list) or len(value) != count:
        raise EvidenceError("invalid evidence list")
    return list(value)


def _bounded_durations(ms: list[float]) -> dict[str, float | None]:
    ordered = sorted(ms)
    return {
        f"p{rank}": ordered[(len(ordered) * rank + 99) // 100 - 1] if ordered else None
        for rank in (50, 95, 99)
    }


@dataclass
class Witness:
    started: datetime
    previous: datetime
    seconds: int
    cadence: int
    planned: int
    rss_roots: int
    recorded: int = 0
    attempted: int = 0
    available: int = 0
    sampled: int = 0
    peak: int = 0
    prior_elapsed: float = 0.0
    unsafe: bool = False
    outcomes: dict[str, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))
    http_statuses: dict[str, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))
    latency: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))

    @classmethod
    def begin(cls, row: dict[str, object]) -> "Witness":
        stamp = _timestamp(row.get("at"))
        _require(
            row.get("record") == "BEGIN"
            and row.get("data_mode") == "FIXTURE"
            and row.get("mode") == "COLLECT_ONLY"
            and row.get("state") == "IN_PROGRESS"
            and all(row.get(k) is v for k, v in FLAGS.items())
            and row.get("routes") == list(ROUTES),
            "not a collect-only fixture witness",
        )
        mode = row.get("test")
        cadence = _integer(row.get("cadence"), 30, 60)
        _require(mode in ("smoke", "24h") and cadence in (30, 60), "invalid soak plan")
        seconds = SOAK_SECONDS if mode == "24h" else 0
        planned = seconds // cadence if seconds else 1
        _require(
            _same(row.get("expected_seconds"), seconds) and _same(row.get("ticks"), planned),
            "inconsistent soak plan",
        )
        ident = row.get("fixture_id")
        _require(
            isinstance(ident, str)
            and len(ident) == 36
            and str(UUID(ident)) == ident
            and UUID(ident).int != 0,
            "invalid fixture identifier",
        )
        pids = row.get("memory_root_pids")
        if not isinstance(pids, list) or len(pids) > 8:
            raise EvidenceError("invalid memory scope")
        roots = {_integer(p, 2, 2**31 - 1) for p in pids}
        _require(
            len(roots) == len(pids)
            and (not seconds or bool(roots))
            and (not roots or row.get("system") == "Linux"),
            "invalid memory scope",
        )
        return cls(stamp, stamp, seconds, cadence, planned, len(roots))

    def clock(self, row: dict[str, object], *, footer: bool) -> tuple[datetime, float]:
        stamp = _timestamp(row.get("at"))
        elapsed = _number(row.get("elapsed_seconds"), 2 * SOAK_SECONDS)
        # The writer stamps wall UTC after starting its metric clock. Refuse witness
        # credit on discontinuous or inconsistent clocks, rather than repairing times.
        _require(
            stamp >= self.previous
            and elapsed >= self.prior_elapsed - (0.0005 if footer else 0.0)
            and abs((stamp - self.started).total_seconds() - elapsed) <= 5,
            "inconsistent witness chronology",
        )
        return stamp, elapsed

    def sample(self, row: dict[str, object]) -> None:
        tick = self.recorded + 1
        _require(
            not self.unsafe and _integer(row.get("tick"), 1, self.planned) == tick,
            "missing, duplicate, or post-abort tick",
        )
        previous_elapsed = self.prior_elapsed
        self.previous, self.prior_elapsed = self.clock(row, footer=False)
        slot = (tick - 1) * self.cadence
        _require(self.prior_elapsed >= slot - 0.001, "tick precedes its scheduled slot")
        readings: list[str] = []
        attempted_ms = 0.0
        for route, item in zip(ROUTES, _values(row.get("reads"), len(ROUTES)), strict=True):
            read = _object(item)
            result = read.get("outcome")
            _require(read.get("route") == route, "missing, duplicate, or swapped route")
            if not isinstance(result, str) or result not in OUTCOMES:
                raise EvidenceError("invalid read outcome")
            status = read.get("status")
            latency = read.get("ms")
            if result in SKIPPED:
                _require(status is None and latency is None, "skipped request has a measurement")
            else:
                ms = _number(latency, 2_000 * self.cadence)
                self.latency[route].append(ms)
                attempted_ms += ms
            if status is not None:
                code = _integer(status, 100, 599)
                self.http_statuses[route][str(code)] += 1
            _require(
                (result not in {"OK", "UNSAFE_MODE_OR_SIGNAL"} or _same(status, 200))
                and (result != "HTTP_ERROR" or (status is not None and status != 200))
                and (status is None or status == 200 or result == "HTTP_ERROR"),
                "outcome conflicts with HTTP status",
            )
            self.outcomes[route][result] += 1
            readings.append(result)
        missed = "SCHEDULER_MISSED" in readings
        if missed:
            _require(
                readings == ["SCHEDULER_MISSED"] * len(ROUTES)
                and self.prior_elapsed >= slot + self.cadence - 0.001,
                "invalid missed slot",
            )
        else:
            # A slow probe may finish in a later window, but the following
            # probe cannot start before the earlier sequential sample finished.
            # Allow a few milliseconds for rounding across six timed reads.
            first_possible = max(slot, previous_elapsed)
            _require(
                first_possible < slot + self.cadence + 0.001
                and self.prior_elapsed + 0.006 >= first_possible + attempted_ms / 1000,
                "probe timing conflicts with its cadence window",
            )
            for index, result in enumerate(readings):
                refused = (
                    "UNSAFE_MODE_OR_SIGNAL" in readings[:index]
                    or (index >= 2 and readings[:2] != ["OK", "OK"])
                    or (index >= 3 and readings[2] != "OK")
                )
                _require(
                    (result == "PREFLIGHT_REFUSED") == refused
                    and (index >= 2 or result != "UNSAFE_MODE_OR_SIGNAL"),
                    "invalid preflight sequence",
                )
            self.attempted += 1
        self.unsafe = "UNSAFE_MODE_OR_SIGNAL" in readings
        ok = readings == ["OK"] * len(ROUTES)
        _require(row.get("tick_ok") is ok, "inconsistent tick success")
        self.available += int(ok)
        self.recorded += 1
        memory = _object(row.get("memory"))
        label, rss = memory.get("status"), memory.get("rss_bytes")
        processes = _integer(memory.get("processes"), 0, 128)
        if missed or not self.rss_roots:
            expected = "NOT_SAMPLED_MISSED_SLOT" if missed else "NOT_REQUESTED"
            _require(
                label == expected and rss is None and processes == 0, "invalid empty memory sample"
            )
        else:
            _integer(memory.get("unreadable_proc_stats"), 0, 4096)
            if label == "SAMPLED":
                _require(processes >= self.rss_roots, "missing selected memory roots")
                self.peak = max(self.peak, _integer(rss, 0, 2**63 - 1))
                self.sampled += 1
            else:
                _require(label == "INCOMPLETE" and rss is None, "invalid incomplete memory sample")

    def result(self, row: dict[str, object]) -> tuple[str, int]:
        stamp, elapsed = self.clock(row, footer=True)
        recorded_enough = (
            self.recorded == self.planned and self.available * 100 >= self.planned * 99
        )
        memory_ok = self.sampled == self.planned and self.peak < RSS_LIMIT
        attempted = self.attempted
        if row.get("state") == "INTERRUPTED":
            state, code = "INTERRUPTED", 130
            # Cancellation can land during one of the next slot's timed reads:
            # the writer increments attempts before await but emits no partial row.
            next_slot = self.recorded * self.cadence
            if (
                not self.unsafe
                and self.recorded < self.planned
                and elapsed >= next_slot - 0.001
                and max(self.prior_elapsed, next_slot) < next_slot + self.cadence + 0.001
                and _same(row.get("attempted_ticks"), attempted + 1)
            ):
                attempted += 1
        elif self.unsafe:
            state, code = "ABORTED_UNSAFE", 1
        elif not self.seconds:
            state, code = (
                ("SMOKE_OK", 0)
                if recorded_enough and (not self.rss_roots or memory_ok)
                else ("SMOKE_FAILED", 1)
            )
        elif recorded_enough and memory_ok and elapsed >= self.seconds:
            _require(
                stamp - self.started >= timedelta(seconds=self.seconds),
                "wall-clock witness does not span planned run",
            )
            state, code = "PASS_FIXTURE_SOAK", 0
        else:
            state, code = "FAIL_FIXTURE_SOAK", 1
        expected = {
            "state": state,
            "exit_code": code,
            "planned_ticks": self.planned,
            "attempted_ticks": attempted,
            "recorded_ticks": self.recorded,
            "all_reads_ok_ticks": self.available,
            "excluded_ticks": 0,
            "sampled_read_availability": self.available / self.planned,
            "sampled_peak_tree_rss_bytes": self.peak if self.sampled else None,
            "rss_samples": self.sampled,
            "sampled_rss_budget_bytes": RSS_LIMIT,
            "outcomes": self.outcomes,
            "http_statuses": self.http_statuses,
            "attempt_latency_ms": {r: _bounded_durations(self.latency[r]) for r in ROUTES},
            **FLAGS,
        }
        _require(
            all(k in row and _same(row[k], v) for k, v in expected.items()),
            "footer disagrees with observed samples",
        )
        return state, code


def audit(raw: bytes, expected_sha256: str) -> tuple[dict[str, object], int]:
    _require(
        len(raw) <= MAX_BYTES and bool(raw) and raw.endswith(b"\n"), "invalid JSONL framing or size"
    )
    digest = hashlib.sha256(raw).hexdigest()
    _require(
        bool(SHA256.fullmatch(expected_sha256)) and digest == expected_sha256,
        "pinned SHA-256 mismatch",
    )
    lines = raw[:-1].split(b"\n", MAX_ROWS)
    _require(len(lines) <= MAX_ROWS, "too many witness records")
    witness: Witness | None = None
    end_seen = False
    state, result = "INCOMPLETE_NO_END", 1
    for line in lines:
        _require(0 < len(line) <= MAX_LINE and not end_seen, "invalid witness framing or order")
        row = _object(
            json.loads(
                line.decode("utf-8"),
                object_pairs_hook=_pairs,
                parse_constant=_invalid_constant,
                parse_float=_float,
            )
        )
        if witness is None:
            witness = Witness.begin(row)
        elif row.get("record") == "SAMPLE":
            witness.sample(row)
        elif row.get("record") == "END":
            state, result = witness.result(row)
            end_seen = True
        else:
            raise EvidenceError("unexpected witness record")
    if witness is None:  # Framing rejects empty input.
        raise EvidenceError("missing BEGIN record")
    return {
        "audit": "FIXTURE_LOG_CONSISTENCY_ONLY",
        "sha256": digest,
        "state": state,
        "end_record_present": end_seen,
        "recorded_ticks": witness.recorded,
        "planned_ticks": witness.planned,
        "all_reads_ok_ticks": witness.available,
        "last_sample_elapsed_seconds": witness.prior_elapsed if witness.recorded else None,
        **FLAGS,
    }, 0 if result == 0 else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-sha256", required=True, help="trusted SHA-256 of the JSONL")
    args = parser.parse_args(argv)
    try:
        payload, code = audit(sys.stdin.buffer.read(MAX_BYTES + 1), args.expected_sha256)
    except EvidenceError as error:
        print(str(error), file=sys.stderr)
        return 2
    except (ValueError, RecursionError, OSError):
        print("cannot read valid fixture witness JSONL", file=sys.stderr)
        return 2
    print(json.dumps(payload, allow_nan=False, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
