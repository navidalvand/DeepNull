"""Synthetic point-in-time QA, not traceable data or release evidence."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from typing import cast

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from deepnull.clock import HORIZON
from deepnull.domain.assets import Asset, canonical_unit
from deepnull.domain.forecast import Direction
from deepnull.domain.observations import (
    AvailabilityBasis,
    DataOrigin,
    Observation,
    Quality,
    QuoteKind,
)
from deepnull.features.builder import FeatureSnapshot, QuoteRequirement, build_market_snapshot
from deepnull.features.calendar import CalendarVersion, MarketCalendar, MarketSession, SessionState
from deepnull.features.coverage_audit import (
    CoverageCutoff,
    CoverageEvidence,
    CoveragePlan,
    audit_historical_coverage,
)
from deepnull.features.labels import LabelPolicy, decide_label_origin, resolve_label

_T = datetime(2026, 1, 2, 10, tzinfo=UTC)
_MIN = timedelta(minutes=1)
_US = timedelta(microseconds=1)
_GOLD = Asset.GOLD_18K_IRR_PER_GRAM
_USD = Asset.USD_IRR_FREE
_XAU = Asset.XAUUSD_USD_PER_TROY_OZ
_REQUIRED = (
    QuoteRequirement(asset=_GOLD, source_id="fixture:gold", max_age=_MIN),
    QuoteRequirement(asset=_USD, source_id="fixture:fx", max_age=_MIN),
    QuoteRequirement(asset=_XAU, source_id="fixture:xau", max_age=_MIN),
)
_POLICY = LabelPolicy(
    source_id="fixture:gold",
    origin=DataOrigin.FIXTURE,
    version="coverage-label-v1",
    calendar_source_id="fixture:gold",
    base_max_age=_MIN,
    lateness=_MIN,
)


def _calendar(state: SessionState = SessionState.OPEN) -> MarketCalendar:
    sessions = tuple(
        MarketSession(
            asset=req.asset,
            source_id=req.source_id,
            starts_at=_T - HORIZON,
            ends_at=_T + 8 * HORIZON,
            state=state,
        )
        for req in _REQUIRED
    )
    return MarketCalendar(
        (
            CalendarVersion(
                version=f"fixture-coverage-{state.value.lower()}",
                known_at=_T - 2 * HORIZON,
                origin=DataOrigin.FIXTURE,
                sessions=sessions,
            ),
        )
    )


def _quote(
    req: QuoteRequirement,
    at: datetime,
    value: str = "100.005",
    *,
    revision: int = 1,
    available: datetime | None = None,
    key: str | None = None,
) -> Observation:
    seen = at if available is None else available
    event_key = key or f"synthetic:{req.source_id}:{at.isoformat()}"
    return Observation(
        asset=req.asset,
        source_id=req.source_id,
        event_key=event_key,
        revision=revision,
        event_at=at,
        available_at=seen,
        ingested_at=seen,
        basis=AvailabilityBasis.LIVE_OBSERVED,
        raw_value=Decimal(value),
        raw_unit=canonical_unit(req.asset),
        payload_hash=sha256(f"{event_key}:{revision}:{value}".encode()).hexdigest(),
        quality=Quality.VALID,
        kind=QuoteKind.QUOTE,
        origin=DataOrigin.FIXTURE,
    )


def _snapshot(
    at: datetime, rows: tuple[Observation, ...], calendar: MarketCalendar
) -> FeatureSnapshot:
    return build_market_snapshot(
        rows,
        _REQUIRED,
        as_of=at,
        grid_minutes=5,
        origin=DataOrigin.FIXTURE,
        calendar=calendar,
        windows=(15,),
    )


def _evidence(
    at: datetime,
    *,
    state: SessionState = SessionState.OPEN,
    target: str | None = "101",
    omit: Asset | None = None,
    pending: bool = False,
) -> CoverageEvidence:
    cal = _calendar(state)
    rows = tuple(
        _quote(r, point) for r in _REQUIRED if r.asset is not omit for point in (at - 15 * _MIN, at)
    )
    if target is not None:
        rows += (_quote(_REQUIRED[0], at + HORIZON, target),)
    label = decide_label_origin(rows, as_of=at, policy=_POLICY, calendar=cal)
    return CoverageEvidence(
        cutoff=at,
        snapshot=_snapshot(at, rows, cal),
        label_origin=label,
        outcome=None
        if pending or state is not SessionState.OPEN
        else resolve_label(label, rows, now=label.matures_at, calendar=cal),
    )


def _plan(*slots: CoverageCutoff) -> CoveragePlan:
    return CoveragePlan(
        cutoffs=tuple(slots), requirements=_REQUIRED, grid_minutes=5, label_policy=_POLICY
    )


def _open(at: datetime = _T) -> CoverageCutoff:
    return CoverageCutoff(cutoff=at, session_state=SessionState.OPEN)


def test_exact_predeclared_denominators_co_coverage_and_no_gap_substitution() -> None:
    a, b, c, d, e, f, g, h = (_T + i * _MIN for i in (0, 15, 65, 70, 75, 80, 145, 150))
    plan = _plan(
        _open(a),
        _open(b),
        _open(c),
        _open(d),
        CoverageCutoff(cutoff=e, session_state=SessionState.CLOSED),
        CoverageCutoff(cutoff=f, session_state=SessionState.UNKNOWN),
        _open(g),
        _open(h),
    )
    evidence = (
        CoverageEvidence(cutoff=a),
        _evidence(b),
        _evidence(c, target=None),
        _evidence(d, target="100.01"),
        _evidence(e, state=SessionState.CLOSED),
        _evidence(f, state=SessionState.UNKNOWN),
        _evidence(g, target="99", omit=_USD),
        _evidence(h, pending=True),
    )
    report = audit_historical_coverage(plan, evidence, analysis_at=h + 2 * HORIZON)
    assert report.origin is DataOrigin.FIXTURE
    assert (report.scheduled, report.open_slots, report.closed_slots, report.unknown_slots) == (
        8,
        6,
        1,
        1,
    )
    assert report.open_missing_snapshots == 1 and report.open_co_coverage == 4 / 6
    assert report.open_available_by_asset == ((_GOLD, 5), (_USD, 4), (_XAU, 5))
    assert (
        report.open_all_required,
        report.open_resolved,
        report.open_unresolved,
        report.open_pending,
    ) == (4, 3, 1, 2)
    assert (report.open_pending_before_maturity, report.open_no_final_after_maturity) == (0, 2)
    assert report.paired_resolved == 2 and report.paired_classes == (
        (Direction.UP, 1),
        (Direction.FLAT, 1),
        (Direction.DOWN, 0),
    )
    assert report.nonoverlap_open_cutoffs == (a, d, g)
    assert report.nonoverlap_paired_resolved == 1
    assert report.nonoverlap_paired_classes == (
        (Direction.UP, 0),
        (Direction.FLAT, 1),
        (Direction.DOWN, 0),
    )


def test_missing_final_label_is_distinct_from_an_immature_slot() -> None:
    row = _evidence(_T, pending=True)
    assert row.label_origin is not None
    plan = _plan(_open())
    exact_maturity = row.label_origin.matures_at
    before = audit_historical_coverage(plan, (row,), analysis_at=exact_maturity - _US)
    assert (before.open_pending_before_maturity, before.open_no_final_after_maturity) == (1, 0)
    at = audit_historical_coverage(plan, (row,), analysis_at=exact_maturity)
    assert (at.open_pending_before_maturity, at.open_no_final_after_maturity) == (0, 1)
    assert before.open_pending == at.open_pending == 1
    assert before.paired_resolved == at.paired_resolved == 0


def test_later_label_revision_remains_distinct_from_current_feature_cutoff() -> None:
    cal = _calendar()
    known = tuple(_quote(req, _T) for req in _REQUIRED)
    target = _quote(_REQUIRED[0], _T + HORIZON, "101")
    revised = _quote(
        _REQUIRED[0],
        target.event_at,
        "99",
        revision=2,
        available=_T + 3 * HORIZON,
        key=target.event_key,
    )
    late_base = _quote(
        _REQUIRED[0], _T, "95", revision=2, available=_T + _US, key=known[0].event_key
    )
    observations = (*known, target, revised, late_base)
    snapshot = _snapshot(_T, observations, cal)
    assert snapshot.snapshot_sha256 == _snapshot(_T, known, cal).snapshot_sha256
    origin = decide_label_origin(observations, as_of=_T, policy=_POLICY, calendar=cal)
    assert origin.base == known[0]
    first = resolve_label(origin, observations, now=origin.matures_at, calendar=cal)
    second = resolve_label(
        origin, observations, now=revised.available_at, calendar=cal, previous=first
    )
    assert (
        first.direction is Direction.UP
        and second.direction is Direction.DOWN
        and second.revision == 2
    )
    plan = _plan(_open())
    row = CoverageEvidence(cutoff=_T, snapshot=snapshot, label_origin=origin, outcome=first)
    before = audit_historical_coverage(plan, (row,), analysis_at=_T + 2 * HORIZON)
    assert before.paired_classes == ((Direction.UP, 1), (Direction.FLAT, 0), (Direction.DOWN, 0))
    with pytest.raises(ValueError, match="not known by the analysis cutoff"):
        audit_historical_coverage(
            plan, (replace(row, outcome=second),), analysis_at=revised.available_at - _US
        )
    after = audit_historical_coverage(
        plan, (replace(row, outcome=second),), analysis_at=revised.available_at
    )
    assert after.paired_classes == ((Direction.UP, 0), (Direction.FLAT, 0), (Direction.DOWN, 1))
    assert before.open_available_by_asset == after.open_available_by_asset


def test_no_pairing_across_gold_revision_or_distinct_label_origins() -> None:
    p = _plan(_open())
    a = _evidence(_T)
    assert a.label_origin is not None and a.label_origin.base is not None and a.outcome is not None
    wrong_base = replace(a.label_origin.base, revision=2, payload_hash="c" * 64)
    wrong_origin = replace(a.label_origin, base=wrong_base)
    wrong_outcome = replace(a.outcome, origin=wrong_origin)
    now = _T + 2 * HORIZON
    with pytest.raises(ValueError, match="exact supplied label origin"):
        audit_historical_coverage(p, (replace(a, outcome=wrong_outcome),), analysis_at=now)
    with pytest.raises(ValueError, match="gold revision"):
        audit_historical_coverage(
            p, (replace(a, label_origin=wrong_origin, outcome=wrong_outcome),), analysis_at=now
        )
    with pytest.raises(ValueError, match="exact supplied label origin"):
        audit_historical_coverage(p, (replace(a, label_origin=None),), analysis_at=now)


@pytest.mark.parametrize(
    "case",
    [
        "future_current",
        "future_lag",
        "wrong_source",
        "wrong_cohort",
        "wrong_origin",
        "wrong_grid",
        "duplicate",
        "duplicate_value",
        "unknown_family",
        "unbounded_decimal",
        "changed_value",
        "stale_lag",
        "missing_field",
        "missing_marker",
        "bad_price",
    ],
)
def test_feature_availability_requires_exact_current_evidence_and_no_lag_leakage(case: str) -> None:
    p = _plan(_open())
    row = _evidence(_T)
    snap = row.snapshot
    assert snap is not None
    (current,) = (x for x in snap.provenance if x.key == "gold")
    (lag,) = (x for x in snap.provenance if x.key == "gold_return_15m")
    if case in ("future_current", "future_lag", "wrong_source", "bad_price"):
        needle = lag if case == "future_lag" else current
        if case.startswith("future"):
            bad = replace(needle, available_at=needle.event_at + _US)
        elif case == "wrong_source":
            bad = replace(current, source_id="fixture:other")
        else:
            bad = replace(current, price_decimal="Infinity")
        snap = replace(
            snap, provenance=tuple(bad if fact is needle else fact for fact in snap.provenance)
        )
    elif case == "wrong_cohort":
        snap = replace(snap, origin=DataOrigin.OBSERVED)
    elif case == "wrong_origin":
        snap = replace(snap, as_of=_T + _US)
    elif case == "wrong_grid":
        snap = replace(snap, grid_minutes=60)
    elif case == "duplicate":
        snap = replace(snap, provenance=(*snap.provenance, current))
    elif case == "duplicate_value":
        snap = replace(snap, values=(*snap.values, snap.values[0]))
    elif case == "changed_value":
        snap = replace(
            snap, values=tuple((k, 2.0 if k == "gold_price" else v) for k, v in snap.values)
        )
    elif case in ("unknown_family", "unbounded_decimal", "stale_lag"):
        needle = lag if case == "stale_lag" else current
        if case == "unknown_family":
            bad = replace(current, key="xau")
        elif case == "unbounded_decimal":
            bad = replace(current, price_decimal="0" * 65)
        else:
            bad = replace(lag, event_at=lag.event_at - 2 * _MIN)
        snap = replace(
            snap, provenance=tuple(bad if fact is needle else fact for fact in snap.provenance)
        )
    elif case == "missing_field":
        snap = replace(snap, values=tuple((k, v) for k, v in snap.values if k != "usd_price"))
    else:
        snap = replace(snap, missing=("gold",))
    with pytest.raises(ValueError):
        audit_historical_coverage(p, (replace(row, snapshot=snap),), analysis_at=_T + 2 * HORIZON)


def test_scope_cannot_drop_reorder_or_mix_synthetic_ledgers() -> None:
    next_t = _T + 15 * _MIN
    p = _plan(_open(), _open(next_t))
    a, b = _evidence(_T), _evidence(next_t)
    with pytest.raises(ValueError, match="one-for-one"):
        audit_historical_coverage(p, (a,), analysis_at=_T + 3 * HORIZON)
    with pytest.raises(ValueError, match="one-for-one"):
        audit_historical_coverage(p, (a, b), analysis_at=_T)
    for wrong in ((b, a), (a, a)):
        with pytest.raises(ValueError, match="order and cutoff"):
            audit_historical_coverage(p, wrong, analysis_at=_T + 3 * HORIZON)
    for wrong_plan in ((_open(), _open()), (_open(next_t), _open())):
        with pytest.raises(ValueError, match="strictly chronological"):
            _plan(*wrong_plan)
    with pytest.raises(ValueError, match="bounded fixture plan"):
        replace(p, label_policy=replace(_POLICY, allow_estimates=True))
    with pytest.raises(ValueError, match="bounded fixture plan"):
        replace(
            p,
            label_policy=replace(
                _POLICY,
                source_id="authorized-looking",
                calendar_source_id=None,
                origin=DataOrigin.OBSERVED,
            ),
        )
    with pytest.raises(ValueError, match="pinned gold"):
        replace(
            p, label_policy=replace(_POLICY, source_id="fixture:other", calendar_source_id=None)
        )
    with pytest.raises(ValueError, match="bounded fixture plan"):
        _plan(*((_open(),) * 50_001))
    with pytest.raises(ValueError, match="full label maturity"):
        _plan(_open(datetime.max.replace(tzinfo=UTC)))
    with pytest.raises(ValueError, match="timezone-aware"):
        _open(_T.replace(tzinfo=None))


def test_undefined_coverage_and_no_resolved_signal_for_calendar_closed() -> None:
    closed = CoverageCutoff(cutoff=_T, session_state=SessionState.CLOSED)
    result = audit_historical_coverage(
        _plan(closed), (_evidence(_T, state=SessionState.CLOSED),), analysis_at=_T + 2 * HORIZON
    )
    assert (
        result.open_co_coverage is None
        and result.closed_slots == 1
        and not result.nonoverlap_open_cutoffs
    )
    assert result.paired_resolved == result.nonoverlap_paired_resolved == 0
    with pytest.raises(ValueError, match="session"):
        audit_historical_coverage(_plan(closed), (_evidence(_T),), analysis_at=_T + 2 * HORIZON)
    with pytest.raises(ValueError, match="predeclared session"):
        CoverageCutoff(cutoff=_T, session_state=cast(SessionState, "OPEN"))


@given(st.lists(st.integers(0, 240), min_size=1, max_size=35, unique=True))
@settings(max_examples=30, deadline=None)
def test_nonoverlap_is_fixed_on_utc_open_schedule_before_evidence(offsets: list[int]) -> None:
    zone = timezone(timedelta(hours=3, minutes=30))
    cutoffs = tuple(_open((_T + i * _MIN).astimezone(zone)) for i in sorted(offsets))
    p = _plan(*cutoffs)
    rows = tuple(CoverageEvidence(cutoff=s.cutoff) for s in cutoffs)
    audit = audit_historical_coverage(p, rows, analysis_at=_T + 8 * HORIZON)
    selected = audit.nonoverlap_open_cutoffs
    assert selected[0] == cutoffs[0].cutoff and audit.paired_resolved == 0
    for slot in cutoffs:
        if slot.cutoff not in selected:
            assert any(a < slot.cutoff <= a + HORIZON + _POLICY.tolerance for a in selected)
    assert all(t.tzinfo is UTC for t in selected)
