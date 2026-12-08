"""Exact units at the money boundary; theoretical prices are never observations."""

from decimal import Context, Decimal, localcontext
from enum import StrEnum


class Asset(StrEnum):
    GOLD_18K_IRR_PER_GRAM = "GOLD_18K_IRR_PER_GRAM"
    USD_IRR_FREE = "USD_IRR_FREE"
    XAUUSD_USD_PER_TROY_OZ = "XAUUSD_USD_PER_TROY_OZ"
    USDT_IRR = "USDT_IRR"


class Unit(StrEnum):
    IRR_PER_GRAM = "IRR_PER_GRAM"
    TMN_PER_GRAM = "TMN_PER_GRAM"
    IRR_PER_USD = "IRR_PER_USD"
    TMN_PER_USD = "TMN_PER_USD"
    USD_PER_TROY_OZ = "USD_PER_TROY_OZ"
    IRR_PER_USDT = "IRR_PER_USDT"
    TMN_PER_USDT = "TMN_PER_USDT"


def canonical_unit(asset: Asset) -> Unit:
    if not isinstance(asset, Asset):
        raise TypeError("unrecognized asset")
    return {
        Asset.GOLD_18K_IRR_PER_GRAM: Unit.IRR_PER_GRAM,
        Asset.USD_IRR_FREE: Unit.IRR_PER_USD,
        Asset.XAUUSD_USD_PER_TROY_OZ: Unit.USD_PER_TROY_OZ,
        Asset.USDT_IRR: Unit.IRR_PER_USDT,
    }[asset]


def positive_price(value: Decimal) -> Decimal:
    """Require a positive exact number fitting NUMERIC(30,10) without rounding."""
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise ValueError("expected a finite positive Decimal price")
    _, digits, exp = value.as_tuple()
    assert isinstance(exp, int)  # special values rejected above
    # Ignore redundant trailing zeroes; never round an actual quote.
    pos = len(digits)
    while pos > 0 and digits[pos - 1] == 0:
        pos -= 1
    effective_exp = exp + len(digits) - pos
    if value.adjusted() >= 20 or effective_exp < -10:
        raise ValueError("price exceeds NUMERIC(30,10)")
    return value


def _shift_currency(value: Decimal, shift: int) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("expected finite Decimal money")
    sign, digits, exponent = value.as_tuple()
    assert isinstance(exponent, int)
    # Construct by digits, not multiplication/division under ambient precision.
    return Decimal((sign, digits, exponent + shift))


def toman_to_irr(value: Decimal) -> Decimal:
    return _shift_currency(value, 1)


def irr_to_toman(value: Decimal) -> Decimal:
    return _shift_currency(value, -1)


def canonical_price(asset: Asset, value: Decimal, unit: Unit) -> Decimal:
    """Normalize only compatible units; USDT is never substituted for free USD."""
    expected = canonical_unit(asset)
    if not isinstance(unit, Unit):
        raise TypeError("unrecognized unit")
    positive_price(value)
    if unit is expected:
        return value
    if (unit, expected) in {
        (Unit.TMN_PER_GRAM, Unit.IRR_PER_GRAM),
        (Unit.TMN_PER_USD, Unit.IRR_PER_USD),
        (Unit.TMN_PER_USDT, Unit.IRR_PER_USDT),
    }:
        return positive_price(toman_to_irr(value))
    raise ValueError(f"{unit.value} is incompatible with {asset.value}")


def economic_reference(xauusd: Decimal, usdirr: Decimal) -> Decimal:
    """Derived 18K IRR/gram reference, not a quoted benchmark or target."""
    positive_price(xauusd)
    positive_price(usdirr)
    with localcontext(Context(prec=50)):
        return xauusd * usdirr * Decimal("0.75") / Decimal("31.1034768")
