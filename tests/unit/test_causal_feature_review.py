"""Research QA uses synthetic quotes exclusively, even for the observed-shaped boundary."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256

import pytest

from deepnull.domain.assets import Asset, canonical_unit
from deepnull.domain.forecast import Reason
from deepnull.domain.observations import (
    AvailabilityBasis,
    DataOrigin,
    Observation,
    ObservationConflict,
    Quality,
    QuoteKind,
    latest_asof,
)
from deepnull.features.builder import (
    FeatureInputError,
    FeatureSnapshot,
    QuoteRequirement,
    build_market_snapshot,
)
from deepnull.features.calendar import CalendarVersion, MarketCalendar, MarketSession, SessionState

T = datetime(2000, 1, 1, 10, tzinfo=UTC)
M = timedelta(minutes=1)
H = 60 * M
GOLD = Asset.GOLD_18K_IRR_PER_GRAM
USD = Asset.USD_IRR_FREE
XAU = Asset.XAUUSD_USD_PER_TROY_OZ
QA = "qa-gold"
FX = "qa-fx"
WORLD = "qa-global"
PROBE = DataOrigin.OBSERVED


def _quote(
    key: str = "base",
    *,
    at: datetime = T,
    asset: Asset = GOLD,
    source: str = QA,
    price: str = "100",
) -> Observation:
    return Observation(
        asset=asset,
        source_id=source,
        event_key=key,
        revision=1,
        event_at=at,
        ingested_at=at,
        available_at=at,
        basis=AvailabilityBasis.LIVE_OBSERVED,
        raw_value=Decimal(price),
        raw_unit=canonical_unit(asset),
        payload_hash=sha256(f"{key}|{price}".encode()).hexdigest(),
        quality=Quality.VALID,
        kind=QuoteKind.QUOTE,
        origin=PROBE,
    )


def _session(
    asset: Asset = GOLD,
    source: str | None = QA,
    *,
    start: datetime = T - 2 * H,
    end: datetime = T + 2 * H,
    state: SessionState = SessionState.OPEN,
) -> MarketSession:
    return MarketSession(asset=asset, source_id=source, starts_at=start, ends_at=end, state=state)


def _version(
    *sessions: MarketSession,
    name: str = "qa-v1",
    known: datetime = T - 3 * H,
    origin: DataOrigin = PROBE,
) -> CalendarVersion:
    return CalendarVersion(version=name, known_at=known, sessions=sessions, origin=origin)


def _requirement(asset: Asset = GOLD, source: str = QA) -> QuoteRequirement:
    return QuoteRequirement(asset=asset, source_id=source, max_age=5 * M)


_DEFAULT_REQUIREMENTS = (_requirement(),)


def _snapshot(
    rows: list[Observation] | tuple[Observation, ...],
    calendar: MarketCalendar,
    requirements: tuple[QuoteRequirement, ...] = _DEFAULT_REQUIREMENTS,
) -> FeatureSnapshot:
    return build_market_snapshot(
        rows,
        requirements,
        as_of=T,
        grid_minutes=5,
        origin=PROBE,
        calendar=calendar,
    )


def _latest(rows: list[Observation]) -> Observation | None:
    return latest_asof(rows, cutoff=T, asset=GOLD, source_id=QA, max_age=5 * M, origin=PROBE)


def test_backdated_impossible_release_is_excluded_but_does_not_revive_older_key() -> None:
    base = _quote(at=T - 2 * M)
    impossible = replace(
        base,
        revision=2,
        event_at=T - M,
        ingested_at=T + H,
        available_at=T - 2 * M,
        basis=AvailabilityBasis.PROVIDER_RELEASE,
    )
    calendar = MarketCalendar((_version(_session()),))
    assert _latest([impossible]) is None
    assert _latest([base, impossible]) is None
    assert _snapshot([base, impossible], calendar).vector()["gold_price"] is None
    future = replace(impossible, available_at=T + H)
    assert _latest([base, future]) is base
    moved = replace(impossible, event_at=T - 30 * M, ingested_at=T, available_at=T)
    assert _latest([base, moved]) is None


def test_unknown_availability_cannot_backdate_receipt_or_rewrite_prior_snapshot() -> None:
    original = _quote()
    with pytest.raises(ValueError, match="receipt time"):
        replace(
            original,
            revision=2,
            basis=AvailabilityBasis.UNKNOWN,
            available_at=T - M,
            ingested_at=T + H,
            quality=Quality.QUARANTINED,
        )
    unknown_future = replace(
        original,
        revision=2,
        basis=AvailabilityBasis.UNKNOWN,
        available_at=T + H,
        ingested_at=T + H,
        quality=Quality.QUARANTINED,
    )
    unknown_now = replace(unknown_future, available_at=T, ingested_at=T)
    calendar = MarketCalendar((_version(_session()),))
    before = _snapshot([original], calendar)
    assert _snapshot([unknown_future, original], calendar) == before
    assert _snapshot([unknown_now, original], calendar).vector()["gold_price"] is None


@pytest.mark.parametrize("source_id", ["fixture:qa", "FiXtUrE:qa", "  FIXTURE:gold"])
def test_observed_ingress_and_requirements_refuse_fixture_namespace(source_id: str) -> None:
    with pytest.raises(ValueError, match="fixture source namespace"):
        _quote(source=source_id)
    with pytest.raises(FeatureInputError, match="non-fixture sources"):
        _snapshot([], MarketCalendar((_version(_session()),)), (_requirement(source=source_id),))


def test_conflicting_prices_fail_closed_with_causal_and_deterministic_provenance() -> None:
    a, b = _quote("a"), _quote("b", price="110")
    calendar = MarketCalendar((_version(_session()),))
    with pytest.raises(ObservationConflict) as error:
        _latest([b, a])
    assert error.value.observations == (a, b)
    result = _snapshot([a, b], calendar)
    assert result == _snapshot([b, a], calendar)
    assert result.vector()["gold_price"] is None
    issue = result.issues[0]
    assert issue.reason is Reason.SOURCE_CONFLICT and issue.calendar_version == "qa-v1"
    assert (issue.asset, issue.source_id, issue.key, issue.at) == (GOLD, QA, "gold", T)
    assert [row.payload_sha256 for row in issue.conflicts] == [a.payload_hash, b.payload_hash]
    assert all(row.available_at <= T for row in issue.conflicts)
    duplicate_equal = _quote("b")
    equal_selected = _latest([a, duplicate_equal])
    assert equal_selected is not None and equal_selected.raw_value == Decimal("100")


def test_old_conflict_only_marks_relevant_anchor_not_current_quote() -> None:
    old_a = _quote("anchor-a", at=T - 30 * M)
    old_b = _quote("anchor-b", at=T - 30 * M, price="130")
    now = _quote("now", price="103")
    calendar = MarketCalendar((_version(_session()),))
    assert _latest([now, old_a, old_b]) is now
    result = _snapshot([now, old_a, old_b], calendar)
    assert result.vector()["gold_price"] == 103
    assert result.vector()["gold_return_30m"] is None
    assert any(
        item.key == "gold_return_30m" and item.reason is Reason.SOURCE_CONFLICT
        for item in result.issues
    )
    assert not any(
        item.key == "gold" and item.reason is Reason.SOURCE_CONFLICT for item in result.issues
    )


def test_explicit_and_versioned_conflict_fail_closed_without_resurrection() -> None:
    current = _quote("now")
    suspect = replace(current, revision=2, quality=Quality.CONFLICT)
    nearby = _quote("nearby", at=T - M, price="99")
    calendar = MarketCalendar((_version(_session()),))
    result = _snapshot([nearby, current, suspect], calendar)
    assert result.vector()["gold_price"] is None
    assert result.issues[0].reason is Reason.SOURCE_CONFLICT
    assert tuple(p.revision for p in result.issues[0].conflicts) == (2,)
    # Old duplicate-revision collisions do not taint the much later window.
    old = _quote("old", at=T - 20 * M)
    collision = replace(old, raw_value=Decimal("101"))
    assert _latest([old, collision, current]) is current
    corrected = replace(suspect, revision=3, quality=Quality.VALID)
    assert _latest([current, suspect, corrected]) is corrected


def test_no_observed_fixture_bounds_or_unverified_scope() -> None:
    with pytest.raises(FeatureInputError, match="require a calendar"):
        build_market_snapshot(
            [_quote()],
            (_requirement(),),
            as_of=T,
            grid_minutes=5,
            origin=PROBE,
            session_start=T - H,
            session_end=T + H,
            calendar_version="qa",
        )
    for table in (
        MarketCalendar((_version(_session(source=None)),)),
        MarketCalendar((_version(_session(source="qa-wrong")),)),
        MarketCalendar((_version(_session(), known=T + M),)),
        MarketCalendar((_version(_session(), origin=DataOrigin.FIXTURE),)),
    ):
        result = _snapshot([_quote()], table)
        assert result.vector()["gold_price"] is None
        assert result.issues[0].reason is Reason.SESSION_UNKNOWN


def test_cross_market_reference_requires_independent_open_sources() -> None:
    rows = (
        _quote(),
        _quote("usd", asset=USD, source=FX, at=T - 3 * M),
        _quote("xau", asset=XAU, source=WORLD),
    )
    requirements = (_requirement(), _requirement(USD, FX), _requirement(XAU, WORLD))
    table = MarketCalendar(
        (
            _version(
                _session(),
                _session(USD, FX, end=T - 2 * M),
                _session(USD, FX, start=T - 2 * M, state=SessionState.CLOSED),
                _session(XAU, WORLD),
            ),
        )
    )
    result = _snapshot(rows, table, requirements)
    values = result.vector()
    assert values["gold_price"] == values["xau_price"] == 100
    assert values["usd_price"] is values["economic_reference_18k"] is values["premium_log"] is None
    assert any(item.key == "usd" and item.reason is Reason.MARKET_CLOSED for item in result.issues)


def test_anchor_calendar_is_versioned_at_anchor_time_not_forecast_time() -> None:
    current, anchor = _quote("now"), _quote("anchor", at=T - 60 * M, price="85")
    regular = _session()
    present = _version(regular, name="qa-present", known=T - 30 * M)
    future = _version(_session(state=SessionState.CLOSED), name="qa-future", known=T + M)
    past_closed = _version(_session(state=SessionState.CLOSED))
    before = _snapshot([current, anchor], MarketCalendar((past_closed, present)))
    after = _snapshot([current, anchor], MarketCalendar((past_closed, present, future)))
    assert before == after
    assert before.vector()["gold_price"] == 100 and before.vector()["gold_return_60m"] is None
    assert any(
        item.key == "gold_return_60m"
        and item.reason is Reason.MARKET_CLOSED
        and item.calendar_version == "qa-v1"
        for item in before.issues
    )
    open_at_both = _snapshot([current, anchor], MarketCalendar((_version(regular), present)))
    assert open_at_both.vector()["gold_return_60m"] is not None
    assert {ev.key: ev.calendar_version for ev in open_at_both.provenance} == {
        "gold": "qa-present",
        "gold_return_60m": "qa-v1",
    }


def test_declared_sessions_do_not_bridge_a_closure_or_carry_a_stale_quote() -> None:
    old, now = _quote("old", at=T - H, price="70"), _quote("now")
    sessions = (_session(end=T - 4 * M), _session(start=T - 2 * M))
    calendar = MarketCalendar((_version(*sessions),))
    at_open = T - 2 * M
    result = build_market_snapshot(
        [old, replace(now, event_at=at_open, available_at=at_open, ingested_at=at_open)],
        (_requirement(),),
        as_of=at_open,
        grid_minutes=5,
        origin=PROBE,
        calendar=calendar,
    )
    assert result.vector()["gold_price"] == 100
    assert result.vector()["gold_return_60m"] is None
    assert any(
        item.key == "gold_return_60m" and item.reason is Reason.MARKET_CLOSED
        for item in result.issues
    )
    old_just_within_age = _quote("stale", at=T - 5 * M)
    stale = build_market_snapshot(
        [old_just_within_age],
        (_requirement(),),
        as_of=at_open,
        grid_minutes=5,
        origin=PROBE,
        calendar=calendar,
    )
    assert stale.vector()["gold_price"] is None
