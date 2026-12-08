from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext

from hypothesis import given
from hypothesis import strategies as st

from deepnull.domain.assets import Asset, Unit, irr_to_toman, toman_to_irr
from deepnull.domain.forecast import Direction, Probabilities, classify_prices
from deepnull.domain.observations import (
    AvailabilityBasis,
    DataOrigin,
    Observation,
    Quality,
    QuoteKind,
    latest_asof,
)

GOLD = Asset.GOLD_18K_IRR_PER_GRAM
T = datetime(2026, 1, 1, 12, tzinfo=UTC)


@given(
    st.decimals(
        min_value="0.0000000001",
        max_value="999999999999999",
        places=10,
        allow_nan=False,
        allow_infinity=False,
    )
)
def test_exact_conversion_independent_of_ambient_precision(amount: Decimal) -> None:
    with localcontext() as ctx:
        ctx.prec = 3
        assert irr_to_toman(toman_to_irr(amount)) == amount


@given(st.integers(1, 1_000_000_000), st.integers(1, 1_000_000_000))
def test_return_direction_symmetry(first: int, second: int) -> None:
    a, b = Decimal(first), Decimal(second)
    opposite = {
        Direction.UP: Direction.DOWN,
        Direction.DOWN: Direction.UP,
        Direction.FLAT: Direction.FLAT,
    }
    assert opposite[classify_prices(a, b)] is classify_prices(b, a)


@given(
    st.lists(st.tuples(st.integers(1, 86400), st.integers(1, 100_000)), max_size=30),
    st.booleans(),
)
def test_future_arrivals_never_revise_an_earlier_snapshot(
    future: list[tuple[int, int]], reverse: bool
) -> None:
    def make(rev: int, delay: int, price: int) -> Observation:
        return Observation(
            asset=GOLD,
            source_id="fixture-quotes",
            event_key="q",
            revision=rev,
            event_at=T,
            ingested_at=T + timedelta(seconds=delay),
            available_at=T + timedelta(seconds=delay),
            raw_value=Decimal(price),
            raw_unit=Unit.IRR_PER_GRAM,
            payload_hash=f"{rev:064x}",
            origin=DataOrigin.FIXTURE,
            quality=Quality.VALID,
            basis=AvailabilityBasis.LIVE_OBSERVED,
            kind=QuoteKind.QUOTE,
        )

    initial = make(1, 0, 100)
    rows = [initial] + [
        make(i + 2, delay, price) for i, (delay, price) in enumerate(future)
    ]
    if reverse:
        rows.reverse()
    assert (
        latest_asof(
            rows,
            cutoff=T,
            asset=GOLD,
            source_id="fixture-quotes",
            max_age=timedelta(minutes=5),
            origin=DataOrigin.FIXTURE,
        )
        == initial
    )


@given(st.integers(0, 10000), st.integers(0, 10000))
def test_valid_probability_distribution_always_preserves_class_order(
    a: int, b: int
) -> None:
    x, y = sorted((a, b))
    p = Probabilities(x / 10000, (y - x) / 10000, (10000 - y) / 10000)
    assert p.values() == (x / 10000, (y - x) / 10000, (10000 - y) / 10000)
    assert p.confidence == max(p.values())
