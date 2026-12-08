"""Synthetic fixture-only tests of point-in-time calendars and label resolution."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from itertools import permutations
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given
from hypothesis import strategies as st

from deepnull.domain.assets import Asset, Unit, canonical_unit
from deepnull.domain.forecast import DEFAULT_DELTA, Direction, classify_return, log_return
from deepnull.domain.observations import (
    AvailabilityBasis,
    DataOrigin,
    Observation,
    Quality,
    QuoteKind,
)
from deepnull.features.calendar import CalendarVersion, MarketCalendar, MarketSession, SessionState
from deepnull.features.labels import (
    LabelOrigin,
    LabelOutcome,
    LabelPolicy,
    LabelReason,
    OutcomeStatus,
    decide_label_origin,
    resolve_label,
)

_ORIGIN = datetime(2026, 12, 3, 10, tzinfo=UTC)
_TARGET = _ORIGIN + timedelta(hours=1)
_5M = timedelta(minutes=5)
_GOLD = Asset.GOLD_18K_IRR_PER_GRAM
_SOURCE = "fixture:p03"
_FIXTURE = DataOrigin.FIXTURE
_STRICT = LabelPolicy(
    source_id=_SOURCE,
    origin=_FIXTURE,
    version="fixture-only-v1",
    base_max_age=_5M,
    lateness=timedelta(minutes=2),
)


def _session(
    start: datetime = _ORIGIN - timedelta(hours=1),
    end: datetime = _ORIGIN + timedelta(hours=3),
    *,
    state: SessionState = SessionState.OPEN,
    source: str | None = None,
    asset: Asset = _GOLD,
) -> MarketSession:
    return MarketSession(asset=asset, source_id=source, starts_at=start, ends_at=end, state=state)


def _version(
    *sessions: MarketSession,
    known: datetime = _ORIGIN,
    version: str = "fixture-calendar-v1",
    origin: DataOrigin = _FIXTURE,
) -> CalendarVersion:
    return CalendarVersion(version=version, known_at=known, sessions=sessions, origin=origin)


_DEFAULT = MarketCalendar((_version(_session()),))


def _quote(
    event: datetime,
    *,
    available: datetime | None = None,
    price: str = "100",
    revision: int = 1,
    key: str | None = None,
    asset: Asset = _GOLD,
    origin: DataOrigin = _FIXTURE,
    source: str = _SOURCE,
    basis: AvailabilityBasis = AvailabilityBasis.LIVE_OBSERVED,
    quality: Quality = Quality.VALID,
    kind: QuoteKind = QuoteKind.QUOTE,
) -> Observation:
    available = available if available is not None else event
    identity = key if key is not None else event.isoformat()
    raw = Decimal(price)
    return Observation(
        asset=asset,
        source_id=source,
        event_key=identity,
        revision=revision,
        event_at=event,
        ingested_at=available,
        available_at=available,
        basis=basis,
        raw_value=raw,
        raw_unit=canonical_unit(asset),
        payload_hash=sha256(
            f"{identity}|{event.isoformat()}|{revision}|{raw}|{quality.value}".encode()
        ).hexdigest(),
        quality=quality,
        kind=kind,
        origin=origin,
    )


_BASE = _quote(_ORIGIN)


def _decide(
    *rows: Observation,
    calendar: MarketCalendar = _DEFAULT,
    policy: LabelPolicy = _STRICT,
    at: datetime = _ORIGIN,
) -> LabelOrigin:
    return decide_label_origin(rows, as_of=at, calendar=calendar, policy=policy)


def test_calendar_versions_are_asof_normalized_and_cohort_explicit() -> None:
    zone = ZoneInfo("Asia/Tehran")
    session = _session(_ORIGIN.astimezone(zone), _TARGET.astimezone(zone) + _5M)
    past = _version(session)
    next_ = _version(
        _session(state=SessionState.CLOSED), version="fixture-calendar-v2", known=_TARGET
    )
    observed = _version(_session(source="research-example"), origin=DataOrigin.OBSERVED)
    calendar = MarketCalendar((next_, past, observed))
    assert session.starts_at == _ORIGIN and session.starts_at.tzinfo is UTC
    assert calendar.asof(_ORIGIN - timedelta(microseconds=1), origin=_FIXTURE) is None
    assert calendar.asof(_ORIGIN.astimezone(zone), origin=_FIXTURE) == past
    assert calendar.asof(_TARGET, origin=_FIXTURE) == next_
    assert calendar.asof(_ORIGIN, origin=DataOrigin.OBSERVED) == observed
    assert past.session_at(asset=_GOLD, source_id=None, instant=_ORIGIN) == session
    assert past.session_at(asset=_GOLD, source_id=_SOURCE, instant=_ORIGIN) is None
    assert past.session_at(asset=_GOLD, source_id=None, instant=_TARGET + _5M) is None
    assert past.session_at(asset=_GOLD, source_id=None, instant=_ORIGIN - _5M) is None


def test_scope_and_calendar_errors_are_fail_closed() -> None:
    a = _session()
    with pytest.raises(ValueError, match="overlapping"):
        _version(a, _session(state=SessionState.UNKNOWN))
    with pytest.raises(ValueError, match="ambiguous"):
        MarketCalendar((_version(a), _version(a, version="other")))
    with pytest.raises(ValueError, match="ambiguous"):
        MarketCalendar((_version(a), _version(a, known=_TARGET)))
    with pytest.raises(ValueError, match="duration"):
        _session(_ORIGIN, _ORIGIN)
    with pytest.raises(ValueError, match="asset-wide"):
        _session(source="")
    with pytest.raises(ValueError, match="aware"):
        _version(a, known=_ORIGIN.replace(tzinfo=None))
    with pytest.raises(ValueError, match="explicit"):
        _version(a, version="")
    with pytest.raises(ValueError, match="inverted"):
        _version(a).assess_span(asset=_GOLD, source_id=None, starts_at=_TARGET, ends_at=_ORIGIN)
    scoped = _version(
        a,
        _session(source=_SOURCE, state=SessionState.CLOSED),
        _session(asset=Asset.USD_IRR_FREE),
    )
    assert (
        scoped.session_at(asset=_GOLD, source_id=_SOURCE, instant=_ORIGIN).state
        is SessionState.CLOSED
    )
    assert _decide(_BASE, calendar=MarketCalendar((scoped,))).eligible
    assert (
        _decide(
            _BASE,
            calendar=MarketCalendar((scoped,)),
            policy=replace(_STRICT, calendar_source_id=_SOURCE),
        ).reason
        is LabelReason.MARKET_CLOSED
    )


def test_adjacent_sessions_and_exact_close_do_not_bridge() -> None:
    prospectively_known = _version(
        _session(end=_TARGET),
        _session(_TARGET, _TARGET + timedelta(hours=2)),
    )
    result = _decide(_BASE, calendar=MarketCalendar((prospectively_known,)))
    assert not result.eligible and result.reason is LabelReason.MARKET_CLOSED
    unknown = _version(_session(state=SessionState.UNKNOWN))
    assert _decide(_BASE, calendar=MarketCalendar((unknown,))).reason is LabelReason.SESSION_UNKNOWN
    assert _decide(_BASE, calendar=MarketCalendar(())).reason is LabelReason.SESSION_UNKNOWN
    unreleased = _version(_session(), known=_ORIGIN + timedelta(microseconds=1))
    assert (
        _decide(_BASE, calendar=MarketCalendar((unreleased,))).reason is LabelReason.SESSION_UNKNOWN
    )


def test_fixed_elapsed_horizon_across_dst_fold() -> None:
    zone = ZoneInfo("America/New_York")
    start = datetime(2026, 11, 1, 1, 30, fold=0, tzinfo=zone)
    finish = datetime(2026, 11, 1, 1, 30, fold=1, tzinfo=zone)
    basis = _quote(start)
    calendar = MarketCalendar(
        (
            _version(
                _session(
                    start - timedelta(hours=1),
                    finish.astimezone(UTC) + _5M,
                ),
                known=start,
            ),
        )
    )
    origin = _decide(basis, calendar=calendar, at=start)
    assert origin.eligible and origin.target_at == finish.astimezone(UTC)
    outcome = resolve_label(
        origin,
        [_quote(finish)],
        now=origin.matures_at,
        calendar=calendar,
    )
    assert outcome.status is OutcomeStatus.RESOLVED
    assert outcome.actual_elapsed == timedelta(hours=1)


def test_origin_selects_only_latest_fresh_point_in_time_canonical_quote() -> None:
    boundary = _quote(_ORIGIN - _5M)
    stale = _quote(_ORIGIN - _5M - timedelta(microseconds=1))
    future = _quote(_ORIGIN + timedelta(microseconds=1))
    late = _quote(_ORIGIN, available=_ORIGIN + timedelta(microseconds=1))
    before_open = _quote(_ORIGIN - timedelta(seconds=1))
    trade = _quote(_ORIGIN, kind=QuoteKind.TRADE, key="trade")
    usd = _quote(_ORIGIN, asset=Asset.USD_IRR_FREE)
    wrong = _quote(_ORIGIN, source="fixture:other")
    observed = _quote(_ORIGIN, origin=DataOrigin.OBSERVED, source="other")
    basis_unknown = _quote(_ORIGIN, basis=AvailabilityBasis.UNKNOWN, key="unknown")
    too_early_claim = _quote(
        _ORIGIN,
        available=_ORIGIN - timedelta(seconds=1),
        basis=AvailabilityBasis.PROVIDER_RELEASE,
        key="apparent-release-before-event",
    )
    calendar = MarketCalendar((_version(_session(_ORIGIN, _TARGET + _5M)),))
    assert (
        _decide(
            before_open,
            trade,
            usd,
            wrong,
            observed,
            basis_unknown,
            too_early_claim,
            stale,
            future,
            late,
            calendar=calendar,
        ).reason
        is LabelReason.BASE_UNAVAILABLE
    )
    assert _decide(stale, boundary, future, late).base == boundary
    assert _decide(_BASE).base == _BASE


def test_estimated_input_is_explicit_opt_in_unknown_never_eligible() -> None:
    estimated = _quote(_ORIGIN, basis=AvailabilityBasis.CONSERVATIVE_ESTIMATE)
    assert _decide(estimated).reason is LabelReason.BASE_UNAVAILABLE
    opt_in = replace(_STRICT, allow_estimates=True)
    assert _decide(estimated, policy=opt_in).base == estimated
    assert (
        _decide(
            _quote(_ORIGIN, basis=AvailabilityBasis.UNKNOWN),
            policy=opt_in,
        ).reason
        is LabelReason.BASE_UNAVAILABLE
    )
    observed_policy = replace(_STRICT, source_id="research-example", origin=DataOrigin.OBSERVED)
    assert _decide(_BASE, policy=observed_policy).reason is LabelReason.SESSION_UNKNOWN


def test_known_corrections_never_resurrect_old_same_event_revision() -> None:
    first = _quote(_ORIGIN - timedelta(minutes=2), key="a")
    # Rev2 changes event time far behind freshness. Filter only after supersession.
    moved = _quote(
        _ORIGIN - timedelta(minutes=15),
        key="a",
        revision=2,
        available=_ORIGIN,
    )
    bad = _quote(first.event_at, key="a", revision=2, quality=Quality.QUARANTINED)
    invalid_basis = _quote(first.event_at, key="a", revision=2, basis=AvailabilityBasis.UNKNOWN)
    assert _decide(first, moved).reason is LabelReason.BASE_UNAVAILABLE
    assert _decide(first, bad).reason is LabelReason.BASE_UNAVAILABLE
    assert _decide(invalid_basis, first).reason is LabelReason.BASE_UNAVAILABLE
    assert _decide(first, replace(moved, available_at=_ORIGIN + _5M)).base == first


def test_conflicting_source_events_fail_closed_regardless_input_order() -> None:
    alternate = _quote(_ORIGIN, price="90")
    alternate_key = _quote(_ORIGIN, price="90", key="different-id")
    flagged = replace(_BASE, quality=Quality.CONFLICT)
    for conflict in (alternate, alternate_key, flagged):
        for rows in permutations((_BASE, conflict)):
            assert _decide(*rows).reason is LabelReason.SOURCE_CONFLICT
    assert _decide(_BASE, _BASE).base == _BASE


def test_target_waits_for_tolerance_and_lateness_then_tie_prefers_earlier() -> None:
    origin = _decide(_quote(_ORIGIN - timedelta(minutes=2)))
    earlier = _quote(_TARGET - _5M, price="100.2")
    later = _quote(_TARGET + _5M, price="105")
    outlier = _quote(_TARGET - _5M - timedelta(microseconds=1), price="1")
    rows = (later, earlier, outlier)
    assert origin.matures_at == _TARGET + timedelta(minutes=7)
    pending = resolve_label(
        origin,
        rows,
        now=origin.matures_at - timedelta(microseconds=1),
        calendar=_DEFAULT,
    )
    assert pending.status is OutcomeStatus.PENDING and pending.revision is None
    assert pending.direction is pending.target is pending.reason is None
    result = resolve_label(origin, rows, now=origin.matures_at, calendar=_DEFAULT)
    assert result.calendar_version == origin.calendar_version
    assert result.status is OutcomeStatus.RESOLVED and result.revision == 1
    assert result.direction is Direction.FLAT  # log(1.002) is strictly below .002.
    assert result.target == earlier and result.log_return == log_return(
        Decimal(100), Decimal("100.2")
    )
    assert result.horizon_error == -_5M
    assert result.actual_elapsed == timedelta(minutes=57)
    assert result.availability_cutoff == origin.matures_at
    assert classify_return(DEFAULT_DELTA) is classify_return(-DEFAULT_DELTA) is Direction.FLAT


def test_target_exact_match_and_only_frozen_source_and_timestamps() -> None:
    origin = _decide(_BASE, policy=replace(_STRICT, tolerance=timedelta(0)))
    for fake_target in (
        _quote(_TARGET + timedelta(microseconds=1)),
        _quote(_TARGET, basis=AvailabilityBasis.UNKNOWN),
        _quote(_TARGET, source="fixture:other"),
        _quote(_TARGET, origin=DataOrigin.OBSERVED, source="other"),
        _quote(_TARGET, asset=Asset.XAUUSD_USD_PER_TROY_OZ),
    ):
        result = resolve_label(origin, [fake_target], now=origin.matures_at, calendar=_DEFAULT)
        assert result.status is OutcomeStatus.UNRESOLVED
        assert (
            result.direction is result.target is result.log_return is result.actual_elapsed is None
        )
        assert result.reason is LabelReason.TARGET_UNAVAILABLE
    target = _quote(_TARGET, price="99")
    result = resolve_label(origin, [target], now=origin.matures_at, calendar=_DEFAULT)
    assert result.target == target and result.direction is Direction.DOWN
    assert result.horizon_error == timedelta(0)


def test_target_cannot_fall_after_origin_session_near_close() -> None:
    calendar = MarketCalendar((_version(_session(end=_TARGET + timedelta(seconds=1))),))
    origin = _decide(_BASE, calendar=calendar)
    assert origin.eligible
    after_close = _quote(_TARGET + timedelta(seconds=1))
    before_close = _quote(_TARGET - timedelta(seconds=2), price="101")
    result = resolve_label(
        origin, [after_close, before_close], now=origin.matures_at, calendar=calendar
    )
    assert result.target == before_close and result.direction is Direction.UP


def test_scope_calendar_revision_closing_market_invalidates_result_not_origin() -> None:
    closed = _version(_session(end=_TARGET), known=_ORIGIN + _5M, version="emergency-close")
    cal = MarketCalendar((*_DEFAULT.versions, closed))
    origin = _decide(_BASE, calendar=cal)
    stale = resolve_label(origin, [_quote(_TARGET)], now=origin.matures_at, calendar=cal)
    assert origin.eligible and origin.calendar_version == "fixture-calendar-v1"
    assert stale.calendar_version == "emergency-close" and stale.reason is LabelReason.MARKET_CLOSED
    assert stale.status is OutcomeStatus.UNRESOLVED and stale.direction is None
    missing = resolve_label(
        origin, [_quote(_TARGET)], now=origin.matures_at, calendar=MarketCalendar(())
    )
    assert (
        missing.status is OutcomeStatus.UNRESOLVED and missing.reason is LabelReason.SESSION_UNKNOWN
    )
    assert not missing.calendar_version


def test_late_resolution_is_reproducible_then_explicitly_appends_and_keeps_base() -> None:
    origin = _decide(_BASE)
    late_time = origin.matures_at + timedelta(microseconds=1)
    target = _quote(_TARGET, available=late_time, price="103")
    delayed = resolve_label(origin, [target], now=late_time, calendar=_DEFAULT)
    assert delayed.reason is LabelReason.TARGET_UNAVAILABLE and delayed.revision == 1
    assert delayed.availability_cutoff == origin.matures_at
    future = late_time + _5M
    base_correction = _quote(_BASE.event_at, available=late_time, price="200", revision=2)
    next_ = resolve_label(
        origin, [target, base_correction], now=future, calendar=_DEFAULT, previous=delayed
    )
    assert next_.status is OutcomeStatus.RESOLVED and next_.revision == 2
    assert next_.direction is Direction.UP and next_.origin.base == _BASE
    assert delayed.status is OutcomeStatus.UNRESOLVED
    assert next_ is resolve_label(
        origin, [target], now=future + _5M, calendar=_DEFAULT, previous=next_
    )
    conflict = replace(target, quality=Quality.CONFLICT, revision=2, available_at=future)
    revoked = resolve_label(
        origin, [target, conflict], now=future + _5M, calendar=_DEFAULT, previous=next_
    )
    assert revoked.status is OutcomeStatus.UNRESOLVED and revoked.revision == 3
    assert revoked.reason is LabelReason.SOURCE_CONFLICT and revoked.direction is None
    assert next_.status is OutcomeStatus.RESOLVED and next_.direction is Direction.UP


def test_outcome_honors_visible_target_correction_and_preserves_audit() -> None:
    origin = _decide(_BASE)
    first = _quote(_TARGET, price="104")
    initial = resolve_label(origin, [first], now=origin.matures_at, calendar=_DEFAULT)
    corrected = _quote(_TARGET, price="95", available=origin.matures_at + _5M, revision=2)
    rows = [corrected, first]
    assert (
        resolve_label(origin, rows, now=origin.matures_at + _5M, calendar=_DEFAULT).target == first
    )
    next_ = resolve_label(
        origin,
        rows,
        now=origin.matures_at + _5M,
        calendar=_DEFAULT,
        previous=initial,
    )
    assert next_.direction is Direction.DOWN and next_.target is corrected and next_.revision == 2


def test_maturity_reports_ineligible_reason_instead_of_fake_flat_outcome() -> None:
    origin = _decide()
    result = resolve_label(origin, [_quote(_TARGET)], now=origin.matures_at, calendar=_DEFAULT)
    assert result.status is OutcomeStatus.UNRESOLVED
    assert result.reason is LabelReason.BASE_UNAVAILABLE and result.direction is None


def test_bad_provenance_and_outcome_states_not_constructible() -> None:
    for override in (
        {"source_id": "unscoped-fixture"},
        {"version": ""},
        {"calendar_source_id": "another-source"},
        {"lateness": -_5M},
        {"tolerance": _5M + timedelta(seconds=1)},
        {"base_max_age": timedelta(0)},
        {"delta": Decimal("NaN")},
    ):
        with pytest.raises(ValueError):
            replace(_STRICT, **override)  # type: ignore[arg-type]
    origin = _decide(_BASE)
    mature = resolve_label(origin, [_quote(_TARGET)], now=origin.matures_at, calendar=_DEFAULT)
    pending = resolve_label(origin, [], now=_TARGET, calendar=_DEFAULT)
    with pytest.raises(ValueError, match="ineligible"):
        replace(origin, reason=LabelReason.SESSION_UNKNOWN)
    with pytest.raises(ValueError, match="causal"):
        replace(origin, base=replace(_BASE, raw_unit=Unit.TMN_PER_GRAM, available_at=_TARGET))
    with pytest.raises(ValueError, match="resolution clock"):
        resolve_label(origin, [], now=origin.as_of - _5M, calendar=_DEFAULT)
    with pytest.raises(ValueError, match="prior mature"):
        resolve_label(origin, [], now=origin.matures_at, calendar=_DEFAULT, previous=pending)
    with pytest.raises(ValueError, match="later check time"):
        resolve_label(
            origin,
            [_quote(_TARGET, price="20", revision=2)],
            now=origin.matures_at,
            calendar=_DEFAULT,
            previous=mature,
        )
    with pytest.raises(ValueError, match="pending"):
        LabelOutcome(origin=origin, checked_at=origin.matures_at, status=OutcomeStatus.PENDING)
    with pytest.raises(ValueError, match="revision"):
        replace(mature, revision=0)
    with pytest.raises(ValueError, match="cutoff"):
        replace(mature, availability_cutoff=origin.matures_at - _5M)
    with pytest.raises(ValueError, match="resolved label"):
        replace(mature, direction=Direction.UP)
    with pytest.raises(ValueError, match="unresolved"):
        replace(mature, status=OutcomeStatus.UNRESOLVED, reason=LabelReason.TARGET_UNAVAILABLE)


@given(
    second_delay=st.integers(min_value=1, max_value=7200),
    raw=st.integers(min_value=1, max_value=10**14),
    shift=st.integers(min_value=-150, max_value=150),
)
def test_future_price_and_calendar_mutations_do_not_change_frozen_origin(
    second_delay: int,
    raw: int,
    shift: int,
) -> None:
    later = _ORIGIN + timedelta(seconds=second_delay)
    event = _ORIGIN + timedelta(minutes=shift)
    future_revision = _quote(
        event, key=_BASE.event_key, price=str(raw), revision=2, available=max(later, event)
    )
    future_version = _version(
        _session(state=SessionState.CLOSED), known=later, version="later-fixture-calendar"
    )
    mutated_calendar = MarketCalendar((*_DEFAULT.versions, future_version))
    assert _decide(_BASE, future_revision, calendar=mutated_calendar) == _decide(_BASE)


def test_calendar_and_policy_reject_untyped_wire_values() -> None:
    with pytest.raises(TypeError, match="calendar asset and state"):
        _session(state="OPEN")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="session records"):
        _version("2026-12-03")  # type: ignore[arg-type]
    calendar = _DEFAULT.versions[0]
    with pytest.raises(TypeError, match="explicit calendar asset"):
        calendar.session_at(asset="GOLD_18K_IRR_PER_GRAM", source_id=None, instant=_ORIGIN)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="asset-wide"):
        calendar.session_at(asset=_GOLD, source_id="", instant=_ORIGIN)
    with pytest.raises(TypeError, match="calendar cohort"):
        _DEFAULT.asof(_ORIGIN, origin="FIXTURE")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="opt-in"):
        replace(_STRICT, allow_estimates="false")  # type: ignore[arg-type]


def test_superseded_conflicts_and_unrelated_quotes_do_not_change_labels() -> None:
    moved = _quote(_ORIGIN, revision=3, price="99")
    same_a = _quote(_ORIGIN, revision=2, price="100")
    same_b = _quote(_ORIGIN, revision=2, price="103")
    assert _decide(moved, same_a, same_b, _BASE).base == moved
    same_quote_other_key = _quote(_ORIGIN, price="99", key="zzz")
    assert _decide(same_quote_other_key, moved).base == moved
    assert _decide(moved, same_quote_other_key).base == moved
    origin = _decide(moved)
    result = resolve_label(
        origin, [_quote(_TARGET, price="100")], now=origin.matures_at, calendar=_DEFAULT
    )
    with pytest.raises(ValueError, match="resolution clock"):
        replace(result, checked_at=origin.as_of - _5M)
