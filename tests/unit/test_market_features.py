from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256

import pytest
from hypothesis import given
from hypothesis import strategies as st

from deepnull.domain.assets import Asset, Unit
from deepnull.domain.observations import (
    AvailabilityBasis,
    DataOrigin,
    Observation,
    Quality,
    QuoteKind,
)
from deepnull.features.builder import FeatureInputError, QuoteRequirement, build_market_snapshot

START = datetime(2026, 1, 2, 8, tzinfo=UTC)
CUTOFF = START + timedelta(minutes=60)
END = START + timedelta(hours=4)
GRID = 30
GOLD = Asset.GOLD_18K_IRR_PER_GRAM
USD = Asset.USD_IRR_FREE
XAU = Asset.XAUUSD_USD_PER_TROY_OZ
POLICY = tuple(
    QuoteRequirement(asset=a, source_id=a.value, max_age=timedelta(minutes=5))
    for a in (GOLD, USD, XAU)
)


def _quote(asset: Asset, at: datetime, price: int, *, revision: int = 1) -> Observation:
    units = {GOLD: Unit.IRR_PER_GRAM, USD: Unit.IRR_PER_USD, XAU: Unit.USD_PER_TROY_OZ}
    return Observation(
        asset=asset,
        source_id=asset.value,
        event_key=f"{asset}:{at.isoformat()}",
        revision=revision,
        event_at=at,
        available_at=at,
        ingested_at=at,
        basis=AvailabilityBasis.LIVE_OBSERVED,
        raw_value=Decimal(price),
        raw_unit=units[asset],
        payload_hash=sha256(f"{asset}{at}{price}{revision}".encode()).hexdigest(),
        quality=Quality.VALID,
        kind=QuoteKind.QUOTE,
        origin=DataOrigin.FIXTURE,
    )


def snapshot(rows: list[Observation]):
    return build_market_snapshot(
        rows,
        POLICY,
        as_of=CUTOFF,
        session_start=START,
        session_end=END,
        calendar_version="qa-calendar-v1",
        grid_minutes=GRID,
        origin=DataOrigin.FIXTURE,
    )


def test_known_anchors_economic_reference_and_explicit_missing_history() -> None:
    result = snapshot(
        [
            _quote(GOLD, START, 110),
            _quote(GOLD, CUTOFF, 120),
            _quote(USD, CUTOFF, 200),
            _quote(XAU, CUTOFF, 31),
        ]
    )
    v = result.vector()
    assert v["gold_return_60m"] == pytest.approx(0.08701137698962977)
    assert v["gold_return_240m"] is None
    assert v["economic_reference_18k"] == pytest.approx(31 * 200 * 0.75 / 31.1034768)
    assert v["premium_log"] is not None and not result.missing
    assert {q.key for q in result.provenance} == {"gold", "gold_return_60m", "usd", "xau"}
    assert len(result.snapshot_sha256) == 64


@given(st.integers(min_value=1, max_value=30_000), st.integers(min_value=1, max_value=600))
def test_late_and_future_perturbations_do_not_change_snapshot(price: int, seconds: int) -> None:
    original = _quote(GOLD, CUTOFF, 210)
    seen = CUTOFF + timedelta(seconds=seconds)
    late = replace(_quote(GOLD, CUTOFF, price, revision=2), available_at=seen, ingested_at=seen)
    future = _quote(USD, seen, price)
    assert snapshot([original]) == snapshot([future, late, original])


def test_exclude_unknown_wrong_origin_and_pre_session_records() -> None:
    rows = [
        replace(_quote(GOLD, CUTOFF, 123), basis=AvailabilityBasis.UNKNOWN),
        replace(_quote(USD, CUTOFF, 456), origin=DataOrigin.OBSERVED),
        _quote(XAU, START - timedelta(minutes=1), 789),
    ]
    result = snapshot(rows)
    assert set(result.missing) == {"gold", "usd", "xau"}
    assert result.provenance == ()
    assert result.vector()["gold_price"] is None


def test_revised_invalid_quote_not_resurrected() -> None:
    org = _quote(GOLD, CUTOFF, 1)
    revoked = replace(_quote(GOLD, CUTOFF, 1, revision=2), quality=Quality.QUARANTINED)
    assert snapshot([revoked, org]).vector()["gold_price"] is None


def test_require_known_aligned_session() -> None:
    with pytest.raises(FeatureInputError):
        build_market_snapshot(
            (),
            POLICY,
            as_of=CUTOFF + timedelta(minutes=1),
            session_start=START,
            session_end=END,
            calendar_version="qa",
            grid_minutes=GRID,
            origin=DataOrigin.FIXTURE,
        )
