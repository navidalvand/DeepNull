"""Synthetic schedule-only cases; no durable slots, jobs, or signals."""

from datetime import UTC, datetime, timedelta, timezone
from typing import cast
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from deepnull.clock import HORIZON
from deepnull.config import Grid
from deepnull.domain.assets import Asset
from deepnull.domain.forecast import Reason
from deepnull.domain.observations import DataOrigin
from deepnull.features.calendar import CalendarVersion, MarketCalendar, MarketSession, SessionState
from deepnull.operations.slot_plan import MAX_PLANNED_SLOTS, PlannedSlot, PlanState, plan_slots
from deepnull.policy.quality import VerifiedCadence, calendar_revision_sha256

_AT = datetime(2026, 8, 1, 9, 3, 5, 654321, tzinfo=UTC)
_MIN = timedelta(minutes=1)
_SEC = timedelta(seconds=1)
_US = timedelta(microseconds=1)
_DELAY = 30 * _SEC
_GOLD = Asset.GOLD_18K_IRR_PER_GRAM


def _cadence(anchor: datetime = _AT, grid: Grid = 5) -> VerifiedCadence:
    return VerifiedCadence(grid_minutes=grid, anchor=anchor, approval_sha256="2" * 64)


def _session(
    starts_at: datetime = _AT - HORIZON,
    ends_at: datetime = _AT + 12 * HORIZON,
    *,
    state: SessionState = SessionState.OPEN,
    source: str | None = None,
    asset: Asset = _GOLD,
) -> MarketSession:
    return MarketSession(
        asset=asset, source_id=source, starts_at=starts_at, ends_at=ends_at, state=state
    )


def _version(
    *sessions: MarketSession,
    known: datetime = _AT - 2 * HORIZON,
    name: str = "fixture-v1",
    origin: DataOrigin = DataOrigin.FIXTURE,
) -> CalendarVersion:
    return CalendarVersion(version=name, known_at=known, sessions=tuple(sessions), origin=origin)


def test_uses_explicit_phase_canonical_utc_and_exclusive_deadline() -> None:
    tz = timezone(timedelta(hours=3, minutes=30))
    cadence = _cadence(_AT.astimezone(tz))
    version = _version(_session())
    rows = plan_slots(
        starts_at=(_AT - _US).astimezone(tz),
        ends_at=(_AT + 15 * _MIN).astimezone(tz),
        report_at=_AT + 5 * _MIN + _DELAY - _US,
        cadence=cadence,
        calendar=MarketCalendar((version,)),
    )
    assert tuple(row.cutoff for row in rows) == (_AT, _AT + 5 * _MIN, _AT + 10 * _MIN)
    assert all(cadence.includes(row.cutoff) and row.cutoff.tzinfo is UTC for row in rows)
    assert all(
        row.target_at - row.cutoff == HORIZON and row.deadline_at - row.cutoff == _DELAY
        for row in rows
    )
    assert [row.state for row in rows] == [PlanState.MISSED, PlanState.PENDING, PlanState.UPCOMING]
    assert [row.reason for row in rows] == [Reason.MISSED_SLOT, None, None]
    digest = calendar_revision_sha256(version)
    assert all(
        row.asset is _GOLD and row.origin is DataOrigin.FIXTURE and row.grid_minutes == 5
        for row in rows
    )
    assert all(
        row.cadence_sha256 == cadence.sha256 and row.calendar_sha256 == digest for row in rows
    )
    assert rows[1].checked_calendar_sha256 == digest and rows[0].checked_calendar_sha256 is None
    cutoff = _AT + 5 * _MIN
    at_deadline = plan_slots(
        starts_at=cutoff,
        ends_at=cutoff + _US,
        report_at=cutoff + _DELAY,
        cadence=cadence,
        calendar=MarketCalendar((version,)),
    )
    assert at_deadline[0].state is PlanState.MISSED


def test_dst_does_not_change_hour_or_calendar_cutoff() -> None:
    ny = ZoneInfo("America/New_York")
    starts = datetime(2026, 3, 8, 1, 50, tzinfo=ny)
    ends = datetime(2026, 3, 8, 3, 40, tzinfo=ny)
    version = _version(_session(starts, datetime(2026, 3, 8, 4, 10, tzinfo=ny)), known=starts)
    rows = plan_slots(
        starts_at=starts,
        ends_at=ends,
        report_at=starts,
        cadence=_cadence(starts, 30),
        calendar=MarketCalendar((version,)),
    )
    assert tuple(row.cutoff for row in rows) == (
        datetime(2026, 3, 8, 6, 50, tzinfo=UTC),
        datetime(2026, 3, 8, 7, 20, tzinfo=UTC),
    )
    assert rows[0].target_at.astimezone(ny).hour == 3
    assert rows[0].target_at - rows[0].cutoff == HORIZON
    assert [x.state for x in rows] == [
        PlanState.PENDING,
        PlanState.MARKET_CLOSED,
    ]  # 4:20 exceeds that exact session


def test_calendar_is_exact_scope_and_known_open_through_target() -> None:
    exact, other = "fixture:benchmark", "fixture:alternate"
    close_at = _AT + HORIZON
    version = _version(
        _session(_AT - _MIN, close_at, source=exact),
        _session(close_at, close_at + 2 * HORIZON, source=exact),
        _session(source=other),
        _session(asset=Asset.USD_IRR_FREE),
    )
    cal = MarketCalendar((version,))

    def scoped(source_id: str | None) -> PlannedSlot:
        return plan_slots(
            starts_at=_AT,
            ends_at=_AT + _US,
            report_at=_AT,
            cadence=_cadence(),
            calendar=cal,
            calendar_source_id=source_id,
        )[0]

    # The target equals the first half-open end; an adjacent open cannot bridge it.
    closed = scoped(exact)
    assert (closed.state, closed.reason) == (PlanState.MARKET_CLOSED, Reason.MARKET_CLOSED)
    assert scoped(other).state is PlanState.PENDING
    unknown = scoped(None)
    assert (unknown.state, unknown.reason) == (PlanState.SESSION_UNKNOWN, Reason.SESSION_UNKNOWN)
    assert unknown.calendar_sha256 == calendar_revision_sha256(version)


def test_future_known_calendar_not_visible_and_after_cutoff_open_cannot_promote() -> None:
    late = _version(_session(), known=_AT + _SEC)
    cal = MarketCalendar((late,))
    for now in (_AT - _US, _AT + 2 * _SEC, _AT + 2 * HORIZON):
        row = plan_slots(
            starts_at=_AT, ends_at=_AT + _US, report_at=now, cadence=_cadence(), calendar=cal
        )[0]
        assert row.state is PlanState.SESSION_UNKNOWN and row.calendar_version is None
        assert row.checked_calendar_sha256 is None
    future = _AT + 5 * _MIN
    for now, expected in ((_AT, PlanState.SESSION_UNKNOWN), (late.known_at, PlanState.UPCOMING)):
        projected = plan_slots(
            starts_at=future, ends_at=future + _US, report_at=now, cadence=_cadence(), calendar=cal
        )[0]
        assert projected.state is expected
    known_empty = _version(_session(state=SessionState.UNKNOWN), known=_AT, name="known-gap")
    with_gap = MarketCalendar((known_empty, late))
    row = plan_slots(
        starts_at=_AT,
        ends_at=_AT + _US,
        report_at=_AT + 2 * _SEC,
        cadence=_cadence(),
        calendar=with_gap,
    )[0]
    assert row.state is PlanState.SESSION_UNKNOWN and row.calendar_version == "known-gap"


def test_late_calendar_can_veto_pending_but_not_erase_causal_expiry() -> None:
    first = _version(_session())
    revised = _version(_session(state=SessionState.CLOSED), known=_AT + _SEC, name="fixture-v2")
    cal = MarketCalendar((revised, first))
    before = plan_slots(
        starts_at=_AT, ends_at=_AT + _US, report_at=_AT, cadence=_cadence(), calendar=cal
    )[0]
    assert before.state is PlanState.PENDING
    vetoed = plan_slots(
        starts_at=_AT, ends_at=_AT + _US, report_at=_AT + _SEC, cadence=_cadence(), calendar=cal
    )[0]
    assert vetoed.state is PlanState.MARKET_CLOSED
    assert vetoed.calendar_sha256 == calendar_revision_sha256(first)
    assert vetoed.checked_calendar_sha256 == calendar_revision_sha256(revised)
    elapsed = plan_slots(
        starts_at=_AT, ends_at=_AT + _US, report_at=_AT + _DELAY, cadence=_cadence(), calendar=cal
    )[0]
    assert elapsed.state is PlanState.MISSED and elapsed.calendar_version == first.version
    assert elapsed.checked_calendar_sha256 is None


def test_observed_mode_needs_exact_already_verified_revisions_and_never_uses_fixture() -> None:
    # Synthetic stand-ins test only the verified-input contract; nothing is admitted here.
    observed = _version(
        _session(source="reported-benchmark"), origin=DataOrigin.OBSERVED, name="observed-shape"
    )
    unchecked = _version(
        _session(source="reported-benchmark"),
        known=_AT + _SEC,
        origin=DataOrigin.OBSERVED,
        name="revised-shape",
    )
    fixture = _version(_session(source="fixture:gold"))
    cal = MarketCalendar((fixture, observed, unchecked))

    def state(now: datetime, *signed: CalendarVersion) -> PlanState:
        return plan_slots(
            starts_at=_AT,
            ends_at=_AT + _US,
            report_at=now,
            cadence=_cadence(),
            calendar=cal,
            origin=DataOrigin.OBSERVED,
            calendar_source_id="reported-benchmark",
            verified_observed_calendar_sha256=frozenset(
                calendar_revision_sha256(v) for v in signed
            ),
        )[0].state

    assert state(_AT) is PlanState.SESSION_UNKNOWN
    assert state(_AT, fixture) is PlanState.SESSION_UNKNOWN
    assert state(_AT, observed) is PlanState.PENDING
    assert state(_AT + _SEC, observed) is PlanState.SESSION_UNKNOWN
    assert state(_AT + _SEC, observed, unchecked) is PlanState.PENDING
    assert state(_AT + _DELAY, observed) is PlanState.MISSED


def test_missing_or_ambiguous_calendar_and_invalid_bounds_never_guess() -> None:
    def basic(
        *,
        starts: datetime = _AT,
        ends: datetime = _AT + _US,
        cal: MarketCalendar | None = None,
        delay: timedelta = _DELAY,
        source: str | None = None,
        origin: DataOrigin = DataOrigin.FIXTURE,
        hashes: frozenset[str] = frozenset(),
    ) -> tuple[PlanState, ...]:
        return tuple(
            x.state
            for x in plan_slots(
                starts_at=starts,
                ends_at=ends,
                report_at=_AT,
                cadence=_cadence(),
                calendar=cal,
                calendar_source_id=source,
                max_issue_delay=delay,
                origin=origin,
                verified_observed_calendar_sha256=hashes,
            )
        )

    assert basic() == (PlanState.SESSION_UNKNOWN,)
    assert basic(cal=MarketCalendar(())) == (PlanState.SESSION_UNKNOWN,)
    assert basic(starts=_AT + _US, ends=_AT + 5 * _MIN) == ()
    assert len(basic(ends=_AT + MAX_PLANNED_SLOTS * 5 * _MIN)) == MAX_PLANNED_SLOTS
    with pytest.raises(ValueError, match="row bound"):
        basic(ends=_AT + MAX_PLANNED_SLOTS * 5 * _MIN + _US)
    with pytest.raises(ValueError, match="half-open"):
        basic(ends=_AT)
    with pytest.raises(ValueError, match="timezone-aware"):
        basic(starts=_AT.replace(tzinfo=None))
    for bad in (timedelta(), 60 * _SEC + _US):
        with pytest.raises(ValueError, match="calendar policy"):
            basic(delay=bad)
    for source, origin in (
        ("unnamespaced", DataOrigin.FIXTURE),
        ("fixture:gold", DataOrigin.OBSERVED),
        ("bad/source", DataOrigin.OBSERVED),
    ):
        with pytest.raises(ValueError, match="calendar policy"):
            basic(source=source, origin=origin)
    with pytest.raises(ValueError, match="calendar policy"):
        basic(origin=DataOrigin.OBSERVED, hashes=frozenset({"not-a-digest"}))
    with pytest.raises(ValueError, match="calendar policy"):
        basic(hashes=frozenset({"a" * 64}))
    with pytest.raises(ValueError, match="ambiguous calendar"):
        MarketCalendar((_version(_session()), _version(_session(), name="second")))
    with pytest.raises(ValueError, match="overlapping calendar"):
        _version(_session(), _session())
    near_end = datetime.max.replace(tzinfo=UTC) - _MIN
    with pytest.raises(ValueError, match="full forecast horizon"):
        plan_slots(
            starts_at=near_end,
            ends_at=near_end + _US,
            report_at=near_end,
            cadence=_cadence(near_end),
            calendar=None,
        )
    with pytest.raises(ValueError, match="calendar policy"):
        plan_slots(
            starts_at=_AT,
            ends_at=_AT + _US,
            report_at=_AT,
            cadence=cast(VerifiedCadence, "unverified"),
            calendar=None,
        )


@given(start=st.integers(-3000, 3000), span=st.integers(1, 3600))
@settings(max_examples=40, deadline=None)
def test_scheduler_grid_and_time_classification_are_deterministic(start: int, span: int) -> None:
    a, b = _AT + start * _SEC, _AT + (start + span) * _SEC
    version = _version(_session(), known=_AT - 2 * HORIZON)
    cal = MarketCalendar((version,))
    cadence = _cadence()
    rows = plan_slots(starts_at=a, ends_at=b, report_at=_AT, cadence=cadence, calendar=cal)
    # Independent finite oracle for all phase-aligned intervals crossing this bounded input window.
    expected = tuple(_AT + x * 5 * _MIN for x in range(-12, 24) if a <= _AT + x * 5 * _MIN < b)
    assert tuple(x.cutoff for x in rows) == expected
    assert rows == plan_slots(starts_at=a, ends_at=b, report_at=_AT, cadence=cadence, calendar=cal)
    for row in rows:
        assert row.target_at == row.cutoff + HORIZON
        assert row.state is (
            PlanState.MISSED
            if row.deadline_at <= _AT
            else PlanState.UPCOMING
            if row.cutoff > _AT
            else PlanState.PENDING
        )
