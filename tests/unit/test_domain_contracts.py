from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from deepnull.clock import (
    FrozenClock,
    SystemClock,
    as_utc,
    parse_provider_time,
    target_at,
    utc_iso,
)
from deepnull.domain.assets import (
    Asset,
    Unit,
    canonical_price,
    canonical_unit,
    economic_reference,
    irr_to_toman,
    positive_price,
    toman_to_irr,
)
from deepnull.domain.forecast import (
    Direction,
    ForecastStatus,
    ForecastWindow,
    Probabilities,
    Reason,
    classify_prices,
    classify_return,
    log_return,
)
from deepnull.domain.observations import (
    AvailabilityBasis,
    DataOrigin,
    Observation,
    Quality,
    QuoteKind,
    latest_asof,
)

D = Decimal
T = datetime(2026, 12, 8, 12, tzinfo=UTC)
GOLD = Asset.GOLD_18K_IRR_PER_GRAM


def obs() -> Observation:
    return Observation(
        asset=GOLD,
        source_id="fixture-quotes",
        event_key="q1",
        revision=1,
        event_at=T,
        ingested_at=T,
        available_at=T,
        basis=AvailabilityBasis.LIVE_OBSERVED,
        raw_value=D("1200.1"),
        raw_unit=Unit.TMN_PER_GRAM,
        payload_hash="a" * 64,
        quality=Quality.VALID,
        kind=QuoteKind.QUOTE,
        origin=DataOrigin.FIXTURE,
    )


def latest(
    *rows: Observation, offset: int = 0, allow_estimates: bool = False
) -> Observation | None:
    return latest_asof(
        rows,
        cutoff=T + timedelta(seconds=offset),
        asset=GOLD,
        source_id="fixture-quotes",
        max_age=timedelta(seconds=300),
        origin=DataOrigin.FIXTURE,
        include_estimated=allow_estimates,
    )


def test_t01_exact_money_units_and_reference() -> None:
    assert canonical_unit(GOLD) is Unit.IRR_PER_GRAM
    assert canonical_price(
        Asset.USD_IRR_FREE, D("1.2345678901"), Unit.TMN_PER_USD
    ) == D("12.345678901")
    assert canonical_price(Asset.USDT_IRR, D("1.5"), Unit.TMN_PER_USDT) == 15
    assert canonical_price(
        Asset.XAUUSD_USD_PER_TROY_OZ, D("3000.1"), Unit.USD_PER_TROY_OZ
    ) == D("3000.1")
    assert obs().price == D("12001")
    number = D("123456789012345678.1234567890")
    assert irr_to_toman(toman_to_irr(number)) == number
    assert economic_reference(D("31.1034768"), D("1000000")) == D("750000")
    assert positive_price(D("1.0000000000000000000000")) == 1
    assert positive_price(D("99999999999999999999.9999999999")) == D(
        "99999999999999999999.9999999999"
    )
    for bad in (
        D("1.00000000001"),
        D("NaN"),
        D("Infinity"),
        D("0"),
        D("-1"),
        D("1e20"),
    ):
        with pytest.raises(ValueError):
            positive_price(bad)
    with pytest.raises(ValueError):
        canonical_price(Asset.USD_IRR_FREE, D(10), Unit.IRR_PER_USDT)
    with pytest.raises(ValueError):
        canonical_price(GOLD, D("9e19"), Unit.TMN_PER_GRAM)
    with pytest.raises(ValueError):
        toman_to_irr(D("NaN"))


def test_t02_parse_explicit_calendar_zone_and_persian_digits() -> None:
    assert parse_provider_time(
        "۱۴۰۳/۰۱/۰۱ ۱۲:۰۰:۰۰", calendar="jalali", zone_name="Asia/Tehran"
    ) == datetime(2024, 3, 20, 8, 30, tzinfo=UTC)
    assert parse_provider_time(
        "١٤٠٣/١٢/٣٠ ١٢:٠٠+03:30", calendar="jalali", zone_name="Asia/Tehran"
    ) == datetime(2025, 3, 20, 8, 30, tzinfo=UTC)
    assert parse_provider_time("2026-12-08T12:00Z", calendar="gregorian") == T
    for invalid in (
        "2026-12-08",
        "2026-12-08 garbage",
        "2026-02-29 12:00:00Z",
        "2026-12-08 12:00+09:60",
        "X" * 65,
    ):
        with pytest.raises(ValueError):
            parse_provider_time(invalid, calendar="gregorian")
    with pytest.raises(ValueError):
        parse_provider_time("2026-12-08 12:00", calendar="gregorian")
    with pytest.raises(ValueError):
        parse_provider_time(
            "1500-01-01 10:00:00", calendar="jalali", zone_name="Asia/Tehran"
        )
    with pytest.raises(ValueError):
        parse_provider_time(
            "1404-12-30 10:00:00", calendar="jalali", zone_name="Asia/Tehran"
        )
    with pytest.raises(ValueError):
        parse_provider_time(
            "2026-12-08 12:00Z", calendar="gregorian", zone_name="Asia/Tehran"
        )
    with pytest.raises(ValueError):
        parse_provider_time(
            "2026-12-08 12:00Z", calendar="gregorian", zone_name="Unknown/Zone"
        )
    with pytest.raises(ValueError):
        as_utc(T.replace(tzinfo=None))


def test_t02_dst_requires_unambiguous_event_and_uses_elapsed_horizon() -> None:
    zone = "America/New_York"
    for wall in ("2024-03-10 02:15", "2024-11-03 01:15"):
        with pytest.raises(ValueError):
            parse_provider_time(wall, calendar="gregorian", zone_name=zone)
    first = parse_provider_time(
        "2024-11-03 01:15-04:00", calendar="gregorian", zone_name=zone
    )
    second = parse_provider_time(
        "2024-11-03 01:15-05:00", calendar="gregorian", zone_name=zone
    )
    assert target_at(first.astimezone(ZoneInfo(zone))) == second
    assert FrozenClock(T).now() == T
    assert utc_iso(T.astimezone(ZoneInfo(zone))) == "2026-12-08T12:00:00Z"
    assert SystemClock().now().tzinfo is UTC


def test_t03_log_classification_boundary() -> None:
    assert log_return(D(100), D(100)) == 0
    assert classify_prices(D(1000), D(1001)) is Direction.FLAT
    assert classify_prices(D(1000), D(1003)) is Direction.UP
    assert classify_prices(D(1000), D(997)) is Direction.DOWN
    # A simple +0.2% threshold is not the log-return boundary.
    assert classify_prices(D("1"), D("1.002001")) is Direction.FLAT
    for r in ("0.002", "-0.002", "0"):
        assert classify_return(D(r)) is Direction.FLAT
    assert classify_return(D("0.00200001")) is Direction.UP
    assert classify_return(D("-0.00200001")) is Direction.DOWN
    with pytest.raises(ValueError):
        classify_return(D("NaN"))
    with pytest.raises(ValueError):
        classify_return(D(0), D("-0.002"))
    assert ForecastStatus.NO_SIGNAL.value not in {d.value for d in Direction}
    assert (
        next(iter(Reason)) is Reason.PAUSED and list(Reason)[-1] is Reason.MISSED_SLOT
    )


def test_t04_simplex_and_unique_argmax() -> None:
    p = Probabilities(0.65, 0.2, 0.15)
    assert p.values() == (0.65, 0.2, 0.15)
    assert p.confidence == 0.65 and p.unique_argmax is Direction.UP
    assert Probabilities(0.4, 0.4, 0.2).unique_argmax is None
    assert Probabilities(0.1, 0.1, 0.8).unique_argmax is Direction.DOWN
    assert Probabilities(0.1, 0.8, 0.1).unique_argmax is Direction.FLAT
    assert Probabilities(0.2, 0.3, 0.500001).down == 0.500001
    assert Probabilities(0.2, 0.3, 0.499999).down == 0.499999
    for floats in [
        (float("nan"), 0, 1),
        (float("inf"), 0, 0),
        (-0.2, 0.6, 0.6),
        (1.2, 0, 0),
        (0.2, 0.3, 0.500002),
        (True, 0.0, 0.0),
    ]:
        with pytest.raises(ValueError):
            Probabilities(*floats)


def test_availability_and_revision_no_resurrection() -> None:
    base = obs()
    assert latest(base) == base
    assert latest(base, offset=300) == base
    assert latest(base, offset=301) is None
    assert (
        latest(replace(base, asset=Asset.USD_IRR_FREE, raw_unit=Unit.IRR_PER_USD))
        is None
    )
    assert latest(replace(base, source_id="other")) is None
    assert latest(replace(base, origin=DataOrigin.OBSERVED)) is None
    assert latest(replace(base, basis=AvailabilityBasis.CONSERVATIVE_ESTIMATE)) is None
    assert (
        latest(
            replace(base, basis=AvailabilityBasis.CONSERVATIVE_ESTIMATE),
            allow_estimates=True,
        )
        is not None
    )
    assert (
        latest(replace(base, basis=AvailabilityBasis.UNKNOWN), allow_estimates=True)
        is None
    )
    revoked = replace(
        base,
        revision=2,
        quality=Quality.QUARANTINED,
        available_at=T + timedelta(seconds=1),
    )
    assert latest(revoked, base) == base
    assert latest(revoked, base, offset=1) is None
    assert (
        latest(base, replace(base, revision=2, event_at=T + timedelta(days=1))) is None
    )
    collision = replace(base, raw_value=D(5))
    with pytest.raises(ValueError):
        latest(base, collision)
    assert latest(base, collision, revoked, offset=1) is None
    assert latest(revoked, base, collision, offset=1) is None
    for key in ("source_id", "event_key", "payload_hash"):
        with pytest.raises(ValueError):
            replace(base, **{key: ""})
    with pytest.raises(ValueError):
        replace(base, revision=0)
    with pytest.raises(ValueError):
        replace(base, ingested_at=T + timedelta(seconds=1))
    with pytest.raises(ValueError):
        latest_asof(
            [base],
            asset=GOLD,
            cutoff=T,
            max_age=timedelta(seconds=-1),
            source_id="fixture-quotes",
            origin=DataOrigin.FIXTURE,
        )
    with pytest.raises(ValueError):
        ForecastWindow(T, T - timedelta(seconds=1))
    assert ForecastWindow(T, T).target_at == T + timedelta(hours=1)


def test_unknown_boundary_values_cannot_select_eligible_data() -> None:
    with pytest.raises(TypeError):
        canonical_unit("GOLD_18K_IRR_PER_GRAM")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        canonical_price(GOLD, D(1), "TMN_PER_GRAM")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        replace(obs(), basis="LIVE_OBSERVED")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        latest_asof(
            [obs()],
            cutoff=T,
            asset=GOLD,
            source_id="fixture-quotes",
            max_age=timedelta(0),
            origin="OBSERVED",
        )  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        parse_provider_time("2026-01-01 10:00Z", calendar="other")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        Probabilities(0.5, 0.500001, 1e-300)
