"""Existing synthetic snapshot projections only, never provider or live data."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Context, Decimal, localcontext

import pytest

from deepnull.domain.assets import Asset, Unit
from deepnull.domain.observations import (
    AvailabilityBasis,
    DataOrigin,
    Observation,
    Quality,
    QuoteKind,
)
from deepnull.features.builder import FeatureSnapshot, QuoteRequirement, build_market_snapshot
from deepnull.features.calendar import CalendarVersion, MarketCalendar, MarketSession, SessionState
from deepnull.features.fixture_market_context import (
    FixtureMarketContext,
    FixtureMarketContextRefused,
    QuoteUnavailable,
    project_fixture_market_context,
)

_T = datetime(2025, 1, 2, 10, tzinfo=UTC)
_SEC = timedelta(seconds=1)
_US = timedelta(microseconds=1)
_GOLD = Asset.GOLD_18K_IRR_PER_GRAM
_USD = Asset.USD_IRR_FREE
_XAU = Asset.XAUUSD_USD_PER_TROY_OZ
_REQUIREMENTS = tuple(
    QuoteRequirement(asset=asset, source_id=f"fixture:{source}", max_age=60 * _SEC)
    for asset, source in ((_GOLD, "gold"), (_USD, "usd"), (_XAU, "xau"))
)


def _quotes() -> tuple[Observation, ...]:
    return tuple(
        Observation(
            asset=req.asset,
            source_id=req.source_id,
            event_key=f"example:{i}",
            revision=1,
            event_at=_T - 5 * _SEC,
            ingested_at=_T - 2 * _SEC,
            available_at=_T - 2 * _SEC,
            basis=AvailabilityBasis.LIVE_OBSERVED,
            quality=Quality.VALID,
            raw_value=Decimal(value),
            raw_unit=unit,
            payload_hash=str(i) * 64,
            kind=QuoteKind.QUOTE,
            origin=DataOrigin.FIXTURE,
        )
        for i, (req, value, unit) in enumerate(
            zip(
                _REQUIREMENTS,
                ("12345678901234567.000321", "32100.123456789", "2405.6789012345"),
                (Unit.TMN_PER_GRAM, Unit.TMN_PER_USD, Unit.USD_PER_TROY_OZ),
                strict=True,
            ),
            start=1,
        )
    )


def _snapshot(
    rows: tuple[Observation, ...],
    *,
    closed: Asset | None = None,
    known: bool = True,
) -> FeatureSnapshot:
    sessions = tuple(
        MarketSession(
            asset=req.asset,
            source_id=req.source_id,
            starts_at=_T - timedelta(hours=1),
            ends_at=_T + timedelta(hours=2),
            state=SessionState.CLOSED if req.asset is closed else SessionState.OPEN,
        )
        for req in _REQUIREMENTS
    )
    cal = MarketCalendar(
        (
            CalendarVersion(
                version="fixture-calendar-v1",
                known_at=_T - timedelta(hours=2) if known else _T + _US,
                origin=DataOrigin.FIXTURE,
                sessions=sessions,
            ),
        )
    )
    return build_market_snapshot(
        rows,
        _REQUIREMENTS,
        as_of=_T,
        grid_minutes=30,
        origin=DataOrigin.FIXTURE,
        calendar=cal,
        windows=(15,),
    )


def _project(snapshot: FeatureSnapshot) -> FixtureMarketContext:
    return project_fixture_market_context(
        snapshot,
        expected_snapshot_sha256=snapshot.snapshot_sha256,
        expected_cutoff=_T,
        requirements=_REQUIREMENTS,
    )


def test_exact_prices_from_toman_conversion_and_original_formula_not_display() -> None:
    rows = _quotes()
    snap = _snapshot(rows)
    # The Float64 physical feature schema cannot represent the exact synthetic quote.
    assert Decimal(str(snap.vector()["gold_price"])) != Decimal("123456789012345670.00321")
    modified = replace(
        snap,
        values=tuple(
            (key, None if key in ("economic_reference_18k", "premium_log") else value)
            for key, value in snap.values
        ),
    )
    with localcontext(Context(prec=3)):
        result = _project(snap)
        assert result == _project(modified)
    gold = result.observed_gold
    comparison = result.comparison
    assert result.origin is DataOrigin.FIXTURE and result.cutoff == _T
    assert result.snapshot_sha256 == snap.snapshot_sha256
    assert result.calendar_version == "fixture-calendar-v1" and result.unavailable == ()
    assert gold is not None and comparison is not None
    assert gold.asset is _GOLD and gold.unit is Unit.IRR_PER_GRAM
    assert gold.kind == "OBSERVED_SYNTHETIC_INPUT"
    assert gold.price_decimal == "123456789012345670.00321"
    assert (gold.source_id, gold.revision, gold.payload_sha256) == (
        rows[0].source_id,
        1,
        rows[0].payload_hash,
    )
    assert gold.event_at == rows[0].event_at and gold.available_at == rows[0].available_at
    assert comparison.kind == "DERIVED_THEORETICAL_REFERENCE" and comparison.ground_truth is False
    assert (
        comparison.usd.price_decimal == "321001.23456789"
        and comparison.usd.unit is Unit.IRR_PER_USD
    )
    assert (
        comparison.xau.price_decimal == "2405.6789012345"
        and comparison.xau.unit is Unit.USD_PER_TROY_OZ
    )
    with localcontext(Context(prec=50)):
        reference = (
            Decimal("2405.6789012345")
            * Decimal("321001.23456789")
            * Decimal("0.75")
            / Decimal("31.1034768")
        )
        expected_log = (Decimal(gold.price_decimal) / reference).ln()
    assert comparison.unit is Unit.IRR_PER_GRAM
    assert comparison.theoretical_18k_irr_per_gram_decimal == format(reference, "f")
    assert comparison.premium_log_decimal == format(expected_log, "f")
    assert gold.price_decimal != comparison.theoretical_18k_irr_per_gram_decimal


def test_missing_or_stale_input_withholds_comparison_but_keeps_usable_gold() -> None:
    rows = _quotes()
    no_usd = _project(_snapshot((rows[0], rows[2])))
    assert no_usd.observed_gold is not None and no_usd.comparison is None
    assert no_usd.unavailable == ((_USD, QuoteUnavailable.MISSING_OR_STALE),)
    too_old = replace(rows[1], event_at=_T - 61 * _SEC)
    assert no_usd == replace(
        _project(_snapshot((rows[0], too_old, rows[2]))), snapshot_sha256=no_usd.snapshot_sha256
    )
    snap = _snapshot(rows)
    stricter = (replace(_REQUIREMENTS[0], max_age=5 * _SEC - _US), *_REQUIREMENTS[1:])
    output = project_fixture_market_context(
        snap,
        expected_snapshot_sha256=snap.snapshot_sha256,
        expected_cutoff=_T,
        requirements=stricter,
    )
    assert output.observed_gold is output.comparison is None
    assert output.unavailable == ((_GOLD, QuoteUnavailable.FRESHNESS_EXCEEDED),)


def test_conflict_closed_and_unknown_are_not_a_zero_or_comparison() -> None:
    rows = _quotes()
    closed = _project(_snapshot(rows, closed=_XAU))
    assert closed.observed_gold is not None and closed.comparison is None
    assert closed.unavailable == ((_XAU, QuoteUnavailable.MARKET_CLOSED),)
    unknown = _project(_snapshot(rows, known=False))
    assert unknown.observed_gold is unknown.comparison is None
    assert unknown.calendar_version is None
    assert unknown.unavailable == tuple(
        (asset, QuoteUnavailable.SESSION_UNKNOWN) for asset in (_GOLD, _USD, _XAU)
    )
    conflicting = replace(rows[0], event_key="synthetic-conflict", raw_value=Decimal("2222"))
    conflict = _project(_snapshot((*rows, conflicting)))
    assert conflict.observed_gold is conflict.comparison is None
    assert conflict.unavailable == ((_GOLD, QuoteUnavailable.SOURCE_CONFLICT),)


@pytest.mark.parametrize(
    "profile",
    [
        "future_availability",
        "future_event",
        "inverted_clocks",
        "wrong_asset",
        "wrong_source",
        "mixed_case_source",
        "foreign_calendar",
        "bool_revision",
        "bad_payload_sha",
        "too_long_event_id",
        "nan",
        "inf",
        "negative",
        "zero",
        "excess_scale",
        "excess_precision",
        "exponent_not_canonical",
    ],
)
def test_malformed_current_provenance_refused(profile: str) -> None:
    snap = _snapshot(_quotes())
    fact = next(item for item in snap.provenance if item.key == "gold")
    changes = {
        "future_availability": {"available_at": _T + _US},
        "future_event": {"event_at": _T + _US, "available_at": _T + _US},
        "inverted_clocks": {"available_at": fact.event_at - _US},
        "wrong_asset": {"asset": _XAU},
        "wrong_source": {"source_id": "fixture:unexpected"},
        "mixed_case_source": {"source_id": "FIXTURE:gold"},
        "foreign_calendar": {"calendar_version": "fixture-other"},
        "bool_revision": {"revision": True},
        "bad_payload_sha": {"payload_sha256": "payload-not-a-pin"},
        "too_long_event_id": {"event_key": "x" * 257},
        "nan": {"price_decimal": "NaN"},
        "inf": {"price_decimal": "Infinity"},
        "negative": {"price_decimal": "-10"},
        "zero": {"price_decimal": "0.000"},
        "excess_scale": {"price_decimal": "0.00000000001"},
        "excess_precision": {"price_decimal": "1" * 21},
        "exponent_not_canonical": {"price_decimal": "100e2"},
    }
    mutated = replace(fact, **changes[profile])
    with pytest.raises(FixtureMarketContextRefused):
        _project(
            replace(snap, provenance=tuple(mutated if it is fact else it for it in snap.provenance))
        )


@pytest.mark.parametrize(
    "profile",
    [
        "observed",
        "bad_native_pin",
        "wrong_cutoff",
        "oversize_provenance",
        "duplicate_provenance",
        "duplicate_values",
        "nonfinite_shadow_price",
        "mismatched_age",
        "missing_field",
        "missing_marker",
    ],
)
def test_snapshot_container_and_consistency_boundary(profile: str) -> None:
    snap = _snapshot(_quotes())
    if profile == "observed":
        snap = replace(snap, origin=DataOrigin.OBSERVED)
    elif profile == "bad_native_pin":
        snap = replace(snap, snapshot_sha256="checksum")
    elif profile == "wrong_cutoff":
        snap = replace(snap, as_of=_T + _US)
    elif profile == "oversize_provenance":
        snap = replace(snap, provenance=snap.provenance * 25)
    elif profile == "duplicate_provenance":
        snap = replace(snap, provenance=(*snap.provenance, snap.provenance[0]))
    elif profile == "duplicate_values":
        snap = replace(snap, values=(*snap.values, snap.values[0]))
    elif profile == "nonfinite_shadow_price":
        snap = replace(
            snap,
            values=tuple((k, float("inf") if k == "gold_price" else v) for k, v in snap.values),
        )
    elif profile == "mismatched_age":
        snap = replace(
            snap, values=tuple((k, 100.0 if k == "gold_age_seconds" else v) for k, v in snap.values)
        )
    elif profile == "missing_field":
        snap = replace(snap, values=tuple((k, v) for k, v in snap.values if k != "gold_price"))
    else:
        snap = replace(snap, missing=("gold",))
    with pytest.raises(FixtureMarketContextRefused):
        _project(snap)


def test_independently_expected_pin_cutoff_and_sources_are_mandatory() -> None:
    snap = _snapshot(_quotes())
    inputs = {
        "expected_snapshot_sha256": snap.snapshot_sha256,
        "expected_cutoff": _T,
        "requirements": _REQUIREMENTS,
    }
    for override in (
        {"expected_snapshot_sha256": "a" * 64},
        {"expected_cutoff": _T - _US},
        {"expected_cutoff": _T.replace(tzinfo=None)},
        {"requirements": _REQUIREMENTS[:-1]},
        {
            "requirements": (
                *_REQUIREMENTS[:2],
                replace(_REQUIREMENTS[-1], source_id="authentic-xau"),
            )
        },
        {
            "requirements": (
                *_REQUIREMENTS[:2],
                replace(_REQUIREMENTS[-1], source_id="fixture:foreign"),
            )
        },
    ):
        with pytest.raises(FixtureMarketContextRefused):
            project_fixture_market_context(snap, **(inputs | override))


def test_snapshot_provenance_cannot_assert_a_quote_or_trade_kind() -> None:
    gold, usd, xau = _quotes()
    synthetic_trade = replace(gold, kind=QuoteKind.TRADE)
    result = _project(_snapshot((synthetic_trade, usd, xau)))
    assert result.observed_gold is not None
    assert result.observed_gold.kind == "OBSERVED_SYNTHETIC_INPUT"
    assert not hasattr(result.observed_gold, "quote_kind")
