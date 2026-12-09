import copy
import hashlib
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tools.audit_fixture_soak import MAX_BYTES, EvidenceError, audit
from tools.soak_fixture import ROUTES, RSS_LIMIT, SOAK_SECONDS

START = datetime(2025, 1, 7, 12, tzinfo=UTC)
FLAGS = {"nfr03_certified": False, "nfr04_certified": False}


def _at(seconds: float) -> str:
    return (START + timedelta(seconds=seconds)).isoformat()


def _begin(*, soak: bool = False) -> dict[str, Any]:
    return {
        "at": _at(0),
        "record": "BEGIN",
        "state": "IN_PROGRESS",
        "data_mode": "FIXTURE",
        "mode": "COLLECT_ONLY",
        "test": "24h" if soak else "smoke",
        "expected_seconds": SOAK_SECONDS if soak else 0,
        "ticks": 1440 if soak else 1,
        "cadence": 60,
        "routes": list(ROUTES),
        "system": "Linux",
        "memory_root_pids": [12],
        "fixture_id": "ba70419e-aca7-4d13-8420-342a527db8b8",
        **FLAGS,
    }


def _sample(tick: int, *, rss: int = 4096, elapsed: float | None = None) -> dict[str, Any]:
    t = (tick - 1) * 60 + 0.1 if elapsed is None else elapsed
    return {
        "at": _at(t),
        "record": "SAMPLE",
        "tick": tick,
        "elapsed_seconds": t,
        "tick_ok": True,
        "reads": [{"route": r, "outcome": "OK", "status": 200, "ms": 1.5} for r in ROUTES],
        "memory": {
            "rss_bytes": rss,
            "status": "SAMPLED",
            "processes": 1,
            "unreadable_proc_stats": 0,
        },
    }


def _end(
    *,
    ticks: int = 1,
    seen: int = 1,
    elapsed: float = 0.2,
    rss: int = 4096,
    state: str = "SMOKE_OK",
) -> dict[str, Any]:
    return {
        "at": _at(elapsed),
        "elapsed_seconds": elapsed,
        "record": "END",
        "state": state,
        "exit_code": {"SMOKE_OK": 0, "PASS_FIXTURE_SOAK": 0, "INTERRUPTED": 130}.get(state, 1),
        "planned_ticks": ticks,
        "attempted_ticks": seen,
        "recorded_ticks": seen,
        "all_reads_ok_ticks": seen,
        "sampled_read_availability": seen / ticks,
        "excluded_ticks": 0,
        "sampled_rss_budget_bytes": RSS_LIMIT,
        "rss_samples": seen,
        "sampled_peak_tree_rss_bytes": rss if seen else None,
        "outcomes": {r: {"OK": seen} for r in ROUTES} if seen else {},
        "http_statuses": {r: {"200": seen} for r in ROUTES} if seen else {},
        "attempt_latency_ms": {
            r: dict.fromkeys(("p50", "p95", "p99"), 1.5 if seen else None) for r in ROUTES
        },
        **FLAGS,
    }


def _encode(rows: list[dict[str, Any]]) -> bytes:
    return "".join(json.dumps(r) + "\n" for r in rows).encode()


def _check(raw: bytes) -> tuple[dict[str, object], int]:
    return audit(raw, hashlib.sha256(raw).hexdigest())


def test_completed_smoke_is_not_production_or_a_day() -> None:
    payload, code = _check(_encode([_begin(), _sample(1), _end()]))
    assert code == 0 and payload["state"] == "SMOKE_OK"
    assert payload["audit"] == "FIXTURE_LOG_CONSISTENCY_ONLY"
    assert payload["end_record_present"] is True
    assert payload["last_sample_elapsed_seconds"] == 0.1
    assert payload["nfr03_certified"] is payload["nfr04_certified"] is False
    assert "fixture_id" not in payload and "memory_root_pids" not in payload


def test_complete_but_synthetic_day_is_only_internal_log_consistency() -> None:
    rows = [_begin(soak=True), *(_sample(i) for i in range(1, 1441))]
    rows.append(_end(ticks=1440, seen=1440, elapsed=86400.0, state="PASS_FIXTURE_SOAK"))
    payload, code = _check(_encode(rows))
    assert code == 0 and payload["state"] == "PASS_FIXTURE_SOAK"
    assert payload["recorded_ticks"] == 1440
    bunched = [
        _begin(soak=True),
        *(_sample(i, elapsed=86400.0) for i in range(1, 1441)),
        rows[-1],
    ]
    with pytest.raises(EvidenceError, match="cadence window"):
        _check(_encode(bunched))
    # A footer can be internally self-consistent but fail to span the actual day in wall UTC.
    rows[-1]["at"] = _at(86399.9999)
    with pytest.raises(EvidenceError, match="wall-clock"):
        _check(_encode(rows))


def test_previous_completion_prevents_bunched_or_impossible_attempts() -> None:
    late = _sample(1, elapsed=60.001)
    payload, code = _check(_encode([_begin(soak=True), late, _sample(2)]))
    assert code == 1 and payload["recorded_ticks"] == 2  # One valid late completion.
    bunched = _sample(1, elapsed=120.01)
    follower = _sample(2, elapsed=120.02)
    with pytest.raises(EvidenceError, match="cadence window"):
        _check(_encode([_begin(soak=True), bunched, follower]))
    # Six sequential 1.5 ms calls cannot all occur in 1 ms.
    with pytest.raises(EvidenceError, match="cadence window"):
        _check(_encode([_begin(soak=True), _sample(1, elapsed=0.001)]))


@pytest.mark.parametrize("soak", [False, True])
def test_no_footer_never_claims_a_pass_even_when_each_observed_sample_was_good(soak: bool) -> None:
    payload, code = _check(_encode([_begin(soak=soak), _sample(1)]))
    assert code == 1 and payload["state"] == "INCOMPLETE_NO_END"
    assert payload["end_record_present"] is False and payload["all_reads_ok_ticks"] == 1


def test_interrupted_footer_and_no_samples_are_distinct_from_unsealed_file() -> None:
    raw = _encode([_begin(soak=True), _end(ticks=1440, seen=0, state="INTERRUPTED")])
    payload, code = _check(raw)
    assert code == 1 and payload["state"] == "INTERRUPTED"
    assert payload["end_record_present"] is True and payload["last_sample_elapsed_seconds"] is None


def test_interrupt_during_next_read_allows_exactly_one_unrecorded_attempt() -> None:
    end = _end(ticks=1440, seen=0, state="INTERRUPTED")
    end["attempted_ticks"] = 1
    payload, code = _check(_encode([_begin(soak=True), end]))
    assert code == 1 and payload["state"] == "INTERRUPTED"
    assert payload["recorded_ticks"] == 0
    end["attempted_ticks"] = 2
    with pytest.raises(EvidenceError, match="footer"):
        _check(_encode([_begin(soak=True), end]))


def test_interrupt_cannot_count_future_or_already_missed_slot_as_in_flight() -> None:
    end = _end(ticks=1440, state="INTERRUPTED")
    end["attempted_ticks"] = 2
    with pytest.raises(EvidenceError, match="footer"):
        _check(_encode([_begin(soak=True), _sample(1), end]))

    end.update(at=_at(60.01), elapsed_seconds=60.01)
    payload, code = _check(_encode([_begin(soak=True), _sample(1), end]))
    assert code == 1 and payload["state"] == "INTERRUPTED"

    end.update(at=_at(120.1), elapsed_seconds=120.1)
    with pytest.raises(EvidenceError, match="footer"):
        _check(_encode([_begin(soak=True), _sample(1, elapsed=120.01), end]))


def test_high_memory_is_not_a_smoke_pass() -> None:
    payload, code = _check(
        _encode(
            [
                _begin(),
                _sample(1, rss=RSS_LIMIT),
                _end(rss=RSS_LIMIT, state="SMOKE_FAILED"),
            ]
        )
    )
    assert code == 1 and payload["state"] == "SMOKE_FAILED"


def test_missed_slot_cannot_be_removed_from_denominator() -> None:
    sample = _sample(1, elapsed=60.1)
    sample.update(
        tick_ok=False,
        reads=[
            {"route": r, "outcome": "SCHEDULER_MISSED", "status": None, "ms": None} for r in ROUTES
        ],
        memory={"status": "NOT_SAMPLED_MISSED_SLOT", "processes": 0, "rss_bytes": None},
    )
    end = _end(ticks=1440, seen=0, elapsed=60.2, state="INTERRUPTED")
    end.update(recorded_ticks=1, outcomes={r: {"SCHEDULER_MISSED": 1} for r in ROUTES})
    payload, code = _check(_encode([_begin(soak=True), sample, end]))
    assert code == 1 and payload["recorded_ticks"] == 1 and payload["planned_ticks"] == 1440


def test_unsafe_stops_later_reads_and_rejects_any_later_sample() -> None:
    sample = _sample(1)
    sample["tick_ok"] = False
    sample["reads"][2]["outcome"] = "UNSAFE_MODE_OR_SIGNAL"
    for read in sample["reads"][3:]:
        read.update(outcome="PREFLIGHT_REFUSED", status=None, ms=None)
    end = _end(ticks=1440, state="ABORTED_UNSAFE")
    end.update(
        all_reads_ok_ticks=0,
        sampled_read_availability=0.0,
        outcomes={r["route"]: {r["outcome"]: 1} for r in sample["reads"]},
        http_statuses={r: {"200": 1} for r in ROUTES[:3]},
        attempt_latency_ms={
            r: dict.fromkeys(("p50", "p95", "p99"), 1.5 if r in ROUTES[:3] else None)
            for r in ROUTES
        },
    )
    payload, code = _check(_encode([_begin(soak=True), sample, end]))
    assert code == 1 and payload["state"] == "ABORTED_UNSAFE"
    with pytest.raises(EvidenceError, match="post-abort"):
        _check(_encode([_begin(soak=True), sample, _sample(2)]))


@pytest.mark.parametrize(
    ("row", "key", "value"),
    [
        (0, "data_mode", "AUTHENTIC"),
        (0, "mode", "PUBLISHED"),
        (0, "nfr04_certified", 0),
        (0, "fixture_id", "not-an-id"),
        (0, "ticks", True),
        (0, "cadence", 31),
        (0, "routes", []),
        (0, "memory_root_pids", [3, 3]),
        (0, "memory_root_pids", [True]),
        (1, "tick", 0),
        (1, "tick", True),
        (1, "tick_ok", 1),
        (1, "at", _at(-1)),
        (1, "elapsed_seconds", 100.0),
        (1, "elapsed_seconds", "0.1"),
        (1, "reads", []),
        (2, "planned_ticks", 0),
        (2, "recorded_ticks", 0),
        (2, "attempted_ticks", 0),
        (2, "all_reads_ok_ticks", 0),
        (2, "sampled_read_availability", 0.0),
        (2, "sampled_peak_tree_rss_bytes", 42),
        (2, "excluded_ticks", 1),
        (2, "exit_code", False),
        (2, "nfr03_certified", True),
        (2, "http_statuses", {}),
        (2, "attempt_latency_ms", {}),
        (2, "rss_samples", 0),
        (2, "state", "PASS_FIXTURE_SOAK"),
        (2, "elapsed_seconds", 0.08),
    ],
)
def test_inconsistent_or_mislabelled_witness_is_rejected(row: int, key: str, value: object) -> None:
    rows = [_begin(), _sample(1), _end()]
    rows[row][key] = value
    with pytest.raises(ValueError):
        _check(_encode(rows))


@pytest.mark.parametrize(
    "kind", ["route", "status", "outcome", "negative_latency", "root", "absent_rss"]
)
def test_inconsistent_nested_fields_are_rejected(kind: str) -> None:
    rows = [_begin(), _sample(1), _end()]
    sample = rows[1]
    if kind == "route":
        sample["reads"][0]["route"] = "ready"
    elif kind == "status":
        sample["reads"][0]["status"] = 503
    elif kind == "outcome":
        sample["reads"][0]["outcome"] = "PREFLIGHT_REFUSED"
        sample["reads"][0]["status"] = sample["reads"][0]["ms"] = None
    elif kind == "negative_latency":
        sample["reads"][0]["ms"] = -1.0
    elif kind == "root":
        sample["memory"]["processes"] = 0
    else:
        sample["memory"]["rss_bytes"] = None
    with pytest.raises(EvidenceError):
        _check(_encode(rows))


@pytest.mark.parametrize("outcome", ["TIMEOUT", "TRANSPORT_ERROR", "INVALID_RESPONSE"])
def test_non_200_without_attempt_to_read_body_is_an_http_error(outcome: str) -> None:
    sample = _sample(1)
    sample["reads"][0].update(status=503, outcome=outcome)
    with pytest.raises(EvidenceError, match="HTTP status"):
        _check(_encode([_begin(), sample]))


def test_invalid_framing_or_hash_and_extra_records_refuse() -> None:
    begin, sample, end = _begin(), _sample(1), _end()
    raw = _encode([begin, sample, end])
    with pytest.raises(EvidenceError, match="SHA"):
        audit(raw, "0" * 64)
    for corrupted in (
        b"",
        raw[:-1],
        raw + b"\n",
        _encode([begin, sample, end, copy.deepcopy(end)]),
        raw.replace(b'"tick": 1, ', b'"tick": 2, "tick": 1, '),
        raw.replace(b'"ms": 1.5', b'"ms": NaN'),
        raw.replace(b'"ms": 1.5', b'"ms": 1e400'),
        b"x" * (MAX_BYTES + 1),
        b"\n" * 3000,
        b"x" * 8200 + b"\n",
    ):
        with pytest.raises(EvidenceError):
            _check(corrupted)


@pytest.mark.parametrize(("test", "code"), [("sealed", 0), ("incomplete", 1), ("bad", 2)])
def test_cli_never_echoes_untrusted_content(test: str, code: int) -> None:
    rows = [_begin(), _sample(1), _end()] if test == "sealed" else [_begin(), _sample(1)]
    if test == "bad":
        rows[0]["mode"] = "PRIVATE_PAYLOAD_LITERAL"
    raw = _encode(rows)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "tools.audit_fixture_soak",
            "--expected-sha256",
            hashlib.sha256(raw).hexdigest(),
        ],
        input=raw,
        capture_output=True,
        check=False,
        timeout=5,
    )
    assert result.returncode == code
    assert b"PRIVATE_PAYLOAD_LITERAL" not in result.stdout + result.stderr
