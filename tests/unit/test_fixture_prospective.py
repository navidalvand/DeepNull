"""Synthetic JSON inputs only; no DB, workers, credentials or real outcomes."""

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any, cast
from uuid import UUID

import pytest

from deepnull.clock import HORIZON, utc_iso
from deepnull.evaluation.fixture_prospective import (
    MAX_FIXTURE_AUDIT_BYTES,
    MAX_FIXTURE_PROSPECTIVE_SLOTS,
    FixtureProspectiveRefused,
    _check_nesting,
    audit_fixture_prospective,
)

_T = datetime(2025, 1, 2, 10, tzinfo=UTC)
_SEC = timedelta(seconds=1)
_MIN = timedelta(minutes=1)
_US = timedelta(microseconds=1)


def _uuid(n: int) -> str:
    return str(UUID(int=n))


def _native() -> dict[str, Any]:
    origins = [_T + n * _MIN for n in (0, 15, 66, 132, 198, 265)]
    statuses = ("ISSUED", "LATE", "MISSED", "ABSTAINED", "ISSUED", "PENDING")
    slots = [
        {"slot_id": _uuid(i), "session_id": _uuid(session), "cutoff": utc_iso(at)}
        for i, (at, session) in enumerate(
            zip(origins, (31, 31, 31, 32, 32, 33), strict=True), start=1
        )
    ]
    results: list[dict[str, Any]] = [
        {
            "slot_id": slot["slot_id"],
            "cutoff": slot["cutoff"],
            "target_at": utc_iso(at + HORIZON),
            "issuance": status,
            "decision_at": utc_iso(at + delay * _SEC) if delay is not None else None,
        }
        for slot, at, status, delay in zip(
            slots, origins, statuses, (10, 30, 45, 5, 20, None), strict=True
        )
    ]
    results[0].update(
        forecast_id=_uuid(101),
        probabilities={"up": 0.6, "flat": 0.3, "down": 0.1},
        outcome={
            "outcome_id": _uuid(201),
            "revision": 1,
            "status": "RESOLVED",
            "resolved_at": utc_iso(origins[0] + HORIZON + 5 * _MIN),
            "actual": "UP",
        },
    )
    results[3].update(
        forecast_id=_uuid(104),
        reasons=["NO_APPROVED_MODEL"],
        outcome={
            "outcome_id": _uuid(204),
            "revision": 1,
            "status": "UNRESOLVED",
            "resolved_at": utc_iso(origins[3] + HORIZON + 5 * _MIN),
        },
    )
    results[4].update(forecast_id=_uuid(105), probabilities={"up": 1, "flat": 0, "down": 0})
    return {
        "schema": "deepnull.fixture-prospective-input.v1",
        "cohort": "FIXTURE",
        "frozen_at": utc_iso(_T - _MIN),
        "as_of": utc_iso(origins[-1] + 10 * _SEC),
        "policy": {
            "issue_delay_us": 30_000_000,
            "target_tolerance_us": 300_000_000,
            "lateness_us": 0,
        },
        "slots": slots,
        "results": results,
    }


def _raw(doc: dict[str, Any]) -> bytes:
    return json.dumps(doc, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _audit(raw: bytes) -> dict[str, object]:
    return audit_fixture_prospective(raw, expected_sha256=sha256(raw).hexdigest())


def _nested(value: dict[str, object]) -> dict[str, object]:
    return cast(dict[str, object], value["audit"])


def test_well_formed_deep_json_is_refused_before_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = b"[" * 9 + b"null" + b"]" * 9
    assert isinstance(json.loads(raw), list)

    def decode(*args: object, **kwargs: object) -> None:
        pytest.fail("excessive nesting must be rejected before JSON decoding")

    monkeypatch.setattr(json, "loads", decode)
    with pytest.raises(FixtureProspectiveRefused, match="Invalid fixture prospective document"):
        _audit(raw)


def test_json_nesting_preflight_ignores_escaped_strings() -> None:
    raw = json.dumps({"text": '[{\\"' * 20 + "]]}\\"}).encode()
    _check_nesting(raw)
    with pytest.raises(ValueError, match="unbalanced fixture JSON"):
        _check_nesting(b"]")


def test_projects_full_fixture_denominators_and_scope_with_stable_nominal_selection() -> None:
    doc = _native()
    raw = _raw(doc)
    result = _audit(raw)
    assert result == json.loads(json.dumps(result, allow_nan=False))
    assert {key: value for key, value in result.items() if key != "audit"} == {
        "schema": "deepnull.fixture-prospective-audit.v1",
        "cohort": "FIXTURE",
        "status": "FIXTURE_QA",
        "publication_mode": "COLLECT_ONLY",
        "admission_granted": False,
        "input_sha256": sha256(raw).hexdigest(),
    }
    audit = _nested(result)
    assert (audit["cohort"], audit["as_of"]) == ("FIXTURE", doc["as_of"])
    assert audit["first_origin"] == utc_iso(_T)
    assert audit["last_matured_origin"] == utc_iso(_T + 198 * _MIN)
    assert {
        k: audit[k]
        for k in (
            "eligible_sessions",
            "eligible_origins",
            "issue_pending",
            "missed",
            "late",
            "abstained",
            "issued",
            "pending_outcomes",
            "unresolved_outcomes",
            "resolved_outcomes",
            "matured",
            "matured_resolved",
            "nonoverlapping_matured",
            "nonoverlapping_matured_resolved",
        )
    } == {
        "eligible_sessions": 3,
        "eligible_origins": 6,
        "issue_pending": 1,
        "missed": 1,
        "late": 1,
        "abstained": 1,
        "issued": 2,
        "pending_outcomes": 4,
        "unresolved_outcomes": 1,
        "resolved_outcomes": 1,
        "matured": 2,
        "matured_resolved": 1,
        "nonoverlapping_matured": 2,
        "nonoverlapping_matured_resolved": 1,
    }
    assert audit["issued_p95_seconds"] == 20
    assert audit["forecast_coverage"] == 2 / 6
    assert audit["label_coverage_on_matured_forecasts"] == 1 / 2
    assert audit["nonoverlapping_slots"] == [_uuid(i) for i in (1, 3, 4, 5, 6)]
    assert set(audit).isdisjoint(
        {"source_provenance_sha256", "sample_counts_floor_met", "accuracy"}
    )
    assert all(len(str(audit[key])) == 64 for key in ("schedule_sha256", "results_sha256"))
    doc["slots"].reverse()
    doc["results"].reverse()
    reordered = _audit(_raw(doc))
    assert reordered["input_sha256"] != result["input_sha256"]
    assert reordered["audit"] == audit


def test_empty_schedule_does_not_invent_ratios_latency_or_outcomes() -> None:
    doc = _native() | {"slots": [], "results": []}
    result = _nested(_audit(_raw(doc)))
    assert result["eligible_origins"] == result["eligible_sessions"] == result["matured"] == 0
    assert result["nonoverlapping_slots"] == []
    for field in (
        "first_origin",
        "last_matured_origin",
        "issued_p95_seconds",
        "forecast_coverage",
        "label_coverage_on_matured_forecasts",
    ):
        assert result[field] is None


@pytest.mark.parametrize("pin", ["a" * 63, "A" * 64, "0" * 64, True, None])
def test_expected_digest_is_required_before_decode(pin: object) -> None:
    with pytest.raises(FixtureProspectiveRefused, match="SHA-256"):
        audit_fixture_prospective(b"not-json-private-input", expected_sha256=cast(str, pin))


@pytest.mark.parametrize("raw", [b"", b"a" * (MAX_FIXTURE_AUDIT_BYTES + 1), bytearray(b"{}")])
def test_bytes_type_and_cap(raw: object) -> None:
    with pytest.raises(FixtureProspectiveRefused, match="byte limit"):
        _audit(cast(bytes, raw))


@pytest.mark.parametrize(
    "raw",
    [
        b"\xff",
        b"\xef\xbb\xbf{}",
        b"[]",
        b'{"a":1,"\\u0061":2}',
        b'{"a": {"a":1,"a":2}}',
        b"[" * 2000,
        b'{"a":' + b"1" * 20 + b"}",
    ],
)
def test_malformed_json_is_refused_without_raw_details(raw: bytes) -> None:
    with pytest.raises(FixtureProspectiveRefused, match=r"^Invalid fixture prospective document$"):
        _audit(raw)


@pytest.mark.parametrize("lane", ["AUTHENTIC_SHADOW", "OBSERVED", "fixture", True, None])
def test_authentic_and_untyped_scope_are_refused(lane: object) -> None:
    with pytest.raises(FixtureProspectiveRefused):
        _audit(_raw(_native() | {"cohort": lane}))


@pytest.mark.parametrize(
    "path",
    [
        (),
        ("policy",),
        ("slots", 0),
        ("results", 0),
        ("results", 0, "probabilities"),
        ("results", 0, "outcome"),
    ],
)
def test_unknown_fields_at_every_level_are_refused(path: tuple[str | int, ...]) -> None:
    doc = _native()
    target: Any = doc
    for key in path:
        target = target[key]
    target["verified_shadow"] = "never-include-input-in-diagnostics"
    with pytest.raises(FixtureProspectiveRefused, match=r"^Invalid fixture prospective document$"):
        _audit(_raw(doc))


@pytest.mark.parametrize("lane", ["slots", "results"])
def test_above_row_cap_is_rejected_before_domain_audit(lane: str) -> None:
    doc = _native()
    doc[lane] = [doc[lane][0] if lane == "slots" else doc[lane][-1]] * (
        MAX_FIXTURE_PROSPECTIVE_SLOTS + 1
    )
    raw = _raw(doc)
    assert len(raw) < MAX_FIXTURE_AUDIT_BYTES
    with pytest.raises(FixtureProspectiveRefused, match=r"^Invalid fixture prospective document$"):
        _audit(raw)


@pytest.mark.parametrize(
    "bad_id",
    [str(UUID(int=0)), "00000000-0000-0000-0000-0000000000AA", "00000000000000000000000000000001"],
)
def test_uuid_must_be_canonical_and_not_nil(bad_id: str) -> None:
    doc = _native()
    for target, key in (
        (doc["slots"][0], "session_id"),
        (doc["slots"][0], "slot_id"),
        (doc["results"][0], "forecast_id"),
        (doc["results"][0]["outcome"], "outcome_id"),
    ):
        old = target[key]
        target[key] = bad_id
        with pytest.raises(FixtureProspectiveRefused):
            _audit(_raw(doc))
        target[key] = old


@pytest.mark.parametrize(
    "stamp",
    [
        "2025-01-02 10:00:00Z",
        "2025-01-02T10:00:00+00:00",
        "2025-01-02T10:00:00",
        "2025-01-02T10:00:00.000000Z",
        "2025-01-02T10:00:00.1Z",
        "2025-01-02T10:00:60Z",
    ],
)
def test_utc_stamps_are_exact_canonical_encoding(stamp: str) -> None:
    doc = _native()
    doc["slots"][0]["cutoff"] = stamp
    with pytest.raises(FixtureProspectiveRefused):
        _audit(_raw(doc))


@pytest.mark.parametrize(
    "token",
    [
        b"true",
        b'"0.6"',
        b"NaN",
        b"Infinity",
        b"-1e-900",
        b"1e-900",
        b"1.0000000000000000001",
        b"1e999",
        b"0.9",
    ],
)
def test_bad_probabilities_are_never_corrected_or_treated_as_absence(token: bytes) -> None:
    raw = _raw(_native()).replace(b'"up":0.6', b'"up":' + token, 1)
    with pytest.raises(FixtureProspectiveRefused):
        _audit(raw)


@pytest.mark.parametrize(
    "key,value",
    [
        ("issue_delay_us", True),
        ("issue_delay_us", 0),
        ("issue_delay_us", 30_000_000.0),
        ("target_tolerance_us", 300_000_001),
        ("lateness_us", 604_800_000_001),
    ],
)
def test_strict_frozen_policy_bounds(key: str, value: object) -> None:
    doc = _native()
    doc["policy"][key] = value
    with pytest.raises(FixtureProspectiveRefused):
        _audit(_raw(doc))


@pytest.mark.parametrize(
    "failure",
    [
        "drop",
        "repeat",
        "unreached",
        "too_early_freeze",
        "wrong_horizon",
        "issued_on_deadline",
        "not_mature",
        "future_correction",
        "past_pending_deadline",
        "forecast_reused",
        "wrong_label",
        "abstained_reasons",
        "session_recurs",
    ],
)
def test_domain_chronology_issuance_and_maturity_are_not_weakened(failure: str) -> None:
    doc = _native()
    if failure == "drop":
        doc["results"].pop()
    elif failure == "repeat":
        doc["results"][-1] = doc["results"][0]
    elif failure == "unreached":
        doc["as_of"] = utc_iso(_T + 265 * _MIN - _US)
    elif failure == "too_early_freeze":
        doc["frozen_at"] = utc_iso(_T + _US)
    elif failure == "wrong_horizon":
        doc["results"][0]["target_at"] = utc_iso(_T + HORIZON + _US)
    elif failure == "issued_on_deadline":
        doc["results"][0]["decision_at"] = utc_iso(_T + 30 * _SEC)
    elif failure == "not_mature":
        doc["results"][0]["outcome"]["resolved_at"] = utc_iso(_T + HORIZON + 5 * _MIN - _US)
    elif failure == "future_correction":
        doc["results"][0]["outcome"]["resolved_at"] = utc_iso(_T + 265 * _MIN + 10 * _SEC + _US)
    elif failure == "past_pending_deadline":
        doc["as_of"] = utc_iso(_T + 265 * _MIN + 30 * _SEC)
    elif failure == "forecast_reused":
        doc["results"][0]["forecast_id"] = doc["results"][4]["forecast_id"]
    elif failure == "wrong_label":
        doc["results"][0]["outcome"]["actual"] = "NO_SIGNAL"
    elif failure == "abstained_reasons":
        doc["results"][3]["reasons"] = ["NO_APPROVED_MODEL", "NO_APPROVED_MODEL"]
    else:
        doc["slots"][-1]["session_id"] = doc["slots"][0]["session_id"]
    with pytest.raises(FixtureProspectiveRefused):
        _audit(_raw(doc))
